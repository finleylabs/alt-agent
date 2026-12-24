"""Tests for the task browser (alt-agent tasks): its data model and statistics, then the real command in a
pseudo-terminal on records made with the fake executor.

Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import fcntl
import importlib.util
import json
import os
import pty
import re
import select
import signal
import shlex
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / 'skills' / 'alt-agent' / 'scripts'
TOOL = SCRIPTS / 'alt-agent'
FAKE = shlex.quote(str(ROOT / 'tests' / 'fake-executor'))
CLEAR = ('CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'ALT_AGENT_DEPTH', 'LC_ALL')


def load():
    spec = importlib.util.spec_from_file_location('alt_agent_tasks', SCRIPTS / 'alt_agent_tasks.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


T = load()
NOW = time.mktime((2026, 12, 8, 15, 0, 0, 0, 0, -1))


def meta(tid, rnd=1, status='done', session=None, resume=None, profile='codex', label='', ago=3600, dur=120, **extra):
    m = {'id': tid, 'round': rnd, 'max_rounds': 5, 'status': status, 'profile': profile, 'tier': 'ask', 'mode': 'plan',
         'label': label, 'exec': {'executor': 'codex'}, 'submitted_at': NOW - ago, 'started_at': NOW - ago,
         'question_head': 'question of ' + tid, 'workdir': '/w'}
    if status != 'running':
        m['ended_at'] = NOW - ago + dur
    if session:
        m['session_id'] = session
    if resume:
        m['resume_session'] = resume
    m.update(extra)
    return m


class TextTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual([T.fmt_dur(x) for x in (5, 65, 205, 3725)], ['5s', '1m 05s', '3m 25s', '1h 02m'])
        self.assertEqual([T.fmt_tokens(x) for x in (None, 950, 2500, 46000, 3900000)], ['–', '950', '2.5k', '46k', '3.9M'])
        self.assertEqual(T.cached_pct({'input': 1000, 'cached': 906}), '90.6%')
        self.assertEqual(T.cached_pct({'input': 0, 'cached': 0}), '–')
        self.assertEqual(T.fmt_when(NOW - 60, NOW), '14:59')
        self.assertEqual(T.fmt_when(NOW - 86400, NOW), '12-07 15:00')

    def test_clean_drops_terminal_controls(self):
        # a reply must not be able to move the cursor, retitle the window or clear the screen
        self.assertEqual(T.clean('a\x1b[2Jb\x1b]0;x\x07c\r\nd\te\x9bf'), 'a[2Jb]0;xc\nd   ef')

    def test_wrap_counts_wide_characters(self):
        lines = T.wrap_lines('一二三四五六七八九十', 8)
        self.assertEqual(lines, ['一二三四', '五六七八', '九十'])
        self.assertEqual(T.wrap_lines('alpha beta gamma delta', 12), ['alpha beta', 'gamma delta'])
        self.assertEqual(T.wrap_lines('a\n\nb', 20), ['a', '', 'b'])
        self.assertEqual(T.pad('长标签很长很长', 8), '长标签… ')         # cut, then padded to 8 columns
        self.assertEqual(T.wrap_lines('ab  ' + 'x' * 20, 10), ['ab  xxxxxx', 'xxxxxxxxxx', 'xxxx'])   # space too far back

    def test_wrap_is_linear(self):
        # one pass over the text: a long line without spaces, and one with, both wrap quickly
        for text in ('y' * 200000, 'word ' * 40000):
            start = time.time()
            lines = T.wrap_lines(text, 74)
            self.assertLess(time.time() - start, 2.0)
            self.assertTrue(all(T.dwidth(x) <= 74 for x in lines))
            self.assertEqual(''.join(lines).replace(' ', ''), text.replace(' ', ''))

    def test_read_file_head_and_tail(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / 'f'
            p.write_bytes(b'x' * 10 + b'\n' + b'y' * (T.READ_MAX + 10))
            head, cut = T.read_file(p)
            self.assertTrue(cut)
            self.assertTrue(head.startswith('x' * 10))
            tail, _ = T.read_file(p, tail=True)
            self.assertTrue(tail.endswith('y' * 10))
            self.assertEqual(T.read_file(Path(t) / 'missing'), (None, False))


class ModelTest(unittest.TestCase):
    def test_grouping_by_session(self):
        d = Path('/x')
        pairs = [(d, meta('a1', session='S1', label='one', ago=5000)),
                 (d, meta('a2', rnd=2, session='S1', resume='S1', label='one', ago=4000)),
                 (d, meta('b1', status='failed', ago=3000, label='two')),              # failed first round: alone
                 (d, meta('c1', status='running', ago=10, label='three')),
                 (d, meta('e1', session='S2', ago=2000)),
                 (d, meta('e3', rnd=3, resume='S2', ago=100, dur=50, label='kept'))]          # round 2 cleaned up: still together
        convs = T.conversations(pairs)
        by_label = {c.label: c for c in convs}
        self.assertEqual([m['id'] for _, m in by_label['one'].rounds], ['a1', 'a2'])
        self.assertEqual([m['id'] for _, m in by_label['kept'].rounds], ['e1', 'e3'])
        self.assertEqual({c.label: c.section for c in convs},
                         {'one': 'done', 'two': 'attention', 'three': 'running', 'kept': 'done'})
        self.assertEqual([c.label for c in convs], ['three', 'kept', 'two', 'one'])   # most recent activity first

    def test_section_and_search(self):
        d = Path('/x')
        cancelled = T.conversations([(d, meta('x', status='cancelled', label='stop'))])[0]
        self.assertEqual((cancelled.section, cancelled.status), ('done', 'cancelled'))   # a cancel is deliberate
        reaping = T.conversations([(d, meta('y', status='done', reap_pending=True))])[0]
        self.assertEqual(reaping.section, 'attention')
        conv = T.conversations([(d, meta('z', label='cache-design', profile='opus'))])[0]
        self.assertTrue(conv.matches('CACHE opus'))
        self.assertTrue(conv.matches('question of'))
        self.assertFalse(conv.matches('cache codex'))

    def test_stats(self):
        d = Path('/x')
        usage = {'a': {'input': 1000, 'cached': 900, 'output': 10}, 'b': {'input': 3000, 'cached': 1500, 'output': 30}}
        pairs = [(d, meta('a', session='S', dur=60, ago=3 * 86400)),
                 (d, meta('b', rnd=2, resume='S', dur=180, ago=86400, mode='edit')),
                 (d, meta('c', status='failed', profile='opus', ago=3600)),
                 (d, meta('old', dur=600, ago=40 * 86400))]
        convs = T.conversations(pairs)
        s = T.stats(convs, 30, NOW, lambda tdir, m: usage.get(m['id']))
        self.assertEqual((s['rounds'], s['conversations'], s['resumed'], s['with_usage']), (3, 2, 1, 2))
        self.assertEqual(round(s['done_pct']), 67)
        self.assertEqual(s['median'], 120)
        prof = dict(s['profiles'])
        self.assertEqual(prof['codex']['usage'], {'input': 4000, 'cached': 2400, 'output': 40})
        self.assertEqual((prof['opus']['failed'], prof['opus']['usage']), (1, None))
        self.assertEqual(s['modes'], {'plan': 2, 'edit': 1})
        self.assertEqual(len(s['per_day']), 3)
        everything = T.stats(convs, None, NOW, lambda tdir, m: None)
        self.assertEqual((everything['rounds'], everything['with_usage']), (4, 0))
        self.assertEqual(T.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.9), 9)


class InfoTest(unittest.TestCase):
    def test_empty_log_hint(self):
        # codex and agy write their progress to stdout.txt, so an empty log says where it is
        b = T.Browser(None, None)
        b.tab = T.TABS.index('Log')
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / 'log.txt').write_text('')
            for executor, hint in (('codex', True), ('agy', True), ('claude', False)):
                m = meta('t-' + executor, exec={'executor': executor})
                text = '\n'.join(b.content(Path(t), m, 100))
                self.assertEqual('%s writes its progress as JSON events to stdout.txt' % executor in text, hint, text)

    def test_session_total_only_for_codex(self):
        b = T.Browser(None, None)
        total = {'input': 140, 'cached': 100, 'output': 9}
        claude = meta('c', exec={'executor': 'claude'}, usage_total=total, usage=total)
        self.assertNotIn('total so far', '\n'.join(b.info_lines(Path('/x'), claude, 100)))   # an older record's claude total
        codex = meta('x', usage_total=total, usage=total)
        self.assertIn('Session     total so far: input 140', '\n'.join(b.info_lines(Path('/x'), codex, 100)))

    def test_round_that_runs_elsewhere_by_itself(self):
        b = T.Browser(None, None)
        m = meta('x', status='running', remote={'host': 'devbox'})
        self.assertNotIn('by itself', '\n'.join(b.info_lines(Path('/x'), m, 100)))
        self.assertIn('runs on devbox by itself; what is shown is as of the last look', ' '.join('\n'.join(
            b.info_lines(Path('/x'), {**m, 'async': True}, 100)).split()))

    def test_log_of_a_round_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / 'log.txt').write_text('')
            self.assertIn('log empty', T.activity(d, time.time()))
            (d / 'remote.log').write_text('from there')
            self.assertRegex(T.activity(d, time.time()), '^log 10 B, written')
            self.assertEqual(T.tab_file('Log', d), d / 'remote.log')    # what the tab shows, and p prints
            self.assertEqual(T.tab_file('Reply', d), d / 'reply.md')


class BrowserTest(unittest.TestCase):
    """The real command in a pseudo-terminal, on records made with the fake executor."""
    KEYS = {'DOWN': '\x1b[B', 'UP': '\x1b[A', 'RIGHT': '\x1b[C', 'LEFT': '\x1b[D', 'ENTER': '\r', 'ESC': '\x1b', 'TAB': '\t'}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix='alt-agent-tasks-')
        tmp = Path(cls._tmp.name).resolve()
        cls.home, work, state = tmp / 'data', tmp / 'work', tmp / 'state'
        for d in (cls.home, work, state):
            d.mkdir()
        cls.env = {**{k: v for k, v in os.environ.items() if k not in CLEAR},
                   'ALT_AGENT_HOME': str(cls.home), 'FAKE_STATE': str(state), 'TERM': 'xterm', 'LANG': 'C.UTF-8'}
        cfg = ('record = "%s"\nmax_rounds = 5\nwait = "20s"\nselectable = ["fake"]\n\n[profiles.fake]\nexecutor = "command"\n'
               'command = "%s --mode {mode} --session {session}"\nresume = "%s --mode {mode} --resume {session}"\n'
               'modes = { plan = "plan" }\n')

        def ask(*args, record='full'):
            (cls.home / 'config.toml').write_text(cfg % (record, FAKE, FAKE))
            subprocess.run([sys.executable, str(TOOL), 'ask', *args], cwd=work, env=cls.env, capture_output=True, timeout=60)

        ask('design of the \x1b[2Jcache layer', '--profile', 'fake', '--label', 'cache-design')
        ask('and eviction?', '--resume', 'cache-design')
        ask('FAKE_FAIL break', '--profile', 'fake', '--label', 'broken-run')
        ask('a quick one', '--profile', 'fake', '--label', 'lean-one', record='lean')
        cls.tasks = sorted(p.name for p in (cls.home / 'tasks').iterdir())

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def drive(self, keys, cols=100, rows=30):
        """Run `alt-agent tasks`, type keys, quit with q; return (exit code, raw output, each screen as text)."""
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execve(sys.executable, [sys.executable, str(TOOL), 'tasks'], self.env)
            finally:
                os._exit(127)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))
        out, screens = bytearray(), []

        def drain(seconds):
            end = time.time() + seconds
            while time.time() < end:
                if select.select([fd], [], [], 0.05)[0]:
                    try:
                        out.extend(os.read(fd, 65536))
                    except OSError:
                        return

        def screen():
            frame = out.decode('utf-8', 'replace').rsplit('\x1b[H', 1)[-1]
            return re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', frame).replace('\r', '')

        try:
            end = time.time() + 10
            while b'alt-agent tasks' not in out and time.time() < end:
                drain(0.1)
            drain(0.5)   # the rest of the first frame (it may come in several reads, e.g. on macOS)
            screens.append(screen())
            for k in keys + ['q']:
                try:
                    os.write(fd, self.KEYS.get(k, k).encode())
                except OSError:   # it has already exited (e.g. after p); macOS reports EIO on a closed terminal
                    break
                drain(0.4)
                screens.append(screen())
            end = time.time() + 10
            while time.time() < end:
                done, status = os.waitpid(pid, os.WNOHANG)
                if done:
                    return os.waitstatus_to_exitcode(status), out.decode('utf-8', 'replace'), screens
                drain(0.1)
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            self.fail('alt-agent tasks did not exit; output:\n%s' % out.decode(errors='replace')[-2000:])
        finally:
            os.close(fd)

    def test_list_sections_and_preview(self):
        code, raw, screens = self.drive([])
        self.assertEqual(code, 0, raw[-1500:])
        first = screens[0]
        self.assertIn('3 conversations · 4 rounds', first)
        self.assertLess(first.index('NEEDS ATTENTION 1'), first.index('DONE 2'))   # the failed one comes first
        self.assertRegex(first, r'› ✕  broken-run +fake +ask +1/5 +failed')
        self.assertIn('A  failed: command exit code 1', first)                  # preview of the selected one
        self.assertIn('\x1b[?1049h', raw)                                        # alternate screen, left on exit
        self.assertTrue(raw.rstrip().endswith('\x1b[?1049l'))
        self.assertNotIn('Traceback', raw)

    def test_detail_sections_and_rounds(self):
        # down to cache-design (DONE: lean-one, then cache-design), open it: the latest round's reply
        code, raw, screens = self.drive(['DOWN', 'DOWN', 'ENTER', 'TAB', 'LEFT', '4'])
        self.assertEqual(code, 0, raw[-1500:])
        reply, question, earlier, info = screens[3], screens[4], screens[5], screens[6]
        self.assertIn('cache-design', reply)
        self.assertIn('[2 ✓]', reply)
        self.assertIn('turn=2', reply)                             # the fake executor's reply
        self.assertIn('and eviction?', question)
        self.assertIn('[1 ✓]', earlier)
        self.assertIn('design of the [2Jcache layer', earlier)   # the escape sequence was not passed to the terminal
        self.assertNotIn('\x1b[2Jcache', raw)
        self.assertIn('Tokens      – (not reported)', info)       # command profiles report no token use
        self.assertIn('Profile     fake (command)', info)

    def test_lean_and_failed_rounds(self):
        code, raw, screens = self.drive(['ENTER', 'ESC', 'DOWN', 'ENTER', '2'])
        self.assertEqual(code, 0, raw[-1500:])
        self.assertIn('(no reply: the round failed)', screens[1])
        self.assertIn('fake: failing on purpose', screens[1])
        self.assertIn('lean-one', screens[4])
        self.assertIn('(dropped: record = lean)', screens[5])

    def test_search_and_stats(self):
        code, raw, screens = self.drive(['/', 'l', 'e', 'a', 'n', 'ENTER', 'ESC', 't', 'LEFT', 'RIGHT', 'RIGHT'])
        self.assertEqual(code, 0, raw[-1500:])
        found = screens[6]
        self.assertIn('search: "lean"', found)
        self.assertIn('lean-one', found)
        self.assertNotIn('broken-run', found)
        self.assertIn('broken-run', screens[7])                       # esc cleared the search
        stats = screens[8]
        self.assertIn('4 rounds  ·  3 conversations  ·  75% done', stats)
        self.assertRegex(stats, r'fake +4 +3 +1 +0')
        self.assertIn('token use known for 0 of 4 rounds', stats)
        self.assertIn('[7d]', screens[9])
        self.assertIn('[all]', screens[11])

    def test_print_path(self):
        code, raw, _ = self.drive(['DOWN', 'DOWN', 'ENTER', 'p'])
        self.assertEqual(code, 0, raw[-1500:])
        printed = raw.rsplit('\x1b[?1049l', 1)[-1]                   # after the screen is restored
        self.assertRegex(printed, r'/tasks/[^/]+/reply\.md')
        self.assertTrue(Path(printed.strip().splitlines()[0]).is_file())

    def test_signals_and_paused_output_restore_the_terminal(self):
        # Ctrl-S (would pause output) then q; and a kill while it runs: both leave with the terminal restored
        code, raw, _ = self.drive(['\x13'])
        self.assertEqual(code, 0, raw[-800:])
        self.assertTrue(raw.rstrip().endswith('\x1b[?25h\x1b[?1049l'))
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            pid, fd = pty.fork()
            if pid == 0:
                try:
                    os.execve(sys.executable, [sys.executable, str(TOOL), 'tasks'], self.env)
                finally:
                    os._exit(127)
            out = bytearray()
            try:
                end = time.time() + 10
                while b'alt-agent tasks' not in out and time.time() < end:
                    if select.select([fd], [], [], 0.1)[0]:
                        out.extend(os.read(fd, 65536))
                os.kill(pid, sig)
                end, status = time.time() + 10, None
                while time.time() < end and status is None:
                    if select.select([fd], [], [], 0.1)[0]:
                        try:
                            data = os.read(fd, 65536)
                        except OSError:   # EIO once the terminal's other end is closed: stop reading, keep waiting
                            data = b''
                        out.extend(data)
                    done, st = os.waitpid(pid, os.WNOHANG)
                    if done == pid:
                        status = st
                if status is None:
                    os.kill(pid, 9)
                    os.waitpid(pid, 0)
                    self.fail('no exit after %s' % sig)
                self.assertEqual(os.waitstatus_to_exitcode(status), 0)
                self.assertIn(b'\x1b[?25h\x1b[?1049l', out)
                self.assertNotIn(b'Traceback', out)
            finally:
                os.close(fd)

    def test_leaves_when_the_terminal_takes_no_output(self):
        # nobody reads the terminal (like an SSH client that stopped reading): redraws fill its output queue, and a
        # kill must still end the browser within a couple of seconds, not wait for the queue to drain. The test keeps
        # its own end of the browser's side of the terminal open: macOS drops unread output once that side is closed
        master, slave = os.openpty()
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack('HHHH', 60, 200, 0, 0))
        proc = subprocess.Popen([sys.executable, str(TOOL), 'tasks'], stdin=slave, stdout=slave, stderr=slave,
                                env=self.env, start_new_session=True)
        try:
            out = bytearray()
            end = time.time() + 10
            while b'alt-agent tasks' not in out and time.time() < end:
                if select.select([master], [], [], 0.1)[0]:
                    out.extend(os.read(master, 65536))
            for _ in range(300):   # keys make it redraw; the output is no longer read
                os.write(master, b'jk')
            time.sleep(1)
            proc.send_signal(signal.SIGTERM)
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.fail('the browser did not leave while its output was blocked')
            self.assertEqual(code, 0)
            # reading again: the queued drawing was dropped, so the screen restoring did reach the terminal
            after = bytearray()
            while select.select([master], [], [], 0.5)[0]:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                after.extend(data)
            self.assertIn(b'\x1b[?25h\x1b[?1049l', after)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(slave)
            os.close(master)

    def test_terminal_that_is_not_the_controlling_one(self):
        # stdin and stdout on a terminal, but no controlling terminal (a new session that never acquired one):
        # /dev/tty would fail; the browser opens the terminal its stdout is on
        master, slave = os.openpty()
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 100, 0, 0))
        proc = subprocess.Popen([sys.executable, str(TOOL), 'tasks'], stdin=slave, stdout=slave, stderr=slave,
                                env=self.env, start_new_session=True)
        os.close(slave)
        out = bytearray()
        try:
            end = time.time() + 10
            while b'alt-agent tasks' not in out and time.time() < end and proc.poll() is None:
                if select.select([master], [], [], 0.1)[0]:
                    with contextlib.suppress(OSError):
                        out.extend(os.read(master, 65536))
            self.assertIn(b'alt-agent tasks', out, out[-500:])
            os.write(master, b'q')
            self.assertEqual(proc.wait(timeout=10), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master)

    def test_small_terminal(self):
        code, raw, screens = self.drive([], cols=40, rows=10)
        self.assertEqual(code, 0)
        self.assertIn('too small', screens[0])

    def test_records_unchanged(self):
        before = {p: p.read_bytes() for p in (self.home / 'tasks').rglob('*') if p.is_file()}
        self.drive(['ENTER', 'TAB', 'TAB', 'TAB', 'ESC', 't', 'ESC'])
        after = {p: p.read_bytes() for p in (self.home / 'tasks').rglob('*') if p.is_file()}
        self.assertEqual(before, after)   # browsing finished tasks writes nothing



class ObservedStateTest(BrowserTest):
    """Records written by hand: a running task whose worker is gone, one with leftover processes, and fields carrying
    terminal control sequences. The browser shows them and changes nothing."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix='alt-agent-tasks-')
        cls.home = Path(cls._tmp.name).resolve() / 'data'
        cls.env = {**{k: v for k, v in os.environ.items() if k not in CLEAR},
                   'ALT_AGENT_HOME': str(cls.home), 'TERM': 'xterm', 'LANG': 'C.UTF-8'}
        now = time.time()
        gone = subprocess.Popen(['true'])   # a worker that has exited and been reaped: a real, valid pid on every platform
        gone.wait()
        records = [
            meta('20261208-ask-dead01', status='running', label='dead-worker', pid=gone.pid, pid_start='1',
                 submitted_at=now - 600, started_at=now - 600, exec={'executor': 'command'}),
            meta('20261208-ask-reap01', status='cancelled', label='left-over', reap_pending=True,
                 reap_error='1 process(es) have not exited yet', submitted_at=now - 500, ended_at=now - 400),
            meta('20261208-ask-evil01', status='failed', label='evil\x1b]0;pwned\x07label',
                 error='boom \x1b[2J\x1b[31mred', workdir='/w/\x1b[5mblink', question_head='q \x1b[H',
                 submitted_at=now - 300, ended_at=now - 200),
        ]
        for m in records:
            d = cls.home / 'tasks' / m['id']
            d.mkdir(parents=True)
            (d / 'meta.json').write_text(json.dumps(m))
            (d / 'lock').touch()

    def test_list_sections_and_preview(self):
        code, raw, screens = self.drive([])
        self.assertEqual(code, 0, raw[-1500:])
        first = screens[0]
        self.assertIn('NEEDS ATTENTION 3', first)
        self.assertRegex(first, r'✕  dead-worker .+worker gone')
        self.assertRegex(first, r'⊘  left-over .+processes left')
        # nothing from the records reaches the terminal as a control sequence
        for seq in ('\x1b]0;pwned', '\x1b[2J', '\x1b[31mred', '\x1b[5m', 'q \x1b[H'):
            self.assertNotIn(seq, raw.split('\x1b[?1049h', 1)[1])
        self.assertIn('evil]0;pwnedlabel', first)

    def test_preview_of_observed_states(self):
        code, raw, screens = self.drive(['DOWN', 'DOWN'])   # newest activity first: evil, left-over, dead-worker
        self.assertEqual(code, 0, raw[-1500:])
        self.assertIn('failed: boom [2J[31mred', screens[0])
        self.assertIn('processes are not confirmed to have exited; alt-agent cancel 20261208', screens[1])
        self.assertIn('alt-agent status 20261208-ask-dead01 records it as failed', screens[2])

    def test_detail_sections_and_rounds(self):
        code, raw, screens = self.drive(['DOWN', 'DOWN', 'ENTER', '4'])
        self.assertEqual(code, 0, raw[-1500:])
        self.assertIn('[1 ✕]', screens[3])
        self.assertIn('its worker process is gone', screens[4])

    def test_records_unchanged(self):
        before = {p: p.read_bytes() for p in (self.home / 'tasks').rglob('*') if p.is_file()}
        self.drive(['ENTER', '4', 'ESC', 'DOWN', 'ENTER', 'ESC', 'DOWN', 'ENTER', 'ESC', 't'])
        after = {p: p.read_bytes() for p in (self.home / 'tasks').rglob('*') if p.is_file()}
        self.assertEqual(before, after)   # no failed mark, no reaping: the browser only observes

    def test_lean_and_failed_rounds(self):
        pass   # covered by BrowserTest

    def test_search_and_stats(self):
        code, raw, screens = self.drive(['t'], cols=50, rows=20)   # the narrowest size: every column still shown
        self.assertEqual(code, 0, raw[-1500:])
        stats = screens[1]
        for col in ('Rounds', 'Cancel', 'Median', 'p90', 'Input', 'Cached', 'Output'):
            self.assertIn(col, stats)

    def test_print_path(self):
        pass   # covered by BrowserTest


if __name__ == '__main__':
    unittest.main()
