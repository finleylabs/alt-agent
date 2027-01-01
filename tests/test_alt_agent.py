"""alt-agent regression tests: a fake executor covers async waiting, cancellation, recovery, resume, context, scope detection and cleanup.

Run: python3 -m unittest discover -s tests -v
"""
import io
import importlib.machinery
import importlib.util
import contextlib
import errno
import json
import os
import re
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / 'skills' / 'alt-agent'
TOOL = SKILL / 'scripts' / 'alt-agent'
FAKE = ROOT / 'tests' / 'fake-executor'
FAKE_CMD = shlex.quote(str(FAKE))   # command profiles run through bash: quote the path (it may contain spaces)
FAKE_AGY = ROOT / 'tests' / 'fake-agy'
FAKE_CODEX = ROOT / 'tests' / 'fake-codex'
FAKE_SSH = ROOT / 'tests' / 'fake-ssh'


def load_module():
    loader = importlib.machinery.SourceFileLoader('alt_agent_mod', str(TOOL))
    spec = importlib.util.spec_from_loader('alt_agent_mod', loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


# Variables cleared from the test environment (the tests may themselves run inside an agent): host session ids
# decide the scope, ALT_AGENT_DEPTH would refuse every call, and the rest would change what the helper receives
TEST_CLEAR = ('CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CODEX_THREAD_ID', 'ALT_AGENT_DEPTH',
              'CLAUDE_CODE_CHILD_NOTES_DIR', 'CLAUDE_CODE_SKIP_PROMPT_HISTORY', 'GIT_DIR', 'GIT_WORK_TREE',
              'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES')

SESSION = 'aaaaaaaa-1111-2222-3333-444444444444'
SCOPE = 'claude-code-' + SESSION


def config(**over):
    base = {
        'record': '"full"', 'max_rounds': '3', 'wait': '"10s"',
        'retention': '{ days = 30, log_max = "1MB" }',
    }
    base.update({k: v for k, v in over.items() if k != 'extra'})
    head = '\n'.join('%s = %s' % kv for kv in base.items())
    return head + '''
selectable = ["fake", "fake-review"]

[profiles.fake]
executor = "command"
command  = "%(fake)s --mode {mode} --session {session}"
resume   = "%(fake)s --mode {mode} --resume {session}"
modes    = { plan = "plan", edit = "edit", auto = "auto", danger = "danger" }
note     = "fake executor"

[profiles.fake-review]
executor = "command"
command  = "%(fake)s --mode {mode} --session {session}"
modes    = { plan = "plan", edit = "edit", auto = "auto", danger = "danger" }

[profiles.hidden]
executor = "command"
command  = "%(fake)s --mode {mode} --session {session}"
resume   = "%(fake)s --mode {mode} --resume {session}"
modes    = { plan = "plan", edit = "edit", auto = "auto", danger = "danger" }
''' % {'fake': FAKE_CMD} + over.get('extra', '')


def group_members_alive(pgid):
    """The processes of a process group that are not zombies (Linux: /proc; elsewhere: ps)."""
    if os.path.exists('/proc/self/stat'):
        out = []
        for stat in Path('/proc').glob('[0-9]*/stat'):
            with contextlib.suppress(OSError):
                fields = stat.read_text().rsplit(')', 1)[1].split()
                if int(fields[2]) == pgid and fields[0] != 'Z':
                    out.append(int(stat.parent.name))
        return out
    r = subprocess.run(['ps', '-Ao', 'pid=,pgid=,stat='], capture_output=True, text=True)
    return [int(f[0]) for f in (ln.split() for ln in r.stdout.splitlines()) if int(f[1]) == pgid and not f[2].startswith('Z')]


def proc_running(pid):
    """The process exists and is not a zombie. Linux reads /proc, other platforms use ps."""
    if os.path.exists('/proc/self/stat'):
        try:
            s = Path('/proc/%d/stat' % pid).read_text()
        except OSError:
            return False
        return s[s.rindex(')') + 2:].split()[0] not in ('Z', 'X')
    for _ in range(20):
        r = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True)
        if r.stdout.strip() or not r.stderr.strip():   # else the lookup failed, which macOS ps does now and then
            break
        time.sleep(0.05)
    return bool(r.stdout.strip()) and not r.stdout.strip().startswith('Z')


def wait_until(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class AltAgentTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='alt-agent-test-')
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / 'data'
        self.proj = self.tmp / 'proj'
        self.state = self.tmp / 'state'
        for d in (self.home, self.proj, self.state):
            d.mkdir()
        self.write_config(config())
        self.env = {k: v for k, v in os.environ.items() if k not in TEST_CLEAR}
        # guard: any unexpected real codex or agy call during tests fails immediately, without network access
        guard = self.tmp / 'bin'
        guard.mkdir()
        for agent in ('codex', 'agy'):
            (guard / agent).write_text('#!/bin/sh\necho "test guard: real %s must not run" >&2\nexit 97\n' % agent)
            (guard / agent).chmod(0o755)
        self.env.update(ALT_AGENT_HOME=str(self.home), FAKE_STATE=str(self.state),
                        CLAUDECODE='1', CLAUDE_CODE_SESSION_ID=SESSION,
                        PATH='%s:%s' % (guard, os.environ.get('PATH', '')))

    def tearDown(self):
        # safety net: stop tasks still running at the end of a test
        for meta_path in self.home.glob('tasks/*/meta.json'):
            try:
                meta = json.loads(meta_path.read_text())
            except ValueError:
                continue
            if isinstance(meta, dict) and meta.get('status') == 'running':
                self.run_tool('cancel', meta['id'])
        self._tmp.cleanup()

    def write_config(self, text):
        (self.home / 'config.toml').write_text(text)

    def run_tool(self, *args, cwd=None, env=None, timeout=60, profile='fake'):
        """Runs alt-agent. A new ask / review conversation must name a profile: unless the call gives --profile or
        --resume itself, profile is added (None: the call is run as given)."""
        if profile and args[:1] in (('ask',), ('review',)) and not {'--profile', '--resume'} & set(args):
            args = (*args, '--profile', profile)
        e = dict(self.env)
        for k, v in (env or {}).items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        return subprocess.run([sys.executable, str(TOOL), *args], cwd=str(cwd or self.proj), env=e,
                              capture_output=True, text=True, timeout=timeout)

    def task_dirs(self):
        return sorted(self.home.glob('tasks/2*'))

    def meta(self, tid):
        [d] = [d for d in self.task_dirs() if d.name == tid]
        return json.loads((d / 'meta.json').read_text())

    @staticmethod
    def task_id(out):
        m = re.search(r'\[(\d{8}-[a-z]+-[0-9a-f]{6})\]', out)
        assert m, out
        return m.group(1)

    def fake_pids(self):
        files = list(self.state.glob('pids-*'))
        self.assertEqual(len(files), 1)
        return [int(p) for p in files[0].read_text().split()]

    # ------------------------------------------------------------------ basic calls

    def test_refuses_up_front_when_processes_cannot_be_inspected(self):
        # e.g. a sandbox that blocks ps: refuse before writing anything, so no failed task is left behind
        r = self.run_tool('ask', 'x', env={'ALT_AGENT_FAULT': 'no-inspection'})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('cannot inspect processes', r.stderr)
        self.assertEqual(self.task_dirs(), [])
        self.assertFalse((self.home / 'tasks').exists())   # checked before anything is written
        r = self.run_tool('review', '--goal', 'g', '.', env={'ALT_AGENT_FAULT': 'no-inspection'})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('cannot inspect processes', r.stderr)
        r = self.run_tool('ask', 'first', '--label', 'c')
        self.assertEqual(r.returncode, 0, r.stderr)
        convs = list(self.home.glob('conversations/*.json'))
        self.assertEqual(len(convs), 1)
        before = convs[0].read_text()
        r = self.run_tool('ask', '--resume', 'c', 'second', env={'ALT_AGENT_FAULT': 'no-inspection'})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(convs[0].read_text(), before)          # no round reserved
        self.assertEqual(len(self.task_dirs()), 1)
        r = self.run_tool('doctor', env={'ALT_AGENT_FAULT': 'no-inspection'})
        self.assertEqual(r.returncode, 1)
        self.assertIn('cannot inspect processes', r.stdout)

    def test_config_example_matches_builtin_default(self):
        # the example shipped in the skill directory must stay identical to the built-in default
        self.assertEqual((SKILL / 'config.example.toml').read_text(encoding='utf-8'), load_module().DEFAULT_CONFIG)

    def test_copied_skill_dir_runs_standalone(self):
        # skill installers copy only the skill directory: the copy must run on its own (worker and gate re-exec it)
        copy = self.tmp / 'elsewhere' / 'alt-agent'
        shutil.copytree(SKILL, copy)
        other = self.tmp / 'other-project'
        other.mkdir()
        r = subprocess.run([str(copy / 'scripts' / 'alt-agent'), 'ask', 'hello', '--profile', 'fake'], cwd=str(other), env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('turn=1', r.stdout)
        self.assertIn('cwd=%s' % other, r.stdout)
        meta = json.loads(next(self.home.glob('tasks/*/meta.json')).read_text())
        self.assertEqual(meta['exec']['command'], FAKE_CMD + ' --mode {mode} --session {session}')

    def test_helper_env(self):
        # listed independently of the main program, so dropping or adding a name there makes this test fail
        drop = ('CLAUDE_CODE_CHILD_NOTES_DIR', 'CLAUDE_CODE_SKIP_PROMPT_HISTORY', 'GIT_DIR', 'GIT_WORK_TREE',
                'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES')
        # everything else passes through as is, host session variables included (tested harmless)
        keep = {'CLAUDECODE': '1', 'CLAUDE_CODE_MESSAGING_SOCKET': '/tmp/s.sock', 'CODEX_THREAD_ID': 'T',
                'OTHER_HOST_SESSION_ID': 'H', 'CLAUDE_CONFIG_DIR': '/tmp/cfg', 'CODEX_HOME': '/tmp/codex',
                'CLAUDE_CODE_EFFORT_LEVEL': 'low', 'HTTPS_PROXY': 'http://proxy:3128', 'ANTHROPIC_API_KEY': 'k1',
                'SOME_UNKNOWN_SETTING': 'v'}
        dropped = {k: '/nonexistent' if k.startswith('GIT_') else 'x' for k in drop}
        r = self.run_tool('ask', 'hi', env={**dropped, **keep, 'FAKE_CHECK_VARS': ','.join([*drop, *keep]),
                                            'FAKE_SHOW_VALUES': ','.join(keep)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('leaked=%s ' % ','.join(keep), r.stdout)
        self.assertIn('values=%s ' % ';'.join('%s=%s' % kv for kv in keep.items()), r.stdout)   # values unchanged
        self.assertEqual(self.meta(self.task_id(r.stdout))['scope'], 'claude-code-' + SESSION)  # read from the caller

    def test_git_location_vars_do_not_redirect(self):
        # called with GIT_DIR / GIT_WORK_TREE pointing at repo B (as from a git hook): repo A is still used,
        # by alt-agent's own git calls and by the helper
        a = self.make_repo()
        (a / 'sub').mkdir()
        b = self.tmp / 'repoB'
        b.mkdir()
        self.git(b, 'init', '-q', '-b', 'main')
        (b / 'b.txt').write_text('b\n')
        self.git(b, 'add', 'b.txt')
        self.git(b, 'commit', '-q', '-m', 'b')
        redirect = {'GIT_DIR': str(b / '.git'), 'GIT_WORK_TREE': str(b), 'GIT_OBJECT_DIRECTORY': str(b / '.git' / 'objects'),
                    'FAKE_CHECK_VARS': 'GIT_DIR,GIT_WORK_TREE,GIT_OBJECT_DIRECTORY'}
        r = self.run_tool('ask', 'x', cwd=a / 'sub', env=redirect)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('cwd=%s' % a, r.stdout)
        self.assertIn('leaked=- ', r.stdout)
        mb = subprocess.run(['git', '-C', str(a), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        for base in ('main', 'HEAD'):
            r = self.run_tool('review', '--goal', 'g', '--base', base, cwd=a / 'sub', env=redirect)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('Repository: %s\n' % a, r.stdout)
            self.assertIn('since %s ' % mb, r.stdout)

    def test_workdir_path_kept_exactly(self):
        # a repository whose name ends in a space, next to one that does not: the exact one is used
        spaced, plain = self.tmp / 'app ', self.tmp / 'app'
        for d in (spaced, plain):
            (d / 'sub').mkdir(parents=True)
            self.git(d, 'init', '-q')
        self.assertEqual(self.first_meta(spaced / 'sub')['workdir'], str(spaced))
        bad = self.tmp / os.fsdecode(b'bad-\xff')                     # not representable in UTF-8
        try:
            bad.mkdir()
        except OSError as e:
            if e.errno != errno.EILSEQ:
                raise
            self.skipTest('this file system allows only UTF-8 names (e.g. APFS), so such a directory cannot exist')
        r = self.run_tool('ask', 'x', cwd=bad)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('not valid UTF-8', r.stderr)

    def test_ask_done_and_records(self):
        r = self.run_tool('ask', 'hello', 'world')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('turn=1', r.stdout)
        self.assertIn('depth=1', r.stdout)            # the helper has ALT_AGENT_DEPTH
        self.assertIn('claudecode=1', r.stdout)       # host session variables pass through (tested harmless)
        self.assertIn('host_session=%s' % SESSION, r.stdout)
        self.assertIn('cwd=%s' % self.proj, r.stdout)  # the helper runs in the project directory
        self.assertIn('consultant', r.stdout)          # the first round carries the preamble
        self.assertIn('hello world', r.stdout)
        self.assertIn('rounds: 1/3', r.stdout)
        [d] = self.task_dirs()
        self.assertEqual(d.parent, self.home / 'tasks')                # all tasks in one flat directory
        meta = json.loads((d / 'meta.json').read_text())
        self.assertEqual((meta['status'], meta['round'], meta['tier']), ('done', 1, 'ask'))
        self.assertEqual((meta['scope'], meta['workdir']), (SCOPE, str(self.proj)))
        self.assertFalse((self.home / 'projects').exists())
        self.assertTrue(meta['session_id'])
        self.assertEqual(sorted(p.name for p in d.iterdir()), ['input.md', 'lock', 'log.txt', 'meta.json', 'reply.md', 'stdout.txt'])
        self.assertIn('hello world', (d / 'reply.md').read_text())
        self.assertTrue((self.home / 'state.lock').exists())
        self.assertFalse((self.home / 'locks').exists())        # no per-session / per-conversation lock files
        [conv] = list((self.home / 'conversations').glob('*.json'))
        self.assertEqual(json.loads(conv.read_text()), {'rounds': 1, 'last_task': d.name})

    def test_question_from_file(self):
        q = self.tmp / 'q.md'
        q.write_text('question from a file')
        r = self.run_tool('ask', '-f', str(q))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('question from a file', r.stdout)

    def test_mode_per_round(self):
        r = self.run_tool('ask', 'q1', '--label', 'm')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('mode: plan', r.stdout.splitlines()[0])                  # default
        self.assertIn('Permission mode for this round: plan (read-only', r.stdout)
        r = self.run_tool('ask', 'q2', '--resume', 'm', '--mode', 'edit')
        self.assertIn('mode: edit', r.stdout.splitlines()[0])
        self.assertIn('Permission mode for this round: edit', r.stdout)     # stated on resumes too
        r = self.run_tool('ask', 'q3', '--resume', 'm')
        self.assertIn('mode: plan', r.stdout.splitlines()[0])                  # not inherited from the previous round
        self.assertEqual(self.meta(self.task_id(r.stdout))['mode'], 'plan')
        (self.proj / 'x.md').write_text('x')
        r = self.run_tool('review', '--goal', 'g', 'x.md', '--mode', 'danger')
        self.assertIn('Permission mode for this round: danger', r.stdout)
        r = self.run_tool('ask', 'x', '--mode', 'yolo')
        self.assertEqual(r.returncode, 2)
        self.assertIn('unknown --mode', r.stderr)

    def test_command_contract(self):
        r = self.run_tool('ask', 'first', '--label', 'k', '--mode', 'edit')
        self.assertEqual(r.returncode, 0, r.stderr)
        sid = re.search(r'session=(\S+)', r.stdout).group(1)
        self.assertIn('mode=edit', r.stdout)
        self.assertEqual(self.meta(self.task_id(r.stdout))['session_id'], sid)   # the id alt-agent generated
        r = self.run_tool('ask', 'second', '--resume', 'k')                       # the fake refuses unknown resumes
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('turn=2 session=%s mode=plan' % sid, r.stdout)

    def test_reply_kept_as_is(self):
        r = self.run_tool('ask', 'FAKE_CRLF')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [d] = self.task_dirs()
        self.assertEqual((d / 'reply.md').read_bytes(), b'first\r\nsecond\rlast\n')
        self.assertIn('first\r\nsecond\rlast\n', subprocess.run([sys.executable, str(TOOL), 'wait', d.name], env=self.env,
                                                               cwd=str(self.proj), capture_output=True).stdout.decode())

    def test_command_profile_modes_declared(self):
        self.write_config(config().replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "fake-review", "full"]')
                          + '\n[profiles.full]\nexecutor = "command"\ncommand = "%s --mode {mode} --session {session}"\n'
                            'resume = "%s --mode {mode} --resume {session}"\nmodes = { danger = "danger" }\n'
                          % (FAKE_CMD, FAKE_CMD))
        r = self.run_tool('ask', 'x', '--profile', 'full')               # the default mode plan is not declared
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('does not support --mode plan', r.stderr)
        self.assertEqual(self.task_dirs(), [])
        r = self.run_tool('ask', 'x', '--profile', 'full', '--mode', 'danger', '--label', 'f')
        self.assertEqual(r.returncode, 0, r.stderr)
        [conv] = list((self.home / 'conversations').glob('*.json'))
        before = conv.read_text()
        r = self.run_tool('ask', 'y', '--resume', 'f')                     # refused before any round is reserved
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(conv.read_text(), before)
        r = self.run_tool('ask', 'y', '--resume', 'f', '--mode', 'danger')
        self.assertIn('rounds: 2/3', r.stdout)

    def test_doctor_command_profile(self):
        self.write_config(config(extra='\n[profiles.broken]\nexecutor = "command"\ncommand = "x {mode} {session}"\nresume = "if then fi ( {mode} {session}"\n'
                                       'modes = { plan = "", edit = "\'" }\n'))
        r = self.run_tool('doctor')
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('command syntax (mode plan) ok', r.stdout)
        self.assertIn('command syntax (mode edit) error', r.stdout)      # every mode's arguments are checked
        self.assertIn('resume syntax (mode plan) error', r.stdout)
        self.assertIn('resume syntax (mode edit) error', r.stdout)
        self.assertIn('modes: plan, edit, auto, danger; resume: yes', r.stdout)

    def test_refusals(self):
        cases = [
            (('ask', '   '), {}, 'question is empty'),
            (('ask', 'x'), {'ALT_AGENT_DEPTH': '1'}, 'ALT_AGENT_DEPTH'),
            (('ask', 'x', '--profile', 'hidden'), {}, 'selectable'),
            (('ask', 'x', '--profile', 'nope'), {}, 'does not exist'),
            (('ask', 'x', '--profile', ''), {}, 'does not exist'),           # not silently the default
            (('ask', 'x', '--label', 'bad label'), {}, 'label'),
            (('ask', 'x', '--bogus'), {}, 'unknown option'),
            (('review', 'x'), {}, '--goal'),
            (('review', '--goal', 'g'), {}, 'specify the paths to review'),
            (('review', '--goal', 'g', 'missing.md'), {}, 'does not exist'),
            (('review', '--goal', 'g', '.', '--context', 'nope.md'), {}, 'cannot read context file'),
            (('review', '--goal', 'g', '--base', ''), {}, 'given but empty'),
            (('wait', '20260101-ask-000000'), {}, 'not found'),
            (('ask', 'x', '--wait', 'nan'), {}, 'finite'),
            (('ask', 'x', '--wait', 'inf'), {}, 'finite'),
            (('status',), {'ALT_AGENT_DEPTH': '1'}, 'ALT_AGENT_DEPTH'),
            (('handoff',), {}, 'unknown subcommand'),
            (('ask', 'x', '--project', '.'), {}, 'unknown option'),
            (('ask', 'x', '--context', 'nope.md'), {}, 'cannot read context file'),
            (('status', '--limit', '-1'), {}, '--limit'),
            (('cancel', 'last'), {'ALT_AGENT_DEPTH': '1'}, 'ALT_AGENT_DEPTH'),
            (('wait', '20260101-ask-000000'), {'ALT_AGENT_DEPTH': '1'}, 'ALT_AGENT_DEPTH'),
        ]
        for args, env, msg in cases:
            with self.subTest(args=args):
                r = self.run_tool(*args, env=env)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(msg, r.stderr)
        self.assertEqual(self.task_dirs(), [])

    # ------------------------------------------------------------------ review

    def git(self, repo, *args):
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args],
                       check=True, capture_output=True)

    def make_repo(self, commit=True):
        repo = self.tmp / 'repo'
        repo.mkdir()
        self.git(repo, 'init', '-q', '-b', 'main')
        (repo / 'a.txt').write_text('line1\n')
        if commit:
            self.git(repo, 'add', 'a.txt')
            self.git(repo, 'commit', '-q', '-m', 'init')
        return repo

    def test_review_paths_and_context(self):
        (self.proj / 'plan.md').write_text('PLAN-BODY')
        (self.proj / 'docs').mkdir()
        ctxf = self.tmp / 'compat.md'
        ctxf.write_text('must stay compatible with old clients')
        r = self.run_tool('review', '--goal', 'assess the migration plan', 'plan.md', 'docs', '--context', str(ctxf),
                          '--label', 'rv')
        self.assertEqual(r.returncode, 0, r.stderr)
        for s_ in ('Independently review', 'at most 3 rounds', '## Review goal', 'assess the migration plan', '%s (file)' % (self.proj / 'plan.md'),
                   '%s (directory)' % (self.proj / 'docs'), '## Background material', 'compat.md', 'must stay compatible with old clients'):
            self.assertIn(s_, r.stdout)
        self.assertNotIn('PLAN-BODY', r.stdout)            # path mode only lists paths; the helper reads them itself
        self.assertEqual(self.meta(self.task_id(r.stdout))['tier'], 'review')

    def test_ask_context(self):
        # background goes with the task: attached explicitly each round, nothing is added automatically
        a, b = self.tmp / 'a.md', self.tmp / 'b.md'
        a.write_text('## heading inside A\n    indented')
        b.write_text('B-BODY')
        r = self.run_tool('ask', 'q1', '--context', str(a), '--context', str(b), '--label', 'c')
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt = r.stdout.split('---', 1)[1]
        self.assertIn('## Background material', prompt)
        self.assertIn('<<<<<< file content begins\n## heading inside A\n    indented\n>>>>>> file content ends', prompt)
        self.assertLess(prompt.index('A\n    indented'), prompt.index('B-BODY'))    # in the order given
        self.assertLess(prompt.index('B-BODY'), prompt.index('## Question'))
        r = self.run_tool('ask', 'q2', '--resume', 'c')
        self.assertNotIn('B-BODY', r.stdout.split('---', 1)[1])      # not resent automatically
        r = self.run_tool('ask', 'q3', '--resume', 'c', '--context', str(b))
        self.assertIn('## Background material added this round', r.stdout)
        q = self.tmp / 'q.md'
        q.write_text('question from file')
        r = self.run_tool('ask', '-f', str(q), '--context', str(a))
        self.assertIn('question from file', r.stdout)
        self.assertIn('heading inside A', r.stdout)
        bad = self.tmp / 'bad.md'
        bad.write_bytes(b'\xff\xfe')
        [conv] = [c for c in (self.home / 'conversations').glob('*.json') if json.loads(c.read_text())['rounds'] == 3]
        before = conv.read_text()
        r = self.run_tool('ask', 'q4', '--resume', 'c', '--context', str(bad))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(conv.read_text(), before)                   # refused before any round is reserved

    def test_invalid_utf8_refused_before_reservation(self):
        name = os.fsdecode(b'bad-\xff.txt')                          # a valid file name that is not UTF-8
        try:
            (self.proj / name).write_text('x')
        except OSError as e:
            if e.errno != errno.EILSEQ:
                raise
            self.skipTest('this file system allows only UTF-8 names (e.g. APFS), so such a file cannot exist')
        (self.proj / 'ok.md').write_text('x')
        r = self.run_tool('review', '--goal', 'g', 'ok.md', '--label', 'u')
        self.assertEqual(r.returncode, 0, r.stderr)
        [conv] = list((self.home / 'conversations').glob('*.json'))
        before = conv.read_text()
        r = self.run_tool('review', name, '--resume', 'u')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('not valid UTF-8', r.stderr)
        self.assertEqual(conv.read_text(), before)
        self.assertEqual(len(self.task_dirs()), 1)

    def test_review_git_uncommitted(self):
        repo = self.make_repo()
        (repo / 'a.txt').write_text('line1\nline2-added\n')
        (repo / 'new.txt').write_text('new')
        (repo / 'sub').mkdir()
        r = self.run_tool('review', '--goal', 'g', cwd=repo / 'sub')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('Repository: %s' % repo, r.stdout)
        self.assertIn('uncommitted changes against HEAD: staged, unstaged and untracked files', r.stdout)
        self.assertIn('inspect them in the repository yourself', r.stdout)
        self.assertNotIn('line2-added', r.stdout)           # the diff is not computed or inlined
        self.assertNotIn('new.txt', r.stdout)
        self.assertIn('cwd=%s' % repo, r.stdout)           # the helper runs at the repository root
        [d] = self.task_dirs()
        self.assertFalse((d / 'review.diff').exists())

    def test_review_git_without_commits(self):
        repo = self.make_repo(commit=False)
        r = self.run_tool('review', '--goal', 'g', cwd=repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('no commits yet', r.stdout)

    def test_review_clean_tree_not_refused(self):
        # alt-agent no longer pre-checks for changes: the helper looks for itself
        repo = self.make_repo()
        r = self.run_tool('review', '--goal', 'g', cwd=repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_review_base_and_path_limit(self):
        repo = self.make_repo()
        self.git(repo, 'checkout', '-q', '-b', 'feature')
        (repo / 'b.txt').write_text('feature-commit\n')
        self.git(repo, 'add', 'b.txt')
        self.git(repo, 'commit', '-q', '-m', 'feat')
        (repo / 'a.txt').write_text('line1\nworking-change\n')
        mb = subprocess.run(['git', '-C', str(repo), 'merge-base', 'main', 'HEAD'], capture_output=True, text=True).stdout.strip()
        r = self.run_tool('review', '--goal', 'g', '--base', 'main', cwd=repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('all changes since %s (the merge base of HEAD and main)' % mb, r.stdout)   # full SHA, fixed now
        self.assertNotIn('feature-commit', r.stdout)
        self.assertNotIn('Limited to these paths', r.stdout)
        r = self.run_tool('review', '--goal', 'g', '--base', 'main', 'b.txt', cwd=repo)
        self.assertIn('Limited to these paths:\n- %s' % (repo / 'b.txt'), r.stdout)
        r = self.run_tool('review', '--goal', 'g', '--base', 'nope', cwd=repo)
        self.assertEqual(r.returncode, 2)
        self.assertIn('merge-base', r.stderr)
        r = self.run_tool('review', '--goal', 'g', '--base=--independent', cwd=repo)
        self.assertEqual(r.returncode, 2)
        self.assertIn('not an option', r.stderr)
        r = self.run_tool('review', '--goal', 'g', '--base', os.fsdecode(b'bad-\xff'), cwd=repo)   # git echoes the byte
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn('Traceback', r.stderr)

    def test_review_resume(self):
        (self.proj / 'x.md').write_text('v1')
        r = self.run_tool('review', '--goal', 'find bugs', 'x.md', '--label', 'rv')
        self.assertEqual(r.returncode, 0, r.stderr)
        extra = self.tmp / 'more.md'
        extra.write_text('EXTRA-CONSTRAINT')
        r = self.run_tool('review', 'x.md', '--resume', 'rv', '--context', str(extra))
        self.assertEqual(r.returncode, 0, r.stderr)
        for s_ in ('round 2/3', '(same as the previous round)', '## Under review (this round)', 'Background material added this round', 'EXTRA-CONSTRAINT', 'turn=2'):
            self.assertIn(s_, r.stdout)
        self.assertNotIn('Independently review', r.stdout)
        r = self.run_tool('ask', 'x', '--resume', 'rv')
        self.assertEqual(r.returncode, 2)                  # tier mismatch
        self.run_tool('ask', 'q', '--label', 'qa')
        r = self.run_tool('review', '--goal', 'g', 'x.md', '--resume', 'qa')
        self.assertEqual(r.returncode, 2)
        r = self.run_tool('review', 'x.md', '--resume', 'last')   # last picks the most recent review of this tier
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('round 3/3', r.stdout)

    def test_review_profile(self):
        (self.proj / 'x.md').write_text('x')
        r = self.run_tool('review', '--goal', 'g', 'x.md', '--profile', 'fake-review')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('profile: fake-review', r.stdout)
        r = self.run_tool('review', '--goal', 'g', 'x.md', '--profile', 'hidden')
        self.assertEqual(r.returncode, 2)

    def test_review_resume_uses_conversation_repo(self):
        repo = self.make_repo()
        (repo / 'a.txt').write_text('line1\nchange-in-A\n')
        r = self.run_tool('review', '--goal', 'g', cwd=repo)
        tid = self.task_id(r.stdout)
        other = self.tmp / 'repoB'
        other.mkdir()
        self.git(other, 'init', '-q')
        (other / 'b.txt').write_text('B-only')
        r = self.run_tool('review', '--resume', tid, cwd=other)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('Repository: %s\n' % repo, r.stdout)
        self.assertNotIn(str(other), r.stdout.split('---', 1)[1])
        self.assertIn('cwd=%s' % repo, r.stdout)

    def test_review_untracked_unicode_and_deleted_path(self):
        repo = self.make_repo()
        (repo / 'old.py').write_text('old-content\n')
        self.git(repo, 'add', 'old.py')
        self.git(repo, 'commit', '-q', '-m', 'old')
        self.git(repo, 'checkout', '-q', '-b', 'feature')
        self.git(repo, 'rm', '-q', 'old.py')
        self.git(repo, 'commit', '-q', '-m', 'rm')
        r = self.run_tool('review', '--goal', 'g', '--base', 'main', 'old.py', 'café [draft].md', cwd=repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)      # deleted and not-yet-existing paths are accepted with --base
        self.assertIn('- %s\n- %s' % (repo / 'old.py', repo / 'café [draft].md'), r.stdout)

    def test_review_context_is_delimited(self):
        (self.proj / 'x.md').write_text('x')
        ctxf = self.tmp / 'doc.md'
        ctxf.write_text('## a heading that must not be taken as part of the prompt')
        r = self.run_tool('review', '--goal', 'g', 'x.md', '--context', str(ctxf))
        self.assertIn('<<<<<< file content begins\n## a heading that must not be taken as part of the prompt\n>>>>>> file content ends', r.stdout)

    def test_resume_refused_when_last_round_meta_missing(self):
        r = self.run_tool('ask', 'a', '--label', 'm')
        t1 = self.task_id(r.stdout)
        r = self.run_tool('ask', 'b', '--resume', 'm')
        t2 = self.task_id(r.stdout)
        [d] = [d for d in self.task_dirs() if d.name == t2]
        (d / 'meta.json').unlink()
        r = self.run_tool('ask', 'c', '--resume', t1)
        self.assertEqual(r.returncode, 2)
        self.assertIn('cannot confirm', r.stderr)

    def test_doctor_does_not_write(self):
        fresh = self.tmp / 'fresh-home'
        r = self.run_tool('doctor', env={'ALT_AGENT_HOME': str(fresh)})
        self.assertFalse(fresh.exists())
        self.assertIn('not created yet', r.stdout)
        before = sorted(p.name for p in self.home.iterdir())
        self.run_tool('doctor')
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), before)

    def test_profile_args_not_restricted(self):
        # profiles are maintained by humans and trusted: native arguments are passed through unchecked;
        # network = true from older configs is accepted and ignored
        self.write_config(config(extra='\n[profiles.cl]\nexecutor = "claude"\nargs = ["--verbose", "--settings", "{}"]\n'
                                       '\n[profiles.cx]\nexecutor = "codex"\nnetwork = true\nargs = ["-c", "sandbox_mode=\\"x\\""]\n'))
        r = self.run_tool('status')
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_review_base_symlink_path(self):
        repo = self.make_repo()
        outside = self.tmp / 'outside'
        outside.mkdir()
        self.git(repo, 'checkout', '-q', '-b', 'feature')
        os.symlink(str(outside), str(repo / 'ext'))
        self.git(repo, 'add', 'ext')
        self.git(repo, 'commit', '-q', '-m', 'link')
        r = self.run_tool('review', '--goal', 'g', '--base', 'main', 'ext', cwd=repo)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('- %s\n' % (repo / 'ext'), r.stdout)            # the link itself, not its target
        self.assertNotIn(str(outside), r.stdout.split('---', 1)[1])

    def test_review_path_through_symlink_and_dotdot(self):
        # link/../plan.md is where the system resolves it: next to link's target, not next to link
        other = self.tmp / 'other'
        (other / 'sub').mkdir(parents=True)
        (other / 'plan.md').write_text('OTHER')
        (self.proj / 'plan.md').write_text('LOCAL')
        os.symlink(str(other / 'sub'), str(self.proj / 'link'))
        r = self.run_tool('review', '--goal', 'g', 'link/../plan.md')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('- %s (file)' % (other / 'plan.md'), r.stdout)
        for bad in ('plan.md/../plan.md', 'plan.md/'):                 # do not open as given (ENOTDIR)
            r = self.run_tool('review', '--goal', 'g', bad)
            self.assertEqual(r.returncode, 2, (bad, r.stdout + r.stderr))

    def test_review_context_keeps_indentation(self):
        (self.proj / 'x.md').write_text('x')
        ctxf = self.tmp / 'snippet.py'
        ctxf.write_text('    indented_first_line()\nsecond()\n')
        r = self.run_tool('review', '--goal', 'g', 'x.md', '--context', str(ctxf))
        self.assertIn('<<<<<< file content begins\n    indented_first_line()\nsecond()\n>>>>>> file content ends', r.stdout)

    def test_usage_recorded_in_meta(self):
        # a stand-in for codex exec: JSON events on stdout, the final message in the -o file
        # like codex, it reports the session's running total, which a resume continues
        fake = self.tmp / 'bin' / 'codex-usage'
        fake.write_text('#!%s\nimport json, os, sys, uuid\nargs = sys.argv[1:]\n'
                        'if args == ["--version"]: print("codex-cli 0.177.0"); sys.exit(0)\n'
                        'sys.stdin.read()\n'
                        'sid = args[-2] if "resume" in args else str(uuid.uuid4())\n'
                        'f = os.path.join(os.environ["FAKE_STATE"], "codex-total-" + sid)\n'
                        'prev = json.load(open(f)) if os.path.exists(f) else [0, 0, 0]\n'
                        'total = [prev[0] + 1000, prev[1] + 900, prev[2] + 50]\n'
                        'json.dump(total, open(f, "w"))\n'
                        'open(args[args.index("-o") + 1], "w").write("the reply")\n'
                        'for ev in ({"type": "thread.started", "thread_id": sid}, {"type": "turn.completed", "usage": '
                        '{"input_tokens": total[0], "cached_input_tokens": total[1], "output_tokens": total[2]}}):\n'
                        '    print(json.dumps(ev))\n' % sys.executable)
        fake.chmod(0o755)
        one = {'input': 1000, 'cached': 900, 'output': 50}
        for record in ('full', 'lean'):
            self.write_config(config(record='"%s"' % record, extra='\n[profiles.cx]\nexecutor = "codex"\ncommand = "%s"\n' % fake)
                              .replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "cx"]'))
            r = self.run_tool('ask', 'q', profile='cx')
            self.assertEqual(r.returncode, 0, r.stderr)
            tid = self.task_id(r.stdout)
            self.assertEqual((self.meta(tid)['usage'], self.meta(tid)['usage_total']), (one, one))
            self.assertEqual((self.home / 'tasks' / tid / 'stdout.txt').exists(), record == 'full')   # lean: only meta keeps it
            r = self.run_tool('ask', 'more', '--resume', tid)
            self.assertEqual(r.returncode, 0, r.stderr)
            m = self.meta(self.task_id(r.stdout))
            self.assertEqual(m['usage_total'], {'input': 2000, 'cached': 1800, 'output': 100})
            self.assertEqual(m['usage'], one)   # this round's own use: its total minus the first round's

    def cx_profile(self, extra='', **over):
        self.write_config(config(extra='\n[profiles.cx]\nexecutor = "codex"\ncommand = "%s"\n%s' % (FAKE_CODEX, extra), **over)
                          .replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "cx"]'))
        self.env['CODEX_HOME'] = str(self.tmp / 'codexhome')
        (self.tmp / 'codexhome').mkdir(exist_ok=True)

    def codex_usage_env(self, version, *counts):
        return {'FAKE_CODEX_VERSION': version, 'FAKE_CODEX_USAGE': json.dumps([
            dict(zip(('input_tokens', 'cached_input_tokens', 'output_tokens'), count)) for count in counts])}

    def test_codex_usage_contracts_and_upgrade(self):
        self.cx_profile('model = "gpt-c"\n', record='"lean"')
        # Both streams describe the same fresh round. The last message is unchanged.
        for version, events in (
                ('0.177.0', ((10, 2, 3), (20, 4, 6))),
                ('0.178.0', ((10, 2, 3), (10, 2, 3)))):
            with self.subTest(version=version):
                r = self.run_tool('ask', 'first', profile='cx', env=self.codex_usage_env(version, *events))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                tid = self.task_id(r.stdout)
                m = self.meta(tid)
                self.assertEqual(m['usage'], {'input': 20, 'cached': 4, 'output': 6})
                self.assertEqual(m['usage_total'], m['usage'])
                self.assertEqual(m['models'], {'gpt-c': m['usage']})
                self.assertIn('codex ok profile=', r.stdout)
                self.assertNotIn('intermediate reply', r.stdout)
                # In 0.178.0 the first live notification already includes the restored history;
                # subsequent completed turns contribute only their increments. Upgrade from old CLI too.
                r = self.run_tool('ask', 'more', '--resume', tid,
                                  env=self.codex_usage_env('0.178.0', (35, 7, 8), (12, 2, 1)))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                m = self.meta(self.task_id(r.stdout))
                self.assertEqual(m['usage_total'], {'input': 47, 'cached': 9, 'output': 9})
                self.assertEqual(m['usage'], {'input': 27, 'cached': 5, 'output': 3})
                self.assertEqual(m['models'], {'gpt-c': m['usage']})
                self.assertNotIn('intermediate reply', r.stdout)

    def test_modern_resume_after_unversioned_history(self):
        self.cx_profile(record='"lean"')
        r = self.run_tool('ask', 'first', profile='cx',
                          env=self.codex_usage_env('0.178.0', (10, 2, 3), (10, 2, 3)))
        tid = self.task_id(r.stdout)
        # Simulate the pre-fix record: only the last increment was persisted, no retained stdout.
        path = self.home / 'tasks' / tid / 'meta.json'
        m = self.meta(tid)
        m.pop('codex_usage_mode')
        m['usage_total'] = {'input': 10, 'cached': 2, 'output': 3}
        path.write_text(json.dumps(m))
        r = self.run_tool('ask', 'more', '--resume', tid,
                          env=self.codex_usage_env('0.178.0', (30, 6, 9)))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        m = self.meta(self.task_id(r.stdout))
        self.assertNotIn('usage', m)   # do not report 20, which includes an earlier round's 10
        self.assertEqual(m['usage_total'], {'input': 30, 'cached': 6, 'output': 9})
        r = self.run_tool('ask', 'third', '--resume', m['id'],
                          env=self.codex_usage_env('0.178.0', (40, 8, 12)))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.meta(self.task_id(r.stdout))['usage'], {'input': 10, 'cached': 2, 'output': 3})

    def test_remote_codex_usage_contract(self):
        env = self.remote_profile(profile='model = "gpt-c"\n')
        version = self.codex_usage_env('0.178.0', (10, 2, 3), (10, 2, 3))
        for opts in ((), ('--async',)):
            r = self.run_tool('ask', 'first', '--profile', 'rx', '--workdir', 'repo', *opts,
                              env={**env, **version})
            self.assertIn(r.returncode, (0, 3), r.stdout + r.stderr)
            tid = self.task_id(r.stdout)
            if r.returncode == 3:
                r = self.run_tool('wait', tid, '--wait', '40', env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            m = self.meta(tid)
            self.assertEqual(m['codex_usage_mode'], 'per-turn')
            self.assertEqual(m['usage'], {'input': 20, 'cached': 4, 'output': 6})
            self.assertEqual(m['models'], {'gpt-c': m['usage']})
            self.assertIn('codex ok profile=', r.stdout)
            self.assertNotIn('intermediate reply', r.stdout)

    def test_codex_unknown_version_does_not_guess_usage(self):
        self.cx_profile()
        for events in (((10, 2, 3),), ((10, 2, 3), (20, 4, 6))):
            r = self.run_tool('ask', 'first', profile='cx', env=self.codex_usage_env('unknown', *events))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            m = self.meta(self.task_id(r.stdout))
            self.assertIsNone(m['codex_usage_mode'])
            if len(events) == 1:
                self.assertEqual(m['usage'], {'input': 10, 'cached': 2, 'output': 3})
                r = self.run_tool('ask', 'more', '--resume', m['id'],
                                  env=self.codex_usage_env('unknown', (20, 4, 6)))
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn('usage', self.meta(self.task_id(r.stdout)))
            else:
                self.assertNotIn('usage', m)
            self.assertIn('codex ok profile=', r.stdout)

    def test_codex_model(self):
        # codex's events do not name the model: the profile's, or else that of the session's latest turn in codex's records
        one = {'input': 10, 'cached': 0, 'output': 3}
        self.cx_profile(record='"lean"')
        r = self.run_tool('ask', 'q', '--label', 'c', profile='cx', env={'FAKE_CODEX_MODEL': 'gpt-a'})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.meta(self.task_id(r.stdout))['models'], {'gpt-a': one})
        self.assertTrue(r.stdout.endswith('\ntokens: gpt-a · input 10 · output 3 · cached 0 (0.0%)\nrounds: 1/3\n'), r.stdout)
        r = self.run_tool('ask', 'q', '--resume', 'c', env={'FAKE_CODEX_MODEL': 'gpt-b'})   # its default changed meanwhile
        tid = self.task_id(r.stdout)
        self.assertEqual(self.meta(tid)['models'], {'gpt-b': one})
        r = self.run_tool('status', tid)
        self.assertRegex(r.stdout, r'(?s)r2/3.*\n      tokens: gpt-b · input 10 .*r1/3.*\n      tokens: gpt-a · input 10 ')
        # no record of the session: unknown, and the rest is there all the same
        r = self.run_tool('ask', 'q', profile='cx')
        self.assertNotIn('models', self.meta(self.task_id(r.stdout)))
        self.assertIn('\ntokens: input 10 · output 3 · cached 0 (0.0%)\nrounds: ', r.stdout)
        self.cx_profile('model = "gpt-c"\n')
        r = self.run_tool('ask', 'q', profile='cx')
        self.assertEqual(self.meta(self.task_id(r.stdout))['models'], {'gpt-c': one})
        # a failed round without token use, and a command profile: no such line
        for q, profile in (('FAKE_SPOOF', 'cx'), ('q', 'fake')):
            self.assertNotIn('tokens:', self.run_tool('ask', q, profile=profile).stdout)

    def test_remote_codex_model(self):
        # codex's records are on the other machine then, so only the profile tells; ones here are not taken for them
        env = {**self.remote_profile(), 'FAKE_CODEX_MODEL': 'gpt-a'}
        r = self.run_tool('ask', 'q', '--profile', 'rx', '--workdir', 'repo', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(list((self.tmp / 'codexhome').glob('sessions/*/*/*/*.jsonl')))
        self.assertNotIn('models', self.meta(self.task_id(r.stdout)))
        self.assertIn('\ntokens: input 10 · ', r.stdout)
        self.assertRegex(self.run_tool('stats').stdout, r'\nrx +\(unknown\) +1 +10 ')
        self.remote_profile('model = "gpt-c"\n')
        r = self.run_tool('ask', 'q', '--profile', 'rx', '--workdir', 'repo', '--async', '--wait', '30', env=env)
        self.assertIn('\ntokens: gpt-c · input 10 · ', r.stdout)

    def test_claude_models_over_a_resume(self):
        fake = self.tmp / 'claude-models'                       # the session's running totals per model, as claude reports them
        fake.write_text('#!%s\nimport json, sys\nsys.stdin.read()\nr = "-r" in sys.argv\n'
                        'use = lambda i, c, o: {"inputTokens": i, "cacheReadInputTokens": c, "outputTokens": o}\n'
                        'print(json.dumps({"type": "result", "is_error": False, "result": "ok", '
                        '"session_id": sys.argv[sys.argv.index("-r" if r else "--session-id") + 1], '
                        '"usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 5}, '
                        '"modelUsage": {"big": use(20, 180, 10) if r else use(10, 90, 5), **({"small": use(300, 0, 7)} if r else {})}}))\n'
                        % sys.executable)
        fake.chmod(0o755)
        self.write_config(self.claude_config('command = "%s"\n' % fake))
        r = self.run_tool('ask', 'x', '--label', 'c', profile='cl')
        self.assertIn('\ntokens: big · input 100 · output 5 · cached 90 (90.0%)\n', r.stdout)
        r = self.run_tool('ask', 'x', '--resume', 'c')
        m = self.meta(self.task_id(r.stdout))
        self.assertEqual((m['usage'], m['models']), ({'input': 400, 'cached': 90, 'output': 12},
                                                     {'big': {'input': 100, 'cached': 90, 'output': 5},
                                                      'small': {'input': 300, 'cached': 0, 'output': 7}}))
        self.assertIn('\ntokens: small · input 300 · output 7 · cached 0 (0.0%); big · input 100 · output 5 · cached 90 (90.0%)\n', r.stdout)

    def test_stats(self):
        self.assertEqual(self.run_tool('stats').stdout, 'last 30 days: 0 rounds in 0 conversations\n')
        self.cx_profile('model = "gpt-c"\n')
        for q, args in (('one', ('--profile', 'cx', '--label', 'c')), ('two', ('--resume', 'c')), ('three', ('--profile', 'fake'))):
            r = self.run_tool('ask', q, *args, env={'FAKE_CODEX_MODEL': 'x'})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('stats')
        self.assertEqual((r.returncode, r.stdout.splitlines()), (0, [
            'last 30 days: 3 rounds in 2 conversations',
            'profile  model             rounds  input  output  cached  hit rate',
            'cx       gpt-c                  2     20       6       0      0.0%',
            'fake     (no token count)       1      –       –       –         –',
            'total                           3     20       6       0      0.0%']))
        got = json.loads(self.run_tool('stats', '--json', '--days', '7', '--profile', 'cx').stdout)
        use = {'input': 20, 'cached': 0, 'output': 6}
        self.assertEqual(got, {'days': 7, 'rounds': 2, 'conversations': 1, 'rounds_with_usage': 2, 'profiles': [
            {'profile': 'cx', 'rounds': 2, 'done': 2, 'failed': 0, 'cancelled': 0, 'rounds_with_usage': 2, 'usage': use,
             'models': [{'model': 'gpt-c', 'rounds': 2, **use}]}]})
        for tid in [d.name for d in self.task_dirs()]:          # 40 days ago: only with a longer range
            path = self.home / 'tasks' / tid / 'meta.json'
            path.write_text(json.dumps({**self.meta(tid), 'submitted_at': time.time() - 40 * 86400}))
        self.assertIn(': 0 rounds', self.run_tool('stats').stdout)
        for days, head in (('45.5', 'last 45.5 days: 3 rounds'), ('0', 'all records: 3 rounds')):
            self.assertIn(head, self.run_tool('stats', '--days', days).stdout)
        for args in (('--days', 'x'), ('--days', '-1'), ('--days', 'nan'), ('--days', 'inf'), ('cx',), ('--json=1',)):
            self.assertEqual(self.run_tool('stats', *args).returncode, 2, args)

    def agy_profile(self, args='[]'):
        self.write_config(config(extra='\n[profiles.gem]\nexecutor = "agy"\ncommand = "%s"\nmodel = "gemini-x"\nargs = %s\n'
                                 % (FAKE_AGY, args)).replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "gem"]'))

    def agy_round(self, tid, what='args'):
        """What fake-agy recorded for a round: its arguments, or the settings it read (from a file in the task
        directory, removed when the round was finalized)."""
        m = self.meta(tid)
        return json.loads((self.state / ('agy-%s-%s-%d' % (what, m['session_id'], m['round']))).read_text())

    def test_agy_round_trip(self):
        # the prompt goes in as one stream-json message; agy's own conversation id is recorded and resumed; with the
        # terminal sandbox, plan and edit run commands in it
        self.agy_profile('["--effort", "high", "--settings", "{\\"verbosity\\": \\"low\\", \\"permissions\\": '
                         '{\\"deny\\": [\\"read_file(/secret)\\"], \\"allow\\": [\\"command(git)\\"]}}"]')
        A = load_module().AgyAdapter
        r = self.run_tool('ask', 'first question\nwith "quotes" and ünïcode', '--mode', 'edit', profile='gem')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tid = self.task_id(r.stdout)
        m = self.meta(tid)
        self.assertRegex(m['session_id'], r'^[0-9a-f-]{36}$')
        self.assertEqual(m['executor_state'], {'sandbox': True})
        probe = json.loads((self.state / 'agy-probe').read_text())   # in the round's directory, slash commands on
        self.assertEqual(probe['cwd'], str(self.proj))
        self.assertEqual(json.loads(probe['args'][probe['args'].index('--settings') + 1]), {'disableSlashCommands': False})
        self.assertIn('turn=1 conversation=%s cwd=%s' % (m['session_id'], self.proj), r.stdout)
        self.assertIn('first question\nwith "quotes" and ünïcode', r.stdout)
        self.assertIn('only the working directory (and temporary directories) can be written', r.stdout)
        self.assertEqual(m['usage'], {'input': 1000, 'cached': 900, 'output': 10})
        self.assertEqual(m['models'], {'gemini-x': m['usage']})
        self.assertTrue(r.stdout.endswith('\ntokens: gemini-x · input 1.0k · output 10 · cached 900 (90.0%)\nrounds: 1/3\n'), r.stdout)
        self.assertNotIn('note:', r.stdout)
        for name in ('input.jsonl', 'agy-settings.json'):   # alt-agent's own files for agy, removed
            self.assertFalse((self.home / 'tasks' / tid / name).exists(), name)
        a = self.agy_round(tid)
        self.assertEqual(a[a.index('--model') + 1], 'gemini-x')
        self.assertIn('--effort', a)
        self.assertEqual(a.count('--settings'), 1)   # the profile's settings merged into the round's, as a file
        self.assertEqual(a[a.index('--settings') + 1], str(self.home / 'tasks' / tid / 'agy-settings.json'))
        settings = self.agy_round(tid, 'settings')
        self.assertEqual(settings['verbosity'], 'low')
        self.assertEqual((settings['toolPermission'], settings['enableTerminalSandbox'], settings['agentMode']),
                         ('proceed-in-sandbox', True, ''))
        self.assertEqual(settings['permissions'], {'deny': ['read_file(/secret)'],
                                                   'allow': ['command(git)', 'write_file(%s)' % os.path.realpath(self.proj)]})
        self.assertNotIn('--conversation', a)
        r = self.run_tool('ask', 'second', '--resume', tid)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t2 = self.task_id(r.stdout)
        self.assertIn('turn=2 conversation=%s' % m['session_id'], r.stdout)
        self.assertNotIn('note:', r.stdout)
        self.assertEqual(self.meta(t2)['usage'], {'input': 1000, 'cached': 900, 'output': 10})   # this call's steps
        self.assertEqual(self.meta(t2)['executor_state'], {'sandbox': True})
        self.assertNotIn('usage_total', self.meta(t2))   # only codex keeps its running total
        a = self.agy_round(t2)
        self.assertEqual(a[a.index('--conversation') + 1], m['session_id'])
        # plan, the default: no file writes; the profile's own rules stay (its setup is the user's)
        self.assertEqual(self.agy_round(t2, 'settings')['permissions'],
                         {'deny': ['read_file(/secret)'] + A.NO_WRITES, 'allow': ['command(git)']})
        prompt = (self.home / 'tasks' / t2 / 'input.md').read_text()
        self.assertIn('Permission mode for this round: plan (', prompt)
        self.assertIn('your commands run in a sandbox with no network where files are read-only', prompt)
        self.assertIn('Never request to run a command outside the sandbox', prompt)
        r = self.run_tool('ask', 'q')   # other executors get no such hint, and no executor state
        self.assertNotIn('Under this helper', r.stdout)
        self.assertNotIn('executor_state', self.meta(self.task_id(r.stdout)))

    def test_agy_review_and_lean_record(self):
        # review gets the same hint and state, first round and resume; lean keeps meta and the reply only
        self.agy_profile()
        self.write_config((self.home / 'config.toml').read_text().replace('record = "full"', 'record = "lean"'))
        (self.proj / 'plan.md').write_text('the plan')
        r = self.run_tool('review', '--goal', 'check it', 'plan.md', profile='gem')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tid = self.task_id(r.stdout)
        self.assertIn('Under this helper your commands run in a sandbox', r.stdout)
        self.assertEqual(self.meta(tid)['executor_state'], {'sandbox': True})
        self.assertEqual(self.meta(tid)['usage'], {'input': 1000, 'cached': 900, 'output': 10})
        self.assertEqual(sorted(x.name for x in (self.home / 'tasks' / tid).iterdir()), ['lock', 'meta.json', 'reply.md'])
        r = self.run_tool('review', '--resume', tid, '--mode', 'edit', 'plan.md', env={'FAKE_AGY_NO_SANDBOX': '1'})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t2 = self.task_id(r.stdout)
        self.assertIn("you cannot run commands on this machine", r.stdout)
        self.assertEqual(self.meta(t2)['executor_state']['sandbox'], False)
        self.assertEqual(self.agy_round(t2, 'settings')['permissions'], {'deny': ['command(*)']})

    def test_agy_resume_failures(self):
        self.agy_profile()
        r = self.run_tool('ask', 'AGY_DENIED please', '--mode', 'edit', profile='gem')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('needed an approval that a headless agy run cannot get', r.stdout)
        self.assertIn('"write_file" permission', r.stdout)
        r = self.run_tool('ask', 'more', '--resume', self.task_id(r.stdout))   # a failed first round: nothing to resume
        self.assertEqual(r.returncode, 2)
        self.assertIn('start a new conversation', r.stderr)
        r = self.run_tool('ask', 'q', profile='gem')
        tid = self.task_id(r.stdout)
        (self.state / ('agy-conv-' + self.meta(tid)['session_id'])).unlink()   # agy no longer has the conversation
        r = self.run_tool('ask', 'more', '--resume', tid)
        self.assertEqual(r.returncode, 1)
        self.assertIn('conversation "%s" not found' % self.meta(tid)['session_id'], r.stdout)

    def test_agy_without_sandbox(self):
        # no terminal sandbox: plan and edit deny commands (the model gets an error and goes on) and say so
        self.agy_profile('["--settings", "{\\"agentMode\\": \\"accept-edits\\"}"]')
        env = {'FAKE_AGY_NO_SANDBOX': '1'}
        A = load_module().AgyAdapter
        for mode, deny in (('plan', ['command(*)'] + A.NO_WRITES), ('edit', ['command(*)'])):
            r = self.run_tool('ask', 'q', '--mode', mode, profile='gem', env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            tid = self.task_id(r.stdout)
            self.assertEqual(self.meta(tid)['executor_state'], {'sandbox': False, 'sandbox_reason': 'no sandbox in this test'})
            self.assertIn("you cannot run commands on this machine (agy's terminal sandbox is unavailable)", r.stdout)
            s = self.agy_round(tid, 'settings')
            self.assertEqual((s['toolPermission'], s['agentMode'], 'enableTerminalSandbox' in s, s['permissions']),
                             ('request-review', '', False, {'deny': deny}))
        r = self.run_tool('ask', 'q', '--mode', 'auto', profile='gem', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('note: agy could not use Auto mode here (no sandbox in this test)', r.stdout)
        tid = self.task_id(r.stdout)
        self.assertNotIn('executor_state', self.meta(tid))   # auto: agy decides itself
        self.assertEqual(self.agy_round(tid)[self.agy_round(tid).index('--mode') + 1], 'auto')
        self.assertNotIn('agentMode', self.agy_round(tid, 'settings'))   # the profile's agentMode would override --mode
        for bad in ('FAKE_AGY_PROBE_FAIL', 'FAKE_AGY_PROBE_ODD'):   # a probe that fails, or gives no config report
            r = self.run_tool('ask', 'q', profile='gem', env={bad: '1'})
            self.assertEqual(self.meta(self.task_id(r.stdout))['executor_state']['sandbox'], False, bad)

    def test_agy_refused_args(self):
        # refused when the config is loaded (the cases themselves: AgyAdapterTest.test_validate)
        for args, why in (('["--settings", "{not json"]', 'args: --settings is not valid JSON'),
                          ('["-mode", "plan", "--add-dir", "/x"]', 'args: --add-dir, --mode are set by the adapter')):
            self.agy_profile(args)
            r = self.run_tool('status')
            self.assertEqual(r.returncode, 2, args)
            self.assertIn('profiles.gem: ' + why, r.stderr)

    def test_agy_doctor(self):
        self.agy_profile('["--gemini_dir", "%s"]' % (self.tmp / 'g'))
        r = self.run_tool('doctor', env={'FAKE_AGY_NO_SANDBOX': '1'})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for line in ('version 9.1.0', 'agy options complete', 'signed in',
                     'terminal sandbox unavailable here (no sandbox in this test): plan and edit rounds run no commands'):
            self.assertIn(line, r.stdout)
        r = self.run_tool('doctor')
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn('terminal sandbox available', r.stdout)
        probe = json.loads((self.state / 'agy-probe').read_text())['args']
        self.assertEqual(probe[:2], ['--gemini_dir', str(self.tmp / 'g')])   # where agy is signed in
        for env, why in (({'FAKE_AGY_PROBE_FAIL': '1'}, 'could not check the terminal sandbox: the probe failed: agy exit '
                                                         'code 2: Error: unknown flag'),
                         ({'FAKE_AGY_PROBE_ODD': '1'}, 'the probe failed: agy gave no config report'),
                         ({'FAKE_AGY_HELP_FAIL': '1'}, 'agy options unknown: %s --help failed (exit code 1)' % FAKE_AGY),
                         ({'FAKE_AGY_HELP': 'Usage of agy:\n  --conversation\n  --dangerously-skip-permissions\n'
                                            '  --input-format\n  --model   Model\n  --output-format\n  --settings'},
                          'agy options missing: --mode')):   # --model is not --mode
            r = self.run_tool('doctor', env=env)
            self.assertEqual(r.returncode, 1, env)
            self.assertIn(why, r.stdout)
        r = self.run_tool('doctor', env={'FAKE_AGY_SIGNED_OUT': '1'})
        self.assertEqual(r.returncode, 1)
        self.assertIn('not signed in: Error: Please sign in', r.stdout)
        self.assertNotIn('terminal sandbox', r.stdout)

    def test_tasks_needs_a_terminal(self):
        r = self.run_tool('tasks')
        self.assertEqual(r.returncode, 2)
        self.assertIn('needs a terminal', r.stderr)
        self.assertIn('status --all', r.stderr)
        r = self.run_tool('tasks', 'extra')
        self.assertEqual(r.returncode, 2)
        self.assertIn('usage: alt-agent tasks', r.stderr)

    def test_doctor_version_from_stdout(self):
        fake_codex = self.tmp / 'bin' / 'codex-probe'
        fake_codex.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "codex-cli 9.9.9"; '
                              'echo "WARNING: cannot create alias" >&2; exit 0; fi\n'
                              'echo "--json --output-last-message --skip-git-repo-check --config --dangerously-bypass-approvals-and-sandbox"\n')
        fake_codex.chmod(0o755)
        self.write_config(config(extra='\n[profiles.cx]\nexecutor = "codex"\ncommand = "%s"\nversion = "9.9.9"\n'
                                 % fake_codex))
        r = self.run_tool('doctor', env={'CODEX_HOME': str(self.tmp)})
        self.assertIn('version codex-cli 9.9.9', r.stdout)
        self.assertIn('codex exec resume options complete', r.stdout)
        self.assertNotIn('but the installed one is', r.stdout)

    # ------------------------------------------------------------------ doctor

    def test_doctor(self):
        r = self.run_tool('doctor')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('config valid', r.stdout)
        self.assertIn('no problems found', r.stdout)
        self.write_config(config(extra='\n[profiles.cx]\nexecutor = "codex"\ncommand = "/nonexistent/codex"\n'))
        r = self.run_tool('doctor')
        self.assertEqual(r.returncode, 1)
        self.assertIn('executable /nonexistent/codex not found', r.stdout)
        self.write_config('broken = = toml')
        r = self.run_tool('doctor')
        self.assertEqual(r.returncode, 1)
        r = self.run_tool('doctor', env={'ALT_AGENT_DEPTH': '1'})
        self.assertEqual(r.returncode, 2)

    def test_doctor_live(self):
        # a real round per selectable profile, and a resume that must recall the first round's code word
        r = self.run_tool('doctor', '--live', '--wait', '30', env={'FAKE_RECALL': '1'})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r'✓ fake \(mode plan\): first round \S+; resume \S+, recalls the first round')
        self.assertRegex(r.stdout, r'✓ fake-review \(mode plan\): first round \S+; no resume template')
        self.assertNotIn('hidden', r.stdout.split('live check')[1])
        self.assertEqual(len(self.task_dirs()), 3)            # ordinary tasks: two first rounds and one resume
        self.assertIn('no problems found', r.stdout)
        # a resume that does not continue the conversation is caught
        r = self.run_tool('doctor', '--live', '--wait', '30')
        self.assertEqual(r.returncode, 1)
        self.assertIn('does not name the code word', r.stdout)
        # a failing helper, and one that does not answer in time (its task is cancelled)
        self.write_config(config().replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "broken"]')
                          + '\n[profiles.broken]\nexecutor = "command"\ncommand = "echo no key >&2; exit 7"\n'
                            'modes = { plan = "" }\n')
        r = self.run_tool('doctor', '--live', '--wait', '30', env={'FAKE_RECALL': '1'})
        self.assertEqual(r.returncode, 1)
        self.assertIn('✗ broken (mode plan): first round failed:', r.stdout)
        self.assertIn('✓ fake (mode plan)', r.stdout)
        r = self.run_tool('doctor', '--live', '--wait', '1', env={'FAKE_DELAY': '5'})
        self.assertEqual(r.returncode, 1)
        self.assertIn('no reply within 1s, and it was still running then (alt-agent status ', r.stdout)   # not cancelled
        self.assertIn('running', [json.loads((d / 'meta.json').read_text())['status'] for d in self.task_dirs()])
        self.assertEqual(self.run_tool('doctor', '--wait', '5').returncode, 2)   # --wait only with --live

    def test_doctor_profile(self):
        # --profile limits the executor probes and the live rounds to the profiles named
        r = self.run_tool('doctor', '--profile', 'hidden')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('profile hidden (command):', r.stdout)
        self.assertNotIn('profile fake ', r.stdout)
        self.assertNotIn('profile fake-review ', r.stdout)
        r = self.run_tool('doctor', '--live', '--wait', '30', '--profile', 'fake', '--profile', 'fake',
                          env={'FAKE_RECALL': '1'})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        live = r.stdout.split('live check')[1]
        self.assertEqual(live.count('✓ fake '), 1)
        self.assertRegex(live, r'✓ fake \(mode plan\): first round \S+; resume \S+, recalls the first round')
        self.assertNotIn('fake-review', live)
        self.assertEqual(len(self.task_dirs()), 2)            # its first round and its resume only
        for args, why in ((('--profile', 'nope'), "profile 'nope' does not exist"),
                          (('--live', '--profile', 'hidden'), "profile 'hidden' is not in selectable, and doctor --live")):
            r = self.run_tool('doctor', *args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(why, r.stderr)
        self.assertEqual(len(self.task_dirs()), 2)

    def test_doctor_live_details(self):
        # each profile gets its own code word, so one profile's conversation cannot pass for another's
        self.run_tool('doctor', '--live', '--wait', '30', env={'FAKE_RECALL': '1'})
        words = [re.search(r'code word (ALT-\w+)', (d / 'input.md').read_text()).group(1)
                 for d in self.task_dirs() if 'Remember the code word' in (d / 'input.md').read_text()]
        self.assertEqual(len(words), 2)
        self.assertEqual(len(set(words)), 2)
        # with max_rounds = 1 there is no resume to check, and that is not a problem
        self.write_config(config(max_rounds='1'))
        r = self.run_tool('doctor', '--live', '--wait', '30')
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn('max_rounds is 1, so resume not checked', r.stdout)
        # a flag given a value is refused before anything runs
        before = len(self.task_dirs())
        r = self.run_tool('doctor', '--live=false')
        self.assertEqual(r.returncode, 2)
        self.assertIn('--live takes no value', r.stderr)
        self.assertEqual(len(self.task_dirs()), before)

    def test_doctor_live_interrupted(self):
        # Ctrl-C: the check says the submitted rounds keep running (they are ordinary tasks) instead of claiming more
        e = {**self.env, 'FAKE_DELAY': '30'}
        p = subprocess.Popen([sys.executable, str(TOOL), 'doctor', '--live', '--wait', '60'], cwd=str(self.proj),
                             env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        end = time.time() + 20
        while time.time() < end and len(self.task_dirs()) < 2:
            time.sleep(0.1)
        p.send_signal(signal.SIGINT)
        out, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 1, out + err)
        self.assertIn('interrupted; check rounds already submitted keep running like any task', err)
        self.assertNotIn('Traceback', err)

    def test_unwritable_data_directory_is_a_refusal(self):
        self.run_tool('status')   # the data directory exists
        os.chmod(self.home, 0o555)
        try:
            r = self.run_tool('ask', 'x')
        finally:
            os.chmod(self.home, 0o755)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('cannot write', r.stderr)
        self.assertIn('ALT_AGENT_HOME', r.stderr)
        self.assertNotIn('Traceback', r.stderr)

    def test_config(self):
        # stdout is the config text verbatim (redirectable), the source goes to stderr, nothing is validated
        default = load_module().DEFAULT_CONFIG
        r = self.run_tool('config')
        self.assertEqual((r.returncode, r.stdout), (0, (self.home / 'config.toml').read_text()))
        self.assertIn(str(self.home / 'config.toml'), r.stderr)
        self.write_config('broken = = toml')
        r = self.run_tool('config')
        self.assertEqual((r.returncode, r.stdout), (0, 'broken = = toml'))
        r = self.run_tool('config', '--default')
        self.assertEqual((r.returncode, r.stdout), (0, default))
        fresh = self.tmp / 'fresh-home'
        r = self.run_tool('config', env={'ALT_AGENT_HOME': str(fresh)})
        self.assertEqual((r.returncode, r.stdout), (0, default))
        self.assertIn('does not exist', r.stderr)
        self.assertFalse(fresh.exists())
        (self.home / 'config.toml').write_bytes(b'\xff')
        self.assertEqual(self.run_tool('config').returncode, 2)
        self.assertEqual(self.run_tool('config', 'x').returncode, 2)
        self.assertEqual(self.run_tool('config', env={'ALT_AGENT_DEPTH': '1'}).returncode, 2)

    def test_invalid_config_refused(self):
        bad = [
            config().replace('selectable = ["fake", "fake-review"]', 'default = "fake"\nselectable = ["fake"]'),   # from an older version
            config().replace('selectable = ["fake", "fake-review"]', 'selectable = []'),
            config().replace('selectable = ["fake", "fake-review"]\n', ''),
            config(extra='\n[profiles.cx]\nexecutor = "codex"\nfamily = "openai"\n'),
            config(extra='\n[roles]\nask = "fake"\n'),
            config(extra='\n[profiles.cx]\nexecutor = "codex"\ncaps = ["ask", "review", "resume"]\n'),
            config(extra='\n[quota]\nper_day = 3\n'),
            config(max_rounds='0'),
            config(extra='\n[projects."/x".roles]\nask = "fake"\n'),
            'this is = = not toml',
            'profiles = "codex"\n',
            config().replace('selectable = ["fake", "fake-review"]', 'selectable = "fake"'),
            config(extra='\n[profiles.cx]\nexecutor = "codex"\nnetwork = false\n'),
            config(extra='\n[profiles.cx]\nexecutor = []\n'),
            config(extra='\n[profiles.cx]\nexecutor = "codex"\nargs = "-s x"\n'),
            config(extra='\n[profiles.cx]\nexecutor = "codex"\ncommand = "./tests/codex"\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x"\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x"\nmodes = {}\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x"\nmodes = ["plan"]\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x {mode}"\nmodes = { yolo = "" }\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = " "\nmodes = { plan = "" }\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x"\nmodes = { plan = "" }\nmodel = "m"\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x"\nmodes = { plan = "" }\nargs = []\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x"\nmodes = { plan = "--ro" }\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x \\"${mode}\\""\nmodes = { plan = "--ro" }\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x ${session}"\nresume = "x -r {session}"\nmodes = { plan = "" }\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x {mode} {session}"\nresume = "x -r {session}"\nmodes = { plan = "--ro" }\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x"\nresume = "x -r {session}"\nmodes = { plan = "" }\n'),
            config(extra='\n[profiles.c]\nexecutor = "command"\ncommand = "x {session}"\nresume = "x -r"\nmodes = { plan = "" }\n'),
            config(extra='\n[profiles.cx]\nexecutor = "codex"\nmodes = { plan = "" }\n'),
            config(extra='\n[profiles.cx]\nexecutor = "codex"\nresume = "x"\n'),
        ]
        for text in bad:
            with self.subTest(text=text[-60:]):
                self.write_config(text)
                r = self.run_tool('ask', 'x')
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn('config', r.stderr)
        self.write_config(config(extra='\n[profiles.cx]\nexecutor = "codex"\nnetwork = false\n'))
        r = self.run_tool('ask', 'x')
        self.assertIn('network is no longer supported', r.stderr)   # refused rather than silently going online

    def test_failures(self):
        r = self.run_tool('ask', 'FAKE_FAIL')
        self.assertEqual(r.returncode, 1)
        self.assertIn('failed', r.stdout)
        self.assertIn('command exit code 1', r.stdout)
        self.assertIn('failing on purpose', r.stdout)         # stderr tail in the error, kept in meta.json
        [d] = self.task_dirs()
        self.assertIn('partial output', (d / 'stdout.txt').read_text())   # the output is kept for diagnosis
        self.assertFalse((d / 'reply.md').exists())
        r = self.run_tool('ask', 'FAKE_NOREPLY')
        self.assertEqual(r.returncode, 1)
        self.assertIn('gave no reply', r.stdout)
        r = self.run_tool('status')
        self.assertEqual(r.stdout.count('failed'), 2, r.stdout)

    def test_missing_executor_binary(self):
        self.write_config(config().replace(FAKE_CMD + ' ', '/nonexistent/fake '))
        r = self.run_tool('ask', 'x')
        self.assertEqual(r.returncode, 1)
        self.assertIn('command exit code 127', r.stdout)
        self.assertIn('/nonexistent/fake', r.stdout)          # the stderr tail is part of the error

    # ------------------------------------------------------------------ async and cancellation

    def test_wait_after_timeout(self):
        r = self.run_tool('ask', 'FAKE_SLEEP=1.5', '--wait', '0')
        self.assertEqual(r.returncode, 3, r.stderr)
        tid = self.task_id(r.stdout)
        self.assertIn('alt-agent wait %s' % tid, r.stdout)
        r = self.run_tool('wait', tid, '--wait', '0')
        self.assertEqual(r.returncode, 3)
        r = self.run_tool('wait', tid, '--wait', '15')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('turn=1', r.stdout)

    def test_wait_for_several_tasks(self):
        ids = {}
        for name, q in (('slow', 'FAKE_SLEEP=5'), ('quick', 'FAKE_SLEEP=2'), ('long', 'FAKE_SLEEP=60')):
            ids[name] = self.task_id(self.run_tool('ask', q, '--label', name, '--wait', '0').stdout)
        # in the order they end; a task named twice is waited for once
        t0 = time.time()
        r = self.run_tool('wait', 'slow', ids['quick'], ids['slow'], '--wait', '30')
        self.assertLess(time.time() - t0, 20)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(re.findall(r'(?m)^\[(\S+)\] (\w+)', r.stdout), [(ids['quick'], 'done'), (ids['slow'], 'done')])
        self.assertIn('\nrounds: 1/3\n\n[%s] done' % ids['slow'], r.stdout)
        # the time is for all of them together; one that still runs decides the exit code, then one that failed
        failed = self.task_id(self.run_tool('ask', 'FAKE_FAIL', '--wait', '10').stdout)
        t0 = time.time()
        r = self.run_tool('wait', ids['long'], failed, ids['quick'], '--wait', '2')
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        got = re.findall(r'(?m)^\[(\S+)\] (\w+)', r.stdout)      # those that are over at once in any order
        self.assertEqual((sorted(got), got[-1]), (sorted([(failed, 'failed'), (ids['quick'], 'done'), (ids['long'], 'running')]),
                                                  (ids['long'], 'running')))
        self.assertEqual(self.run_tool('wait', failed, ids['quick'], '--wait', '0').returncode, 1)
        # one that is unknown: refused before any is waited for
        r = self.run_tool('wait', ids['long'], '20260101-ask-000000')
        self.assertEqual((r.returncode, r.stdout), (2, ''))
        self.assertEqual(self.run_tool('wait').returncode, 2)

    def test_wait_for_several_with_one_in_trouble(self):
        # one that takes long to look at (e.g. ssh to a host that does not answer) and then turns out to be cleaned up:
        # the other's result is there at once, and counts
        mod = load_module()
        a, b = [self.task_id(self.run_tool('ask', 'q').stdout) for _ in range(2)]

        def refresh(d, real=mod.refresh):
            if d.name != a:
                return real(d)
            time.sleep(2)
            if gone_late:
                return {}
            os.unlink(d / 'lock')
            return mod.task_lock(d)
        for gone_late, why in ((True, 'the record of task %s is gone' % a), (False, 'task %s no longer exists' % a)):
            out, at = io.StringIO(), []
            out.flush = lambda: at.append((time.time() - t0, out.getvalue()))
            t0 = time.time()
            with mock.patch.object(mod, 'DATA', self.home), mock.patch.object(mod, 'refresh', refresh), \
                    mock.patch.object(mod, 'load_config', lambda: {'wait': 1, 'max_rounds': 3}), contextlib.redirect_stdout(out):
                self.assertEqual(mod.cmd_wait([a, b, '--wait', '0']), 1)
            self.assertLess(at[0][0], 1.5)
            self.assertIn('[%s] done' % b, at[0][1])
            self.assertIn('\nrounds: 1/3\n\nerror: ' + why, out.getvalue())

    def test_submitter_killed_task_survives(self):
        """The host kills the foreground call (its whole process group); the task continues and the result is fetched by id from another directory."""
        e = dict(self.env)
        p = subprocess.Popen([sys.executable, str(TOOL), 'ask', 'FAKE_SLEEP=2', '--wait', '30', '--profile', 'fake'],
                             cwd=str(self.proj), env=e, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        self.assertTrue(wait_until(lambda: len(self.task_dirs()) == 1))
        time.sleep(0.5)
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        tid = self.task_dirs()[0].name
        elsewhere = self.tmp / 'elsewhere'
        elsewhere.mkdir()
        r = self.run_tool('wait', tid, '--wait', '15', cwd=elsewhere, env={'CLAUDE_CODE_SESSION_ID': None})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('turn=1', r.stdout)

    def test_cancel_kills_process_group(self):
        r = self.run_tool('ask', 'FAKE_SLEEP=60 FAKE_CHILD', '--wait', '1')
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        tid = self.task_id(r.stdout)
        self.assertTrue(wait_until(lambda: list(self.state.glob('pids-*'))))
        time.sleep(0.2)
        pids = self.fake_pids()
        self.assertEqual(len(pids), 2)
        self.assertTrue(all(proc_running(p) for p in pids))
        worker = self.meta(tid)['pid']
        r = self.run_tool('cancel', tid)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('cancelled', r.stdout)
        self.assertTrue(wait_until(lambda: not any(proc_running(p) for p in pids + [worker])))
        self.assertEqual(self.meta(tid)['status'], 'cancelled')
        r = self.run_tool('wait', tid)
        self.assertEqual(r.returncode, 1)
        self.assertIn('error: cancelled', r.stdout)
        r = self.run_tool('cancel', tid)
        self.assertEqual(r.returncode, 0)
        self.assertIn('nothing to cancel', r.stdout)

    def test_cancel_kills_stubborn_group_member(self):
        r = self.run_tool('ask', 'FAKE_SLEEP=60 FAKE_STUBBORN', '--wait', '1')
        tid = self.task_id(r.stdout)
        self.assertTrue(wait_until(lambda: list(self.state.glob('pids-*'))))
        time.sleep(0.3)
        pids = self.fake_pids()
        self.assertEqual(len(pids), 2)
        r = self.run_tool('cancel', tid)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(wait_until(lambda: not any(proc_running(p) for p in pids)))

    def test_cancel_retry_after_interruption(self):
        """cancel is killed after writing the final state but before signalling: a second cancel must take over the reaping."""
        r = self.run_tool('ask', 'FAKE_SLEEP=60 FAKE_CHILD', '--wait', '1')
        tid = self.task_id(r.stdout)
        self.assertTrue(wait_until(lambda: list(self.state.glob('pids-*'))))
        time.sleep(0.2)
        pids = self.fake_pids()
        [d] = self.task_dirs()
        meta = json.loads((d / 'meta.json').read_text())
        meta.update(status='cancelled', reap_pending=True, error='cancelled', ended_at=time.time())
        (d / 'meta.json').write_text(json.dumps(meta))
        self.assertTrue(all(proc_running(p) for p in pids))
        r = self.run_tool('cancel', tid)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(wait_until(lambda: not any(proc_running(p) for p in pids)))
        self.assertNotIn('reap_pending', self.meta(tid))
        self.assertFalse((d / 'reply.md').exists())

    def test_cancel_lean_finalizes_files(self):
        self.write_config(config(record='"lean"'))
        r = self.run_tool('ask', 'FAKE_SLEEP=60', '--wait', '0.5')
        tid = self.task_id(r.stdout)
        r = self.run_tool('cancel', tid)
        self.assertEqual(r.returncode, 0)
        [d] = self.task_dirs()
        self.assertTrue(wait_until(lambda: sorted(p.name for p in d.iterdir()) == ['lock', 'meta.json']),
                        sorted(p.name for p in d.iterdir()))

    def test_gate_blocks_without_go(self):
        """If the worker never releases the gate (e.g. it crashes before registering), the helper command never runs."""
        marker = self.tmp / 'ran'
        r, w = os.pipe()
        os.close(w)
        p = subprocess.run([sys.executable, str(TOOL), '_gate', str(r), 'touch', str(marker)], pass_fds=(r,))
        os.close(r)
        self.assertEqual(p.returncode, 125)
        self.assertFalse(marker.exists())

    def test_worker_crash_recovery(self):
        r = self.run_tool('ask', 'FAKE_SLEEP=60 FAKE_CHILD', '--wait', '1')
        tid = self.task_id(r.stdout)
        self.assertTrue(wait_until(lambda: list(self.state.glob('pids-*'))))
        time.sleep(0.2)
        pids = self.fake_pids()
        os.kill(self.meta(tid)['pid'], signal.SIGKILL)
        r = self.run_tool('wait', tid, '--wait', '5')
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('worker process is gone', r.stdout)
        # the helper (and its children) are cleaned up as orphans
        self.assertTrue(wait_until(lambda: not any(proc_running(p) for p in pids)))

    # ------------------------------------------------------------------ resume and rounds

    def test_resume_and_round_limit(self):
        r = self.run_tool('ask', 'first', '--label', 'conv')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_tool('ask', 'second', '--resume', 'conv')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('turn=2', r.stdout)
        self.assertIn('rounds: 2/3', r.stdout)
        self.assertIn('label: conv', r.stdout)         # label carried over
        self.assertNotIn('consultant', r.stdout)        # a resume does not resend the preamble
        r = self.run_tool('ask', 'third', '--resume', 'last')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('turn=3', r.stdout)
        self.assertIn('rounds: 3/3', r.stdout)
        r = self.run_tool('ask', 'fourth', '--resume', 'conv')
        self.assertEqual(r.returncode, 2)
        self.assertIn('round limit', r.stderr)
        r = self.run_tool('ask', 'x', '--resume', 'conv', '--profile', 'fake')
        self.assertEqual(r.returncode, 2)
        r = self.run_tool('ask', 'x', '--resume', 'conv', '--profile', '')
        self.assertEqual(r.returncode, 2)
        self.assertIn('keeps the original profile', r.stderr)
        r = self.run_tool('status', 'conv')
        self.assertEqual(r.returncode, 0)
        self.assertIn('rounds: 3/3', r.stdout)
        self.assertEqual(r.stdout.count(' done '), 3, r.stdout)

    def test_resume_scope(self):
        r = self.run_tool('ask', 'first', '--label', 'mine')
        tid = self.task_id(r.stdout)
        other = {'CLAUDE_CODE_SESSION_ID': 'bbbbbbbb-0000'}
        r = self.run_tool('ask', 'x', '--resume', 'mine', env=other)
        self.assertEqual(r.returncode, 2)               # labels resolve only within this session
        self.assertIn('in this session', r.stderr)
        r = self.run_tool('ask', 'x', '--resume', tid, env=other)
        self.assertEqual(r.returncode, 0, r.stderr)     # task ids resolve globally
        self.assertIn('turn=2', r.stdout)

    def test_resume_requires_done(self):
        r = self.run_tool('ask', 'FAKE_SLEEP=30', '--label', 'slow', '--wait', '0')
        self.assertEqual(r.returncode, 3)
        r = self.run_tool('ask', 'x', '--resume', 'slow')
        self.assertEqual(r.returncode, 2)
        self.assertIn('first round', r.stderr)
        r = self.run_tool('ask', 'FAKE_FAIL', '--label', 'bad')
        r = self.run_tool('ask', 'x', '--resume', 'bad')
        self.assertEqual(r.returncode, 2)

    def test_stale_id_cannot_bypass_round_limit(self):
        r = self.run_tool('ask', 'first')
        tid = self.task_id(r.stdout)
        for expect in ('2/3', '3/3'):
            r = self.run_tool('ask', 'again', '--resume', tid)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('rounds: ' + expect, r.stdout)
        r = self.run_tool('ask', 'again', '--resume', tid)
        self.assertEqual(r.returncode, 2)
        self.assertIn('round limit', r.stderr)
        r = self.run_tool('status', 'last')
        self.assertEqual(r.stdout.count(' done '), 3, r.stdout)   # the chain via resume_of is complete

    def test_resume_checks_profile(self):
        self.run_tool('ask', 'first', '--label', 'p')
        block = ('executor = "command"\ncommand  = "%s --mode {mode} --session {session}"\nresume   = "%s --mode {mode} --resume {session}"\n'
                 'modes    = { plan = "plan", edit = "edit", auto = "auto", danger = "danger" }') % (FAKE_CMD, FAKE_CMD)
        self.write_config(config().replace(block, block.split('\nresume')[0] + '\nmodes    = { plan = "plan" }'))
        r = self.run_tool('ask', 'x', '--resume', 'p')
        self.assertEqual(r.returncode, 2)
        self.assertIn('cannot resume (a command profile needs a resume template)', r.stderr)
        self.write_config(config().replace(block, 'executor = "codex"\ncommand  = "%s"' % FAKE))
        r = self.run_tool('ask', 'x', '--resume', 'p')
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn('changed from command to codex', r.stderr)
        # a command profile whose command changed (e.g. now over ssh) must not receive the old session id
        for field in ('command  = "', 'resume   = "'):
            self.write_config(config().replace(block, block.replace(field + FAKE_CMD, field + 'exec ' + FAKE_CMD)))
            r = self.run_tool('ask', 'x', '--resume', 'p')
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn("the %s of profile 'fake' changed since this conversation\'s last round" % field.split()[0], r.stderr)
        # its modes give arguments on its command line, so they count too
        self.write_config(config().replace('modes    = { plan = "plan", edit', 'modes    = { plan = "plan --x", edit', 1))
        r = self.run_tool('ask', 'x', '--resume', 'p')
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("the modes of profile 'fake' changed", r.stderr)
        self.write_config(config())
        r = self.run_tool('ask', 'x', '--resume', 'p')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('rounds: 2/3', r.stdout)

    def fake_claude(self, name='fake-claude'):
        """A claude executor stand-in: reads the prompt, answers with a result event for the session it was given
        (--session-id on a first round, -r on a resume), and records its arguments."""
        fake = self.tmp / name
        fake.write_text('#!/bin/sh\ncat > /dev/null\necho "$@" >> "%s/claude-args"\nsid=""\n'
                        'while [ $# -gt 0 ]; do case "$1" in --session-id|-r) sid="$2"; shift;; esac; shift; done\n'
                        'printf \'{"type":"result","is_error":false,"result":"claude ok %%s","session_id":"%%s"}\\n\' '
                        '"$sid" "$sid"\n' % self.state)
        fake.chmod(0o755)
        return fake

    def claude_config(self, body, **over):
        return (config(extra='\n[profiles.cl]\nexecutor = "claude"\n' + body, **over)
                .replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "fake-review", "cl"]'))

    def test_native_profile_modes(self):
        fake = self.fake_claude()
        self.write_config(self.claude_config('command = "%s"\nmodes = ["plan"]\n' % fake))
        r = self.run_tool('ask', 'x', '--profile', 'cl', '--mode', 'edit')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("profile 'cl' does not support --mode edit (supported: plan)", r.stderr)
        self.assertEqual(self.task_dirs(), [])
        r = self.run_tool('ask', 'x', '--profile', 'cl', '--label', 'c')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('claude ok', r.stdout)
        self.assertIn('--permission-mode plan', (self.state / 'claude-args').read_text())
        [conv] = list((self.home / 'conversations').glob('*.json'))
        before = conv.read_text()
        r = self.run_tool('ask', 'y', '--resume', 'c', '--mode', 'danger')   # every round is checked
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('does not support --mode danger', r.stderr)
        self.assertEqual(conv.read_text(), before)
        # listed in the order of the modes, whatever the config's order
        self.write_config(self.claude_config('command = "%s"\nmodes = ["edit", "plan", "edit"]\n' % fake))
        self.assertIn('  cl           modes: plan, edit; resume', self.run_tool('status').stdout)
        # the cap is not part of where the session goes: widening it keeps the conversation resumable
        r = self.run_tool('ask', 'y', '--resume', 'c', '--mode', 'edit')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('rounds: 2/3', r.stdout)
        for bad in ('[]', '["write"]', '"plan"', '{ plan = "" }'):
            self.write_config(self.claude_config('command = "%s"\nmodes = %s\n' % (fake, bad)))
            r = self.run_tool('status')
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn('profiles.cl.modes, for a claude profile, is an array of the modes the AI may choose', r.stderr)
        self.write_config(self.claude_config('command = "%s"\nresume = "x"\n' % fake))
        self.assertIn('profiles.cl.resume applies only to command profiles', self.run_tool('status').stderr)

    def test_resume_refuses_changed_native_profile(self):
        # e.g. codex args = ["-p", "<profile>"] choose a provider: a changed profile must not get the conversation so far
        fake = self.fake_claude()
        other = self.fake_claude('other-claude')
        base = 'command = "%s"\nmodel = "m1"\nargs = ["--a"]\n' % fake
        self.write_config(self.claude_config(base))
        r = self.run_tool('ask', 'x', '--profile', 'cl', '--label', 'c')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [conv] = list((self.home / 'conversations').glob('*.json'))
        before = conv.read_text()
        for field, changed in (('command', base.replace(str(fake), str(other))), ('model', base.replace('"m1"', '"m2"')),
                               ('args', base.replace('["--a"]', '["--a", "--b"]')),
                               ('model, args', 'command = "%s"\n' % fake)):
            self.write_config(self.claude_config(changed))
            r = self.run_tool('ask', 'y', '--resume', 'c')
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("the %s of profile 'cl' changed since this conversation\'s last round" % field, r.stderr)
            self.assertIn('another machine, account or provider', r.stderr)
            self.assertEqual(conv.read_text(), before)                    # no round reserved
        self.write_config(self.claude_config(base))
        r = self.run_tool('ask', 'y', '--resume', 'c')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('rounds: 2/3', r.stdout)

    def test_resume_refuses_profile_no_longer_selectable(self):
        self.run_tool('ask', 'first', '--label', 'd')
        self.run_tool('review', '--goal', 'g', '.', '--label', 'rv')
        convs = {p: p.read_text() for p in (self.home / 'conversations').glob('*.json')}
        self.write_config(config().replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake-review"]'))
        for args in (('ask', 'x', '--resume', 'd'), ('review', '--resume', 'rv')):
            r = self.run_tool(*args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("profile 'fake' is no longer in selectable, so its conversations cannot be resumed", r.stderr)
            self.assertIn('  fake-review  modes:', r.stderr)                  # what it can use instead
        self.assertEqual({p: p.read_text() for p in convs}, convs)
        self.write_config(config())
        r = self.run_tool('ask', 'x', '--resume', 'd')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('rounds: 2/3', r.stdout)

    def test_resume_matches_the_last_round(self):
        # a conversation from 0.4.0 may have changed profile between rounds: only the last round's helper has seen all
        # of it, so the profile must match that round, whichever round the resume names
        fake = self.fake_claude()
        base = 'command = "%s"\nargs = ["--b"]\n' % fake
        self.write_config(self.claude_config(base, max_rounds='5'))
        t1 = self.task_id(self.run_tool('ask', 'one', '--profile', 'cl').stdout)
        t2 = self.task_id(self.run_tool('ask', 'two', '--resume', t1).stdout)

        def ran_with(tid, args):   # as if that round had run with other args (0.4.0 resumed regardless)
            [d] = [d for d in self.task_dirs() if d.name == tid]
            m = json.loads((d / 'meta.json').read_text())
            m['exec']['args'] = args
            (d / 'meta.json').write_text(json.dumps(m))
        ran_with(t1, ['--a'])                          # round 1 elsewhere, round 2 as now: resumable through either
        r = self.run_tool('ask', 'three', '--resume', t1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t3 = self.task_id(r.stdout)
        ran_with(t3, ['--a'])                          # the last round elsewhere: refused, even through round 2
        r = self.run_tool('ask', 'four', '--resume', t2)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("the args of profile 'cl' changed since this conversation's last round", r.stderr)

    def codex_profile(self, body='codex_profile = "work"\nargs = ["-c", "x=1"]\n'):
        """A selectable codex profile cx run by fake-codex, with a codex home holding the codex profile work."""
        home = self.tmp / 'codexhome'
        home.mkdir(exist_ok=True)
        (home / 'work.config.toml').write_text('model_provider = "work"\n')
        self.write_config(config(extra='\n[profiles.cx]\nexecutor = "codex"\ncommand = "%s"\n%s' % (FAKE_CODEX, body))
                          .replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "cx"]'))
        return home

    def codex_rounds(self):
        return [json.loads(ln) for ln in (self.state / 'codex-args').read_text().splitlines()]

    def test_codex_profile_goes_before_exec(self):
        # codex exec resume refuses --profile, so codex_profile goes before exec in every round
        home = self.codex_profile()
        env = {'CODEX_HOME': str(home)}
        r = self.run_tool('ask', 'one', '--profile', 'cx', '--label', 'c', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('codex ok profile=work resumed=no', r.stdout)
        r = self.run_tool('ask', 'two', '--resume', 'c', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('codex ok profile=work resumed=yes', r.stdout)
        first, second = self.codex_rounds()
        self.assertEqual(first[:3], ['--profile', 'work', 'exec'])
        self.assertEqual(second[:4], ['--profile', 'work', 'exec', 'resume'])
        for argv in (first, second):
            self.assertEqual(argv.count('--profile'), 1)
            self.assertIn('x=1', argv)                          # args stay after exec
        # doctor probes the options with the profile in place, and checks its file
        r = self.run_tool('doctor', '--profile', 'cx', env=env)
        self.assertIn('✓ codex profile %s' % (home / 'work.config.toml'), r.stdout)
        self.assertIn('✓ codex --profile work exec resume options complete', r.stdout)
        # another codex profile is another provider: the conversation is not resumed with it
        (home / 'other.config.toml').write_text('')
        self.codex_profile('codex_profile = "other"\nargs = ["-c", "x=1"]\n')
        r = self.run_tool('ask', 'three', '--resume', 'c', env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("the codex_profile of profile 'cx' changed", r.stderr)

    def test_codex_profile_file_missing(self):
        # codex would silently run with its base config (e.g. another provider): no round is run then
        home = self.codex_profile()
        env = {'CODEX_HOME': str(home)}
        self.run_tool('ask', 'one', '--profile', 'cx', '--label', 'c', env=env)
        [conv] = list((self.home / 'conversations').glob('*.json'))
        before, tasks = conv.read_text(), self.task_dirs()
        (home / 'work.config.toml').unlink()
        for args in (('ask', 'x', '--profile', 'cx'), ('ask', 'x', '--resume', 'c')):
            r = self.run_tool(*args, env=env)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("profile 'cx' runs codex with the codex profile 'work', but %s does not exist" % (home / 'work.config.toml'),
                          r.stderr)
        self.assertEqual((conv.read_text(), self.task_dirs()), (before, tasks))
        self.assertEqual(len(self.codex_rounds()), 1)
        r = self.run_tool('doctor', '--profile', 'cx', env=env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('✗ codex profile work: %s does not exist (codex would run with its base config)' % (home / 'work.config.toml'),
                      r.stdout)
        # a file codex cannot read is no better
        (home / 'work.config.toml').mkdir()
        r = self.run_tool('ask', 'x', '--profile', 'cx', env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('but cannot read %s' % (home / 'work.config.toml'), r.stderr)
        (home / 'work.config.toml').rmdir()
        # without a codex profile there is nothing to check
        self.codex_profile('')
        (home / 'work.config.toml').unlink()
        r = self.run_tool('ask', 'x', '--profile', 'cx', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.codex_rounds()[-1][0], 'exec')

    def test_codex_profile_validated(self):
        for body, why in (('args = ["-p", "work"]\n', 'profiles.cx: args: -p sets a codex profile'),
                          ('args = ["--profile=work"]\n', 'profiles.cx: args: --profile=work sets a codex profile'),
                          ('args = ["-pwork"]\n', 'set codex_profile = "<name>" instead'),
                          ('codex_profile = "../x"\n', "profiles.cx: codex_profile '../x' is not a codex profile name"),
                          ('codex_profile = 1\n', 'profiles.cx.codex_profile must be a string'),
                          ('codex_profile = "work\\n"\n', "codex_profile 'work\\n' is not a codex profile name"),
                          ('codex_profile = "-work"\n', "codex_profile '-work' is not a codex profile name"),
                          ('codex_profile = ""\n', "codex_profile '' is not a codex profile name"),
                          ('codex_profile = "%s"\n' % ('a' * 101), 'is not a codex profile name (codex reads')):
            self.codex_profile(body)
            r = self.run_tool('status')
            self.assertEqual(r.returncode, 2, body)
            self.assertIn(why, r.stderr)
        self.codex_profile('codex_profile = "%s"\n' % ('a' * 100))           # the longest name
        self.assertEqual(self.run_tool('status').returncode, 0)
        self.write_config(config(extra='\n[profiles.cl]\nexecutor = "claude"\ncodex_profile = "work"\n'))
        self.assertIn('profiles.cl.codex_profile applies only to codex profiles', self.run_tool('status').stderr)
        self.write_config(config().replace('[profiles.hidden]\n', '[profiles.hidden]\ncodex_profile = "work"\n'))
        self.assertIn('profiles.hidden.codex_profile is not used by command profiles', self.run_tool('status').stderr)

    def test_codex_profile_checked_when_the_helper_starts(self):
        # the file may go between submission and the worker starting the helper: codex is not started then
        home = self.codex_profile()
        env = {'CODEX_HOME': str(home)}
        self.run_tool('ask', 'one', '--profile', 'cx', '--label', 'c', env=env)
        r = self.run_tool('ask', 'two', '--resume', 'c', env={**env, 'ALT_AGENT_FAULT': 'after-publish'})
        self.assertEqual(r.returncode, 99)                         # published, but no worker started it
        [tid] = [d.name for d in self.task_dirs() if self.meta(d.name)['round'] == 2]
        (home / 'work.config.toml').unlink()
        self.run_tool('_run', str(self.home / 'tasks' / tid), env=env)
        m = self.meta(tid)
        self.assertEqual(m['status'], 'failed')
        self.assertIn("the codex profile 'work' cannot be used (%s does not exist)" % (home / 'work.config.toml'), m['error'])
        self.assertIn('the helper was not started', m['error'])
        self.assertNotIn('child_pid', m)
        self.assertEqual(len(self.codex_rounds()), 1)

    def test_codex_home_where_codex_looks(self):
        # a relative CODEX_HOME is resolved where codex runs (the conversation's working directory), not the caller's
        subprocess.run(['git', 'init', '-q', str(self.proj)], check=True, env=self.env)
        sub = self.proj / 'sub'
        (sub / 'cfg').mkdir(parents=True)
        (sub / 'cfg' / 'work.config.toml').write_text('')
        self.codex_profile()
        env = {'CODEX_HOME': 'cfg'}
        r = self.run_tool('ask', 'x', '--profile', 'cx', cwd=sub, env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('%s does not exist' % (self.proj / 'cfg' / 'work.config.toml'), r.stderr)
        (self.proj / 'cfg').mkdir()
        (self.proj / 'cfg' / 'work.config.toml').write_text('')
        r = self.run_tool('ask', 'x', '--profile', 'cx', cwd=sub, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('codex ok profile=work', r.stdout)
        # without CODEX_HOME: .codex in HOME
        h = self.tmp / 'h'
        (h / '.codex').mkdir(parents=True)
        env = {'CODEX_HOME': None, 'HOME': str(h)}
        r = self.run_tool('ask', 'x', '--profile', 'cx', env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('%s does not exist' % (h / '.codex' / 'work.config.toml'), r.stderr)
        (h / '.codex' / 'work.config.toml').write_text('')
        r = self.run_tool('ask', 'x', '--profile', 'cx', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('codex ok profile=work', r.stdout)

    def test_codex_profile_and_earlier_snapshots(self):
        # a round recorded before 0.4.2 has no codex_profile in its snapshot: as a profile without one
        home = self.codex_profile('args = ["-c", "x=1"]\n')
        env = {'CODEX_HOME': str(home)}
        t1 = self.task_id(self.run_tool('ask', 'one', '--profile', 'cx', env=env).stdout)
        [d] = [d for d in self.task_dirs() if d.name == t1]
        m = json.loads((d / 'meta.json').read_text())
        del m['exec']['codex_profile']
        (d / 'meta.json').write_text(json.dumps(m))
        r = self.run_tool('ask', 'two', '--resume', t1, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t2 = self.task_id(r.stdout)
        self.codex_profile('codex_profile = "work"\nargs = ["-c", "x=1"]\n')   # a codex profile added: another provider
        r = self.run_tool('ask', 'three', '--resume', t2, env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("the codex_profile of profile 'cx' changed", r.stderr)

    @unittest.skipIf(os.geteuid() == 0, 'root reads files regardless of their permissions')
    def test_codex_home_unreadable(self):
        # doctor reports a codex home it cannot look into instead of failing as a whole
        home = self.codex_profile()
        os.chmod(home, 0)
        try:
            r = self.run_tool('doctor', '--profile', 'cx', env={'CODEX_HOME': str(home)})
            ask = self.run_tool('ask', 'x', '--profile', 'cx', env={'CODEX_HOME': str(home)})
        finally:
            os.chmod(home, 0o755)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertIn('✗ codex profile work: cannot read', r.stdout)
        self.assertIn('login credentials %s (cannot check' % (home / 'auth.json'), r.stdout)
        self.assertEqual(ask.returncode, 2, ask.stdout + ask.stderr)
        self.assertIn("runs codex with the codex profile 'work', but cannot read", ask.stderr)

    def remote_profile(self, profile='codex_profile = "work"\n', transport=''):
        """A selectable codex profile rx on the transport dev (host devbox, reached through fake-ssh, which runs the
        "remote" side on this machine); returns the env its rounds need: the remote codex home and HOME (where the
        round scripts keep their state)."""
        remote, home, rhome = self.tmp / 'remote', self.tmp / 'codexhome', self.tmp / 'rhome'
        for d in (remote / 'repo', home, rhome):
            d.mkdir(parents=True, exist_ok=True)
        (home / 'work.config.toml').write_text('')
        self.write_config(config(extra='\n[transports.dev]\ntype = "ssh"\nhost = "devbox"\nssh = "%s"\nworkdir_root = "%s"\n%s'
                                       '\n[profiles.rx]\nexecutor = "codex"\ntransport = "dev"\ncommand = "%s"\n%s'
                                 % (FAKE_SSH, remote, transport, FAKE_CODEX, profile))
                          .replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "rx"]'))
        env = {'CODEX_HOME': str(home), 'HOME': str(rhome)}
        self.env.update(env)   # for every call of the test, tearDown's cancel included: never the real home directory
        return env

    def remote_state(self, tid):
        return self.tmp / 'rhome' / '.alt-agent-remote' / tid

    def wait_for_codex(self):
        """The running round's fake codex: a pid file left by an earlier round of the test names a process that has exited."""
        pidfile = self.state / 'codex-pid'
        end = time.time() + 20
        while time.time() < end:
            with contextlib.suppress(OSError, ValueError):
                pid = int(pidfile.read_text())
                if proc_running(pid):
                    return pid
            time.sleep(0.1)
        self.fail('the fake codex did not start')

    def test_remote_round_trip(self):
        env = self.remote_profile()
        repo = self.tmp / 'remote' / 'repo'
        r = self.run_tool('status', env=env)
        self.assertIn('  rx    modes: plan, edit, auto, danger; resume; runs on devbox (needs --workdir there, under %s; ask only)'
                      % (self.tmp / 'remote'), r.stdout)
        r = self.run_tool('ask', 'x', '--profile', 'rx', env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("profile 'rx' runs on devbox (transport dev): a new conversation needs --workdir", r.stderr)
        r = self.run_tool('ask', 'one', '--profile', 'rx', '--workdir', 'repo', '--label', 'rr', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('codex ok profile=work resumed=no cwd=%s' % repo, r.stdout)
        t1 = self.task_id(r.stdout)
        m = self.meta(t1)
        self.assertEqual((m['workdir'], m['remote']), ('dev:%s' % repo, {'host': 'devbox', 'workdir': str(repo)}))
        self.assertEqual(m['exec']['transport']['host'], 'devbox')
        self.assertFalse(self.remote_state(t1).exists())        # the round script cleaned up after itself
        self.assertRegex((self.home / 'tasks' / t1 / 'log.txt').read_text(), r'alt-agent-remote [0-9a-f]+: finished: exit code 0')
        r = self.run_tool('ask', 'two', '--resume', 'rr', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('codex ok profile=work resumed=yes cwd=%s' % repo, r.stdout)
        first, second = self.codex_rounds()
        self.assertEqual(first[:3], ['--profile', 'work', 'exec'])
        self.assertNotIn('-o', first + second)                  # the reply comes from the event stream
        self.assertEqual(second[:4], ['--profile', 'work', 'exec', 'resume'])
        for args, why in ((('ask', 'x', '--resume', 'rr', '--workdir', 'repo'), 'keeps the conversation\'s working directory'),
                          (('ask', 'x', '--profile', 'rx', '--workdir', '/etc'), 'is outside the transport dev workdir_root'),
                          (('ask', 'x', '--profile', 'rx', '--workdir', 'repo/../..'), 'is outside the transport dev workdir_root'),
                          (('ask', 'x', '--profile', 'rx', '--workdir', 'nope'), 'does not exist there'),
                          (('review', '--goal', 'g', '--profile', 'rx', '--workdir', 'repo'), 'use alt-agent ask with --workdir')):
            r = self.run_tool(*args, env=env)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(why, r.stderr)

    def test_remote_cancel_stops_the_helper(self):
        env = self.remote_profile()
        r = self.run_tool('ask', 'FAKE_SLEEP=60', '--profile', 'rx', '--workdir', 'repo', '--wait', '0', env=env)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        tid, pid = self.task_id(r.stdout), self.wait_for_codex()
        self.assertTrue(self.remote_state(tid).exists())
        r = self.run_tool('cancel', tid, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('its processes have been terminated', r.stdout)
        self.assertFalse(proc_running(pid))
        self.assertFalse(self.remote_state(tid).exists())
        self.assertNotIn('reap_pending', self.meta(tid))

    def test_remote_helper_stops_when_this_side_goes(self):
        # the local side killed outright (no cancel): the remote round script sees its stdin close and stops the helper
        env = self.remote_profile()
        r = self.run_tool('ask', 'FAKE_SLEEP=60', '--profile', 'rx', '--workdir', 'repo', '--wait', '0', env=env)
        tid, pid = self.task_id(r.stdout), self.wait_for_codex()
        end = time.time() + 10
        while time.time() < end and not self.meta(tid).get('child_pid'):
            time.sleep(0.1)
        os.killpg(self.meta(tid)['child_pid'], signal.SIGKILL)   # the relay and ssh
        end = time.time() + 10
        while time.time() < end and proc_running(pid):
            time.sleep(0.1)
        self.assertFalse(proc_running(pid))
        r = self.run_tool('wait', tid, env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn('reap_pending', self.meta(tid))         # stopping there was confirmed
        self.assertFalse(self.remote_state(tid).exists())

    def test_remote_stop_not_confirmed(self):
        # cancel cannot reach the host: the round stays pending (no resume) until a later cancel confirms
        env = self.remote_profile()
        r = self.run_tool('ask', 'FAKE_SLEEP=60', '--profile', 'rx', '--workdir', 'repo', '--wait', '0', '--label', 'rr', env=env)
        tid, pid = self.task_id(r.stdout), self.wait_for_codex()
        r = self.run_tool('cancel', tid, env={**env, 'FAKE_SSH_DOWN': '1'})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('not confirmed that the helper on devbox stopped (cannot reach devbox over ssh', r.stdout)
        m = self.meta(tid)
        self.assertTrue(m.get('reap_pending'))
        self.assertIn('run alt-agent cancel %s again' % tid, m['reap_error'])
        r = self.run_tool('ask', 'more', '--resume', 'rr', env=env)          # no resume until it is confirmed
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        r = self.run_tool('cancel', tid, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn('reap_pending', self.meta(tid))
        self.assertFalse(proc_running(pid))
        self.assertFalse(self.remote_state(tid).exists())

    def test_remote_helper_ignoring_term_is_killed(self):
        # the local side gone: the round script stops the group with TERM, then KILL for what ignores TERM
        env = self.remote_profile()
        r = self.run_tool('ask', 'FAKE_STUBBORN FAKE_SLEEP=60', '--profile', 'rx', '--workdir', 'repo', '--wait', '0', env=env)
        tid, pid = self.task_id(r.stdout), self.wait_for_codex()
        end = time.time() + 10
        while time.time() < end and not ((self.state / 'codex-stubborn').exists() and self.meta(tid).get('child_pid')):
            time.sleep(0.1)
        stubborn = int((self.state / 'codex-stubborn').read_text())
        os.killpg(self.meta(tid)['child_pid'], signal.SIGKILL)
        end = time.time() + 15
        while time.time() < end and (proc_running(pid) or proc_running(stubborn)):
            time.sleep(0.2)
        self.assertFalse(proc_running(pid))
        self.assertFalse(proc_running(stubborn))

    def test_remote_worker_stopped_directly(self):
        # the worker ended by SIGTERM (not by cancel): the round stays pending until stopping there is confirmed
        env = self.remote_profile()
        r = self.run_tool('ask', 'FAKE_SLEEP=60', '--profile', 'rx', '--workdir', 'repo', '--wait', '0', env=env)
        tid, pid = self.task_id(r.stdout), self.wait_for_codex()
        end = time.time() + 10
        while time.time() < end and not self.meta(tid).get('child_pid'):
            time.sleep(0.1)
        os.kill(self.meta(tid)['pid'], signal.SIGTERM)
        end = time.time() + 15
        while time.time() < end and self.meta(tid).get('status') == 'running':
            time.sleep(0.1)
        m = self.meta(tid)
        self.assertEqual(m['status'], 'failed')
        self.assertTrue(m.get('reap_pending'))
        self.assertIn('not yet confirmed that the helper on devbox stopped', m['reap_error'])
        self.run_tool('status', tid, env=env)                    # recovery confirms it
        self.assertNotIn('reap_pending', self.meta(tid))
        self.assertFalse(proc_running(pid))

    def test_remote_connection_gone_silent(self):
        # no EOF ever arrives (e.g. this machine slept): no heartbeat within the limit stops the helper there
        env = {**self.remote_profile(), 'FAKE_SSH_FREEZE': '1', 'ALT_AGENT_HEARTBEAT_EVERY': '0.5', 'ALT_AGENT_HEARTBEAT_LIMIT': '3'}
        r = self.run_tool('ask', 'FAKE_SLEEP=60', '--profile', 'rx', '--workdir', 'repo', '--wait', '0', env=env)
        tid, pid = self.task_id(r.stdout), self.wait_for_codex()
        end = time.time() + 20
        while time.time() < end and proc_running(pid):
            time.sleep(0.2)
        self.assertFalse(proc_running(pid))
        r = self.run_tool('wait', tid, '--wait', '30', env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('the ssh connection to devbox ended during the round', r.stdout)
        self.assertNotIn('reap_pending', self.meta(tid))

    def test_remote_stop_identifies_the_group(self):
        # a stale record naming a group that is not the round's (a reused id): left alone, not confirmed
        env = self.remote_profile()
        mod = load_module()
        sleeper = subprocess.Popen(['sleep', '60'], start_new_session=True)
        try:
            tid = '20260101-ask-abcdef'
            d = self.remote_state(tid)
            (d / 'claim').mkdir(parents=True)                       # its round script had claimed it
            (d / 'group').write_text('%d not-its-start-time\n' % sleeper.pid)
            meta = {'id': tid, 'exec': {'transport': {'name': 'dev', 'type': 'ssh', 'host': 'devbox', 'ssh': str(FAKE_SSH),
                                                      'ssh_options': []}}}
            with mock.patch.dict(os.environ, {**env, 'PATH': self.env['PATH']}):
                ok, why = mod.remote_stop(meta)
                self.assertFalse(ok)
                self.assertIn('cannot be identified as this round', why)
                self.assertTrue(proc_running(sleeper.pid))
                self.assertTrue(d.exists())
                if Path('/proc/self/stat').exists():             # its recorded start time: then it is the round's
                    stat = Path('/proc/%d/stat' % sleeper.pid).read_text()
                    start = stat.rsplit(')', 1)[1].split()[19]
                    (d / 'group').write_text('%d %s\n' % (sleeper.pid, start))
                    self.assertEqual(mod.remote_stop(meta), (True, None))
                    sleeper.wait(timeout=10)
                    self.assertFalse(d.exists())
        finally:
            sleeper.kill()
            sleeper.wait()

    def shells(self):
        """The shells a host may have as sh that are installed here, as argv prefixes."""
        out = []
        for shell in ('dash', 'bash', 'busybox'):
            path = shutil.which(shell)
            if path:
                out.append((shell, [path, 'sh'] if shell == 'busybox' else [path]))
        return out

    def round_script(self, sh, args, env, data, close_stdin):
        """Start RUN_SCRIPT under sh as sshd would (a session of its own), send data on its stdin (closing it after,
        or keeping it open as the relay does); returns (process, a function giving (rc, stdout, stderr) within a
        bounded time, which kills the group if it has not ended)."""
        mod = load_module()
        p = subprocess.Popen([*sh, '-c', mod.RUN_SCRIPT, 'x', *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True, env=env)
        got = {}
        readers = [threading.Thread(target=lambda k=k, f=f: got.__setitem__(k, f.read()), daemon=True)
                   for k, f in (('out', p.stdout), ('err', p.stderr))]
        for t in readers:
            t.start()
        p.stdin.write(data)
        p.stdin.flush()
        if close_stdin:
            p.stdin.close()

        def result(timeout=40):
            try:
                p.wait(timeout=timeout)
            finally:
                if p.returncode is None:
                    with contextlib.suppress(OSError):
                        os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
                for t in readers:
                    t.join(timeout=5)
                for f in (p.stdin, p.stdout, p.stderr):
                    with contextlib.suppress(OSError):
                        f.close()
            return p.returncode, got.get('out', b''), got.get('err', b'')
        return p, result

    def test_remote_round_script_in_each_shell(self):
        # RUN_SCRIPT under each shell: a whole prompt runs the helper and cleans up (with both watchers running); a
        # short one starts nothing; with its stdin silent past the heartbeat limit, it stops the group, TERM first,
        # then KILL for what ignores TERM
        rhome = self.tmp / 'rhome'
        rhome.mkdir()
        env = {**self.env, 'HOME': str(rhome)}
        count = 0
        for shell, sh in self.shells():
            for case in ('whole', 'short', 'silent'):
                with self.subTest(shell=shell, case=case):
                    count += 1
                    tid = '20260101-ask-%06x' % count
                    helper = ['cat'] if case != 'silent' else ['sh', '-c', 'trap "" TERM; sleep 60']
                    p, result = self.round_script(sh, [tid, 'n0nce', '5', {'whole': '60', 'short': '0', 'silent': '2'}[case],
                                                       str(self.tmp), '', '', *helper], env,
                                                  b'hello' if case != 'short' else b'he', close_stdin=case == 'short')
                    rc, out, err = result()
                    if case == 'whole':
                        self.assertEqual((rc, out), (0, b'hello'), err)
                        self.assertIn(b'alt-agent-remote n0nce: finished: exit code 0', err)
                        self.assertNotIn(b'Interrupted', err)
                        self.assertFalse((rhome / '.alt-agent-remote' / tid).exists())
                    elif case == 'short':
                        self.assertEqual(rc, 125, err)
                        self.assertIn(b'the prompt arrived incomplete', err)
                        self.assertFalse((rhome / '.alt-agent-remote' / tid).exists())
                    else:
                        self.assertEqual(rc, -signal.SIGKILL, err)   # its own group: KILL ends it too
                    end = time.time() + 10                   # nothing is left in the group (zombies awaiting their
                    while time.time() < end and group_members_alive(p.pid):   # reaper aside)
                        time.sleep(0.1)
                    self.assertEqual(group_members_alive(p.pid), [])

    def test_remote_stop_races_the_round_script(self):
        # STOP_SCRIPT against a live round script under each shell: it stops the round (also when two stops run at once,
        # and when the round script cleans up while a stop is between its checks); a stop that comes before the round
        # script registered keeps it from starting the helper
        mod = load_module()
        rhome = self.tmp / 'rhome'
        rhome.mkdir()
        env = {**self.env, 'HOME': str(rhome)}
        count = 0
        for shell, sh in self.shells():
            def stop(tid):
                return subprocess.Popen([*sh, '-c', mod.STOP_SCRIPT, 'x', tid], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, env=env, start_new_session=True)
            for case in ('one', 'two'):
                with self.subTest(shell=shell, case=case):
                    count += 1
                    tid = '20260103-ask-%06x' % count
                    p, result = self.round_script(sh, [tid, 'n0nce', '5', '0', str(self.tmp), '', '', 'sleep', '60'], env,
                                                  b'hello', close_stdin=False)
                    end = time.time() + 10
                    while time.time() < end and not (rhome / '.alt-agent-remote' / tid / 'claim').exists():
                        time.sleep(0.05)
                    time.sleep(0.3)
                    stops = [stop(tid) for _ in range(1 if case == 'one' else 2)]
                    for st in stops:
                        out, err = st.communicate(timeout=60)
                        self.assertEqual((st.returncode, out.strip()), (0, 'alt-agent-remote: stopped'), err)
                    rc, _, err = result()
                    self.assertNotEqual(rc, 0, err)
                    self.assertEqual(group_members_alive(p.pid), [])
                    self.assertFalse((rhome / '.alt-agent-remote' / tid).exists() and
                                     not (rhome / '.alt-agent-remote' / tid / 'claim' / 'stopped').exists())
            with self.subTest(shell=shell, case='stop first'):
                count += 1
                tid = '20260103-ask-%06x' % count
                st = stop(tid)
                out, _ = st.communicate(timeout=60)
                self.assertEqual(out.strip(), 'alt-agent-remote: stopped')
                p, result = self.round_script(sh, [tid, 'n0nce', '5', '0', str(self.tmp), '', '', 'touch', str(self.tmp / 'ran')],
                                              env, b'hello', close_stdin=False)
                rc, _, err = result()
                self.assertEqual(rc, 125, err)
                self.assertIn(b'stopped before it started', err)
                self.assertFalse((self.tmp / 'ran').exists())

    def test_remote_stop_script_in_each_shell(self):
        # STOP_SCRIPT under each shell, with /proc and, as on macOS, with ps: it stops a group it identifies as the
        # round's, and leaves alone one it cannot
        mod = load_module()
        rhome = self.tmp / 'rhome'
        rhome.mkdir()
        env = {**self.env, 'HOME': str(rhome)}
        count = 0
        for shell, sh in self.shells():
            for listing in ('proc', 'ps') if Path('/proc/self').exists() else ('ps',):
                if listing == 'ps' and shell == 'busybox':   # BusyBox's ps lacks -A and -p, and has /proc anyway
                    continue
                prefix = mod.REMOTE_COMMON + ('onproc() { return 1; }\n' if listing == 'ps' else '')

                def run(script, *args):
                    return subprocess.run([*sh, '-c', prefix + script, 'x', *args], capture_output=True, text=True,
                                          env=env, timeout=60)
                boot = run('bootid').stdout.strip()
                cases = ('leader', 'stranger', 'unreadable') + (('rebooted', 'environment') if listing == 'proc' else ())
                for case in cases:
                    with self.subTest(shell=shell, listing=listing, case=case):
                        count += 1
                        tid = '20260102-ask-%06x' % count
                        if case == 'environment':          # the leader gone, a member left with the round's id
                            lead = subprocess.Popen(['sh', '-c', 'ALT_AGENT_TASK=%s sleep 60 & echo $!' % tid],
                                                    stdout=subprocess.PIPE, start_new_session=True, text=True)
                            member, pg = int(lead.stdout.readline()), lead.pid
                            lead.wait()
                            lead.stdout.close()
                        else:
                            proc = subprocess.Popen(['sleep', '60'], start_new_session=True)
                            member = pg = proc.pid
                        start = run('started "$1"', str(pg)).stdout.strip()
                        d = rhome / '.alt-agent-remote' / tid
                        (d / 'claim').mkdir(parents=True)          # its round script had claimed it
                        (d / 'group').write_text({'leader': '%d %s %s\n' % (pg, start, boot),
                                                  'stranger': '%d not-its-start %s\n' % (pg, boot),
                                                  'rebooted': '%d %s another-boot\n' % (pg, start),
                                                  'unreadable': '01 x %s\n' % boot,
                                                  'environment': '%d gone %s\n' % (pg, boot)}[case])
                        try:
                            r = run(mod.STOP_SCRIPT.removeprefix(mod.REMOTE_COMMON), tid)
                            if case in ('leader', 'environment'):
                                self.assertEqual((r.returncode, r.stdout.strip()), (0, 'alt-agent-remote: stopped'), r.stderr)
                                end = time.time() + 10
                                while time.time() < end and proc_running(member):
                                    time.sleep(0.1)
                                self.assertFalse(proc_running(member))
                                self.assertFalse(d.exists())
                            elif case == 'rebooted':                 # the round went with the reboot; this group is not it
                                self.assertEqual(r.returncode, 0, r.stdout)
                                self.assertTrue(proc_running(member))
                                self.assertFalse(d.exists())
                            else:
                                self.assertEqual(r.returncode, 3, r.stdout)
                                self.assertIn('cannot be identified' if case == 'stranger' else 'unreadable', r.stdout)
                                self.assertTrue(proc_running(member))
                                self.assertTrue(d.exists())
                        finally:
                            with contextlib.suppress(OSError):
                                os.killpg(pg, signal.SIGKILL)
                            with contextlib.suppress(OSError):
                                os.kill(member, signal.SIGKILL)
                            if case != 'environment':
                                proc.wait()

    # ---- --async: rounds that go on without the connection

    def async_round(self, *args, transport='', **env):
        """A round of rx submitted with --async whose fake codex holds until self.state/go exists: (task id, codex's pid,
        the env, with FAKE_SSH_CUT naming the file that cuts the network)."""
        full = {**self.remote_profile(transport=transport), 'FAKE_SSH_CUT': str(self.tmp / 'cut'),
                'ALT_AGENT_HEARTBEAT_EVERY': '0.5', 'ALT_AGENT_SILENT_LIMIT': '4', **env}
        r = self.run_tool('ask', 'FAKE_HOLD', '--profile', 'rx', '--workdir', 'repo', '--async', '--label', 'as', *args, env=full)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        return self.task_id(r.stdout), self.wait_for_codex(), full

    def far(self, tid):
        try:
            return json.loads((self.home / 'tasks' / tid / 'remote.json').read_text())
        except (OSError, ValueError):
            return {}

    def let_go(self, tid):
        """Wait until an --async round there was started and nothing here is connected to it any more: its record."""
        self.assertTrue(wait_until(lambda: self.far(tid).get('started') and not proc_running(self.meta(tid)['pid']), 40))
        return self.meta(tid)

    def over(self, tid):
        """Let the helper there end, and wait until its result is there."""
        self.go()
        self.assertTrue(wait_until(lambda: (self.remote_state(tid) / 'rc').exists(), 30))

    @contextlib.contextmanager
    def waiting(self, tid, env):
        """alt-agent wait in the background, connected: the process, whose output is read after the block."""
        p = subprocess.Popen([sys.executable, str(TOOL), 'wait', tid, '--wait', '60'], env={**self.env, **env}, cwd=self.proj,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            self.assertTrue(wait_until(lambda: self.meta(tid).get('look') and self.connected(tid), 30))
            yield p
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdout.close()

    def connected(self, tid):
        m, far = self.meta(tid), self.far(tid)
        return bool(m.get('pid') and proc_running(m['pid']) and far.get('started') and not far.get('lost')
                    and far.get('saved', 0) >= m.get('followed_at', 0))

    def cut(self, how=''):
        (self.tmp / 'cut').write_text(how)

    def uncut(self):
        (self.tmp / 'cut').unlink()

    def go(self):
        (self.state / 'go').touch()

    def check_result(self, tid, env, replies=1):
        """The round is done, its output complete and in order, and nothing is left of it on either side."""
        r = self.run_tool('wait', tid, '--wait', '40', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('codex ok profile=work resumed=no cwd=%s' % (self.tmp / 'remote' / 'repo'), r.stdout)
        d = self.home / 'tasks' / tid
        events = [json.loads(ln) for ln in (d / 'stdout.txt').read_text().splitlines()]
        self.assertEqual([e['type'] for e in events], ['thread.started', 'item.completed', 'item.completed', 'turn.completed'])
        self.assertEqual((d / 'log.txt').read_text().count('a line on stderr'), 1)
        self.assertRegex((d / 'log.txt').read_text(), r'alt-agent-remote [0-9a-f]+: finished: exit code 0')
        self.assertTrue(wait_until(lambda: 'untidy' not in self.meta(tid)))
        self.assertEqual([p.name for p in d.iterdir() if p.name.startswith('remote')], [])
        self.assertTrue(wait_until(lambda: not self.remote_state(tid).exists()))
        self.assertNotIn('reap_pending', self.meta(tid))
        self.assertEqual(len(self.codex_rounds()), replies)

    def test_async_local(self):
        r = self.run_tool('ask', 'x', '--async')
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        tid = self.task_id(r.stdout)
        self.assertIn('It goes on in the background. Get the result: alt-agent wait %s' % tid, r.stdout)
        self.assertNotIn('note:', r.stdout)                       # nothing to say about a connection
        self.assertEqual(self.run_tool('wait', tid).returncode, 0)
        r = self.run_tool('ask', 'y', '--async', '--wait', '20')   # --wait still decides how long this call waits
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.run_tool('ask', 'x', '--async=no').returncode, 2)
        r = self.run_tool('ask', 'x', '--async', '--time-limit', '6h')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('--time-limit is for a round on another machine', r.stderr)
        target = self.proj / 'a.txt'
        target.write_text('x')
        self.assertEqual(self.run_tool('review', '--goal', 'g', str(target), '--async').returncode, 3)

    def test_async_remote_round_trip(self):
        tid, _, env = self.async_round()
        m = self.meta(tid)
        self.assertEqual((m['async'], m['remote']['host'], m['remote']['time_limit']), (True, 'devbox', 0))
        r = self.run_tool('status', tid, env=env)
        self.assertIn('note: the round runs on devbox by itself; its result is kept there for 7 days\n', r.stdout)
        self.go()
        self.check_result(tid, env)
        # per round, like --mode: a resume without it depends on the connection again
        r = self.run_tool('ask', 'two', '--resume', 'as', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('resumed=yes', r.stdout)
        m = self.meta(self.task_id(r.stdout))
        self.assertEqual((m.get('async'), m['remote']), (None, {'host': 'devbox', 'workdir': str(self.tmp / 'remote' / 'repo')}))
        r = self.run_tool('ask', 'three', '--resume', 'as', '--async', '--wait', '30', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('resumed=yes', r.stdout)

    def test_async_returns_once_started(self):
        # the connection can go away as soon as ask returns, however long connecting takes
        env = {**self.remote_profile(), 'FAKE_SSH_CUT': str(self.tmp / 'cut'), 'FAKE_SSH_SLOW': '1.5'}
        ask = ('ask', 'FAKE_HOLD', '--profile', 'rx', '--workdir', 'repo', '--async')
        for args in ((), ('--wait', '0')):
            with self.subTest(args=args):
                r = self.run_tool(*ask, *args, env=env)
                self.cut()
                self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
                self.assertIn('note: the round runs on devbox by itself; its result', r.stdout)
                tid = self.task_id(r.stdout)
                self.assertTrue(self.far(tid).get('started'))
                self.over(tid)
                self.uncut()
                r = self.run_tool('wait', tid, '--wait', '40', env=env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                (self.state / 'go').unlink()
        # it does not wait for ever, and then does not claim that the round goes on by itself
        hold = self.tmp / 'hold'
        r = self.run_tool(*ask, env={**env, 'FAKE_SSH_HOLD': str(hold), 'ALT_AGENT_START_LIMIT': '0.5'})
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        tid = self.task_id(r.stdout)
        self.assertIn('note: the round is not known to have started on devbox yet; until it has, keep this machine on and connected '
                      '(check with alt-agent status %s)\n' % tid, r.stdout)
        self.assertNotIn('by itself', r.stdout)
        hold.touch()
        self.let_go(tid)
        self.assertIn('the round runs on devbox by itself', self.run_tool('status', tid, env=env).stdout)
        self.go()
        self.assertEqual(self.run_tool('wait', tid, '--wait', '40', env=env).returncode, 0)

    def test_async_connects_only_when_asked(self):
        log, d = self.tmp / 'ssh-log', self.home / 'tasks'
        tid, pid, env = self.async_round(FAKE_SSH_LOG=str(log), FAKE_SSH_BANNER='welcome to devbox\n')
        self.let_go(tid)
        calls = lambda: len(log.read_text().splitlines())   # noqa: E731
        n = calls()
        time.sleep(3)
        self.assertRegex(self.run_tool('status', env=env).stdout, r' running .*\(on devbox, as of \d+s ago\)')
        self.run_tool('ask', 'x', env=env)                          # nor does another task, which looks after the records here
        self.assertEqual((calls(), (d / tid / 'stdout.txt').read_bytes()), (n, b''))
        for args, rc in ((('status', tid), 0), (('wait', tid, '--wait', '0'), 3)):   # one look each
            r = self.run_tool(*args, env=env)
            self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
            self.assertIn('the round runs on devbox by itself', r.stdout)
            n += 1
            self.assertEqual(calls(), n)
            self.assertIn(b'progress', (d / tid / 'stdout.txt').read_bytes())
            self.assertFalse(proc_running(self.meta(tid)['pid']))
        self.cut()
        r = self.run_tool('wait', tid, '--wait', '0', env=env)
        self.assertEqual((r.returncode, calls()), (3, n + 1), r.stdout)
        self.assertRegex(r.stdout, r'note: no contact with devbox since \d{4}-\d\d-\d\d \d\d:\d\d \(\d+s\): .+\. Try again later; the round runs')
        self.over(tid)                                             # it ends while it cannot be reached
        self.uncut()
        self.assertEqual(self.meta(tid)['status'], 'running')
        self.check_result(tid, env)

    def test_async_wait_reconnects(self):
        # while wait waits it stays connected, again after the connection was closed, went silent, or its worker was killed
        tid, pid, env = self.async_round()
        self.let_go(tid)
        with self.waiting(tid, env) as p:
            for how in ('', 'freeze'):
                self.cut(how)
                self.assertTrue(wait_until(lambda: self.far(tid).get('lost'), 20))
                self.uncut()
                self.assertTrue(wait_until(lambda: self.connected(tid), 20))
            m = self.meta(tid)
            os.killpg(m['child_pid'], signal.SIGKILL)
            self.assertTrue(wait_until(lambda: self.meta(tid).get('pid') not in (None, m['pid']) and self.connected(tid), 30))
            self.go()
            out = p.communicate(timeout=60)[0]
            self.assertEqual(p.returncode, 0, out)
        self.check_result(tid, env)

    def test_async_wait_gone(self):
        # the connection does not outlast the wait it was made for
        tid, pid, env = self.async_round()
        self.let_go(tid)
        with self.waiting(tid, env) as p:
            t0 = time.time()
            r = self.run_tool('status', tid, env=env)               # another look meanwhile: what is here is fresh
            self.assertIn(' running ', r.stdout)
            self.assertLess(time.time() - t0, 15)
            p.kill()
            p.wait()
            self.assertTrue(wait_until(lambda: not proc_running(self.meta(tid)['pid']), 15))
        self.assertEqual((self.meta(tid)['status'], proc_running(pid)), ('running', True))
        self.go()
        self.check_result(tid, env)

    def interrupted_at(self, point, status):
        """An --async round whose side here ends at a fault point: (task id, env); its status is then as given."""
        tid, pid, env = self.async_round()
        self.without_worker(tid)
        self.over(tid)
        self.run_tool('_run', str(self.home / 'tasks' / tid), env={**env, 'ALT_AGENT_FAULT': point})
        self.assertEqual(self.meta(tid)['status'], status)
        return tid, env

    def test_async_interrupted_before_the_final_state(self):
        tid, env = self.interrupted_at('finish-after-reply', 'running')
        self.assertFalse(self.remote_state(tid).exists())           # what is here is all there is
        d = self.home / 'tasks' / tid                               # nor does that expire
        for name, key in (('meta.json', 'submitted_at'), ('remote.json', 'contact')):
            text = json.loads((d / name).read_text())
            (d / name).write_text(json.dumps({**text, key: text[key] - 30 * 86400}))
        self.run_tool('status', tid, env=env)
        self.check_result(tid, env)
        r = self.run_tool('ask', 'more', '--resume', 'as', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_async_interrupted_after_the_final_state(self):
        tid, env = self.interrupted_at('finish-published', 'done')
        self.assertTrue(self.far(tid))                              # not tidied: the next look does it
        self.run_tool('status', tid, env=env)
        self.check_result(tid, env)
        r = self.run_tool('ask', 'more', '--resume', 'as', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_async_result_not_confirmed(self):
        # the confirmation does not get there: the result is complete here, and is kept there for a while too
        tid, env = self.interrupted_at('follow-settled', 'done')
        self.assertTrue((self.remote_state(tid) / 'rc').exists())
        shutil.rmtree(self.remote_state(tid))
        self.check_result(tid, env)

    def worker(self, tid, patch, call='A.cmd_run([sys.argv[2]])'):
        """Run the worker of a task here (or another call), with the tool (A) patched first."""
        code = ('import importlib.machinery, importlib.util, os, signal, sys, time\n'
                'loader = importlib.machinery.SourceFileLoader("alt_agent_mod", sys.argv[1])\n'
                'A = importlib.util.module_from_spec(importlib.util.spec_from_loader("alt_agent_mod", loader))\n'
                'loader.exec_module(A)\n' + patch + '\n%s\n' % call)
        r = subprocess.run([sys.executable, '-c', code, str(TOOL), str(self.home / 'tasks' / tid)], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def without_worker(self, tid):
        """Leave the record of an --async round as look() does for its next worker: its last record."""
        m = self.let_go(tid)
        (self.home / 'tasks' / tid / 'meta.json').write_text(json.dumps({k: v for k, v in m.items() if k not in ('pid', 'pid_start')}))
        return m

    def test_async_look_ends_with_its_caller(self):
        # also in the middle of something that does not end, before it has all there is
        tid, pid, env = self.async_round()
        self.without_worker(tid)
        d = self.home / 'tasks' / tid
        self.env.update(ALT_AGENT_HEARTBEAT_EVERY='0.5')
        gone = subprocess.Popen(['true'])                           # a pid that did exist: macOS's ps takes no larger ones
        gone.wait()
        (d / 'meta.json').write_text(json.dumps({**self.meta(tid), 'look': {'until': 0, 'by': gone.pid, 'by_start': 'x'}}))
        t0 = time.time()
        self.worker(tid, "A.FOLLOW_SCRIPT = 'echo alt-agent-remote $2 out 1000000; while :; do echo x; sleep 0.1; done'",
                    call='A.follow([sys.argv[2], "--"])')
        self.assertLess(time.time() - t0, 15)
        self.assertTrue((d / 'stdout.txt').read_bytes().startswith(b'x'))
        self.go()

    def test_wait_gives_extra_time_to_its_own_look_only(self):
        mod, clock, worker = load_module(), [1000.0], {}

        def look(tdir, until):
            worker.update(by=os.getpid(), end=until if taken_over else 1e9)
            return True

        def refresh(tdir):
            if clock[0] >= worker.get('end', 1e9):                  # it is over, and somebody else looks at once
                worker.update(by=1, end=1e9)
            return {'status': 'running', 'async': True, 'remote': {'host': 'h'}, 'look': {'by': worker.get('by')}}
        with mock.patch.multiple(mod, look=look, refresh=refresh, now=lambda: clock[0], worker_gone=lambda meta: not worker), \
                mock.patch.object(mod.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s)):
            for taken_over, took in ((True, 10), (False, 10 + mod.LOOK_LIMIT)):
                worker.clear()
                t0 = clock[0]
                mod.wait_for(self.tmp, 10)
                self.assertAlmostEqual(clock[0] - t0, took, delta=1)

    def test_async_new_worker_without_an_identity(self):
        # a passing failure to read its own start time says nothing about the round there: a later worker goes on with it
        tid, pid, env = self.async_round()
        self.without_worker(tid)
        before = {**self.meta(tid), 'submitted_at': time.time() - 600}   # long enough ago for the next worker to come at once
        (self.home / 'tasks' / tid / 'meta.json').write_text(json.dumps(before))
        self.worker(tid, 'A.proc_start = lambda pid: A.UNKNOWN')
        self.assertEqual((self.meta(tid), proc_running(pid)), (before, True))
        self.assertTrue(self.far(tid))
        self.go()
        self.check_result(tid, env)

    def test_async_records_are_on_disk(self):
        # this machine may go down at any time: each record a round there needs is synced, the last one included
        tid, pid, env = self.async_round()
        self.without_worker(tid)
        self.over(tid)
        out = self.worker(tid, 'write = A.write_text\n'
                               'def noted(path, text, sync=False):\n'
                               '    if str(path).endswith("meta.json"): print("untidy" in text, sync)\n'
                               '    write(path, text, sync)\n'
                               'A.write_text = noted')
        self.assertEqual(out.split('\n')[-3:], ['True True', 'False True', ''])
        self.assertNotIn('False\n', out.replace('False True', ''))
        self.check_result(tid, env)

    def test_async_terminated_right_after_the_release(self):
        # SIGTERM comes before the release, and the gate gets to it only after: the release seems to work, but starts nothing
        env = self.remote_profile()
        r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', 'repo', '--label', 'one', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('ask', 'x', '--resume', 'one', '--async', env={**env, 'ALT_AGENT_FAULT': 'after-publish'})
        self.assertEqual(r.returncode, 99)
        [d] = [d for d in self.task_dirs() if self.meta(d.name)['round'] == 2]
        self.worker(d.name, 'write = os.write\n'
                            'def late(fd, data):\n'
                            '    if data != b"1": return write(fd, data)\n'
                            '    gate = A.read_json(A.Path(sys.argv[2]) / "meta.json")["child_pid"]\n'
                            '    os.kill(gate, signal.SIGSTOP)\n'
                            '    os.kill(os.getpid(), signal.SIGTERM)\n'
                            '    try: return write(fd, data)\n'
                            '    finally: os.kill(gate, signal.SIGCONT)\n'
                            'A.os.write = late')
        m = self.meta(d.name)
        self.assertEqual((m['status'], m.get('error'), m.get('not_started'), m.get('reap_pending')),
                         ('failed', 'the worker received a termination signal; the helper was not started', True, None))
        self.assertEqual(len(self.codex_rounds()), 1)

    def test_terminated_just_before_the_release(self):
        # SIGTERM after the helper's gate is recorded and before it is let go: the gate goes first, so nothing starts. A
        # round that is already going on elsewhere is not touched by that; a new one says that it did not start
        tid, pid, env = self.async_round()
        m = self.without_worker(tid)
        r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', 'repo', '--label', 'one', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('ask', 'x', '--resume', 'one', env={**env, 'ALT_AGENT_FAULT': 'after-publish'})
        self.assertEqual(r.returncode, 99)
        [new] = [d.name for d in self.task_dirs() if self.meta(d.name)['round'] == 2]
        for task, old in ((tid, m['child_pid']), (new, 0)):
            self.worker(task, 'write, seen = A.write_json, []\n'
                              'def then_term(path, obj, *a, **k):\n'
                              '    write(path, obj, *a, **k)\n'
                              '    child = obj.get("child_pid")\n'
                              '    if child and child != %d and not seen:\n'
                              '        seen.append(1)\n'
                              '        os.kill(os.getpid(), signal.SIGTERM)\n'
                              '        while A.proc_start(child): time.sleep(0.02)\n'
                              'A.write_json = then_term' % old)
        self.assertEqual((self.meta(tid)['status'], proc_running(pid)), ('running', True))
        m = self.meta(new)
        self.assertEqual((m['status'], m['error'], m.get('not_started'), m.get('reap_pending')),
                         ('failed', 'the worker received a termination signal; the helper was not started', True, None))
        self.go()
        self.run_tool('status', tid, env=env)
        self.check_result(tid, env, replies=2)

    def test_async_log_merge_interrupted(self):
        # a merge of the fetched log into log.txt that was interrupted before it was recorded is done again, not twice
        tid, pid, env = self.async_round()
        d = self.home / 'tasks' / tid
        self.let_go(tid)
        self.run_tool('status', tid, env=env)
        self.assertIn(b'stderr', (d / 'remote.log').read_bytes())
        (d / 'remote.json').write_text(json.dumps({**self.far(tid), 'log_at': (d / 'log.txt').stat().st_size}))
        with open(d / 'log.txt', 'ab') as f:
            f.write((d / 'remote.log').read_bytes())
        self.go()
        self.run_tool('status', tid, env=env)
        self.check_result(tid, env)

    def test_async_time_limit(self):
        # counted from its start, whether or not somebody looks meanwhile
        tid, pid, env = self.async_round(ALT_AGENT_TIME_LIMIT='8')
        self.let_go(tid)
        r = self.run_tool('status', tid, env=env)
        self.assertIn('the round runs on devbox by itself, for at most 8s; ', r.stdout)
        self.assertTrue(proc_running(pid))
        end = time.time() + 40
        while proc_running(pid) and time.time() < end:
            time.sleep(1)
            self.run_tool('status', tid, env=env)
        r = self.run_tool('wait', tid, '--wait', '30', env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('error: the helper on devbox was stopped: it had run for its time limit (8s)', r.stdout)
        self.assertNotIn('reap_pending', self.meta(tid))
        self.assertFalse(proc_running(pid))
        self.assertFalse(self.remote_state(tid).exists())

    def test_async_result_fetched_long_after(self):
        # however long ago the last look was, nothing here gives such a round up: only a look tells how it is
        log = self.tmp / 'ssh-log'
        tid, pid, env = self.async_round(FAKE_SSH_LOG=str(log))
        self.let_go(tid)

        def age(tid, days):
            path, far = self.home / 'tasks' / tid / 'remote.json', self.far(tid)
            path.write_text(json.dumps({**far, 'contact': far['contact'] - days * 86400}))
        age(tid, 30)
        calls = log.read_text()
        self.assertRegex(self.run_tool('status', env=env).stdout, r' running .*\(on devbox, as of 43200m\d\ds ago\)')
        self.assertEqual(log.read_text(), calls)
        self.over(tid)
        self.check_result(tid, env)
        # and it says so when its result is no longer there
        r = self.run_tool('ask', 'x', '--resume', 'as', '--async', env=env)
        tid = self.task_id(r.stdout)
        self.let_go(tid)
        self.over(tid)
        shutil.rmtree(self.remote_state(tid))
        r = self.run_tool('wait', tid, '--wait', '0', env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('there is no trace of it there (a finished result is kept for 7 days)', r.stdout)

    def test_async_look_after_a_failed_process_lookup(self):
        # macOS ps fails now and then: that this side's worker is gone may only be known a moment later
        mod = load_module()
        meta = {'id': 'x', 'status': 'running', 'async': True, 'remote': {'nonce': 'n'}, 'child_pid': 1, 'pid': 2, 'pid_start': 's'}
        looks = []

        def look(tdir, until):
            looks.append(until)
            meta['status'] = 'done'
            return True
        for alive, want in (([None, None, None, False, False], ('done', 1)), ([True, True], ('running', 0))):   # True: another's look
            meta['status'], looks[:] = 'running', []
            with mock.patch.object(mod, 'refresh', lambda tdir: dict(meta)), mock.patch.object(mod, 'look', look), \
                    mock.patch.object(mod, 'proc_alive', side_effect=alive):
                self.assertEqual((mod.wait_for(Path('/x'), 0)['status'], len(looks)), want)

    def test_async_cancel(self):
        tid, pid, env = self.async_round()
        r = self.run_tool('cancel', tid, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(proc_running(pid))
        self.assertFalse(self.remote_state(tid).exists())
        self.assertEqual((self.meta(tid)['status'], self.far(tid)), ('cancelled', {}))
        # without contact it cannot reach the helper, and says when it ends at the latest
        r = self.run_tool('ask', 'FAKE_HOLD', '--profile', 'rx', '--workdir', 'repo', '--async', env=env)
        tid, pid = self.task_id(r.stdout), self.wait_for_codex()
        self.cut()
        r = self.run_tool('cancel', tid, env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('not confirmed that the helper on devbox stopped', r.stdout)
        self.assertIn('; until then it goes on there', r.stdout)
        self.assertTrue(proc_running(pid))
        self.go()                                                  # it may as well finish: then there is nothing to stop
        self.assertTrue(wait_until(lambda: (self.remote_state(tid) / 'rc').exists(), 20))
        self.uncut()
        r = self.run_tool('cancel', tid, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.meta(tid)['status'], 'cancelled')
        self.assertNotIn('reap_pending', self.meta(tid))
        self.assertFalse(self.remote_state(tid).exists())

    def test_async_start_lost_or_refused(self):
        env = {**self.remote_profile(), 'ALT_AGENT_HEARTBEAT_LIMIT': '3'}
        # the connection ended before the round script ran: the round is claimed, so that it never starts, and says so
        ask = ('ask', 'x', '--profile', 'rx', '--workdir', 'repo', '--async', '--wait', '40')
        r = self.run_tool(*ask, env={**env, 'FAKE_SSH_LOSE': 'cannot receive the prompt'})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('error: on devbox: Connection to devbox closed by remote host.; the helper was not started', r.stdout)
        self.assertIn('note: the helper did not receive this round\n', r.stdout)
        tid = self.task_id(r.stdout)
        self.assertNotIn('reap_pending', self.meta(tid))
        self.assertTrue((self.remote_state(tid) / 'claim' / 'stopped').exists())
        # it could not be reached afterwards either: nobody knows whether it runs, so it stays pending until that is settled
        log = self.tmp / 'ssh-log'
        env['FAKE_SSH_CUT'] = str(self.tmp / 'cut')
        r = self.run_tool(*ask[:-1], '0', env={**env, 'FAKE_SSH_LOSE': 'cannot receive the prompt', 'FAKE_SSH_LOSE_CUT': '1',
                                               'FAKE_SSH_LOG': str(log)})
        tid = self.task_id(r.stdout)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)     # known while ask waits for the start, even with --wait 0
        self.assertIn('error: cannot reach devbox over ssh', r.stdout)
        self.assertTrue(self.meta(tid).get('reap_pending'))
        self.uncut()
        self.assertEqual(self.run_tool('cancel', tid, env=env).returncode, 0)
        self.assertNotIn('reap_pending', self.meta(tid))
        # the round script refuses: the file went between the checks and the start
        r = self.run_tool('ask', 'one', '--profile', 'rx', '--workdir', 'repo', '--label', 'q', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('ask', 'two', '--resume', 'q', '--async', env={**env, 'ALT_AGENT_FAULT': 'after-publish'})
        self.assertEqual(r.returncode, 99)
        [tid] = [d.name for d in self.task_dirs() if self.meta(d.name)['round'] == 2]
        (self.tmp / 'codexhome' / 'work.config.toml').unlink()
        self.run_tool('_run', str(self.home / 'tasks' / tid), env=env)
        m = self.meta(tid)
        self.assertEqual((m['status'], m.get('not_started'), m.get('reap_pending')), ('failed', True, None))
        self.assertIn('on devbox: the codex profile file', m['error'])
        self.assertFalse(self.remote_state(tid).exists())

    def test_async_not_allowed(self):
        env = self.remote_profile(transport='async = false\n')
        self.assertIn('ask only; no --async)', self.run_tool('status', env=env).stdout)
        r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', 'repo', '--async', env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('transport dev allows no --async rounds', r.stderr)
        r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', 'repo', '--label', 'k', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('ask', 'x', '--resume', 'k', '--async', env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        r = self.run_tool('ask', 'FAKE_SLEEP=3', '--resume', 'k', '--wait', '0', env=env)
        self.assertIn('note: the round stops if the connection to devbox is lost\n', r.stdout)
        self.assertEqual(self.run_tool('wait', self.task_id(r.stdout), '--wait', '30', env=env).returncode, 0)
        for line, why in (('time_limit = "30s"', 'time_limit must be at least 1m'), ('time_limit = "x"', 'not a valid duration'),
                          ('async = "no"', 'async must be true or false'), ('offline_limit = "2h"', 'is no longer supported')):
            self.remote_profile(transport=line + '\n')
            self.assertIn(why, self.run_tool('status', env=env).stderr)
        self.remote_profile(transport='time_limit = "30m"\n')        # no part of where a conversation lives
        r = self.run_tool('ask', 'x', '--resume', 'k', '--async', '--wait', '30', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.meta(self.task_id(r.stdout))['remote']['time_limit'], 1800)

    def test_async_limit_for_one_round(self):
        env = self.remote_profile(transport='time_limit = "30m"\n')
        new = ('ask', 'x', '--profile', 'rx', '--workdir', 'repo')
        for args, why in (((*new, '--time-limit', '6h'), 'applies only to a round submitted with --async'),
                          ((*new, '--async', '--time-limit', '30s'), 'must be at least 1m'),
                          ((*new, '--async', '--time-limit', 'long'), "--time-limit is not a valid duration: 'long'")):
            r = self.run_tool(*args, env=env)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(why, r.stderr)
        self.assertEqual(self.task_dirs(), [])
        self.assertIn('ask only; --async: at most 30m)', self.run_tool('status', env=env).stdout)
        # it may be above the transport's limit or below it, or lift it, and the next round is back at the transport's
        tid, pid, held = self.async_round('--time-limit', '6h', transport='time_limit = "30m"\n')
        self.assertEqual(self.meta(tid)['remote']['time_limit'], 6 * 3600)
        self.assertIn('by itself, for at most 6h; ', self.run_tool('status', tid, env=held).stdout)
        m = self.let_go(tid)                                    # one of 0.6.0: its limit was one of time without contact
        (self.home / 'tasks' / tid / 'meta.json').write_text(json.dumps({**m, 'remote': {**{k: v for k, v in m['remote'].items() if k != 'time_limit'}, 'limit': 7200}}))
        self.assertIn('by itself; ', self.run_tool('status', tid, env=held).stdout)
        self.go()
        self.check_result(tid, held)
        for args, limit in ((('--time-limit=0',), 0), ((), 1800)):
            r = self.run_tool('ask', 'x', '--resume', 'as', '--async', '--wait', '30', *args, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.meta(self.task_id(r.stdout))['remote']['time_limit'], limit)

    def test_async_doctor(self):
        env = self.remote_profile()
        r = self.run_tool('doctor', '--profile', 'rx', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('✓ --async rounds go on there without a connection', r.stdout)
        r = self.run_tool('doctor', '--profile', 'rx', env={**env, 'FAKE_SSH_KILLS': '1'})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('✗ --async rounds would not work there: processes there end with the connection that started them', r.stdout)
        self.remote_profile(transport='async = false\n')               # not offered: not checked
        self.assertNotIn('--async', self.run_tool('doctor', '--profile', 'rx', env=env).stdout)

    def test_async_where_sessions_end_with_the_connection(self):
        # such a round is reported as what it is, while one that depends on the connection works
        env = self.remote_profile()
        ask = ('ask', 'x', '--profile', 'rx', '--workdir', 'repo', '--wait', '40')
        r = self.run_tool(*ask, env={**env, 'FAKE_SSH_KILLS': '1'})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('ask', 'FAKE_HOLD', *ask[2:], '--async', env={**env, 'FAKE_SSH_KILLS': '1'})
        tid = self.task_id(r.stdout)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('the round on devbox ended without a result: its script there ended early', r.stdout)
        self.assertNotIn('reap_pending', self.meta(tid))

    def follow_script(self, sh, args, env, confirm=True):
        """Run FOLLOW_SCRIPT under sh and take in what it sends: ({'out': bytes, 'log': bytes}, the last word)."""
        p = subprocess.Popen([*sh, '-c', load_module().FOLLOW_SCRIPT, 'x', *map(str, args)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, env=env)
        timer = threading.Timer(30, p.kill)
        timer.start()
        got, last = {'out': b'', 'log': b''}, None
        try:
            for line in p.stdout:
                _, nonce, kind, *arg = line.decode().split(None, 3)
                self.assertEqual(nonce, 'n0nce')
                if kind in got:
                    got[kind] += p.stdout.read(int(arg[0]))
                elif kind not in ('beat', 'now'):
                    last = ' '.join([kind, *arg]).strip()
                    if kind == 'end' and confirm:
                        p.stdin.write(b'\ngot\n')
                        p.stdin.flush()
                    elif kind == 'end':
                        p.stdin.close()
            p.wait()
        finally:
            timer.cancel()
            p.kill()
            p.wait()
            for f in (p.stdin, p.stdout, p.stderr):
                with contextlib.suppress(OSError):
                    f.close()
        return got, last

    def sleeps(self, pg, seconds):
        """The sleep processes of a process group that sleep for that long."""
        out = subprocess.run(['ps', '-Ao', 'pid=,pgid=,args='], capture_output=True, text=True).stdout
        rows = [ln.split(None, 2) for ln in out.splitlines()]
        return [int(r[0]) for r in rows if len(r) == 3 and int(r[1]) == pg and r[2].endswith('sleep %d' % seconds)]

    def test_async_scripts_in_each_shell(self):
        rhome = self.tmp / 'rhome'
        rhome.mkdir()
        env = {**self.env, 'HOME': str(rhome)}
        base, count = rhome / '.alt-agent-remote', 0
        mod = load_module()
        data = bytes(range(256)) * 300 + b'\nend without a newline'
        (self.tmp / 'blob').write_bytes(data)
        for shell, sh in self.shells():
            def start(beat, *helper):
                nonlocal count
                count += 1
                tid = '20260104-ask-%06x' % count
                p, result = self.round_script(sh, [tid, 'n0nce', '5', str(beat), str(self.tmp), '', 'async', *helper], env, b'hello',
                                              close_stdin=True)
                return tid, base / tid, p, result

            with self.subTest(shell=shell, case='whole'):
                tid, d, p, result = start(60, 'sh', '-c', 'cat; cat "$1"; echo oops >&2; exit 7', 'x', str(self.tmp / 'blob'))
                rc, out, err = result()
                self.assertEqual((rc, out), (7, b''), err)          # nothing over the connection but that it started
                self.assertEqual(re.sub(rb'\d+', b'N', err), b'alt-agent-remote nNnce: started: process group N\n')
                self.assertFalse((d / 'prompt').exists())
                want = b'hello' + data
                got, last = self.follow_script(sh, [tid, 'n0nce', 0, 0, 1], env, confirm=False)
                self.assertEqual((got['out'] == want, last), (True, 'end 7'))
                self.assertRegex(got['log'], rb'(?s)oops.*finished: exit code 7')
                self.assertTrue(d.exists())                         # not confirmed: it can be fetched again, from any byte
                got, last = self.follow_script(sh, [tid, 'n0nce', 70000, len(got['log']), 1], env)
                self.assertEqual((got['out'] == want[70000:], got['log'], last), (True, b'', 'end 7'))
                self.assertFalse(d.exists())
            with self.subTest(shell=shell, case='never started'):
                self.assertEqual(self.follow_script(sh, ['20260104-ask-ffff%02x' % count, 'n0nce', 0, 0, 1], env)[1], 'none')
            with self.subTest(shell=shell, case='removed while it is looked at'):
                # the round script refuses and removes its directory after a look found it claimed, and before its group is read
                tid = '20260104-ask-eeee%02x' % count
                (base / tid / 'claim').mkdir(parents=True)
                remover = threading.Timer(1.5, lambda: shutil.rmtree(base / tid))
                remover.start()
                self.assertEqual(self.follow_script(sh, [tid, 'n0nce', 0, 0, 1], env)[1], 'none')
                (base / tid / 'claim' / 'stopped').unlink()          # and one that stays unreadable is said to be
                self.assertRegex(self.follow_script(sh, [tid, 'n0nce', 0, 0, 1], env)[1], 'gone .*/group is unreadable')
            with self.subTest(shell=shell, case='silent'):
                tid, d, p, result = start(2, 'sh', '-c', 'echo hi; trap "" TERM; sleep 60')
                if shell != 'busybox':                              # its sleep is a shell that nobody takes for one
                    self.assertTrue(wait_until(lambda: self.sleeps(p.pid, 1), 10))
                for _ in range(5):                                  # by the helper, say, again and again: the limit holds all the same
                    for pid in self.sleeps(p.pid, 1):
                        with contextlib.suppress(OSError):
                            os.kill(pid, signal.SIGTERM)
                    time.sleep(0.1)
                result()
                self.assertEqual(self.follow_script(sh, [tid, 'n0nce', 0, 0, 1], env), ({'out': b'hi\n', 'log': mock.ANY}, 'gone late'))
            with self.subTest(shell=shell, case='killed'):
                tid, d, p, result = start(60, 'sleep', '60')
                self.assertTrue(wait_until(lambda: (d / 'log').exists() and b'started' in (d / 'log').read_bytes(), 10))
                os.killpg(p.pid, signal.SIGKILL)
                result()
                self.assertIn('gone its script there ended early', self.follow_script(sh, [tid, 'n0nce', 0, 0, 1], env)[1])
            with self.subTest(shell=shell, case='stop after the end'):
                tid, d, p, result = start(60, 'true')
                result()
                r = subprocess.run([*sh, '-c', mod.STOP_SCRIPT, 'x', tid], capture_output=True, text=True, env=env, timeout=60)
                self.assertEqual((r.stdout.strip(), d.exists()), ('alt-agent-remote: stopped', False))
            with self.subTest(shell=shell, case='week old'):
                old, d, p, result = start(60, 'true')
                result()
                os.utime(d / 'rc', (time.time() - 9 * 86400,) * 2)
                start(60, 'true')[3]()
                self.assertTrue(d.exists())                         # there was contact since: perhaps it is being fetched
                os.utime(d / 'beat', (time.time() - 9 * 86400,) * 2)
                start(60, 'true')[3]()
                self.assertFalse(d.exists())

    def test_remote_helper_that_ends_at_once(self):
        # the TERM that ends the watchers may come right after they are forked, before the shell there has reset its traps
        # in them: it must not be lost, or the round would go on after its helper. Here it comes as early as it can, once
        script = load_module().RUN_SCRIPT
        at = script.index('if [ "$how" = async ]; then\n  "$b"')
        script = script[:at] + 'trap "" TERM; kill -TERM "-$pg"; wait; exit 0\n' + script[at:]
        env, ids = {**self.env, 'HOME': str(self.tmp)}, iter(range(1000))
        for shell, sh in self.shells():
            with self.subTest(shell=shell):
                ps = [subprocess.Popen([*sh, '-c', script, 'x', '20260104-ask-%06x' % next(ids), 'n0nce', '2', '600', str(self.tmp),
                                        '', how, 'true'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, start_new_session=True, env=env) for how in ('async', '') * 6]
                try:
                    for p in ps:
                        p.stdin.write(b'hi')
                        p.stdin.flush()                             # and stays open, as the relay keeps it
                    self.assertTrue(wait_until(lambda: all(p.poll() is not None for p in ps), 40))
                    self.assertEqual([(p.returncode, p.stderr.read()) for p in ps], [(0, b'')] * 12)
                finally:
                    for p in ps:
                        if p.poll() is None:
                            os.killpg(p.pid, signal.SIGKILL)
                            p.wait()
                        p.stdin.close()
                        p.stderr.close()

    def test_remote_marks_and_retries(self):
        env = self.remote_profile()
        # the helper's own output that looks like the round script's does not count: an ordinary failure
        r = self.run_tool('ask', 'FAKE_SPOOF', '--profile', 'rx', '--workdir', 'repo', '--label', 'sp', env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        tid = self.task_id(r.stdout)
        self.assertNotIn('not_started', self.meta(tid))
        self.assertIn('note: the helper may have acted on part of this round\n', r.stdout)
        # status retries an unconfirmed stop at most once a minute; cancel always does
        r = self.run_tool('ask', 'FAKE_SLEEP=60', '--profile', 'rx', '--workdir', 'repo', '--wait', '0', env=env)
        tid, pid = self.task_id(r.stdout), self.wait_for_codex()
        self.run_tool('cancel', tid, env={**env, 'FAKE_SSH_DOWN': '1'})
        log = self.tmp / 'ssh-log'
        self.run_tool('status', tid, env={**env, 'FAKE_SSH_LOG': str(log)})
        self.assertFalse(log.exists())                          # within the minute: no new attempt
        self.assertTrue(self.meta(tid).get('reap_pending'))
        r = self.run_tool('cancel', tid, env={**env, 'FAKE_SSH_LOG': str(log)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(log.exists())
        self.assertNotIn('reap_pending', self.meta(tid))

    def test_remote_doctor_non_posix_login_shell(self):
        env = {**self.remote_profile(), 'FAKE_SSH_LOGIN_SHELL': shutil.which('false')}
        r = self.run_tool('doctor', '--profile', 'rx', env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('ran no checks (exit code 1; is the login shell there a POSIX shell?)', r.stdout)

    def test_remote_workdir_paths(self):
        mod = load_module()
        prof = {'name': 'rx', 'transport': {'name': 'dev', 'host': 'devbox', 'workdir_root': None}}
        self.assertEqual(mod.remote_workdir(prof, '~'), '~')
        self.assertEqual(mod.remote_workdir(prof, '~/a/../b'), '~/b')
        self.assertEqual(mod.remote_workdir(prof, '/srv//code/./x'), '/srv/code/x')
        self.assertEqual(mod.remote_workdir(prof, '~///a'), '~/a')
        for bad in ('~/..', '~/../etc', 'rel', ''):
            with self.subTest(bad=bad), self.assertRaises(mod.Refuse):
                mod.remote_workdir(prof, bad)
        prof['transport']['workdir_root'] = '~/code'
        self.assertEqual(mod.remote_workdir(prof, 'svc'), '~/code/svc')
        with self.assertRaises(mod.Refuse):
            mod.remote_workdir(prof, '~/other')
        env = self.remote_profile()
        (self.tmp / 'rhome' / 'proj').mkdir()
        r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', '~/proj', env=env)   # no workdir_root here
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('outside the transport dev workdir_root', r.stderr)
        self.write_config((self.home / 'config.toml').read_text().replace('workdir_root = "%s"\n' % (self.tmp / 'remote'), ''))
        r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', '~/proj', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('cwd=%s' % (self.tmp / 'rhome' / 'proj'), r.stdout)

    def test_remote_checks_before_and_at_start(self):
        env = self.remote_profile()
        r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', 'repo', env={**env, 'FAKE_SSH_DOWN': '1'})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('cannot reach devbox over ssh (transport dev): ssh: connect to host devbox port 22: Connection refused', r.stderr)
        self.assertEqual(self.task_dirs(), [])
        (self.tmp / 'codexhome' / 'work.config.toml').unlink()
        r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', 'repo', env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('work.config.toml is missing or unreadable there', r.stderr)
        # the round script checks again just before it starts codex
        (self.tmp / 'codexhome' / 'work.config.toml').write_text('')
        self.run_tool('ask', 'one', '--profile', 'rx', '--workdir', 'repo', '--label', 'rr', env=env)
        r = self.run_tool('ask', 'two', '--resume', 'rr', env={**env, 'ALT_AGENT_FAULT': 'after-publish'})
        self.assertEqual(r.returncode, 99)
        [tid] = [d.name for d in self.task_dirs() if self.meta(d.name)['round'] == 2]
        (self.tmp / 'codexhome' / 'work.config.toml').unlink()
        self.run_tool('_run', str(self.home / 'tasks' / tid), env=env)
        m = self.meta(tid)
        self.assertEqual(m['status'], 'failed')
        self.assertIn('on devbox: the codex profile file', m['error'])
        self.assertIn('the helper was not started', m['error'])
        self.assertTrue(m.get('not_started'))
        self.assertNotIn('reap_pending', m)
        self.assertIn('note: the helper did not receive this round\n', self.run_tool('wait', tid, env=env).stdout)
        (self.tmp / 'codexhome' / 'work.config.toml').write_text('')
        r = self.run_tool('ask', 'three', '--resume', 'rr', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('round 2 failed before alt-agent tried to launch you', (self.home / 'tasks' / self.task_id(r.stdout) / 'input.md').read_text())
        self.assertEqual(len(self.codex_rounds()), 2)              # rounds 1 and 3: round 2 never started codex
        self.assertFalse(self.remote_state(tid).exists())

    def test_remote_profile_changes(self):
        env = self.remote_profile()
        self.run_tool('ask', 'one', '--profile', 'rx', '--workdir', 'repo', '--label', 'rr', env=env)
        self.write_config((self.home / 'config.toml').read_text().replace('host = "devbox"', 'host = "otherbox"'))
        r = self.run_tool('ask', 'two', '--resume', 'rr', env=env)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("the transport of profile 'rx' changed", r.stderr)
        # renaming the transport (same host) is no change
        text = (self.home / 'config.toml').read_text().replace('host = "otherbox"', 'host = "devbox"')
        self.write_config(text.replace('[transports.dev]', '[transports.box]').replace('transport = "dev"', 'transport = "box"'))
        r = self.run_tool('ask', 'two', '--resume', 'rr', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_remote_config_validated(self):
        base = config(extra='\n[transports.dev]\ntype = "ssh"\nhost = "devbox"\n\n[profiles.rx]\nexecutor = "codex"\ntransport = "dev"\n')
        for old, new, why in (('type = "ssh"', 'type = "mosh"', 'transports.dev.type must be "ssh"'),
                              ('host = "devbox"', 'host = "-oProxyCommand=x"', 'transports.dev.host must be a host name'),
                              ('host = "devbox"', 'host = "devbox"\nport = 22', "transports.dev has unknown field 'port'"),
                              ('host = "devbox"', 'host = "devbox"\nworkdir_root = "code"', 'workdir_root must be an absolute path'),
                              ('transport = "dev"', 'transport = "nope"', "refers to a nonexistent transport 'nope'"),
                              ('transport = "dev"', 'transport = "dev"\nfiles = "none"', 'profiles.rx.files does not apply with a transport'),
                              ('executor = "codex"\ntransport', 'executor = "agy"\nmodes = ["plan", "edit"]\ntransport',
                               'profiles.rx: modes: with a transport, agy profiles support plan and danger only (not edit)'),
                              ('executor = "codex"\ntransport', 'executor = "agy"\nargs = ["--settings", "{}"]\ntransport',
                               'profiles.rx: args: --settings cannot be used with a transport'),
                              ('host = "devbox"', 'host = "devbox"\nssh_options = ["-tt"]', 'must not ask for a terminal'),
                              ('host = "devbox"', 'host = "devbox"\nssh_options = ["-o", "RequestTTY=force"]', 'must not ask for a terminal'),
                              ('host = "devbox"', 'host = "devbox"\nworkdir_root = "~/../x"', 'workdir_root must be an absolute path'),
                              ('host = "devbox"', 'host = "devbox"\nssh_options = ["-4t"]', 'must not ask for a terminal'),
                              ('host = "devbox"', 'host = "devbox"\nssh_options = ["-o", "RequestTTY yes"]', 'must not ask for a terminal'),
                              ('[transports.dev]', '[transports.""]', 'transport names must not be empty')):
            self.write_config(base.replace(old, new))
            r = self.run_tool('status')
            self.assertEqual(r.returncode, 2, new)
            self.assertIn(why, r.stderr)
        for options in ('["-o", "RequestTTY = no"]', '["-i", "/tmp/test-key", "-l", "test-user", "-oPort=22"]'):   # no terminal asked
            self.write_config(base.replace('host = "devbox"', 'host = "devbox"\nssh_options = %s' % options))
            self.assertEqual(self.run_tool('status').returncode, 0, options)
        self.write_config(base.replace('[profiles.hidden]\n', '[profiles.hidden]\ntransport = "dev"\n'))
        self.assertIn('profiles.hidden.transport is not used by command profiles', self.run_tool('status').stderr)

    def test_remote_doctor(self):
        env = self.remote_profile()
        r = self.run_tool('doctor', '--profile', 'rx', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = r.stdout.split('profile rx')[1]
        for want in ('✓ ssh to devbox (transport dev)', '✓ executable %s there' % FAKE_CODEX, '✓ version codex-cli 9.9.9',
                     '✓ codex --profile work exec options complete', '✓ codex --profile work exec resume options complete',
                     '✓ codex profile work', "✓ the session's own process group", '✓ directory %s' % (self.tmp / 'remote')):
            self.assertIn(want, out)
        self.assertNotIn('✗', out)
        r = self.run_tool('doctor', '--profile', 'rx', env={**env, 'FAKE_SSH_DOWN': '1'})
        self.assertIn('✗ cannot reach devbox over ssh (transport dev)', r.stdout)

    def test_remote_claude_round_trip(self):
        env = self.remote_profile()
        fake = self.fake_claude()
        text = (self.home / 'config.toml').read_text()
        self.write_config(text.replace('executor = "codex"\ntransport = "dev"\ncommand = "%s"\ncodex_profile = "work"\n' % FAKE_CODEX,
                                       'executor = "claude"\ntransport = "dev"\ncommand = "%s"\n' % fake))
        r = self.run_tool('ask', 'one', '--profile', 'rx', '--workdir', 'repo', '--label', 'rc', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sid = self.meta(self.task_id(r.stdout))['session_id']
        self.assertIn('claude ok %s' % sid, r.stdout)
        r = self.run_tool('ask', 'two', '--resume', 'rc', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('claude ok %s' % sid, r.stdout)
        self.assertIn('-r %s' % sid, (self.state / 'claude-args').read_text())

    def remote_agy(self, args='["--effort", "high"]'):
        env = self.remote_profile()
        text = (self.home / 'config.toml').read_text()
        self.write_config(text.replace('executor = "codex"\ntransport = "dev"\ncommand = "%s"\ncodex_profile = "work"\n' % FAKE_CODEX,
                                       'executor = "agy"\ntransport = "dev"\ncommand = "%s"\nargs = %s\n' % (FAKE_AGY, args)))
        return env

    def test_remote_agy_round_trip(self):
        env, repo = self.remote_agy(), self.tmp / 'remote' / 'repo'
        self.assertIn('  rx    modes: plan, danger; resume; runs on devbox', self.run_tool('status', env=env).stdout)
        r = self.run_tool('ask', '第一个问题', '--profile', 'rx', '--workdir', 'repo', '--label', 'ra', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tid = self.task_id(r.stdout)
        self.assertIn('cwd=%s\n' % repo, r.stdout)
        self.assertIn('第一个问题', r.stdout)                       # the message arrived whole
        self.assertIn('your commands run in a sandbox', r.stdout)
        self.assertEqual(json.loads((self.state / 'agy-probe').read_text())['cwd'], str(repo))   # asked there
        a = self.agy_round(tid)
        self.assertEqual((a[a.index('--effort') + 1], a[-2:]), ('high', ['-p', '']))
        s = json.loads(a[a.index('--settings') + 1])               # with the command: no file to bring there
        self.assertEqual((s['toolPermission'], s['permissions']), ('proceed-in-sandbox', {'deny': ['write_file(*)', 'edit_file(*)']}))
        for name in ('input.jsonl', 'agy-settings.json'):
            self.assertFalse((self.home / 'tasks' / tid / name).exists())
        self.assertFalse(self.remote_state(tid).exists())
        r = self.run_tool('ask', 'two', '--resume', 'ra', '--mode', 'danger', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('turn=2 conversation=%s' % self.meta(tid)['session_id'], r.stdout)
        a = self.agy_round(self.task_id(r.stdout))
        self.assertIn('--dangerously-skip-permissions', a)
        self.assertEqual(json.loads(a[a.index('--settings') + 1])['toolPermission'], 'always-proceed')
        for mode in ('edit', 'auto'):
            r = self.run_tool('ask', 'x', '--resume', 'ra', '--mode', mode, env=env)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn('does not support --mode %s (supported: plan, danger)' % mode, r.stderr)

    def test_remote_agy_without_sandbox_and_failures(self):
        env = self.remote_agy()
        for extra in ({'FAKE_AGY_NO_SANDBOX': '1'}, {'FAKE_AGY_PROBE_FAIL': '1'}):   # unknown counts as none
            r = self.run_tool('ask', 'x', '--profile', 'rx', '--workdir', 'repo', env={**env, **extra})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('you cannot run commands on this machine', r.stdout)
            self.assertEqual(self.agy_round(self.task_id(r.stdout), 'settings')['permissions'],
                             {'deny': ['command(*)', 'write_file(*)', 'edit_file(*)']})
        r = self.run_tool('ask', 'AGY_DENIED', '--profile', 'rx', '--workdir', 'repo', env=env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('needed an approval that a headless agy run cannot get', r.stdout)
        self.assertNotIn('alt-agent-remote', r.stdout)

    def test_remote_agy_doctor(self):
        env = self.remote_agy('["--gemini_dir", "/srv/g"]')
        r = self.run_tool('doctor', '--profile', 'rx', env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for want in ('✓ executable %s there' % FAKE_AGY, '✓ version 9.1.0', '✓ agy options complete', '✓ signed in',
                     '✓ terminal sandbox available\n'):
            self.assertIn(want, r.stdout)
        probe = json.loads((self.state / 'agy-probe').read_text())
        self.assertEqual((probe['args'][:2], probe['cwd']), (['--gemini_dir', '/srv/g'], str(self.tmp / 'rhome')))
        r = self.run_tool('doctor', '--profile', 'rx', env={**env, 'FAKE_AGY_NO_SANDBOX': '1'})
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn('terminal sandbox unavailable there (no sandbox in this test): plan rounds run no commands', r.stdout)
        r = self.run_tool('doctor', '--profile', 'rx', env={**env, 'FAKE_AGY_SIGNED_OUT': '1'})
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('✗ not signed in: Error: Please sign in', r.stdout)
        r = self.run_tool('doctor', '--profile', 'rx', '--live', env=env)   # fake-agy does not recall: both rounds ran
        self.assertRegex(r.stdout, r'✗ rx \(mode plan\): first round \S+; resume \S+, but its reply does not name the code word')
        text = (self.home / 'config.toml').read_text()                     # only what is wrong is reported
        self.write_config(text.replace('workdir_root = "%s"' % (self.tmp / 'remote'), 'workdir_root = "/nonexistent"'))
        r = self.run_tool('doctor', '--profile', 'rx', env=env)
        self.assertEqual(re.findall(r'✗ (.*)', r.stdout), ['directory /nonexistent does not exist there'], r.stdout)
        self.assertIn('✓ signed in', r.stdout)

    def test_terminated_before_the_helper_is_released(self):
        # SIGTERM while the round's files are written, when the worker has no child to pass it on to yet
        env = self.remote_agy()
        self.run_tool('ask', 'one', '--profile', 'rx', '--workdir', 'repo', '--label', 'rt', env=env)
        r = self.run_tool('ask', 'two', '--resume', 'rt', env={**env, 'ALT_AGENT_FAULT': 'after-publish'})
        self.assertEqual(r.returncode, 99)
        [tid] = [d.name for d in self.task_dirs() if self.meta(d.name)['round'] == 2]
        driver = ('import importlib.machinery, importlib.util, os, signal, sys\n'
                  'loader = importlib.machinery.SourceFileLoader("alt_agent_mod", sys.argv[1])\n'
                  'A = importlib.util.module_from_spec(importlib.util.spec_from_loader("alt_agent_mod", loader))\n'
                  'loader.exec_module(A)\n'
                  'prepare = A.AgyAdapter.prepare\n'
                  'A.AgyAdapter.prepare = lambda *a: (os.kill(os.getpid(), signal.SIGTERM), prepare(*a))[1]\n'
                  'A.cmd_run(sys.argv[2:])\n')
        subprocess.run([sys.executable, '-c', driver, str(TOOL), str(self.home / 'tasks' / tid)], env=self.env, check=True, timeout=60)
        m = self.meta(tid)
        self.assertEqual((m['status'], m['error']), ('failed', 'the worker received a termination signal; the helper was not started'))
        self.assertNotIn('child_pid', m)
        self.assertNotIn('reap_pending', m)
        self.assertEqual(len(list(self.state.glob('agy-args-*'))), 1)      # only round 1 reached agy

    def test_local_workdir_option(self):
        other = self.tmp / 'other'
        other.mkdir()
        r = self.run_tool('ask', 'x', '--workdir', str(other))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('cwd=%s' % other, r.stdout)
        self.assertEqual(self.meta(self.task_id(r.stdout))['workdir'], str(other))
        r = self.run_tool('ask', 'x', '--workdir', str(self.tmp / 'nope'))
        self.assertEqual(r.returncode, 2)
        self.assertIn('is not a directory', r.stderr)
        r = self.run_tool('ask', 'x', '--workdir', '')
        self.assertEqual(r.returncode, 2)
        self.assertIn('--workdir is empty', r.stderr)

    def test_agy_resume_refused_before_its_probe(self):
        # a resume that will be refused (changed profile, or a mode the profile does not allow) does not first run
        # agy's sandbox probe with the profile as it is now
        extra = '\n[profiles.gem]\nexecutor = "agy"\ncommand = "%s"\nmodel = "gemini-x"\nmodes = ["plan"]\nargs = %s\n'
        selectable = ('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "gem"]')
        self.write_config(config(extra=extra % (FAKE_AGY, '[]')).replace(*selectable))
        r = self.run_tool('ask', 'one', '--label', 'g', profile='gem')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        probe = self.state / 'agy-probe'
        self.assertTrue(probe.exists())
        probe.unlink()
        r = self.run_tool('ask', 'two', '--resume', 'g', '--mode', 'edit')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("profile 'gem' does not support --mode edit (supported: plan)", r.stderr)
        self.write_config(config(extra=extra % (FAKE_AGY, '["--effort", "low"]')).replace(*selectable))
        r = self.run_tool('ask', 'two', '--resume', 'g')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("the args of profile 'gem' changed", r.stderr)
        self.assertFalse(probe.exists())
        self.write_config(config(extra=extra % (FAKE_AGY, '[]')).replace(*selectable))
        r = self.run_tool('ask', 'two', '--resume', 'g')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(probe.exists())                # the probe runs once the resume can go ahead

    def test_doctor_live_least_permissive_allowed_mode(self):
        fake = self.fake_claude()
        self.write_config(self.claude_config('command = "%s"\nmodes = ["auto", "edit"]\n' % fake))
        r = self.run_tool('doctor', '--live', '--wait', '30', '--profile', 'cl')
        self.assertIn('cl (mode edit): first round', r.stdout)
        args = (self.state / 'claude-args').read_text()
        self.assertIn('--permission-mode acceptEdits', args)
        self.assertNotIn('--permission-mode plan', args)

    def test_cross_project_resume_uses_original_cwd(self):
        r = self.run_tool('ask', 'first')
        tid = self.task_id(r.stdout)
        other = self.tmp / 'other'
        other.mkdir()
        r = self.run_tool('ask', 'second', '--resume', tid, cwd=other)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('cwd=%s' % self.proj, r.stdout)
        meta = self.meta(self.task_id(r.stdout))
        self.assertEqual(meta['workdir'], str(self.proj))

    def test_cross_dir_resume_scope_and_paths(self):
        # without a host session id: the new round belongs to the caller's directory scope, but runs in the
        # conversation's working directory; relative paths on the command line are the caller's
        nohost = {'CLAUDE_CODE_SESSION_ID': None, 'CLAUDECODE': None}
        a, b = self.tmp / 'A', self.tmp / 'B'
        a.mkdir(), b.mkdir()
        (b / 'ctx.md').write_text('FROM-B')
        r = self.run_tool('ask', 'first', '--label', 'x', cwd=a, env=nohost)
        t1 = self.task_id(r.stdout)
        r = self.run_tool('ask', 'second', '--resume', t1, '--context', 'ctx.md', '--label', 'y', cwd=b, env=nohost)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('cwd=%s' % a, r.stdout)                       # runs where the conversation started
        self.assertIn('FROM-B', r.stdout)                            # the attachment resolved from the caller's cwd
        t2 = self.task_id(r.stdout)
        self.assertNotEqual(self.meta(t1)['scope'], self.meta(t2)['scope'])
        self.assertEqual(self.meta(t2)['workdir'], str(a))
        r = self.run_tool('status', cwd=b, env=nohost)
        self.assertIn(t2, r.stdout)
        self.assertNotIn(t1, r.stdout)
        self.assertIn('workdir: %s' % a, r.stdout)                   # the round runs elsewhere: shown on its line
        r = self.run_tool('wait', 'y', cwd=b, env=nohost)            # the label resolves in B's scope
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('wait', 'x', cwd=b, env=nohost)
        self.assertEqual(r.returncode, 2)                            # A's label is not visible from B

    def test_resume_refused_past_retention_or_damaged_record(self):
        r = self.run_tool('ask', 'first', '--label', 'o')
        t1 = self.task_id(r.stdout)
        [conv] = list((self.home / 'conversations').glob('*.json'))
        conv.write_text(json.dumps({'rounds': 2}))                   # damaged: no last task
        r = self.run_tool('ask', 'again', '--resume', 'o')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('damaged', r.stderr)
        d = next(d for d in self.task_dirs() if d.name == t1)
        meta = json.loads((d / 'meta.json').read_text())
        meta['submitted_at'] = meta['ended_at'] = time.time() - 40 * 86400
        (d / 'meta.json').write_text(json.dumps(meta))
        conv.unlink()                                                 # as cleanup would remove it
        r = self.run_tool('ask', 'again', '--resume', t1)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('past the retention period', r.stderr)
        self.assertEqual(list((self.home / 'conversations').glob('*.json')), [])   # not recreated from round 1

    def test_resume_refused_when_workdir_gone(self):
        gone = self.tmp / 'gone'
        gone.mkdir()
        r = self.run_tool('ask', 'first', '--label', 'g', cwd=gone)
        shutil.rmtree(gone)
        [conv] = list((self.home / 'conversations').glob('*.json'))
        before = conv.read_text()
        r = self.run_tool('ask', 'again', '--resume', 'g')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('no longer exists', r.stderr)
        self.assertEqual(conv.read_text(), before)

    # ------------------------------------------------------------------ working directory and scope

    def first_meta(self, cwd, env=None):
        r = self.run_tool('ask', 'where', cwd=cwd, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return self.meta(self.task_id(r.stdout))

    def test_workdir(self):
        self.assertEqual(self.first_meta(self.proj)['workdir'], str(self.proj))
        deep = self.proj / 'a' / 'b'
        deep.mkdir(parents=True)
        self.assertEqual(self.first_meta(deep)['workdir'], str(deep))        # outside git: the directory itself
        repo = self.tmp / 'repo'
        (repo / 'src').mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        self.assertEqual(self.first_meta(repo / 'src')['workdir'], str(repo))  # inside git: the work tree root
        r = self.run_tool('doctor', cwd=repo / 'src')
        self.assertIn('workdir for a new task: %s' % repo, r.stdout)

    def test_scope(self):
        self.assertEqual(self.first_meta(self.proj)['scope'], SCOPE)
        nohost = {'CLAUDE_CODE_SESSION_ID': None, 'CLAUDECODE': None, 'ALT_AGENT_SESSION': 'ignored'}
        p1 = self.first_meta(self.proj, nohost)['scope']
        other = self.tmp / 'other'
        other.mkdir()
        p2 = self.first_meta(other, nohost)['scope']
        self.assertTrue(p1.startswith('dir-') and p2.startswith('dir-') and p1 != p2, (p1, p2))
        # UUIDv7 ids share a timestamp prefix: the full id is used
        v7a = {'CLAUDE_CODE_SESSION_ID': None, 'CODEX_THREAD_ID': '01900000-0000-7000-8000-000000000001'}
        v7b = {'CLAUDE_CODE_SESSION_ID': None, 'CODEX_THREAD_ID': '01900000-0000-7000-8000-000000000002'}
        self.assertEqual(self.first_meta(self.proj, v7a)['scope'], 'codex-01900000-0000-7000-8000-000000000001')
        self.assertNotEqual(self.first_meta(self.proj, v7a)['scope'], self.first_meta(self.proj, v7b)['scope'])
        both = {'CODEX_THREAD_ID': 'x'}                                       # Claude Code takes precedence
        self.assertEqual(self.first_meta(self.proj, both)['scope'], SCOPE)
        r = self.run_tool('doctor', env=nohost)
        self.assertIn('no host session id: grouped by working directory', r.stdout)

    # ------------------------------------------------------------------ round order, interrupted submission and round notes

    def test_round_info_in_prompt(self):
        r = self.run_tool('ask', 'q1', '--label', 'n')
        self.assertIn('at most 3 rounds', r.stdout)
        self.assertIn('cannot send you anything while you work on a round', r.stdout)   # first round only
        r = self.run_tool('review', '--goal', 'g', '.')
        self.assertIn('cannot send you anything while you work on a round', r.stdout)
        r = self.run_tool('ask', 'q', '--profile', 'fake-review')     # no resume template: no later round
        self.assertIn('only this one round', r.stdout)
        self.assertNotIn('later round', r.stdout)
        r = self.run_tool('ask', 'q2', '--resume', 'n')
        self.assertIn('round 2/3 of this conversation.)', r.stdout)
        self.assertNotIn('cannot send you anything', r.stdout)
        self.assertNotIn('the last one', r.stdout)
        r = self.run_tool('ask', 'q3', '--resume', 'n')
        self.assertIn('round 3/3 of this conversation, and the last one', r.stdout)
        self.write_config(config(max_rounds='1'))
        r = self.run_tool('ask', 'single')
        self.assertIn('only this one round', r.stdout)
        self.assertIn('cannot send you anything while you work', r.stdout)

    # ------------------------------------------------------------------ helpers that cannot see local files

    def files_none_config(self, **over):
        """config() plus a selectable profile far with files = "none" (otherwise like fake)."""
        far = ('\n[profiles.far]\nexecutor = "command"\ncommand  = "%(f)s --mode {mode} --session {session}"\n'
               'resume   = "%(f)s --mode {mode} --resume {session}"\nmodes    = { plan = "plan" }\nfiles    = "none"\n'
               'note     = "remote, no tools"\n' % {'f': FAKE_CMD})
        return config(extra=far, **over).replace('selectable = ["fake", "fake-review"]',
                                                  'selectable = ["fake", "fake-review", "far"]')

    def test_files_none_prompt_and_status(self):
        self.write_config(self.files_none_config())
        r = self.run_tool('status')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('far          modes: plan; resume; cannot see local files  remote, no tools', r.stdout)
        self.assertNotIn('danger; resume; cannot see', r.stdout)
        r = self.run_tool('ask', 'q1', '--profile', 'far', '--label', 'f')
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt = r.stdout.split('---', 1)[1]
        self.assertIn('You cannot access its files, including those whose paths are shown with attached material', prompt)
        self.assertNotIn('You run in its working directory', prompt)
        # only the caller's files: its own environment (e.g. paths on its own machine) stays available, as the mode allows
        self.assertNotIn('work only from', prompt)
        self.assertNotIn('paths it mentions', prompt)
        self.assertIn("you cannot access the main session's files", prompt)   # with the mode
        self.assertEqual(self.meta(self.task_id(r.stdout))['files'], 'none')
        r = self.run_tool('ask', 'q2', '--resume', 'f')
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt = r.stdout.split('---', 1)[1]
        self.assertIn('round 2/3', prompt)
        self.assertIn("you cannot access the main session's files", prompt)   # every round: the preamble is not repeated
        r = self.run_tool('ask', 'local')                                       # other profiles are unchanged
        prompt = r.stdout.split('---', 1)[1]
        self.assertIn('You run in its working directory', prompt)
        self.assertNotIn('cannot access', prompt)
        self.assertNotIn('files', self.meta(self.task_id(r.stdout)))

    def test_files_none_refuses_review(self):
        self.write_config(self.files_none_config())
        r = self.run_tool('review', '--goal', 'g', '.', '--profile', 'far')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('cannot see local files', r.stderr)
        self.assertIn('alt-agent ask', r.stderr)
        self.assertEqual(self.task_dirs(), [])
        # a review conversation whose profile is later marked files = "none" cannot be resumed as a review
        r = self.run_tool('review', '--goal', 'g', '.', '--label', 'rv')
        self.assertEqual(r.returncode, 0, r.stderr)
        convs = list(self.home.glob('conversations/*.json'))
        before = convs[0].read_text()
        self.write_config(self.files_none_config().replace('note     = "fake executor"',
                                                           'files    = "none"\nnote     = "fake executor"'))
        r = self.run_tool('review', '--resume', 'rv', '.')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("profile 'fake' cannot see local files", r.stderr)
        self.assertEqual(convs[0].read_text(), before)          # no round reserved
        self.assertEqual(len(self.task_dirs()), 1)

    def test_context_size_note(self):
        small, big = self.tmp / 'small.md', self.tmp / 'big.md'
        small.write_text('x' * 10)
        big.write_text('y' * 3000)
        self.write_config(self.files_none_config(context_warn='"2KB"'))
        r = self.run_tool('ask', 'q', '--context', str(small), '--context', str(big))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('note:', r.stdout)                       # a helper that can see local files
        self.assertIn('\n      context: 2 files, 2.9KB\n', self.run_tool('status', self.task_id(r.stdout)).stdout)
        r = self.run_tool('ask', 'q', '--context', str(small), '--profile', 'far')
        self.assertNotIn('note:', r.stdout)                       # below the threshold
        r = self.run_tool('ask', 'q', '--context', str(big), '--profile', 'far', '--label', 'big')
        self.assertEqual(r.returncode, 0, r.stderr)
        warning = 'note: --context attached 1 file, 2.9KB, more than context_warn (2.0KB): send only what is needed'
        self.assertIn('\n' + warning, r.stdout)
        tid = self.task_id(r.stdout)
        self.assertEqual(self.meta(tid)['context'], {'files': 1, 'bytes': 3000})
        r = self.run_tool('status', tid)
        self.assertIn('\n      ' + warning, r.stdout)
        self.assertNotIn('context: ', r.stdout)
        r = self.run_tool('ask', 'q2', '--resume', 'big')          # nothing attached this round: no note
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('note: --context attached', r.stdout)
        self.assertNotIn('context', self.meta(self.task_id(r.stdout)))
        r = self.run_tool('ask', 'q', 'FAKE_SLEEP=3', '--context', str(big), '--profile', 'far', '--wait', '0')   # also while running
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn('\n' + warning, r.stdout)
        self.run_tool('wait', self.task_id(r.stdout))
        r = self.run_tool('ask', 'FAKE_FAIL', '--context', str(big), '--profile', 'far')                       # and after a failure
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('\n' + warning, r.stdout)
        tdir = self.home / 'tasks' / self.task_id(r.stdout)
        meta = json.loads((tdir / 'meta.json').read_text())
        meta['context'] = {'files': 'two', 'bytes': 'x'}       # a damaged record is skipped, not a crash
        (tdir / 'meta.json').write_text(json.dumps(meta))
        r = self.run_tool('status', meta['id'])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('context', r.stdout)

    def test_files_and_context_warn_config_checks(self):
        self.write_config(config().replace('note     = "fake executor"', 'files    = "remote"\nnote     = "fake executor"'))
        r = self.run_tool('status')
        self.assertEqual(r.returncode, 2)
        self.assertIn('profiles.fake.files must be "local"', r.stderr)
        self.write_config(config(context_warn='"lots"'))
        r = self.run_tool('status')
        self.assertEqual(r.returncode, 2)
        self.assertIn('context_warn is not a valid size', r.stderr)
        self.write_config(config().replace('note     = "fake executor"', 'files    = "local"\nnote     = "fake executor"'))
        self.assertEqual(self.run_tool('status').returncode, 0)

    def test_submitter_killed_after_reserve(self):
        self.run_tool('ask', 'base', '--label', 'k')
        r = self.run_tool('ask', 'lost', '--resume', 'k', env={'ALT_AGENT_FAULT': 'after-reserve'})
        self.assertEqual(r.returncode, 99)
        r = self.run_tool('ask', 'next', '--resume', 'k')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('rounds: 3/3', r.stdout)            # the reserved round 2 is never reused
        self.assertIn('turn=2', r.stdout)                   # round 2 never ran

    def test_submitter_killed_after_publish(self):
        self.run_tool('ask', 'base', '--label', 'k')
        fast = {'ALT_AGENT_REGISTER_GRACE': '1'}
        r = self.run_tool('ask', 'orphan', '--resume', 'k', env={**fast, 'ALT_AGENT_FAULT': 'after-publish'})
        self.assertEqual(r.returncode, 99)
        orphan = [d.name for d in self.task_dirs() if self.meta(d.name)['round'] == 2]
        self.assertEqual(len(orphan), 1)
        r = self.run_tool('ask', 'next', '--resume', 'k', env=fast)
        self.assertEqual(r.returncode, 2)                    # still considered running within the grace period
        time.sleep(1.2)
        r = self.run_tool('ask', 'next', '--resume', 'k', env=fast)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('rounds: 3/3', r.stdout)
        m = self.meta(orphan[0])
        self.assertEqual(m['status'], 'failed')
        self.assertIn('worker process is gone', m['error'])

    def test_finish_crash_keeps_records_consistent(self):
        # the worker dies after writing reply.md but before publishing done: meta.json decides (failed), the orphaned reply is removed
        r = self.run_tool('ask', 'x', env={'ALT_AGENT_FAULT': 'finish-after-reply'})
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('worker process is gone', r.stdout)
        [d] = self.task_dirs()
        self.assertEqual(json.loads((d / 'meta.json').read_text())['status'], 'failed')
        self.assertFalse((d / 'reply.md').exists())

    def test_orphan_reply_removed_while_reaping_pending(self):
        r = self.run_tool('ask', 'x', '--wait', '0', env={'ALT_AGENT_FAULT': 'finish-after-reply'})
        tid = self.task_id(r.stdout)
        [d] = self.task_dirs()
        self.assertTrue(wait_until(lambda: (d / 'reply.md').exists() and not proc_running(self.meta(tid)['pid'])))
        r = self.run_tool('wait', tid, env={'ALT_AGENT_FAULT': 'reap-incomplete'})   # reaping cannot be confirmed
        self.assertEqual(r.returncode, 1, r.stdout)
        m = self.meta(tid)
        self.assertEqual((m['status'], m.get('reap_pending')), ('failed', True))
        self.assertFalse((d / 'reply.md').exists())

    def test_missing_task_lock_refused_cleanly(self):
        r = self.run_tool('ask', 'x')
        [d] = self.task_dirs()
        (d / 'lock').unlink()
        r = self.run_tool('cancel', d.name)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('no lock file', r.stderr)
        self.assertNotIn('Traceback', r.stderr)
        self.assertFalse((d / 'lock').exists())

    def test_vanished_record_refused_at_once(self):
        r = self.run_tool('ask', 'x')
        [d] = self.task_dirs()
        (d / 'meta.json').write_text('{}')               # the record is gone between lookup and reading
        for args in (('wait', d.name, '--wait', '30'), ('status', d.name), ('cancel', d.name)):
            with self.subTest(args=args):
                t = time.time()
                r = self.run_tool(*args)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn('gone (cleaned up) or damaged', r.stderr)
                self.assertLess(time.time() - t, 10)       # wait does not poll until its deadline

    def test_status_chain_stops_at_vanished_round(self):
        r = self.run_tool('ask', 'one', '--label', 'v')
        t1 = self.task_id(r.stdout)
        r = self.run_tool('ask', 'two', '--resume', 'v')
        t2 = self.task_id(r.stdout)
        (next(d for d in self.task_dirs() if d.name == t1) / 'meta.json').write_text('{}')   # removed meanwhile
        r = self.run_tool('status', t2)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn('None', r.stdout)
        self.assertIn('other rounds have been cleaned up', r.stdout)

    def test_done_without_reply_reported_as_damaged(self):
        r = self.run_tool('ask', 'x')
        [d] = self.task_dirs()
        (d / 'reply.md').unlink()
        r = self.run_tool('wait', d.name)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('record is damaged', r.stdout)

    def test_resume_refused_while_round_active(self):
        self.run_tool('ask', 'base', '--label', 'a')
        r2 = self.run_tool('ask', 'FAKE_SLEEP=2 second', '--resume', 'a', '--wait', '0')
        self.assertEqual(r2.returncode, 3)
        r = self.run_tool('ask', 'third', '--resume', 'a')
        self.assertEqual(r.returncode, 2)
        self.assertIn('still running', r.stderr)
        r = self.run_tool('wait', self.task_id(r2.stdout), '--wait', '15')
        self.assertIn('turn=2', r.stdout)
        r = self.run_tool('ask', 'third', '--resume', 'a')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('turn=3', r.stdout)

    # ------------------------------------------------------------------ rounds that ended without a reply

    def test_cancelled_round_is_reported_and_stated_on_resume(self):
        self.run_tool('ask', 'base', '--label', 'n')
        r2 = self.run_tool('ask', 'FAKE_SLEEP=30 second', '--resume', 'n', '--wait', '0')
        t2 = self.task_id(r2.stdout)
        self.assertTrue(wait_until(lambda: self.meta(t2).get('child_pid')))
        r = self.run_tool('cancel', t2)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn('note: the helper may have acted on part of this round\n', r.stdout)
        self.assertNotIn('changed files', r.stdout)            # plan mode: nothing could be changed
        r = self.run_tool('cancel', t2)                        # already cancelled: still says so
        self.assertIn('note: the helper may have acted on part of this round\n', r.stdout)
        r = self.run_tool('wait', t2)
        self.assertEqual(r.returncode, 1)
        self.assertIn('note: the helper may have acted on part of this round\n', r.stdout)
        r = self.run_tool('ask', 'third', '--resume', 'n')
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt = r.stdout.split('\n---\n', 1)[1]
        self.assertIn('round 2 was cancelled after alt-agent had tried to launch you', prompt)
        self.assertNotIn('may have been changed', prompt)

    def test_failed_rounds_listed_on_resume(self):
        self.write_config(config(max_rounds='5'))
        self.run_tool('ask', 'base', '--label', 'f')
        r = self.run_tool('ask', 'FAKE_FAIL', '--resume', 'f', '--mode', 'edit')
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('note: the helper may have acted on part of this round and changed files\n', r.stdout)
        self.assertNotIn('resume', r.stdout.split('rounds:')[0].split('error:')[1].split('note:', 1)[1])   # promises nothing
        r = self.run_tool('ask', 'FAKE_FAIL again', '--resume', 'f')
        self.assertEqual(r.returncode, 1, r.stdout)
        r = self.run_tool('ask', 'fourth', '--resume', 'f')
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt = r.stdout.split('\n---\n', 1)[1]
        self.assertIn('round 2 failed after alt-agent had tried to launch you', prompt)
        self.assertIn('round 3 failed after alt-agent had tried to launch you', prompt)
        self.assertIn('files may have been changed', prompt)  # round 2 ran in edit mode
        r = self.run_tool('ask', 'fifth', '--resume', 'f')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('failed after', r.stdout)            # only rounds since the last reply are stated

    def test_interrupted_reservation_does_not_hide_earlier_rounds(self):
        self.write_config(config(max_rounds='5'))
        self.run_tool('ask', 'base', '--label', 'g')
        r = self.run_tool('ask', 'FAKE_FAIL', '--resume', 'g', '--mode', 'edit')
        self.assertEqual(r.returncode, 1, r.stdout)
        self.run_tool('ask', 'lost', '--resume', 'g', env={'ALT_AGENT_FAULT': 'after-reserve'})   # round 3: reserved, never published
        r = self.run_tool('ask', 'FAKE_FAIL four', '--resume', 'g')
        self.assertEqual(r.returncode, 1, r.stdout)
        r = self.run_tool('ask', 'five', '--resume', 'g')
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt = r.stdout.split('\n---\n', 1)[1]
        self.assertIn('round 2 failed after alt-agent had tried to launch you', prompt)
        self.assertIn('round 4 failed after alt-agent had tried to launch you', prompt)
        self.assertNotIn('round 3', prompt)

    def test_claude_lost_writes_noted(self):
        # a claude helper whose transcript writes were lost: stream-json exits 0, so the reply is kept with a note
        fake = self.tmp / 'fake-claude'
        events = [{'type': 'system', 'subtype': 'init', 'session_id': 'S'},
                  {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'the answer', 'session_id': 'S'},
                  {'type': 'system', 'subtype': 'session_writes_lost', 'error_code': 'ENOSPC', 'lost': ['transcript']}]
        fake.write_text('#!/bin/sh\ncat > /dev/null\ncat <<"EOF"\n%s\nEOF\n' % '\n'.join(json.dumps(e) for e in events))
        fake.chmod(0o755)
        self.write_config(config(extra='\n[profiles.cl]\nexecutor = "claude"\ncommand = "%s"\n' % fake)
                          .replace('selectable = ["fake", "fake-review"]', 'selectable = ["fake", "fake-review", "cl"]'))
        r = self.run_tool('ask', 'q', '--profile', 'cl')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('the answer', r.stdout)
        self.assertIn('note: claude reported lost writes: transcript (ENOSPC)', r.stdout)
        r = self.run_tool('status', self.task_id(r.stdout))
        self.assertIn('lost writes', r.stdout)

    def test_expired_rounds_not_reported(self):
        # cleanup may remove an expired reply before the expired failure that preceded it: that failure stays unreported
        self.write_config(config(max_rounds='6'))
        self.run_tool('ask', 'base', '--label', 'x')
        t2 = self.task_id(self.run_tool('ask', 'FAKE_FAIL', '--resume', 'x').stdout)
        t3 = self.task_id(self.run_tool('ask', 'three', '--resume', 'x').stdout)
        self.run_tool('ask', 'FAKE_FAIL four', '--resume', 'x')
        old = time.time() - 40 * 86400
        for tid in (t2, t3):
            [d] = [d for d in self.task_dirs() if d.name == tid]
            m = json.loads((d / 'meta.json').read_text())
            m.update(submitted_at=old, started_at=old, ended_at=old)
            (d / 'meta.json').write_text(json.dumps(m))
        [d3] = [d for d in self.task_dirs() if d.name == t3]
        shutil.rmtree(d3)                                      # the reply is gone, the failure before it not yet
        r = self.run_tool('ask', 'five', '--resume', 'x')
        self.assertEqual(r.returncode, 0, r.stderr)
        prompt = r.stdout.split('\n---\n', 1)[1]
        self.assertIn('round 4 failed', prompt)
        self.assertNotIn('round 2', prompt)

    def test_round_that_never_started_the_helper(self):
        self.run_tool('ask', 'base', '--label', 's')
        r = self.run_tool('ask', 'FAKE_FAIL', '--resume', 's')
        t2 = self.task_id(r.stdout)
        [d2] = [d for d in self.task_dirs() if d.name == t2]
        m = json.loads((d2 / 'meta.json').read_text())
        for k in ('child_pid', 'child_start'):                # as if the helper was never started
            m.pop(k, None)
        (d2 / 'meta.json').write_text(json.dumps(m))
        r = self.run_tool('wait', t2)
        self.assertEqual(r.returncode, 1)
        self.assertIn('note: the helper did not receive this round\n', r.stdout)
        r = self.run_tool('ask', 'third', '--resume', 's')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('round 2 failed before alt-agent tried to launch you', r.stdout.split('\n---\n', 1)[1])

    def test_running_task_shows_output_activity(self):
        r = self.run_tool('ask', 'FAKE_SLEEP=30', '--wait', '0')
        tid = self.task_id(r.stdout)
        self.assertTrue(wait_until(lambda: (self.home / 'tasks' / tid / 'log.txt').exists()
                                   and (self.home / 'tasks' / tid / 'log.txt').stat().st_size > 0))
        r = self.run_tool('wait', tid, '--wait', '0')
        self.assertEqual(r.returncode, 3)
        self.assertIn('output so far', r.stdout)
        self.assertRegex(r.stdout, r'log\.txt \d+B, last written \d+s ago')
        self.assertIn('stdout.txt empty', r.stdout)
        self.assertIn(str(self.home / 'tasks' / tid), r.stdout)
        r = self.run_tool('status', tid)
        self.assertIn('output so far', r.stdout)
        self.run_tool('cancel', tid)
        r = self.run_tool('status', tid)
        self.assertNotIn('output so far', r.stdout)           # only while running

    def test_concurrent_resumes_one_wins(self):
        self.run_tool('ask', 'base', '--label', 'c')
        procs = [subprocess.Popen([sys.executable, str(TOOL), 'ask', 'FAKE_SLEEP=1 n%d' % i, '--resume', 'c',
                                   '--wait', '20'], cwd=str(self.proj), env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(2)]
        outs = [p.communicate(timeout=30) for p in procs]
        self.assertEqual(sorted(p.returncode for p in procs), [0, 2], outs)
        ok = next(o for (o, _), p in zip(outs, procs) if p.returncode == 0)
        self.assertIn('turn=2', ok)
        self.assertIn('rounds: 2/3', ok)

    def test_dead_previous_round_reaped_on_resume(self):
        self.run_tool('ask', 'base', '--label', 'c')
        r2 = self.run_tool('ask', 'FAKE_SLEEP=60 FAKE_CHILD', '--resume', 'c', '--wait', '1')
        t2 = self.task_id(r2.stdout)
        self.assertTrue(wait_until(lambda: self.meta(t2).get('child_pid')))
        self.assertTrue(wait_until(lambda: len(self.fake_pids()) == 2, 20))   # the helper and its child are up
        pids = self.fake_pids()
        os.kill(self.meta(t2)['pid'], signal.SIGKILL)
        r = self.run_tool('ask', 'after', '--resume', 'c', '--wait', '20')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('turn=3', r.stdout)
        self.assertFalse(any(proc_running(p) for p in pids))   # the old helper is reaped before the new round starts
        self.assertEqual(self.meta(t2)['status'], 'failed')

    def test_leftover_group_member_killed_after_normal_exit(self):
        r = self.run_tool('ask', 'FAKE_CHILD')
        self.assertEqual(r.returncode, 0, r.stdout)
        pids = self.fake_pids()
        self.assertEqual(len(pids), 2)
        self.assertTrue(wait_until(lambda: not proc_running(pids[1]), 3))

    def test_status_uses_task_max_rounds(self):
        r = self.run_tool('ask', 'q')
        tid = self.task_id(r.stdout)
        self.write_config(config(max_rounds='5'))
        r = self.run_tool('status', tid)
        self.assertIn('rounds: 1/3', r.stdout)
        self.assertIn('r1/3', r.stdout)

    def test_unfinished_reap_blocks_resume(self):
        fault = {'ALT_AGENT_FAULT': 'reap-incomplete'}
        r = self.run_tool('ask', 'q', '--label', 'z', env=fault)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('note:', r.stdout)
        tid = self.task_id(r.stdout)
        m = self.meta(tid)
        self.assertEqual((m['status'], m.get('reap_pending')), ('done', True))
        r = self.run_tool('ask', 'next', '--resume', 'z', env=fault)
        self.assertEqual(r.returncode, 2)
        self.assertIn('leftover processes', r.stderr)
        r = self.run_tool('cancel', tid)                       # the marker is cleared once reaping is confirmed
        self.assertEqual(r.returncode, 0, r.stdout)
        m = self.meta(tid)
        self.assertNotIn('reap_pending', m)
        self.assertEqual(m['status'], 'done')
        [d] = [d for d in self.task_dirs() if d.name == tid]
        self.assertIn('turn=1', (d / 'reply.md').read_text())   # the reply survives the reaping
        r = self.run_tool('ask', 'next', '--resume', 'z')
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_resume_refused_when_last_round_unreadable(self):
        r = self.run_tool('ask', 'a', '--label', 'u')
        t1 = self.task_id(r.stdout)
        r = self.run_tool('ask', 'b', '--resume', 'u')
        t2 = self.task_id(r.stdout)
        [d] = [d for d in self.task_dirs() if d.name == t2]
        (d / 'meta.json').write_text('not json')
        r = self.run_tool('ask', 'c', '--resume', t1)
        self.assertEqual(r.returncode, 2)
        self.assertIn('cannot confirm', r.stderr)

    def test_lean_cancel_immediately(self):
        self.write_config(config(record='"lean"'))
        r = self.run_tool('ask', 'FAKE_SLEEP=60', '--wait', '0')
        self.run_tool('cancel', self.task_id(r.stdout))
        [d] = self.task_dirs()
        time.sleep(1)
        self.assertEqual(sorted(p.name for p in d.iterdir()), ['lock', 'meta.json'])

    def test_cleanup_keeps_running_conversation(self):
        self.run_tool('ask', 'base', '--label', 'r')
        r = self.run_tool('ask', 'FAKE_SLEEP=30', '--resume', 'r', '--wait', '0')
        [conv] = list((self.home / 'conversations').glob('*.json'))
        old = time.time() - 40 * 86400
        os.utime(conv, (old, old))
        (self.home / '.cleanup-stamp').unlink()
        self.run_tool('ask', 'trigger the cleanup')
        self.assertTrue(conv.exists())
        self.run_tool('cancel', self.task_id(r.stdout))

    # ------------------------------------------------------------------ status / cleanup / record level

    def test_new_conversation_must_name_a_profile(self):
        # there is no default: a call without --profile is refused and lists the choices with their notes
        for args in (('ask', 'x'), ('review', '--goal', 'g', 'file.txt')):
            with self.subTest(args=args):
                r = self.run_tool(*args, profile=None)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn('a new conversation needs --profile', r.stderr)
                self.assertIn('  fake         modes: plan, edit, auto, danger; resume  fake executor', r.stderr)
                self.assertIn('  fake-review  modes:', r.stderr)
                self.assertNotIn('hidden', r.stderr)
        self.assertEqual(self.task_dirs(), [])
        for name, why in (('hidden', 'not in selectable'), ('nope', 'does not exist')):
            r = self.run_tool('ask', 'x', '--profile', name)
            self.assertEqual(r.returncode, 2)
            self.assertIn(why, r.stderr)
            self.assertIn('  fake         modes:', r.stderr)
        # a resume keeps its conversation's profile and needs none
        r = self.run_tool('ask', 'first', '--label', 'np', '--profile', 'fake-review')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_tool('ask', 'first', '--label', 'np2')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_tool('ask', 'second', '--resume', 'np2')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.meta(self.task_id(r.stdout))['profile'], 'fake')

    def test_leftover_default_is_refused_with_a_reason(self):
        self.write_config(config().replace('selectable =', 'default = "fake"\nselectable ='))
        r = self.run_tool('ask', 'x')
        self.assertEqual(r.returncode, 2)
        self.assertIn('default is no longer used', r.stderr)

    def test_status(self):
        r = self.run_tool('ask', 'status-question', '--label', 'st')
        tid = self.task_id(r.stdout)
        r = self.run_tool('status')
        self.assertEqual(r.returncode, 0, r.stderr)
        for s in (tid, 'status-question', 'r1/3',
                  '  fake         modes: plan, edit, auto, danger; resume  fake executor',
                  '  fake-review  modes: plan, edit, auto, danger; no resume'):
            self.assertIn(s, r.stdout)
        self.assertNotIn('hidden', r.stdout)
        self.assertNotIn('default', r.stdout)
        r = self.run_tool('status', '--all', env={'CLAUDE_CODE_SESSION_ID': 'cccccccc'})
        self.assertIn('  workdir: %s\n' % self.proj, r.stdout)
        self.assertIn(tid, r.stdout)
        r = self.run_tool('status', env={'CLAUDE_CODE_SESSION_ID': 'cccccccc'})
        self.assertIn('\n\ntasks of this session: (none)', r.stdout)
        self.run_tool('ask', 'second')
        r = self.run_tool('status', '--limit', '1')
        self.assertIn('tasks of this session (1 of 2; --limit <n> for more, 0 for all):', r.stdout)
        self.assertNotIn(tid, r.stdout)                                # newest first
        r = self.run_tool('status', '--all', '--limit', '0')
        self.assertIn('all tasks (2 of 2):', r.stdout)
        r = self.run_tool('status', tid, cwd=self.tmp)
        self.assertIn('directory:', r.stdout)

    def test_cleanup_expired(self):
        r = self.run_tool('ask', 'old')
        tid = self.task_id(r.stdout)
        r = self.run_tool('ask', 'new')
        [d] = [d for d in self.task_dirs() if d.name == tid]
        meta = json.loads((d / 'meta.json').read_text())
        meta['submitted_at'] = meta['ended_at'] = time.time() - 40 * 86400
        (d / 'meta.json').write_text(json.dumps(meta))
        (self.home / '.cleanup-stamp').unlink()
        convs = {json.loads(c.read_text())['last_task']: c for c in (self.home / 'conversations').glob('*.json')}
        long_ago = time.time() - 40 * 86400
        os.utime(convs[tid], (long_ago, long_ago))      # the record's mtime is its last update
        self.run_tool('status')                         # status only reads: no cleanup
        self.assertIn(tid, [d.name for d in self.task_dirs()])
        self.run_tool('ask', 'trigger the cleanup')     # ask / review run it
        names = [d.name for d in self.task_dirs()]
        self.assertNotIn(tid, names)
        self.assertEqual(len(names), 2)
        self.assertFalse(convs[tid].exists())
        self.assertTrue(next(c for t, c in convs.items() if t != tid).exists())

    def test_cleanup_leaves_damaged_task_dirs(self):
        # only unfinished .tmp- assemblies are removed; a task directory without meta.json is a damaged record and
        # stays, because a resume refuses to continue past it (removing it would let a resume through)
        tasks = self.home / 'tasks'
        stale_tmp, lock_only, damaged = tasks / '.tmp-old', tasks / '20260101-ask-aaaaaa', tasks / '20260101-ask-cccccc'
        fresh_tmp = tasks / '.tmp-inflight'                          # a task being published right now
        fresh_tmp.mkdir(parents=True)
        for d in (stale_tmp, lock_only, damaged):
            d.mkdir(parents=True)
            (d / 'lock').touch()
        (damaged / 'input.md').write_text('x')
        long_ago = time.time() - 2 * 86400
        for d in (stale_tmp, lock_only, damaged):
            os.utime(d, (long_ago, long_ago))
        not_object = tasks / '20260101-ask-dddddd'                   # valid JSON, but not a record
        not_object.mkdir()
        (not_object / 'meta.json').write_text('["broken"]')
        (not_object / 'lock').touch()
        bad_time = tasks / '20260101-ask-eeeeee'                     # a timestamp that is not a number
        bad_time.mkdir()
        (bad_time / 'meta.json').write_text(json.dumps({'id': bad_time.name, 'status': 'done', 'tier': 'ask',
                                                         'scope': SCOPE, 'submitted_at': 'unknown'}))
        (bad_time / 'lock').touch()
        r = self.run_tool('ask', 'trigger the cleanup', '--label', 'after')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('status')                                  # one damaged record breaks neither status ...
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('status', '--all')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_tool('ask', 'again', '--resume', 'after')       # ... nor label lookup
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(stale_tmp.exists())
        self.assertTrue(fresh_tmp.exists())
        self.assertTrue(lock_only.exists())
        self.assertTrue(damaged.exists())

    def test_relative_data_home(self):
        (self.proj / 'reldata').mkdir()
        (self.proj / 'reldata' / 'config.toml').write_text(config())
        r = self.run_tool('ask', 'rel', cwd=self.proj, env={'ALT_AGENT_HOME': 'reldata'})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(list((self.proj / 'reldata').glob('tasks/*/reply.md')))

    def test_lean_record(self):
        self.write_config(config(record='"lean"'))
        r = self.run_tool('ask', 'lean')
        self.assertEqual(r.returncode, 0)
        [d] = self.task_dirs()
        self.assertEqual(sorted(p.name for p in d.iterdir()), ['lock', 'meta.json', 'reply.md'])

    def test_log_truncated(self):
        self.write_config(config(retention='{ days = 30, log_max = "2KB" }'))
        r = self.run_tool('ask', 'x' * 20000)
        self.assertEqual(r.returncode, 0)
        [d] = self.task_dirs()
        out = (d / 'stdout.txt').read_text()
        self.assertIn('cut from the middle', out)
        self.assertLess(len(out.encode()), 2300)
        self.assertIn('x' * 20000, (d / 'reply.md').read_text())   # the reply itself is never truncated
        self.assertIn('x' * 20000, r.stdout)



class ProcIdentityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_ps_failure_is_unknown(self):
        mod = self.mod
        with mock.patch.object(mod, 'HAVE_PROC', False), \
                mock.patch.object(mod.subprocess, 'run', side_effect=subprocess.TimeoutExpired('ps', 5)):
            self.assertEqual(mod.proc_start(os.getpid()), mod.UNKNOWN)
            self.assertIsNone(mod.proc_alive(os.getpid(), 'x'))
            self.assertFalse(mod.worker_gone({'pid': os.getpid(), 'pid_start': 'x'}))   # unknown is not dead
            self.assertIsNone(mod.group_alive(os.getpid(), 'x'))
            self.assertEqual(mod.kill_task_procs({'pid': os.getpid() + 1, 'pid_start': 'x'}, grace=0), 1)

    def test_ps_error_with_empty_output_is_unknown(self):
        # macOS ps can report a failed sysctl on stderr, print nothing and still exit 0: not "process gone"
        mod = self.mod
        failed = subprocess.CompletedProcess(['ps'], 0, stdout='', stderr='ps: sysctl failed\n')
        with mock.patch.object(mod, 'HAVE_PROC', False), mock.patch.object(mod.subprocess, 'run', return_value=failed), \
                mock.patch.object(mod.os, 'killpg', return_value=None):   # independent of the runner's process group
            self.assertEqual(mod.proc_start(os.getpid()), mod.UNKNOWN)
            self.assertIsNone(mod.group_members(os.getpgrp()))   # ps -A lists at least itself; empty means failure

    def test_check_process_inspection_refuses_unreadable_identity(self):
        mod = self.mod
        for value in (None, mod.UNKNOWN):
            with self.subTest(value=value), mock.patch.object(mod, 'proc_start', return_value=value):
                with self.assertRaises(mod.Refuse):
                    mod.check_process_inspection()
        mod.check_process_inspection()   # the real environment can inspect itself

    def test_group_permission_error_is_unknown(self):
        # EPERM may come from a sandbox denying inspection of our own helper group: unknown, not empty
        with mock.patch.object(self.mod.os, 'killpg', side_effect=PermissionError('denied')):
            self.assertIsNone(self.mod.group_members(12345))

    def test_ps_fallback_alive_and_gone(self):
        mod = self.mod
        p = subprocess.Popen(['true'])
        p.wait()
        with mock.patch.object(mod, 'HAVE_PROC', False):
            me = mod.proc_start(os.getpid())
            self.assertTrue(me and me != mod.UNKNOWN)
            self.assertTrue(mod.proc_alive(os.getpid(), me))
            self.assertIsNone(mod.proc_start(p.pid))                      # exited: definitely gone


class CommandTemplateTest(unittest.TestCase):
    def test_fill(self):
        A = load_module().CommandAdapter
        prof = {'command': 'run {mode} --id {session} ${HOME} {a,b}', 'resume': 'run {mode} -r {session}',
                'modes': {'plan': '--ro', 'danger': ''}}
        self.assertEqual(A.command(prof, {'mode': 'plan', 'preset_session': 'P'}, Path('/t')),
                         ['bash', '-c', 'run --ro --id P ${HOME} {a,b}'])   # other braces are left to bash
        self.assertEqual(A.command(prof, {'mode': 'danger', 'resume_session': 'S', 'preset_session': None}, Path('/t')),
                         ['bash', '-c', 'run  -r S'])
        # ${mode} / ${session} are bash expansions, not tokens; a mode's arguments are not substituted again
        prof = {'command': 'run "${mode}" {mode} ${session}-{session}', 'resume': None, 'modes': {'plan': '--tag {session}'}}
        self.assertEqual(A.command(prof, {'mode': 'plan', 'preset_session': 'P'}, Path('/t')),
                         ['bash', '-c', 'run "${mode}" --tag {session} ${session}-P'])


class LockTest(unittest.TestCase):
    def test_task_lock_does_not_recreate_removed_task(self):
        mod = load_module()
        with tempfile.TemporaryDirectory() as t:
            gone = Path(t) / 'tasks' / '20260101-ask-000000'
            with self.assertRaises(mod.Refuse):
                with mod.task_lock(gone):
                    pass
            self.assertFalse(gone.parent.exists())
            # nor a lock file in a directory being removed (a late cancel during cleanup)
            gone.mkdir(parents=True)
            with self.assertRaises(mod.Refuse):
                with mod.task_lock(gone):
                    pass
            self.assertEqual(list(gone.iterdir()), [])


    def test_report_on_vanished_record(self):
        # the task was cleaned up between resolving its id and reading it: a clear refusal, not a KeyError
        mod = load_module()
        with self.assertRaises(mod.Refuse):
            mod.report(Path('/nonexistent/tasks/20260101-ask-000000'), {}, {'max_rounds': 5})

    @unittest.skipIf(os.geteuid() == 0, 'root ignores file permissions')
    def test_task_lock_opens_writable(self):
        # an exclusive flock on NFS needs a writable descriptor: a read-only lock file must be rejected, not used
        mod = load_module()
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / 'lock').touch(mode=0o400)
            with self.assertRaises(PermissionError):
                with mod.task_lock(Path(t)):
                    pass


class GroupAliveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    @unittest.skipUnless(os.path.exists('/proc/self/stat'), 'needs /proc')
    def test_gone_group_is_empty_even_if_proc_unreadable(self):
        p = subprocess.Popen(['true'], start_new_session=True)
        p.wait()
        with mock.patch.object(self.mod.Path, 'read_text', side_effect=PermissionError('denied')):
            self.assertEqual(self.mod.group_members(p.pid), [])

    def test_unreadable_proc_entry_is_unknown(self):
        with mock.patch.object(self.mod, 'HAVE_PROC', True), \
                mock.patch.object(self.mod.Path, 'read_text', side_effect=PermissionError('denied')):
            self.assertIsNone(self.mod.group_members(os.getpgrp()))

    def test_leader_identity_and_zombie(self):
        p = subprocess.Popen(['sleep', '0.3'], start_new_session=True)
        start = self.mod.proc_start(p.pid)
        self.assertTrue(self.mod.group_alive(p.pid, start))
        self.assertFalse(self.mod.group_alive(p.pid, start + '9'))     # start time differs: the pid was reused
        time.sleep(0.6)                                                # exited but not reaped: a zombie
        self.assertFalse(self.mod.group_alive(p.pid, start))
        p.wait()

    @unittest.skipUnless(os.path.exists('/proc/self/stat'), 'needs /proc')
    def test_members_after_leader_exit(self):
        p = subprocess.Popen(['sh', '-c', 'sleep 30 & sleep 0.3'], start_new_session=True)
        start = self.mod.proc_start(p.pid)
        p.wait()
        try:
            self.assertTrue(self.mod.group_alive(p.pid, start))        # the leader exited, members remain
            boot, ticks = start.rsplit(':', 1)
            later = '%s:%d' % (boot, int(ticks) + 10 ** 6)
            self.assertFalse(self.mod.group_alive(p.pid, later))       # the member predates the "leader": not the same group
            self.assertFalse(self.mod.group_alive(p.pid, 'other-boot:' + ticks))
        finally:
            os.killpg(p.pid, signal.SIGKILL)


class HelpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def run_help(self, *args):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t) / 'data'
            env = {k: v for k, v in os.environ.items() if k not in TEST_CLEAR}
            r = subprocess.run([sys.executable, str(TOOL), *args], env={**env, 'ALT_AGENT_HOME': str(home)},
                               capture_output=True, text=True, timeout=60)
            self.assertFalse(home.exists())
        self.assertEqual(r.stderr, '')
        self.assertNotIn('\x1b', r.stdout)   # styled in a terminal only
        self.assertLess(max(map(len, r.stdout.splitlines())), 81)
        return r.returncode, r.stdout

    def test_overview(self):
        code, out = self.run_help()
        self.assertEqual(code, 2)
        self.assertLess(len(out.splitlines()), 25)   # fits one screen
        for command in self.mod.COMMANDS:
            self.assertRegex(out, r'(?m)^  %s  +[A-Z]' % command)
        for args in (['--help'], ['-h'], ['help'], ['help', 'nothing']):
            self.assertEqual(self.run_help(*args), (0, out))

    def test_command_help(self):
        # every command describes exactly the options it takes
        class Parsed(Exception):
            pass

        def parsed(argv, spec):
            raise Parsed(set(spec))
        self.assertEqual(set(self.mod.HELP), set(self.mod.COMMANDS))
        for command, fn in self.mod.COMMANDS.items():
            with self.subTest(command=command):
                with mock.patch.object(self.mod, 'parse_args', parsed), self.assertRaises(Parsed) as e:
                    fn([])
                code, out = self.run_help(command, '--help')
                self.assertEqual(code, 0)
                self.assertIn('\nUsage: alt-agent %s' % command, out)
                self.assertIn('\n  -h, --help ', out)
                self.assertEqual(set(re.findall(r'(?m)^ +(--?[a-z-]+)(?! *,)', out)) - {'-h'}, e.exception.args[0])
                self.assertEqual(self.run_help(command, '-h'), (0, out))
                self.assertEqual(self.run_help('help', command), (0, out))


class ClaudeAdapterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def parse(self, text, rc=0):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / 'stdout.txt').write_text(text)
            return self.mod.ClaudeAdapter.parse(t, rc)

    def test_parse(self):
        ok = json.dumps({'type': 'result', 'is_error': False, 'result': 'conclusion', 'session_id': 'S',
                         'usage': {'input_tokens': 10, 'output_tokens': 5}})
        self.assertEqual(self.parse(ok), {'reply': 'conclusion', 'session_id': 'S', 'error': None, 'warning': None,
                                          'usage_total': None, 'usage_own': {'input': 10, 'cached': 0, 'output': 5},
                                          'model_totals': None})
        pretty = json.dumps(json.loads(ok), indent=2)                 # one document over several lines
        self.assertEqual(self.parse(pretty)['reply'], 'conclusion')
        self.assertEqual(self.parse(json.dumps([{'type': 'system'}, json.loads(ok)], indent=2))['reply'], 'conclusion')
        # an array written one element per line: some lines parse on their own, the document is still one array
        first = dict(json.loads(ok), result='earlier')
        arr = [{'type': 'system'}, first, {'type': 'assistant'}, json.loads(ok), {'type': 'system', 'subtype': 'x'}]
        text = '[\n' + ',\n'.join(json.dumps(e) for e in arr) + '\n]\n'
        self.assertEqual(self.parse(text)['reply'], 'conclusion')
        err = json.dumps({'is_error': True, 'result': 'Credit balance too low', 'session_id': 'S'})
        self.assertEqual(self.parse(err, rc=1)['error'], 'Credit balance too low')
        self.assertIn('cannot parse', self.parse('garbage', rc=1)['error'])
        self.assertEqual(self.parse(json.dumps({'is_error': False, 'result': ''}))['error'], 'the helper gave no reply')

    def test_usage(self):
        # claude counts uncached input, cache writes and cache reads separately: input is their sum, cached the reads.
        # modelUsage is the session's running total, subagents and every model included (measured with claude 2.1.332:
        # a resume reports both rounds); usage covers this call's main loop only
        ok = json.dumps({'type': 'result', 'is_error': False, 'result': 'x', 'session_id': 'S',
                         'usage': {'input_tokens': 5, 'cache_creation_input_tokens': 100, 'cache_read_input_tokens': 900,
                                   'output_tokens': 40},
                         'modelUsage': {'claude-opus': {'inputTokens': 7, 'cacheCreationInputTokens': 100,
                                                        'cacheReadInputTokens': 1900, 'outputTokens': 60},
                                        'claude-haiku': {'inputTokens': 3, 'cacheCreationInputTokens': 0,
                                                         'cacheReadInputTokens': 300, 'outputTokens': 20, 'costUSD': 0.1}}})
        r = self.parse(ok)
        self.assertEqual(r['usage_own'], {'input': 1005, 'cached': 900, 'output': 40})
        self.assertEqual(r['usage_total'], {'input': 2310, 'cached': 2200, 'output': 80})
        self.assertEqual(r['model_totals'], {'claude-opus': {'input': 2007, 'cached': 1900, 'output': 60},
                                             'claude-haiku': {'input': 303, 'cached': 300, 'output': 20}})
        unnamed = json.loads(ok)
        unnamed['modelUsage'][''] = unnamed['modelUsage'].pop('claude-haiku')
        r = self.parse(json.dumps(unnamed))                           # not all of it can be told apart
        self.assertEqual((r['usage_total']['input'], r['model_totals']), (2310, None))
        failed = json.dumps({'is_error': True, 'result': 'boom', 'usage': {'input_tokens': 3, 'output_tokens': 1}})
        self.assertEqual(self.parse(failed, rc=1)['usage_own'], {'input': 3, 'cached': 0, 'output': 1})   # a failed round used tokens too
        nothing = {'type': 'result', 'is_error': True, 'result': 'boom', 'usage': {'input_tokens': 0},
                   'modelUsage': {'claude-opus': {'inputTokens': 0, 'outputTokens': 0}}}
        for data in ({'type': 'result', 'is_error': False, 'result': 'x'}, nothing):
            r = self.parse(json.dumps(data))
            self.assertEqual((r['usage_own'], r['usage_total'], r['model_totals']), (None, None, None))

    def test_parse_message_array(self):
        arr = json.dumps([{'type': 'system'}, {'type': 'assistant'},
                          {'type': 'result', 'is_error': False, 'result': 'ok', 'session_id': 'S'}])
        self.assertEqual(self.parse(arr)['reply'], 'ok')

    def test_parse_stream(self):
        # JSON lines (e.g. --output-format stream-json from a profile's args): the reply is the last result event
        lines = [{'type': 'system', 'subtype': 'init', 'session_id': 'S'},
                 {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'input': {'command': 'ls'}}]}},
                 {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'a\nb'}]}},
                 {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'final answer', 'session_id': 'S'}]
        text = '\n'.join(json.dumps(x) for x in lines) + '\n'
        self.assertEqual(self.parse(text), {'reply': 'final answer', 'session_id': 'S', 'error': None, 'warning': None,
                                            'usage_total': None, 'usage_own': None, 'model_totals': None})
        lost = text + json.dumps({'type': 'system', 'subtype': 'session_writes_lost', 'error_code': 'ENOSPC',
                                  'lost': ['transcript']}) + '\n'
        r = self.parse(lost)                                          # stream-json still exits 0: keep the reply, say so
        self.assertEqual((r['reply'], r['error']), ('final answer', None))
        self.assertIn('transcript (ENOSPC)', r['warning'])
        # a line that only starts like a result is a diagnostic, not the reply
        noisy = text + '{"type": "result", "is_error": false, "result": "bogus", "session_id": "X"} [debug] trailing\n'
        self.assertEqual((self.parse(noisy)['reply'], self.parse(noisy)['session_id']), ('final answer', 'S'))
        self.assertEqual(self.parse('not json\n' + text)['reply'], 'final answer')       # a stray line is skipped
        failed = text.replace('"is_error": false', '"is_error": true').replace('final answer', 'Prompt is too long')
        self.assertEqual(self.parse(failed, rc=1)['error'], 'Prompt is too long')
        cut = '\n'.join(json.dumps(x) for x in lines[:3]) + '\n'           # killed before the result
        r = self.parse(cut, rc=143)
        self.assertEqual((r['reply'], r['session_id']), (None, 'S'))
        self.assertIn("no result", r["error"])

    def test_command(self):
        A = self.mod.ClaudeAdapter
        prof = {'command': None, 'model': 'opus', 'args': ['--effort', 'high']}
        new = A.command(prof, {'preset_session': 'P'}, Path('/t'))
        self.assertEqual(new[:6], ['claude', '-p', '--output-format', 'json', '--permission-mode', 'plan'])   # default
        for gone in ('--safe-mode', '--strict-mcp-config', '--tools', '--allowedTools'):
            self.assertNotIn(gone, new)            # no tool or setting restrictions: only the permission mode
        self.assertEqual(new[-4:], ['--effort', 'high', '--session-id', 'P'])
        for mode, native in (('plan', 'plan'), ('edit', 'acceptEdits'), ('auto', 'auto'), ('danger', 'bypassPermissions')):
            # passed explicitly on resumes too: claude -r would otherwise restore the previous mode
            res = A.command(prof, {'resume_session': 'S', 'mode': mode}, Path('/t'))
            self.assertEqual(res[res.index('--permission-mode') + 1], native)
            self.assertEqual(res[-2:], ['-r', 'S'])
        self.assertTrue(A.preset_session())


class AgyAdapterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def parse(self, events, rc=0, log='', meta=None):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / 'stdout.txt').write_text('\n'.join(e if isinstance(e, str) else json.dumps(e) for e in events) + '\n')
            (t / 'log.txt').write_text(log)
            if meta:
                (t / 'meta.json').write_text(json.dumps(meta))
            return self.mod.AgyAdapter.parse(t, rc)

    INIT = {'event': 'init', 'conversation_id': 'C', 'init': {'cwd': '/w', 'model': 'gem-1'}}
    STEP = {'event': 'step_update', 'step_update': {'conversation_id': 'C', 'step_index': 1, 'state': 'DONE',
                                                     'usage': {'input_tokens': 20, 'cache_read_tokens': 80, 'output_tokens': 5}}}

    def result(self, **kw):
        r = {'conversation_id': 'C', 'status': 'SUCCESS', 'response': 'the answer', 'num_turns': 2,
             'usage': {'input_tokens': 120, 'cache_read_tokens': 380, 'output_tokens': 15, 'thinking_tokens': 9}}
        r.update(kw)
        return {'event': 'result', 'result': r}

    def test_parse(self):
        step2 = json.loads(json.dumps(self.STEP))
        step2['step_update']['step_index'] = 3
        r = self.parse([self.INIT, 'not json', '[1]', self.STEP, step2, self.STEP, self.result()])
        self.assertEqual(r, {'reply': 'the answer', 'session_id': 'C', 'error': None, 'warning': None,
                             'usage_total': {'input': 500, 'cached': 380, 'output': 15},     # cache reads added to input
                             'usage_own': {'input': 200, 'cached': 160, 'output': 10},       # each step once
                             'model': 'gem-1'})
        r = self.parse([self.INIT, self.result(status='ERROR', response='', error='boom', finished_reason='error')], rc=1)
        self.assertEqual((r['error'], r['session_id']), ('boom', 'C'))
        r = self.parse([self.INIT], rc=2, log='why it failed\nalt-agent-remote 0123456789abcdef: finished: exit code 2\n')
        self.assertEqual(r['error'], 'agy output has no result event (exit code 2): why it failed')   # not the round script's line
        self.assertEqual(r['model'], 'gem-1')
        self.assertIsNone(self.parse([{'event': 'init', 'init': {'model': ['gem-1']}}, self.result()])['model'])
        r = self.parse([self.INIT, self.result(response='part', finished_reason='print_timeout')], rc=3, log='[agy] print timeout\n')
        self.assertEqual(r['error'], 'agy ended with status SUCCESS (exit code 3): [agy] print timeout (agy finished_reason: '
                                     'print_timeout)')   # the reason once
        self.assertEqual(self.parse([self.INIT, self.result(status='CANCELED', response='')])['error'],
                         'agy ended with status CANCELED (exit code 0)')
        r = self.parse([self.INIT, self.STEP], rc=143, log='Error: authentication required\n')
        self.assertEqual((r['reply'], r['session_id']), (None, 'C'))
        self.assertIn('no result event (exit code 143): Error: authentication required', r['error'])
        self.assertEqual(self.parse([self.result(response='  ')])['error'], 'the helper gave no reply')
        r = self.parse([self.result(response='')], log='jetski: no output produced — a tool required the "command" '
                                                        'permission that headless mode cannot prompt for\n')
        self.assertIn('ended the round without a reply', r['error'])
        self.assertIn("a request to run a command outside agy's sandbox", r['error'])
        self.assertIn('"command" permission', r['error'])
        r = self.parse([self.result(response='', denied_actions=[{'action': 'command'}])])   # no notice on stderr
        self.assertIn('ended the round without a reply', r['error'])
        r = self.parse([self.result(denied_actions=[{'action': 'command'}])])   # a reply, and refused actions
        self.assertEqual(r['error'], None)
        self.assertIn('agy refused actions that needed an approval in this round', r['warning'])
        # the Auto mode warning comes first on stderr: found however long the log grows
        r = self.parse([self.result()], log='warning: --mode auto is not available: AppArmor says no; continuing in '
                                            'the default mode.\n' + 'x' * 40000 + '\n')
        self.assertEqual(r['error'], None)
        self.assertIn('could not use Auto mode here (AppArmor says no)', r['warning'])
        # a result that counted nothing is no total (it would hide the steps' use on a first round)
        r = self.parse([self.STEP, self.result(usage={'input_tokens': 0})])
        self.assertEqual((r['usage_total'], r['usage_own']), (None, {'input': 100, 'cached': 80, 'output': 5}))

    def test_parse_malformed(self):
        odd = {'event': 'step_update', 'step_update': {'conversation_id': ['C'], 'step_index': {'x': 1},
                                                        'usage': {'input_tokens': 1, 'output_tokens': 1}}}
        empty = {'event': 'step_update', 'step_update': {'conversation_id': 'C', 'step_index': 1, 'usage': {}}}
        zero = {'event': 'step_update', 'step_update': {'conversation_id': 'C', 'step_index': 1,
                                                         'usage': {'input_tokens': 0, 'cache_read_tokens': -3}}}
        neg = {'event': 'step_update', 'step_update': {'conversation_id': 'C', 'step_index': 9,
                                                        'usage': {'input_tokens': -50, 'cache_read_tokens': 10}}}
        r = self.parse([self.INIT, odd, self.STEP, empty, zero, neg, self.result(conversation_id=7)])
        self.assertEqual((r['reply'], r['session_id'], r['error']), ('the answer', 'C', None))   # a number is no id
        # the odd step counted; an update counting nothing does not replace the step's; a negative count is 0
        self.assertEqual(r['usage_own'], {'input': 111, 'cached': 90, 'output': 6})
        r = self.parse([self.result(conversation_id='')])
        self.assertEqual((r['session_id'], r['error']), (None, None))
        self.assertIn('no conversation id, so this conversation cannot be resumed', r['warning'])

    def test_parse_resumed(self):
        for cid, warn in (('', None), ('S', None), ('T', 'instead of the resumed S')):   # resumed: the id is known
            r = self.parse([self.result(conversation_id=cid)], meta={'resume_session': 'S'})
            self.assertEqual((r['session_id'], r['warning'] and warn in r['warning']), ('S', warn and True))

    def command(self, prof, meta):
        """(the command, the settings it passes), with the files the worker writes first (prepare)."""
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / 'input.md').write_text('q')
            self.assertEqual(self.mod.AgyAdapter.prepare(prof, meta, t), t / 'input.jsonl')
            cmd = self.mod.AgyAdapter.command(prof, meta, t)
            self.assertEqual(cmd[cmd.index('--settings') + 1], str(t / 'agy-settings.json'))
            return cmd, json.loads((t / 'agy-settings.json').read_text())

    def test_command(self):
        A = self.mod.AgyAdapter
        prof = {'command': None, 'model': 'gemini-x', 'args': ['--effort', 'high', '--settings', '{"permissions": {"deny": ["command(*)"], "allow": ["x"]}, "toolPermission": "strict", "agentMode": "accept-edits"}']}
        ws = os.path.realpath('/tmp')
        expect = {   # (mode, sandbox) -> (flags, toolPermission, sandbox setting, agentMode, deny, allow)
            ('plan', True): ([], 'proceed-in-sandbox', True, '', ['command(*)'] + A.NO_WRITES, ['x']),
            ('plan', False): ([], 'request-review', None, '', ['command(*)'] + A.NO_WRITES, ['x']),
            ('edit', True): ([], 'proceed-in-sandbox', True, '', ['command(*)'], ['x', 'write_file(%s)' % ws]),
            ('edit', False): ([], 'request-review', None, '', ['command(*)'], ['x']),
            ('auto', True): (['--mode', 'auto'], 'request-review', None, None, ['command(*)'], ['x']),
            ('danger', True): (['--dangerously-skip-permissions'], 'always-proceed', None, '', ['command(*)'], ['x']),
        }
        for meta in ({}, {'resume_session': 'S'}):
            for (mode, sandbox), (flags, tp, sb, am, deny, allow) in expect.items():
                cmd, s = self.command(prof, dict(meta, mode=mode, workdir='/tmp', executor_state={'sandbox': sandbox}))
                # the adapter's arguments first, the profile's last: one missing its value can only take -p
                self.assertEqual(cmd[:1 + len(flags)], ['agy'] + flags)
                i = cmd.index('--settings') + 2
                self.assertEqual(cmd[i:i + 6], ['--input-format', 'stream-json', '--output-format', 'stream-json',
                                                '--model', 'gemini-x'])
                self.assertEqual(cmd[i + 6:], (['--conversation', 'S'] if meta else []) + ['--effort', 'high', '-p', ''])
                self.assertEqual(s['permissions'], {'deny': deny, 'allow': allow}, (mode, sandbox))
                self.assertEqual((s['toolPermission'], s.get('enableTerminalSandbox'), s.get('agentMode')), (tp, sb, am),
                                 (mode, sandbox))
                self.assertEqual(s['allowNonWorkspaceAccess'], True)
        # no recorded state (a round from before), or a state that is not a plain true: no sandbox, the safe default
        for state in (None, {'sandbox': 'yes'}):
            self.assertEqual(self.command(prof, {'executor_state': state})[1]['toolPermission'], 'request-review')
        with self.assertRaises(ValueError):   # never a fall-through to danger
            self.command(prof, {'mode': 'yolo'})
        self.assertIsNone(A.preset_session())
        self.assertEqual(A.split_settings(['--a', '--settings={"x": 1}', '-settings', 'f.json', '--b']),
                         ('f.json', ['--a', '--b']))   # agy keeps the last one, and takes one dash or two

    def test_mode_hint(self):
        A = self.mod.AgyAdapter
        yes, no = {'sandbox': True}, {'sandbox': False}
        self.assertIn('read-only', A.mode_hint('plan', yes))
        self.assertIn('Never request to run a command outside the sandbox', A.mode_hint('plan', yes))
        self.assertIn('you cannot run commands on this machine', A.mode_hint('plan', no))
        self.assertIn('you cannot run commands on this machine', A.mode_hint('plan'))
        self.assertIn('only the working directory', A.mode_hint('edit', yes))
        self.assertIn('outside the working directory and temporary directories ends', A.mode_hint('edit', no))
        self.assertIn('would need approval', A.mode_hint('auto'))
        self.assertEqual(A.mode_hint('danger'), '')
        self.assertEqual(self.mod.mode_note('plan', 'Extra.'), 'Permission mode for this round: plan (%s). Extra.'
                         % self.mod.MODES['plan'])

    def test_probes_have_no_terminal(self):
        # agy queries the terminal through /dev/tty even with its output captured; the answers would land in the
        # caller's input, so probes run in a session of their own, where /dev/tty cannot be opened
        rc, out, _ = self.mod.run_capture(['sh', '-c', '(: < /dev/tty) 2>/dev/null && echo tty || echo none'])
        self.assertEqual((rc, out.strip()), (0, 'none'))

    def test_validate(self):
        A = self.mod.AgyAdapter
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / 's.json'
            f.write_text('\ufeff{"permissions": {"deny": ["read_file(/k)"]}}')   # agy accepts a byte order mark
            self.assertIsNone(A.validate({'args': ['--settings', str(f)]}))
            cmd, s = self.command({'command': '/opt/agy', 'args': ['--settings=%s' % f]}, {'mode': 'edit'})
            self.assertEqual(cmd[0], '/opt/agy')
            self.assertEqual(s['permissions']['deny'], ['read_file(/k)', 'command(*)'])
            for args, why in ((['--settings', str(f) + '.missing'], 'cannot read the --settings file'),
                              (['--settings', '~no-such-user-x/s.json'], 'cannot read the --settings file'),
                              (['--settings', 's.json'], 'must be an absolute path'),
                              (['--settings', '{"permissions": []}'], 'must be a JSON object'),
                              (['--settings', '[1]'], 'must be a JSON object'),
                              (['--effort', 'high', '--settings'], '--settings is set by the adapter'),
                              (['-p'], '-p is set by the adapter'),
                              (['-resume=x'], '--resume is set by the adapter'),
                              (['--conversation=x'], '--conversation is set by the adapter'),
                              (['--mode', 'plan', '--dangerously-skip-permissions'],
                               '--dangerously-skip-permissions, --mode are set by the adapter'),
                              (['--add-dir', '/shared', '-project=p'], '--add-dir, --project are set by the adapter'),
                              (['--effort', 'high', '--'], 'a bare -- would make'),
                              (['-model=gemini-4-neon-xhigh', '-effort', 'low'], 'model gemini-4-neon-xhigh already names its '
                                                                                 'effort, which agy refuses together with --effort')):
                self.assertIn(why, A.validate({'args': args}) or '', args)
            self.assertIsNone(A.validate({'args': ['--gemini_dir', '/x', '--effort', 'high', '--sandbox']}))
            self.assertIn('use the base model gemini-4-neon with --effort',
                          A.validate({'model': 'gemini-4-neon-high', 'args': ['--effort', 'low']}))
            for ok in ({'model': 'gemini-4-neon', 'args': ['--effort', 'low']}, {'model': 'gemini-4-neon-high', 'args': []},
                       {'model': 'gemini-pro-orchestrator-neon', 'args': ['--effort', 'low']}):
                self.assertIsNone(A.validate(ok), ok)
            for args, want in ((['--effort', 'high', '--gemini_dir', '/x', '--gemini-dir=/y'], ['--gemini-dir=/y']),
                               (['--gemini_dir=/a', '--gemini-dir=/b'], ['--gemini-dir=/b']),
                               (['--gemini_dir=/a', '--gemini_dir', '/b'], ['--gemini_dir', '/b']),
                               (['-gemini_dir', '/a', '--x'], ['-gemini_dir', '/a']), (['--gemini_dir'], [])):
                self.assertEqual(A.dir_args(args), want, args)

    def test_prepare(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / 'input.md').write_text('line one\nline "two" ü\n')
            self.mod.AgyAdapter.prepare({'args': []}, {}, t)
            [line] = (t / 'input.jsonl').read_text().splitlines()
            self.assertEqual(json.loads(line), {'event': 'user', 'message': {'role': 'user', 'content': 'line one\nline "two" ü\n'}})
            # written in place: no temporary file finalize would not know
            self.assertEqual(sorted(x.name for x in t.iterdir()), ['agy-settings.json', 'input.jsonl', 'input.md'])


class RoundUsageTest(unittest.TestCase):
    """A round's token use from the executor's running session total (see round_usage)."""
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def usage(self, meta, total, own=None, earlier=(), session_id=None):
        records = [(Path('/x'), m) for m in earlier]
        with mock.patch.object(self.mod, 'list_tasks', lambda scope=None: records):
            return self.mod.round_usage(meta, total, own, session_id)

    def u(self, i, c, o):
        return {'input': i, 'cached': c, 'output': o}

    def test_first_round_and_resume(self):
        first = {'id': 'a', 'round': 1, 'session_id': 'S', 'exec': {'executor': 'codex'}, 'usage_total': self.u(100, 80, 10)}
        resume = {'id': 'b', 'round': 2, 'resume_session': 'S', 'exec': {'executor': 'codex'}}
        self.assertEqual(self.usage({'round': 1}, self.u(100, 80, 10)), self.u(100, 80, 10))
        self.assertEqual(self.usage(resume, self.u(160, 130, 15), earlier=[first]), self.u(60, 50, 5))
        # another executor's conversation with the same session id does not count
        other = dict(first, exec={'executor': 'claude'})
        self.assertIsNone(self.usage(resume, self.u(160, 130, 15), earlier=[other]))

    def test_gap_or_implausible_difference(self):
        first = {'id': 'a', 'round': 1, 'session_id': 'S', 'exec': {'executor': 'codex'}, 'usage_total': self.u(100, 80, 10)}
        cancelled = {'id': 'b', 'round': 2, 'resume_session': 'S', 'exec': {'executor': 'codex'}, 'status': 'cancelled'}
        third = {'id': 'c', 'round': 3, 'resume_session': 'S', 'exec': {'executor': 'codex'}}
        # the round just before has no total (it may have used tokens): unknown, not 145 - 100 put on this round
        self.assertIsNone(self.usage(third, self.u(145, 100, 20), earlier=[first, cancelled]))
        # the round before asked to resume S but ran on another session (its total is that session's): unknown
        elsewhere = dict(cancelled, usage_total=self.u(220, 200, 15), session_id='B', status='done')
        self.assertIsNone(self.usage(third, self.u(500, 400, 30), earlier=[first, elsewhere]))
        # a total lower than the earlier one (e.g. totals not restored): own, here none
        second = dict(cancelled, usage_total=self.u(100, 80, 10), status='done', session_id='S')
        self.assertIsNone(self.usage(third, self.u(50, 40, 5), earlier=[first, second]))

    def test_agy(self):
        # agy reports each call's own use: a first round counts its total, a resume its own
        first = {'id': 'a', 'round': 1, 'session_id': 'S', 'exec': {'executor': 'agy'}}
        resume = {'id': 'b', 'round': 2, 'resume_session': 'S', 'exec': {'executor': 'agy'}}
        self.assertEqual(self.usage({'round': 1, 'exec': {'executor': 'agy'}}, self.u(100, 80, 5), self.u(100, 80, 5)),
                         self.u(100, 80, 5))
        self.assertEqual(self.usage(resume, self.u(300, 200, 9), self.u(200, 120, 4), [first]), self.u(200, 120, 4))
        self.assertEqual(self.usage({'round': 1, 'exec': {'executor': 'agy'}}, None, self.u(7, 0, 1)), self.u(7, 0, 1))

    def test_claude_and_forks(self):
        first = {'id': 'a', 'round': 1, 'session_id': 'S', 'exec': {'executor': 'claude'}, 'usage_total': self.u(100, 90, 4)}
        resume = {'id': 'b', 'round': 2, 'resume_session': 'S', 'exec': {'executor': 'claude'}}
        # a first claude round: modelUsage covers just this call, subagents included
        self.assertEqual(self.usage({'round': 1, 'exec': {'executor': 'claude'}}, self.u(100, 90, 4), self.u(60, 50, 3)),
                         self.u(100, 90, 4))
        # a claude resume: its total depends on the version and on forks, so this call's own use (main loop)
        self.assertEqual(self.usage(resume, self.u(450, 300, 20), self.u(200, 150, 9), [first]), self.u(200, 150, 9))
        self.assertIsNone(self.usage(resume, self.u(450, 300, 20), None, [first]))
        # a codex resume whose session changed (a fork): the earlier total is another session's, so unknown
        cx_first = dict(first, exec={'executor': 'codex'})
        cx_resume = dict(resume, exec={'executor': 'codex'})
        self.assertIsNone(self.usage(cx_resume, self.u(500, 400, 30), None, [cx_first], session_id='OTHER'))
        self.assertEqual(self.usage(cx_resume, self.u(500, 400, 30), None, [cx_first], session_id='S'), self.u(400, 310, 26))

    def test_claude_models(self):
        claude = {'exec': {'executor': 'claude'}}
        first = {'id': 'a', 'round': 1, 'session_id': 'S', 'status': 'done', **claude,
                 'model_totals': {'opus': self.u(100, 90, 4), 'haiku': self.u(50, 0, 5)}}
        resume = {'id': 'b', 'round': 2, 'resume_session': 'S', **claude}

        def use(meta, totals, own, earlier=()):
            whole = {k: sum(u[k] for u in totals.values()) for k in ('input', 'cached', 'output')}
            with mock.patch.object(self.mod, 'list_tasks', lambda scope=None: [(Path('/x'), m) for m in earlier]):
                return self.mod.round_use(meta, {'usage_total': whole, 'usage_own': own, 'model_totals': totals, 'session_id': 'S'})
        # a first round: all of it, subagents included
        self.assertEqual(use({'round': 1, **claude}, first['model_totals'], self.u(100, 90, 4)),
                         (self.u(150, 90, 9), first['model_totals']))
        # a resume that continues those totals: what they grew by, and only the models it used
        later = {'opus': self.u(300, 280, 10), 'haiku': self.u(50, 0, 5)}
        self.assertEqual(use(resume, later, self.u(200, 190, 6), [first]), (self.u(200, 190, 6), {'opus': self.u(200, 190, 6)}))
        # its subagents count, also on a model that is new
        later = {'opus': self.u(300, 280, 10), 'haiku': self.u(80, 10, 7), 'sonnet': self.u(40, 0, 1)}
        self.assertEqual(use(resume, later, self.u(200, 190, 6), [first]),
                         (self.u(270, 200, 9), {'opus': self.u(200, 190, 6), 'haiku': self.u(30, 10, 2), 'sonnet': self.u(40, 0, 1)}))
        # totals that were not continued (an older claude, an earlier process that did not exit normally) are this call's:
        # what it reports for itself counts, on its model if there is one only
        for totals, models in (({'opus': self.u(200, 190, 6)}, {'opus': self.u(200, 190, 6)}),
                               ({'opus': self.u(200, 190, 6), 'haiku': self.u(20, 0, 1)}, None)):
            self.assertEqual(use(resume, totals, self.u(200, 190, 6), [first]), (self.u(200, 190, 6), models))
            # nor is there anything to compare with
            self.assertEqual(use(resume, totals, self.u(200, 190, 6)), (self.u(200, 190, 6), models))
            for damaged in ({}, *({'model_totals': x} for x in ('x', [1], {}, {'opus': 'x'}, {'opus': {}},
                                                                {'opus': {**self.u(100, 90, 4), 'input': 'x'}}, {'opus': self.u(-9, 0, 0)}))):
                older = {**{k: v for k, v in first.items() if k != 'model_totals'}, **damaged}
                self.assertEqual(use(resume, totals, self.u(200, 190, 6), [older]), (self.u(200, 190, 6), models))
        # a round in between without totals, or on another session, is not what they grew from
        gap = {'id': 'c', 'round': 3, 'resume_session': 'S', **claude}
        self.assertEqual(use(gap, later, self.u(200, 190, 6), [first, resume]), (self.u(200, 190, 6), None))
        self.assertEqual(use(resume, later, self.u(200, 190, 6), [dict(first, session_id='T')]), (self.u(200, 190, 6), None))
        # nor is one that failed: claude may not have continued its totals, and then goes on from those before
        failed = {**resume, 'session_id': 'S', 'status': 'failed', 'model_totals': {'opus': self.u(1, 0, 0)}}
        self.assertEqual(use(gap, {'opus': self.u(300, 280, 10)}, self.u(200, 190, 6), [first, failed]),
                         (self.u(200, 190, 6), {'opus': self.u(200, 190, 6)}))


class TaskSourceTest(unittest.TestCase):
    """What the task browser reads: worker inspections are bounded and stop when the browser leaves."""
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def run_tasks(self, n, inspect, **kw):
        records = [(Path('/x'), {'id': 't%d' % i, 'status': 'running', 'pid': 1}) for i in range(n)]
        self.mod.TaskSource.checked = {}
        with mock.patch.object(self.mod, 'list_tasks', lambda scope=None: records), \
                mock.patch.object(self.mod, 'worker_gone', inspect):
            return self.mod.TaskSource.tasks(**kw)

    def test_stops_when_leaving(self):
        seen = []
        out = self.run_tasks(5, lambda m: seen.append(m['id']) or True, should_stop=lambda: len(seen) >= 1)
        self.assertEqual(seen, ['t0'])
        self.assertEqual([m.get('worker_gone') for _, m in out], [True, None, None, None, None])

    def test_rounds_that_need_no_worker(self):
        # an --async round on another machine goes on without one; the same on this machine is lost with it
        far = {'async': True, 'submitted_at': time.time(), 'child_pid': 2, 'remote': {'nonce': 'n'}}
        records = [(Path('/x'), {'id': 'a', 'status': 'running', 'pid': 1, **far}),
                   (Path('/x'), {'id': 'b', 'status': 'running', 'pid': 1, **far, 'remote': None})]
        self.mod.TaskSource.checked = {}
        with mock.patch.object(self.mod, 'list_tasks', lambda scope=None: records), \
                mock.patch.object(self.mod, 'worker_gone', lambda m: True):
            self.assertEqual([m.get('worker_gone') for _, m in self.mod.TaskSource.tasks()], [None, True])

    def test_time_budget_and_rotation(self):
        seen = []

        def slow(m):
            seen.append(m['id'])
            time.sleep(0.3)
            return False
        self.run_tasks(5, slow)
        self.assertEqual(len(seen), 2)   # 0.5 s budget: the third is not started
        # the next call starts with those never checked
        records = [(Path('/x'), {'id': 't%d' % i, 'status': 'running', 'pid': 1}) for i in range(5)]
        with mock.patch.object(self.mod, 'list_tasks', lambda scope=None: records), \
                mock.patch.object(self.mod, 'worker_gone', slow):
            self.mod.TaskSource.tasks()
        self.assertEqual(seen[2:], ['t2', 't3'])


class CodexHomeTest(unittest.TestCase):
    def test_codex_home(self):
        mod = load_module()
        with mock.patch.dict(os.environ, {'CODEX_HOME': '', 'HOME': ''}):      # as codex: an empty HOME is no home
            self.assertEqual(mod.codex_home(), mod.real_home() / '.codex')
        with mock.patch.dict(os.environ, {'CODEX_HOME': 'rel'}):
            self.assertEqual(mod.codex_home('/w'), Path('/w/rel'))
        with mock.patch.dict(os.environ, {'CODEX_HOME': '/abs'}):
            self.assertEqual(mod.codex_home('/w'), Path('/abs'))


class CodexParseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def parse(self, events, rc=0, last=None, mode='cumulative'):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / 'meta.json').write_text(json.dumps({'codex_usage_mode': mode}))
            (t / 'stdout.txt').write_text('\n'.join(json.dumps(e) for e in events) + '\nnot json\n')
            if last is not None:
                (t / 'last-message.txt').write_text(last)
            return self.mod.CodexAdapter.parse(t, rc)

    START = {'type': 'thread.started', 'thread_id': '01900000-0000-7000-8000-000000000001'}
    PROGRESS = {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'let me look at the files first'}}
    DONE = {'type': 'turn.completed', 'usage': {'input_tokens': 100, 'cached_input_tokens': 80, 'output_tokens': 7}}

    def test_normal(self):
        r = self.parse([self.START, {'type': 'turn.started'}, self.PROGRESS, self.DONE], last='final reply')
        self.assertEqual((r['reply'], r['error']), ('final reply', None))
        self.assertEqual(r['session_id'], self.START['thread_id'])

    def test_progress_then_turn_failed(self):
        r = self.parse([self.START, self.PROGRESS, {'type': 'turn.failed', 'error': {'message': 'boom'}}])
        self.assertEqual(r['error'], 'boom')

    def test_no_turn_completed(self):
        r = self.parse([self.START, self.PROGRESS])
        self.assertIn('turn.completed', r['error'])

    def test_fallback_to_last_agent_message(self):
        final = {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'conclusion'}}
        r = self.parse([self.START, self.PROGRESS, final, self.DONE])
        self.assertEqual((r['reply'], r['error']), ('conclusion', None))

    def test_nonzero_exit(self):
        r = self.parse([self.START, {'type': 'error', 'message': 'token expired'}], rc=1)
        self.assertEqual(r['error'], 'token expired')

    def test_usage_total(self):
        # turn.completed carries the session's running total (input_tokens include the cached ones): the last one counts
        r = self.parse([self.START, self.DONE], last='x')
        self.assertEqual(r['usage_total'], {'input': 100, 'cached': 80, 'output': 7})
        later = {'type': 'turn.completed', 'usage': {'input_tokens': 160, 'cached_input_tokens': 120, 'output_tokens': 9}}
        r = self.parse([self.START, self.DONE, later], last='x')
        self.assertEqual(r['usage_total'], {'input': 160, 'cached': 120, 'output': 9})   # a snapshot, not a sum
        odd = {'type': 'turn.completed', 'usage': {'input_tokens': 'many', 'cached_input_tokens': None, 'output_tokens': 3}}
        self.assertEqual(self.parse([self.START, odd], last='x')['usage_total'], {'input': 0, 'cached': 0, 'output': 3})
        self.assertIsNone(self.parse([self.START, {'type': 'turn.completed'}], last='x')['usage_total'])

    def test_per_turn_usage(self):
        last = {'type': 'turn.completed', 'usage': {'input_tokens': 10, 'cached_input_tokens': 2, 'output_tokens': 3}}
        result = self.parse([self.START, self.DONE, last], last='final', mode='per-turn')
        self.assertEqual(result['usage_total'], {'input': 110, 'cached': 82, 'output': 10})
        self.assertEqual(result['reply'], 'final')
        result = self.parse([self.START, self.DONE, {'type': 'turn.completed'}, last], last='final', mode='per-turn')
        self.assertIsNone(result['usage_total'])
        self.assertIsNone(result['error'])

    def test_usage_probe_versions(self):
        for version, mode in [('0.177.0', 'cumulative'), ('0.172.0-alpha.2', 'cumulative'),
                              ('0.178.0-alpha.1', None), ('0.178.0', 'per-turn'),
                              ('0.180.0+build', 'per-turn'), ('unknown', None)]:
            with self.subTest(version=version), mock.patch.object(
                    self.mod, 'run_capture', return_value=(0, 'codex-cli ' + version, '')):
                self.assertEqual(self.mod.codex_usage_mode({'workdir': '/tmp'}, 'codex'), mode)
        with mock.patch.object(self.mod, 'run_capture', return_value=(1, 'codex-cli 0.178.0', '')):
            self.assertIsNone(self.mod.codex_usage_mode({'workdir': '/tmp'}, 'codex'))

    def test_missing_session_id(self):
        r = self.parse([self.DONE], last='x')
        self.assertIsNone(r['session_id'])
        self.assertIsNone(r['error'])

    def test_command_modes(self):
        C = self.mod.CodexAdapter
        prof = {'executor': 'codex', 'command': None, 'model': 'm', 'args': ['-c', 'model_reasoning_effort="high"']}
        expect = {
            'plan': ['sandbox_mode="read-only"', 'approval_policy="never"', 'approvals_reviewer="user"'],
            'edit': ['sandbox_mode="workspace-write"', 'approval_policy="never"', 'approvals_reviewer="user"'],
            'auto': ['sandbox_mode="workspace-write"', 'approval_policy="on-request"', 'approvals_reviewer="auto_review"'],
        }
        for meta in ({}, {'resume_session': 'S'}):
            for mode in ('plan', 'edit', 'auto', 'danger', None):
                cmd = C.command(prof, {**meta, 'mode': mode}, Path('/t'))
                if mode == 'danger':
                    self.assertIn('--dangerously-bypass-approvals-and-sandbox', cmd)
                    self.assertFalse([a for a in cmd if 'sandbox_mode' in a])
                else:
                    # every key set every round (also on resume, via -c): nothing is inherited from an earlier round
                    self.assertEqual([cmd[k + 1] for k, a in enumerate(cmd) if a == '-c'][:3], expect[mode or 'plan'])
                self.assertNotIn('-s', cmd)
                self.assertEqual(cmd[-1], '-')
                self.assertIn('model_reasoning_effort="high"', cmd)
        res = C.command(prof, {'resume_session': 'S'}, Path('/t'))
        self.assertEqual(res[:3], ['codex', 'exec', 'resume'])
        self.assertEqual(res[-2], 'S')


if __name__ == '__main__':
    unittest.main()
