"""alt-agent tasks: a read-only task browser in the terminal.

alt-agent loads this file only where it needs it: for `alt-agent tasks`, for `alt-agent stats` (the same statistics, as
text or JSON) and to write a round's token use. It passes in what this file needs (for the browser a source with tasks()),
so this file does not import alt-agent. The browser draws full screen on the terminal's alternate screen
(restored on exit) and reads keys one at a time (cbreak mode). It only reads: it never writes a task record, never
reaps and sends no signal. A running task whose worker is gone, or a task with leftover processes, is shown as
needing attention; status or cancel settles it.

Three views: the conversation list (running and failed first, a preview of the selected one below), a
conversation's rounds (reply, prompt, log and details of each), and statistics per profile.
"""
import codecs
import contextlib
import json
import math
import os
import select
import shutil
import signal
import statistics
import sys
import termios
import time
import tty
import unicodedata

REFRESH = 1.5             # seconds between reloads while the browser is open
READ_MAX = 256 * 1024     # at most this much of a file is shown: the end of a log, the start of anything else
RANGES = (('7d', 7), ('30d', 30), ('all', None))
TABS = ('Reply', 'Question', 'Log', 'Info')
FILES = {'Reply': 'reply.md', 'Question': 'input.md', 'Log': 'log.txt'}
ICONS = {'running': ('●', 'yellow'), 'failed': ('✕', 'red'), 'gone': ('✕', 'red'), 'cancelled': ('⊘', 'dim'),
         'done': ('✓', 'green')}
SECTIONS = (('running', 'RUNNING', 'yellow'), ('attention', 'NEEDS ATTENTION', 'red'), ('done', 'DONE', 'green'))
STYLES = {'bold': '1', 'dim': '2', 'cyan': '36', 'green': '32', 'yellow': '33', 'red': '31', 'focus': '1;36',
          'title': '1', 'head': '1;2'}


# --------------------------------------------------------------------------- text

def cwidth(c):
    return 2 if unicodedata.east_asian_width(c) in ('W', 'F') else 0 if unicodedata.combining(c) else 1


def dwidth(s):
    return sum(cwidth(c) for c in s)


def fit(s, w):
    """s cut to w columns; a cut ends in … so it shows that something is missing."""
    s = s.replace('\n', ' ')
    if dwidth(s) <= w:
        return s
    if w < 1:
        return ''
    out, used = [], 0
    for c in s:
        cw = dwidth(c)
        if used + cw > w - 1:
            break
        out.append(c)
        used += cw
    return ''.join(out) + '…'


def pad(s, w, right=False):
    """s fitted to exactly w columns, padded on the right (or, with right, on the left)."""
    s = fit(s, w)
    gap = ' ' * (w - dwidth(s))
    return gap + s if right else s + gap


def clean(text):
    """Text from a task file made safe to draw: control characters (an escape sequence in a reply would act on the
    terminal) become spaces or are dropped; tabs become spaces. Line breaks are kept."""
    out = []
    for c in text.replace('\r\n', '\n').expandtabs(4):
        o = ord(c)
        if c == '\n':
            out.append(c)
        elif o < 0x20 or 0x7f <= o < 0xa0:
            out.append(' ' if c == '\r' else '')
        else:
            out.append(c)
    return ''.join(out)


def wrap_lines(text, w):
    """text broken into lines of at most w columns: after a space when one is in the second half of the line, else
    mid-word. One pass over the text, so a long line costs no more than its length."""
    w = max(w, 8)
    out = []
    for line in text.split('\n'):
        start = used = 0            # the line being built: line[start:i], used columns wide
        space, space_used = -1, 0   # the last space in it, and the columns up to and including it
        for i, c in enumerate(line):
            cw = cwidth(c)
            if used + cw > w and i > start:
                if space >= start and space_used > w // 2:
                    out.append(line[start:space].rstrip())
                    start, used = space + 1, used - space_used
                else:
                    out.append(line[start:i])
                    start, used = i, 0
                space = -1
            used += cw
            if c == ' ':
                space, space_used = i, used
        out.append(line[start:])
    return out


def num(v):
    """A number from a record; anything else (a damaged record) counts as 0."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and -1e15 < v < 1e15 else 0.0


def fmt_dur(sec):
    sec = int(max(0, sec or 0))
    if sec < 60:
        return '%ds' % sec
    if sec < 3600:
        return '%dm %02ds' % divmod(sec, 60)
    return '%dh %02dm' % (sec // 3600, sec % 3600 // 60)


def fmt_tokens(n):
    if n is None:
        return '–'
    if n < 1000:
        return str(int(n))
    if n < 10000:
        return '%.1fk' % (n / 1000)
    if n < 1000000:
        return '%dk' % round(n / 1000)
    return '%.1fM' % (n / 1000000)


def fmt_size(n):
    return '%d B' % n if n < 1024 else '%d KB' % round(n / 1024) if n < 1024 ** 2 else '%.1f MB' % (n / 1024 ** 2)


def fmt_when(t, now):
    """Today: the time; this year: month-day and time; earlier: the date."""
    lt, ln = time.localtime(t), time.localtime(now)
    if lt[:3] == ln[:3]:
        return time.strftime('%H:%M', lt)
    return time.strftime('%m-%d %H:%M' if lt.tm_year == ln.tm_year else '%Y-%m-%d', lt)


def tokens_text(u):
    return 'input %s · output %s · cached %s (%s)' % (*(fmt_tokens(num(u.get(k))) for k in ('input', 'output', 'cached')),
                                                      cached_pct(u))


def use_cells(u):
    """Input, output, cached and the cache hit rate, for a table."""
    return [fmt_tokens(u[k]) if u else '–' for k in ('input', 'output', 'cached')] + [cached_pct(u)]


def add_use(a, b):
    return {k: int(max(0, num((a or {}).get(k))) + max(0, num(b.get(k)))) for k in ('input', 'cached', 'output')}


def cached_pct(u):
    """The cache hit rate: how much of the input was read from the prompt cache."""
    return '%.1f%%' % (100.0 * num(u.get('cached')) / num(u['input'])) if u and num(u.get('input')) else '–'


def sound(m):
    """A round's record without the fields that are not what they should be: a damaged one must not end the browser or the
    statistics."""
    out = {k: v for k, v in m.items() if v is None or (
        isinstance(v, str) if k in ('id', 'profile', 'tier', 'mode', 'status', 'label', 'workdir', 'question_head', 'session_id',
                                    'resume_session', 'preset_session', 'record', 'error')
        else 0 <= num(v) < 1e11 if k in ('submitted_at', 'started_at', 'ended_at')   # what localtime() takes
        else isinstance(v, dict) if k in ('exec', 'remote', 'usage', 'usage_total', 'models') else True)}
    ran = out.get('exec') or {}
    if any(not isinstance(ran.get(k), (str, type(None))) for k in ('executor', 'model')):
        out.pop('exec')
    return out


def round_tokens(m):
    """A round's token use, recorded in meta.json when it ended (None: not reported)."""
    return m.get('usage') or None


def round_models(m):
    """{model: token use} of a round; the model is None where it is unknown. {} if the round reported no token use. A record
    from before 0.7.0 has no models: the profile's model stands in, but not claude's, which may be an alias (claude may
    serve another model for it)."""
    m = sound(m)
    u, models, ran, out = round_tokens(m), m.get('models') or {}, m.get('exec') or {}, {}
    if not u:
        return {}
    if not models or not all(isinstance(x, dict) for x in models.values()):
        models = {(ran.get('model') if ran.get('executor') != 'claude' else None) or '': u}
    for name, x in models.items():
        name = ' '.join(clean(name).split()) or None
        out[name] = add_use(out.get(name), x)
    return out


def tokens_line(m):
    """A round's token use as alt-agent prints it: per model, most input first."""
    return '; '.join(' · '.join(([name] if name else []) + [tokens_text(u)])
                     for name, u in sorted(round_models(m).items(), key=lambda kv: -num(kv[1].get('input'))))


def read_file(path, tail=False):
    """(text, cut): at most READ_MAX bytes of the file, its end with tail, else its start. None if it is missing."""
    try:
        with open(path, 'rb') as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - READ_MAX) if tail else 0)
            data = f.read(READ_MAX)
    except OSError:
        return None, False
    text = data.decode('utf-8', 'replace')
    if tail and size > READ_MAX:
        text = text.split('\n', 1)[-1]   # the first line was probably cut in the middle
    return clean(text), size > READ_MAX


def profile_text(m):
    """The profile name, with its executor when the name does not already say it (e.g. opus (claude))."""
    name, executor = m.get('profile') or '-', (m.get('exec') or {}).get('executor')
    return name if not executor or executor == name else '%s (%s)' % (name, executor)


def first_line(path):
    text, _ = read_file(path)
    return next((ln.strip() for ln in (text or '').split('\n') if ln.strip()), '')


def log_name(tdir):
    """The log to show: that of an --async round on another machine is in a file of its own until it is over."""
    return 'remote.log' if (tdir / 'remote.log').exists() else 'log.txt'


def tab_file(tab, tdir):
    """The file a tab other than Info shows."""
    return tdir / (log_name(tdir) if tab == 'Log' else FILES[tab])


def activity(tdir, now):
    """What a running helper has written so far, as facts: size and age of its output files."""
    parts = []
    for name in ('stdout.txt', log_name(tdir)):
        try:
            st = (tdir / name).stat()
        except OSError:
            continue
        label = 'stdout' if name == 'stdout.txt' else 'log'
        parts.append('%s %s, written %s ago' % (label, fmt_size(st.st_size), fmt_dur(now - st.st_mtime))
                     if st.st_size else '%s empty' % label)
    return ' · '.join(parts) or 'no output yet'


# --------------------------------------------------------------------------- conversations and statistics

class Conversation:
    """The rounds of one conversation: those sharing the executor's session (a first round without a session yet,
    e.g. one still running or one that failed, stands alone). Grouping by session rather than by following
    resume_of keeps a conversation together when cleanup has removed its earlier rounds."""

    def __init__(self, key):
        self.key, self.rounds = key, []   # rounds: (task directory, meta), oldest first

    @property
    def latest(self):
        return self.rounds[-1][1]

    @property
    def status(self):
        """running; gone (a round is recorded as running, but its worker process is gone: status or cancel settles
        it); else the latest round's status."""
        live = [m for _, m in self.rounds if m.get('status') == 'running']
        if any(not m.get('worker_gone') for m in live):
            return 'running'
        return 'gone' if live else self.latest.get('status') or 'done'

    @property
    def section(self):
        if self.status == 'running':
            return 'running'
        if self.status in ('gone', 'failed') or any(m.get('reap_pending') for _, m in self.rounds):
            return 'attention'
        return 'done'

    @property
    def last_activity(self):
        return max(num(m.get('ended_at')) or num(m.get('started_at')) or num(m.get('submitted_at')) for _, m in self.rounds)

    @property
    def label(self):
        return next((m['label'] for _, m in reversed(self.rounds) if m.get('label')), '')

    def matches(self, query):
        hay = ' '.join(str(m.get(k) or '') for _, m in self.rounds
                       for k in ('id', 'label', 'profile', 'tier', 'mode', 'workdir', 'question_head')).lower()
        return all(word in hay for word in query.lower().split())


def conversation_key(meta):
    sid = meta.get('resume_session') or meta.get('session_id') or meta.get('preset_session')
    executor = (meta.get('exec') or {}).get('executor') or ''
    return ('session', executor, sid) if sid else ('task', meta.get('id'))


def conversations(pairs):
    """[Conversation] from (task directory, meta) pairs, most recent activity first."""
    by_key = {}
    for d, m in pairs:
        m = sound(m)
        if m.get('id'):
            by_key.setdefault(conversation_key(m), Conversation(conversation_key(m))).rounds.append((d, m))
    for c in by_key.values():
        c.rounds.sort(key=lambda r: (num(r[1].get('round')) or 1, num(r[1].get('submitted_at'))))
    return sorted(by_key.values(), key=lambda c: c.last_activity, reverse=True)


def percentile(sorted_values, p):
    return sorted_values[max(0, math.ceil(p * len(sorted_values)) - 1)]


def stats(convs, days, now):
    """Statistics of the rounds submitted in the last days days (None: all)."""
    since = now - days * 86400 if days else None
    rounds = [(d, m) for c in convs for d, m in c.rounds if since is None or num(m.get('submitted_at')) >= since]
    profiles, per_day, tiers, modes = {}, {}, {}, {}
    for d, m in rounds:
        p = profiles.setdefault(m.get('profile') or '-', {'rounds': 0, 'done': 0, 'failed': 0, 'cancelled': 0,
                                                          'durations': [], 'usage': None, 'with_usage': 0, 'models': {}})
        p['rounds'] += 1
        st = m.get('status')
        if st in ('done', 'failed', 'cancelled'):
            p[st] += 1
        if st == 'done':
            p['durations'].append(num(m.get('ended_at')) - (num(m.get('started_at')) or num(m.get('submitted_at'))))
        u = round_tokens(m)
        if u:
            p['with_usage'] += 1
            p['usage'] = add_use(p['usage'], u)
            for name, x in round_models(m).items():   # a round that used two models counts for both
                p['models'][name] = {'rounds': p['models'].get(name, {}).get('rounds', 0) + 1,
                                     **add_use(p['models'].get(name), x)}
        day = time.strftime('%m-%d', time.localtime(num(m.get('submitted_at'))))
        per_day[day] = per_day.get(day, 0) + 1
        tiers[m.get('tier') or '-'] = tiers.get(m.get('tier') or '-', 0) + 1
        modes[m.get('mode') or 'plan'] = modes.get(m.get('mode') or 'plan', 0) + 1
    for p in profiles.values():
        p['durations'].sort()
    durations = sorted(x for p in profiles.values() for x in p['durations'])
    ended = sum(p['done'] + p['failed'] + p['cancelled'] for p in profiles.values())
    return {
        'rounds': len(rounds),
        'conversations': sum(1 for c in convs if any(since is None or num(m.get('submitted_at')) >= since for _, m in c.rounds)),
        'done_pct': 100.0 * sum(p['done'] for p in profiles.values()) / ended if ended else None,
        'median': statistics.median(durations) if durations else None,
        'input': sum((p['usage'] or {}).get('input', 0) for p in profiles.values()),
        'with_usage': sum(p['with_usage'] for p in profiles.values()),
        'profiles': sorted(profiles.items(), key=lambda kv: -kv[1]['rounds']),
        'per_day': sorted(per_day.items()),
        'tiers': tiers, 'modes': modes,
        'resumed': sum(1 for _, m in rounds if num(m.get('round')) > 1),
    }


UNKNOWN = '(unknown)'


def model_rows(s):
    """(profile, model or a label, rounds, token use or None) for each profile's models, most input first, then its rounds
    without token use."""
    out = []
    for name, p in s['profiles']:
        out += [(name, model or UNKNOWN, x['rounds'], x)
                for model, x in sorted(p['models'].items(), key=lambda kv: (-kv[1]['input'], kv[0] or ''))]
        if p['with_usage'] < p['rounds']:
            out.append((name, '(no token count)', p['rounds'] - p['with_usage'], None))
    return out


def stats_notes(s):
    """What the numbers leave out."""
    out = []
    if s['with_usage'] < s['rounds']:
        out.append('token use known for %d of %d rounds: command profiles report none, nor do rounds that are still running, '
                   'were stopped before they reported it, or ended before alt-agent recorded it' % (s['with_usage'], s['rounds']))
    if any(None in p['models'] for _, p in s['profiles']):
        out.append('%s: the model is not in the record: one from before 0.7.0, of codex on another machine (set model in that '
                   'profile to have it shown), or of a claude round whose models could not be told apart' % UNKNOWN)
    return out


def table(rows, left=1):
    """Lines of aligned columns; the first left ones to the left, the others to the right."""
    widths = [max(dwidth(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ['  '.join(pad(c, w, right=i >= left) for i, (c, w) in enumerate(zip(r, widths))).rstrip() for r in rows]


def stats_text(pairs, days, now):
    """alt-agent stats: token use per profile and model of the rounds in (task directory, meta) pairs."""
    s = stats(conversations(pairs), days, now)
    head = '%s: %d rounds in %d conversations' % ('last %g days' % days if days else 'all records', s['rounds'], s['conversations'])
    if not s['rounds']:
        return head
    rows, last = [('profile', 'model', 'rounds', 'input', 'output', 'cached', 'hit rate')], None
    for profile, model, n, u in model_rows(s):
        rows.append((clean(profile) if profile != last else '', model, str(n), *use_cells(u)))
        last = profile
    if len(rows) > 2 and s['with_usage']:
        total = None
        for _, p in s['profiles']:
            total = add_use(total, p['usage'] or {})
        rows.append(('total', '', str(s['rounds']), *use_cells(total)))
    return '\n'.join([head] + table(rows, left=2) + ['note: ' + x for x in stats_notes(s)])


def stats_json(pairs, days, now):
    """alt-agent stats --json: the same, with exact numbers. input includes cached; a model that is unknown is null."""
    s = stats(conversations(pairs), days, now)
    return json.dumps({
        'days': days or None, 'rounds': s['rounds'], 'conversations': s['conversations'], 'rounds_with_usage': s['with_usage'],
        'profiles': [{
            'profile': name, 'rounds': p['rounds'], 'done': p['done'], 'failed': p['failed'], 'cancelled': p['cancelled'],
            'rounds_with_usage': p['with_usage'], 'usage': p['usage'],
            'models': [{'model': model, **x} for model, x in sorted(p['models'].items(), key=lambda kv: (-kv[1]['input'], kv[0] or ''))],
        } for name, p in s['profiles']],
    }, ensure_ascii=False, indent=1)


# --------------------------------------------------------------------------- terminal

class Stop(Exception):
    """An exit signal arrived: leave, from a point where the cleanup can run whole."""


class Term:
    """Full-screen drawing on the alternate screen; keys read one at a time. Input and output go through the
    browser's own non-blocking descriptors of the terminal, so neither a terminal that stops taking output (e.g. an
    SSH client that stopped reading) nor input that vanishes before it is read (Ctrl-C flushes typed keys) can hold
    it: every wait is a select that also watches a pipe. Signals only set a flag and write to that pipe
    (signal.set_wakeup_fd): a resize redraws, an exit signal leaves (Stop)."""

    def __init__(self, wake=None, inp=None, out=None):
        self.fd = sys.stdin.fileno()   # for the terminal mode
        self.inp = inp if inp is not None else self.fd
        self.out = out if out is not None else sys.stdout.fileno()
        self.wake = wake
        self.stopping = False    # set by an exit signal
        self.pending = ''
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.color = not os.environ.get('NO_COLOR')

    def size(self):
        return shutil.get_terminal_size((80, 24))

    def woken(self, ready):
        if self.wake in ready:
            with contextlib.suppress(OSError):
                os.read(self.wake, 64)

    def write(self, s, deadline=None):
        """Write s, waiting while the terminal takes no more. Without a deadline, an exit signal abandons the write
        (Stop); with one (leaving), the write gives up at the deadline. Returns whether all of s was written."""
        data = s.encode('utf-8', 'replace')
        while data:
            if self.stopping and deadline is None:
                raise Stop
            try:
                data = data[os.write(self.out, data):]
                continue
            except BlockingIOError:
                pass
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return False
            self.woken(select.select([self.wake] if self.wake is not None else [], [self.out], [], left)[0])
        return True

    def styled(self, text, style):
        return '\x1b[%sm%s\x1b[0m' % (STYLES[style], text) if style and self.color else text

    def render(self, parts, w):
        """One line from (text, style) parts, cut to w columns. Every piece of text passes through clean() here, so
        nothing read from a task record (a reply, an error, a label, a path) can send a control sequence."""
        out = []
        for text, style in parts:
            text = clean(text).replace('\n', ' ')
            shown = fit(text, w)
            out.append(self.styled(shown, style))
            w -= dwidth(shown)
            if shown != text or w <= 0:   # cut: the parts after it would not fit
                break
        return ''.join(out)

    def draw(self, lines):
        """lines: lists of (text, style) parts. One write per frame, from the top left, each line clearing the rest
        of the old one; \\e[?2026h/l asks the terminal to show the frame at once (others ignore it)."""
        cols, rows = self.size()
        body = '\x1b[K\r\n'.join(self.render(p, cols - 1) for p in lines[:rows])
        self.write('\x1b[?2026h\x1b[H' + body + '\x1b[K\x1b[J\x1b[?2026l')

    def getch(self, timeout=None):
        while not self.pending:
            fds = [self.inp] + ([self.wake] if self.wake is not None else [])
            ready = select.select(fds, [], [], timeout)[0]
            if not ready:
                return None
            if self.wake in ready:
                self.woken(ready)
                if self.stopping:
                    raise Stop
                return 'resize'
            try:
                data = os.read(self.inp, 256)
            except BlockingIOError:   # the input went away after select saw it (e.g. flushed by Ctrl-C): wait again
                continue
            except OSError:            # the terminal is gone
                raise EOFError
            if not data:
                raise EOFError
            self.pending += self.decoder.decode(data)
        c, self.pending = self.pending[0], self.pending[1:]
        return c

    def key(self, timeout=None):
        c = self.getch(timeout)
        if c is None or c == 'resize':
            return c
        if c == '\x1b':
            nxt = self.getch(0.05)
            if nxt is None:
                return 'esc'
            if nxt not in '[O':
                return ''   # Alt+key: ignored
            seq = ''
            while True:
                c = self.getch(0.05)
                if c is None or c == 'resize':
                    break
                seq += c
                if c.isalpha() or c == '~':
                    break
            return {'A': 'up', 'B': 'down', 'C': 'right', 'D': 'left', 'H': 'home', 'F': 'end', 'Z': 'btab', '1~': 'home',
                    '7~': 'home', '4~': 'end', '8~': 'end', '5~': 'pgup', '6~': 'pgdn'}.get(seq, '')
        return {'\r': 'enter', '\n': 'enter', '\x7f': 'backspace', '\x08': 'backspace', '\t': 'tab', '\x15': 'ctrl-u'}.get(c, c)


def rule(cols):
    return [('  ' + '─' * max(0, cols - 4), 'dim')]


def spread(left, right, cols):
    """A line with left parts at the start and right parts ending near the right edge."""
    lw = sum(dwidth(t) for t, _ in left)
    rw = sum(dwidth(t) for t, _ in right)
    gap = cols - 3 - lw - rw
    return left + ([(' ' * gap, '')] + right if gap >= 2 else [])


# --------------------------------------------------------------------------- the browser

class Browser:
    def __init__(self, term, source):
        self.t, self.src = term, source
        self.convs, self.view = [], 'list'
        self.sel_key, self.top = None, 0               # list: the selected conversation and the first body line shown
        self.query, self.searching = '', False
        self.round_i, self.tab, self.scroll, self.follow = 0, 0, 0, False   # detail view
        self.range_i, self.stats_scroll = 1, 0         # stats: 30 days
        self.flash = ''
        self.text_cache = {}                           # (task id, section) -> (what it was made from, wrapped lines)

    # ---- data

    def reload(self):
        self.convs = conversations(self.src.tasks(lambda: self.t.stopping))

    def shown(self):
        convs = [c for c in self.convs if not self.query or c.matches(self.query)]
        order = {s: i for i, (s, _, _) in enumerate(SECTIONS)}
        return sorted(convs, key=lambda c: order[c.section])   # stable: most recent first within a section

    def selected(self, convs):
        for i, c in enumerate(convs):
            if c.key == self.sel_key:
                return i
        return 0 if convs else None

    def current(self):
        """The conversation open in the detail view, and its selected round (task directory, meta)."""
        conv = next((c for c in self.convs if c.key == self.sel_key), None)
        if not conv:
            return None, None
        self.round_i = min(self.round_i, len(conv.rounds) - 1)
        return conv, conv.rounds[self.round_i]

    # ---- loop

    def run(self):
        """Returns a path to print after the screen is restored (p), or None."""
        self.reload()
        while True:
            self.draw()
            k = self.t.key(REFRESH)
            if k is None:
                self.reload()
                continue
            if k == 'resize':
                continue
            self.flash = ''
            done = (self.list_key if self.view == 'list' else self.detail_key if self.view == 'detail' else self.stats_key)(k)
            if done is not None:
                return done or None

    def draw(self):
        cols, rows = self.t.size()
        if cols < 50 or rows < 14:
            self.t.draw([[('  the terminal is too small for alt-agent tasks (%dx%d; at least 50x14)' % (cols, rows), 'yellow')],
                         [('  q quit', 'dim')]])
            return
        self.t.draw((self.list_lines if self.view == 'list' else self.detail_lines if self.view == 'detail' else self.stats_lines)(cols, rows))

    # ---- list view

    def row(self, conv, selected, cols, now):
        status = conv.status
        icon, style = ICONS.get(status, ('?', ''))
        m = conv.latest
        if status == 'running':
            run = next(m2 for _, m2 in conv.rounds if m2.get('status') == 'running' and not m2.get('worker_gone'))
            when = 'running  %s' % fmt_dur(now - (num(run.get('started_at')) or num(run.get('submitted_at')) or now))
        elif status == 'gone':
            when = 'worker gone'
        else:
            when = fmt_when(num(m.get('ended_at')) or num(m.get('submitted_at')), now)
            if any(x.get('reap_pending') for _, x in conv.rounds):
                when = 'processes left  ' + when
            elif status in ('failed', 'cancelled'):
                when = '%s  %s' % (status, when)
        wide = cols >= 76
        label_w = max(12, min(26, cols - (62 if wide else 52)))
        parts = [('  ', ''), ('›' if selected else ' ', 'focus'), (' ', ''), (icon, style), ('  ', ''),
                 (pad(conv.label or '(no label)', label_w), 'focus' if selected else ('dim' if not conv.label else '')),
                 ('   ' + pad(m.get('profile') or '-', 8), '')]
        if wide:
            parts.append(('   ' + pad(m.get('tier') or '-', 6), 'dim'))
        parts += [('   ' + pad('%s/%s' % (m.get('round') or 1, m.get('max_rounds') or '?'), 5, right=True), ''),
                  ('   ' + when, 'red' if conv.section == 'attention' else 'dim')]
        return parts

    def preview(self, conv, cols, now):
        if not conv:
            return [[('', '')]] * 3
        d, m = conv.rounds[-1]
        head = ' · '.join(x for x in (conv.label or '(no label)', m.get('tier'), m.get('profile'), m.get('mode') or 'plan') if x)
        st = m.get('status')
        if m.get('worker_gone'):
            answer, style = 'its worker process is gone; alt-agent status %s records it as failed' % m.get('id'), 'red'
        elif m.get('reap_pending'):
            answer, style = ('%s, but processes are not confirmed to have exited; alt-agent cancel %s retries'
                             % (st, m.get('id'))), 'red'
        elif st == 'running':
            answer, style = activity(d, now), 'yellow'
        elif st in ('failed', 'cancelled'):
            answer, style = '%s: %s' % (st, m.get('error') or 'no reply'), 'red'
        else:
            answer, style = first_line(d / 'reply.md') or '(no reply text)', ''
        return [[('  ', ''), (head, 'bold'), ('  ·  ' + (m.get('workdir') or ''), 'dim')],
                [('  Q  ', 'dim'), (m.get('question_head') or '', '')],
                [('  A  ', 'dim'), (answer, style)]]

    def list_lines(self, cols, rows):
        now = time.time()
        convs = self.shown()
        sel = self.selected(convs)
        if sel is not None:
            self.sel_key = convs[sel].key
        total = sum(len(c.rounds) for c in self.convs)
        running = sum(1 for c in self.convs if c.status == 'running')
        right = '%d conversations · %d rounds' % (len(self.convs), total) + (' · %d running' % running if running else '')
        lines = [spread([('  alt-agent tasks', 'title')], [('all scopes · ' + right, 'dim')], cols), rule(cols)]
        body, sel_line = [], 0
        for name, title, style in SECTIONS:
            group = [c for c in convs if c.section == name]
            if not group:
                continue
            body.append([('  %s ' % title, 'head'), (str(len(group)), style)])
            for c in group:
                if c.key == self.sel_key:
                    sel_line = len(body)
                body.append(self.row(c, c.key == self.sel_key, cols, now))
        if not convs:
            body.append([('  no tasks match "%s"' % self.query if self.query else '  no tasks yet', 'dim')])
        height = rows - 8
        if sel_line < self.top + 1:
            self.top = max(0, sel_line - 1)   # keep the section title above the selection in view when possible
        elif sel_line >= self.top + height:
            self.top = sel_line - height + 1
        self.top = max(0, min(self.top, max(0, len(body) - height)))
        shown = body[self.top:self.top + height]
        if self.top + height < len(body):
            shown[-1] = [('       … %d more below' % (len(body) - self.top - height + 1), 'dim')]
        lines += shown + [[('', '')]] * (height - len(shown))
        lines += [rule(cols)] + self.preview(convs[sel] if sel is not None else None, cols, now) + [rule(cols)]
        if self.searching:
            lines.append([('  / ', 'focus'), (self.query, ''), ('▏', 'focus'), ('     enter keep · esc clear', 'dim')])
        else:
            keys = '  ↑↓ move   enter open   / search   t stats   q quit'
            if self.query:
                keys = '  search: "%s" (esc clears)   ' % self.query + keys.strip()
            lines.append([(self.flash, 'yellow')] if self.flash else [(keys, 'dim')])
        return lines

    def list_key(self, k):
        convs = self.shown()
        sel = self.selected(convs)
        if self.searching:
            if k == 'enter':
                self.searching = False
            elif k == 'esc':
                self.searching, self.query = False, ''
            elif k == 'backspace':
                self.query = self.query[:-1]
            elif k == 'ctrl-u':
                self.query = ''
            elif len(k) == 1 and k.isprintable():
                self.query += k
            elif k in ('up', 'down'):
                self.searching = False
                return self.list_key(k)
            return None
        if k in ('q', '\x03'):
            return ''
        if k == '/':
            self.searching = True
        elif k == 'esc' and self.query:
            self.query = ''
        elif k == 't':
            self.view = 'stats'
        elif sel is not None and k in ('up', 'k', 'down', 'j', 'pgup', 'pgdn', 'home', 'end', 'g', 'G'):
            step = {'up': -1, 'k': -1, 'down': 1, 'j': 1, 'pgup': -10, 'pgdn': 10}.get(k)
            i = (sel + step) if step else (0 if k in ('home', 'g') else len(convs) - 1)
            self.sel_key = convs[max(0, min(len(convs) - 1, i))].key
        elif sel is not None and k in ('enter', 'right', 'l'):
            self.view, self.round_i, self.tab = 'detail', len(convs[sel].rounds) - 1, 0
            self.open_tab()
        return None

    # ---- detail view

    def open_tab(self):
        """Start a section at the top, or at the end for the log of a running round (then follow it)."""
        _, r = self.current()
        self.scroll = 0
        self.follow = bool(r) and TABS[self.tab] == 'Log' and r[1].get('status') == 'running'

    def info_lines(self, d, m, width):
        now = time.time()
        start = num(m.get('started_at')) or num(m.get('submitted_at'))
        end = num(m.get('ended_at')) or (now if m.get('status') == 'running' else start)
        u = round_tokens(m)
        files = []
        for name in ('stdout.txt', log_name(d), 'reply.md', 'input.md'):
            with contextlib.suppress(OSError):
                files.append('%s %s' % (name, fmt_size((d / name).stat().st_size)))
        rows = [
            [('Task', m.get('id') or '')],
            [('Status', m.get('status') or ''), ('Mode', m.get('mode') or 'plan'), ('Record', m.get('record') or 'full')],
            [('Submitted', time.strftime('%m-%d %H:%M:%S', time.localtime(num(m.get('submitted_at'))))),
             ('Duration', fmt_dur(end - start) if start else '–'),
             ('Exit code', '–' if m.get('exit_code') is None else str(m.get('exit_code')))],
            [('Profile', profile_text(m))],
            [('Session', m.get('session_id') or m.get('resume_session') or m.get('preset_session') or '–')],
            [('Workdir', m.get('workdir') or '')],
            [('Directory', str(d))],
            [('Files', ' · '.join(files) or 'none')],
            [('Tokens', tokens_text(u) if u else '– (not reported)')],
        ]
        models = round_models(m)
        if len(models) > 1:
            rows += [[('Model', '%s: %s' % (name or UNKNOWN, tokens_text(x)))]
                     for name, x in sorted(models.items(), key=lambda kv: -num(kv[1].get('input')))]
        elif models:
            rows.append([('Model', next(iter(models)) or UNKNOWN)])
        if isinstance(m.get('usage_total'), dict):
            if (m.get('exec') or {}).get('executor') == 'codex':   # the one executor whose total continues the session
                rows.append([('Session', 'total so far: ' + tokens_text(m['usage_total']))])
        if m.get('worker_gone'):
            rows.append([('Note', 'recorded as running, but its worker process is gone; alt-agent status %s records it as failed'
                                  % m.get('id'))])
        elif m.get('status') == 'running' and m.get('async') and m.get('remote'):
            rows.append([('Note', 'runs on %s by itself; what is shown is as of the last look: alt-agent status %s takes another'
                                  % (clean(str(m['remote'].get('host'))), m.get('id')))])
        for key in ('error', 'warning', 'reap_error'):
            if m.get(key):
                rows.append([({'error': 'Error', 'warning': 'Note', 'reap_error': 'Reaping'}[key], clean(str(m[key])))])
        out = []
        for row in rows:
            if len(row) > 1 and width >= 78:
                out.append(''.join(pad(k, 12) + pad(v, 18) for k, v in row).rstrip())
            else:
                for k, v in row:
                    first, *rest = wrap_lines(v, width - 12)
                    out.append(pad(k, 12) + first)
                    out += [' ' * 12 + x for x in rest]
        return out

    def content(self, d, m, width):
        """The selected section's lines, wrapped to width."""
        tab = TABS[self.tab]
        if tab == 'Info':
            return self.info_lines(d, m, width)
        path = tab_file(tab, d)
        name = path.name
        try:
            st = path.stat()
            stamp = (st.st_mtime, st.st_size)
        except OSError:
            stamp = None
        made_from = (name, stamp, m.get('status'), width)
        cached = self.text_cache.get((m.get('id'), tab))
        if cached and cached[0] == made_from:
            return cached[1]
        status = m.get('status')
        lean = m.get('record') == 'lean' and status != 'running'
        text, cut = read_file(path, tail=(tab == 'Log')) if stamp else (None, False)
        if tab == 'Reply' and status == 'running':
            text, cut = '(still running)', False
        elif tab == 'Reply' and status != 'done':
            text, cut = '(no reply: the round %s)\n\n%s' % (status, clean(m.get('error') or '')), False
        elif text is None:
            text = '(dropped: record = lean)' if lean else '(no %s)' % name
        elif tab == 'Log' and not text.strip():
            executor = (m.get('exec') or {}).get('executor')
            text = '(empty%s)' % ('; %s writes its progress as JSON events to stdout.txt' % executor
                                  if executor in ('codex', 'agy') else '')
        if cut and tab == 'Log':
            text = '(… only the last %d KB is shown)\n\n' % (READ_MAX // 1024) + text
        elif cut:
            text += '\n\n(… only the first %d KB is shown)' % (READ_MAX // 1024)
        lines = wrap_lines(text.rstrip('\n'), width)
        # only the latest snapshot of this round's sections: a log that keeps growing replaces its entry
        self.text_cache = {k: v for k, v in self.text_cache.items() if k[0] == m.get('id')}
        self.text_cache[(m.get('id'), tab)] = (made_from, lines)
        return lines

    def detail_lines(self, cols, rows):
        conv, r = self.current()
        if not conv:
            self.view = 'list'
            return self.list_lines(cols, rows)
        d, m = r
        latest = conv.latest
        right = '%s · %s · %s/%s rounds' % (latest.get('tier') or '-', latest.get('profile') or '-',
                                           latest.get('round') or 1, latest.get('max_rounds') or '?')
        lines = [spread([('  ' + (conv.label or '(no label)'), 'title')], [(right, 'dim')], cols),
                 [('  ' + (m.get('workdir') or ''), 'dim')], rule(cols)]
        rounds = [('  Round  ', 'dim')]
        for i, (_, rm) in enumerate(conv.rounds):
            icon, style = ICONS.get('gone' if rm.get('worker_gone') else rm.get('status'), ('?', ''))
            n = str(rm.get('round') or i + 1)
            rounds += [('[%s %s]' % (n, icon) if i == self.round_i else ' %s %s ' % (n, icon), 'focus' if i == self.round_i else style),
                       ('  ', '')]
        lines.append(spread(rounds, [('← → round', 'dim')], cols))
        tabs, under, at = [('  ', '')], '', 2
        for i, name in enumerate(TABS):
            tabs += [(name, 'focus' if i == self.tab else 'dim'), ('     ', '')]
            if i == self.tab:
                under = ' ' * at + '─' * len(name)
            at += len(name) + 5
        lines += [spread(tabs, [('tab section', 'dim')], cols), [(under, 'focus')]]
        width = cols - 6
        body = self.content(d, m, width)
        height = rows - 10
        bottom = max(0, len(body) - height)
        if self.follow:
            self.scroll = bottom
        self.scroll = max(0, min(self.scroll, bottom))
        shown = body[self.scroll:self.scroll + height]
        lines += [[('  ' + x, '')] for x in shown] + [[('', '')]] * (height - len(shown))
        u = round_tokens(m)
        start = num(m.get('started_at')) or num(m.get('submitted_at'))
        end = num(m.get('ended_at')) or time.time()
        facts = [m.get('status') or '?', fmt_dur(end - start) if start else '–']
        if u:
            facts += ['in ' + fmt_tokens(num(u.get('input'))), 'cached ' + cached_pct(u), 'out ' + fmt_tokens(num(u.get('output')))]
        pos = 'lines %d–%d / %d' % (self.scroll + 1 if body else 0, self.scroll + len(shown), len(body))
        lines += [rule(cols), spread([('  ' + '  ·  '.join(facts), 'dim')], [(pos, 'dim')], cols)]
        keys = '  ↑↓ scroll   g/G top/bottom   p print path   esc back   q quit'
        lines.append([(self.flash, 'yellow')] if self.flash else [(keys, 'dim')])
        return lines

    def detail_key(self, k):
        conv, r = self.current()
        if not conv:
            self.view = 'list'
            return None
        cols, rows = self.t.size()
        page = max(1, rows - 11)
        if k in ('q', '\x03'):
            return ''
        if k in ('esc', 'backspace', 'h'):
            self.view = 'list'
        elif k in ('left', 'right'):
            self.round_i = max(0, min(len(conv.rounds) - 1, self.round_i + (1 if k == 'right' else -1)))
            self.open_tab()
        elif k in ('tab', 'btab'):
            self.tab = (self.tab + (1 if k == 'tab' else -1)) % len(TABS)
            self.open_tab()
        elif k in ('1', '2', '3', '4'):
            self.tab = int(k) - 1
            self.open_tab()
        elif k in ('up', 'k', 'pgup'):
            self.scroll, self.follow = max(0, self.scroll - (page if k == 'pgup' else 1)), False
        elif k in ('down', 'j', 'pgdn', ' '):
            self.scroll += page if k in ('pgdn', ' ') else 1   # draw() clamps it, and follows again at the end
        elif k in ('g', 'home'):
            self.scroll, self.follow = 0, False
        elif k in ('G', 'end'):
            self.scroll, self.follow = 10 ** 9, r[1].get('status') == 'running'
        elif k == 'p':
            d = r[0]
            path = d if TABS[self.tab] == 'Info' else tab_file(TABS[self.tab], d)
            if path.exists():
                return str(path)
            self.flash = '  %s is not on disk' % path.name
        return None

    # ---- stats view

    def stats_lines(self, cols, rows):
        name, days = RANGES[self.range_i]
        s = stats(self.convs, days, time.time())
        tabs = []
        for i, (n, _) in enumerate(RANGES):
            tabs += [('[%s]' % n if i == self.range_i else ' %s ' % n, 'focus' if i == self.range_i else 'dim'), ('  ', '')]
        head = [spread([('  Stats', 'title')], tabs + [('← →', 'dim')], cols), rule(cols)]
        summary = ['%d rounds' % s['rounds'], '%d conversations' % s['conversations']]
        if s['done_pct'] is not None:
            summary.append('%d%% done' % round(s['done_pct']))
        if s['median'] is not None:
            summary.append('median ' + fmt_dur(s['median']))
        if s['with_usage']:
            summary.append('%s tokens in' % fmt_tokens(s['input']))
        body = [[('  ' + '  ·  '.join(summary), 'bold')], [('', '')]]
        if not s['rounds']:
            body.append([('  no rounds in this range', 'dim')])
        else:
            body += self.stats_tables(s, cols) + [[('', '')]]
            if s['with_usage']:
                body += self.model_table(s, cols) + [[('', '')]]
            top = max(n for _, n in s['per_day'])
            bar_w = max(4, min(24, cols - 30))
            for i, (day, n) in enumerate(s['per_day']):
                body.append([('  ' + pad('Per day' if i == 0 else '', 10), 'head'), (day + '  ', ''),
                             (pad('█' * max(1, round(bar_w * n / top)), bar_w), 'cyan'), (pad(str(n), 4, right=True), '')])
            body.append([('', '')])
            facts = [' · '.join('%s %d' % kv for kv in sorted(s['tiers'].items())),
                     ' · '.join('%s %d' % kv for kv in sorted(s['modes'].items())), '%d resumed rounds' % s['resumed']]
            body.append([('  ' + '   ·   '.join(facts), 'dim')])
            for note in stats_notes(s):
                body += [[('  ' + line, 'dim')] for line in wrap_lines(note, cols - 6)]
        height = rows - 4
        self.stats_scroll = max(0, min(self.stats_scroll, len(body) - height))
        shown = body[self.stats_scroll:self.stats_scroll + height]
        keys = [('  ↑↓ scroll   ← → range   esc back   q quit', 'dim')]
        if len(body) > height:
            keys = spread(keys, [('lines %d–%d / %d' % (self.stats_scroll + 1, self.stats_scroll + len(shown), len(body)), 'dim')], cols)
        return head + shown + [[('', '')]] * (height - len(shown)) + [rule(cols), keys]

    @staticmethod
    def stats_tables(s, cols):
        """The per-profile table, split into several (outcomes, durations, tokens) when the terminal is too narrow
        for one, and a group into pieces when even it does not fit."""
        groups = [('Rounds', 'Done', 'Failed', 'Cancel'), ('Median', 'p90'), ('Input', 'Output', 'Cached', 'Hit rate')]
        pw = max(8, min(14, max(dwidth(p) for p, _ in s['profiles']) + 1))
        fits = max(1, (cols - 5 - pw) // 9)   # columns of 9 per table
        tables, cur = [], []
        for group in groups:
            if len(cur) + len(group) > fits and cur:
                tables.append(cur)
                cur = []
            cur += group
            while len(cur) > fits:
                tables.append(cur[:fits])
                cur = cur[fits:]
        tables.append(cur)

        def cells(p):
            durs, u = p['durations'], p['usage']
            return {'Rounds': str(p['rounds']), 'Done': str(p['done']), 'Failed': str(p['failed']),
                    'Cancel': str(p['cancelled']), 'Median': fmt_dur(statistics.median(durs)) if durs else '–',
                    'p90': fmt_dur(percentile(durs, 0.9)) if durs else '–',
                    **dict(zip(groups[-1], use_cells(u)))}

        out = []
        for i, heads in enumerate(tables):
            out += [[('', '')]] * (i > 0)
            out.append([('  ' + pad('Profile', pw) + ''.join(pad(h, 9, right=True) for h in heads), 'head')])
            for pname, p in s['profiles']:
                c = cells(p)
                out.append([('  ' + pad(pname, pw), ''), (''.join(pad(c[h], 9, right=True) for h in heads), '')])
        return out

    @staticmethod
    def model_table(s, cols):
        """Token use per profile and model; the profile and model columns shrink to fit. A narrow terminal has no room
        for the cached tokens: the hit rate tells them."""
        rows = [r for r in model_rows(s) if r[3]]
        columns = [(0, 'Input', 9), (1, 'Output', 9), (2, 'Cached', 9), (3, 'Hit rate', 9)] if cols >= 64 else [
            (0, 'Input', 8), (1, 'Output', 7), (3, 'Hit rate', 9)]
        room = cols - 3 - 7 - sum(w for _, _, w in columns)
        pw = max(8, min(14, room - 8, max(dwidth(r[0]) for r in rows) + 1))
        mw = max(8, min(room - pw, max(dwidth(r[1]) for r in rows) + 1))

        def line(profile, model, n, cells):
            return '  ' + pad(profile, pw - 1) + ' ' + pad(model, mw - 1) + ' ' + pad(n, 7, right=True) + ''.join(
                pad(x, w, right=True) for x, (_, _, w) in zip(cells, columns))
        out = [[(line('Profile', 'Model', 'Rounds', [head for _, head, _ in columns]), 'head')]]
        for profile, model, n, u in rows:
            cells = use_cells(u)
            out.append([(line(profile, model, str(n), [cells[i] for i, _, _ in columns]), '')])
        return out

    def stats_key(self, k):
        cols, rows = self.t.size()
        if k in ('q', '\x03'):
            return ''
        if k in ('esc', 't', 'backspace'):
            self.view = 'list'
        elif k in ('left', 'right'):
            self.range_i = max(0, min(len(RANGES) - 1, self.range_i + (1 if k == 'right' else -1)))
            self.stats_scroll = 0
        elif k in ('up', 'k', 'down', 'j', 'pgup', 'pgdn', ' ', 'g', 'home', 'G', 'end'):
            step = {'up': -1, 'k': -1, 'down': 1, 'j': 1, 'pgup': -(rows - 5), 'pgdn': rows - 5, ' ': rows - 5,
                    'g': -10 ** 9, 'home': -10 ** 9, 'G': 10 ** 9, 'end': 10 ** 9}[k]
            self.stats_scroll = max(0, self.stats_scroll + step)   # stats_lines clamps the end
        return None

def run(source):
    """Open the browser. Returns (error, path): error when it cannot start, else None; path to print once the screen
    is restored (p), else None."""
    # its own non-blocking open files of the terminals stdin and stdout are on (the shell's, shared through them, stay
    # as they are); not /dev/tty, which is the controlling terminal: maybe another one, or none at all
    opened = []
    try:
        saved = termios.tcgetattr(sys.stdin.fileno())
        for std, flags in ((sys.stdin, os.O_RDONLY), (sys.stdout, os.O_WRONLY)):
            opened.append(os.open(os.ttyname(std.fileno()), flags | os.O_NONBLOCK | os.O_NOCTTY))
    except (termios.error, OSError) as e:
        for fd in opened:
            os.close(fd)
        return 'tasks needs a terminal: %s' % e, None
    inp, out = opened
    rfd, wfd = os.pipe()
    for fd in (rfd, wfd):
        os.set_blocking(fd, False)
    term = Term(wake=rfd, inp=inp, out=out)

    def stop(signum, frame):
        term.stopping = True   # no exception here: the waits notice it (woken through the pipe) and leave cleanly

    # Ctrl-C, Ctrl-\ (SIGQUIT), kill (SIGTERM) and a closed terminal (SIGHUP) all leave through the cleanup below,
    # which nothing can interrupt; a resize only wakes the key wait
    exits = (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT, signal.SIGHUP)
    previous = {sig: signal.getsignal(sig) for sig in exits + (signal.SIGWINCH,)}
    for sig in exits:
        signal.signal(sig, stop)
    signal.signal(signal.SIGWINCH, lambda signum, frame: None)
    old_wake = signal.set_wakeup_fd(wfd)   # every signal writes to the pipe, which wakes the waits
    printed = None
    try:
        tty.setcbreak(term.fd, termios.TCSANOW)
        mode = termios.tcgetattr(term.fd)
        mode[0] &= ~termios.IXON   # Ctrl-S would pause the output
        termios.tcsetattr(term.fd, termios.TCSANOW, mode)
        try:
            term.write('\x1b[?1049h\x1b[?25l')   # alternate screen, cursor hidden
            printed = Browser(term, source).run()
        except (Stop, KeyboardInterrupt, EOFError):
            pass
    finally:
        # each step guarded on its own: the terminal mode first (it never blocks); output resumed in case it was paused,
        # and drawing still queued for a terminal that stopped reading dropped (the screen it draws is being left), so
        # the restoring fits; then the screen (CAN ends any sequence the dropped output cut short), given a second
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(term.fd, termios.TCSANOW, saved)
        with contextlib.suppress(termios.error, OSError):
            termios.tcflow(term.out, termios.TCOON)
        with contextlib.suppress(termios.error, OSError):
            termios.tcflush(term.out, termios.TCOFLUSH)
        with contextlib.suppress(OSError):
            term.write('\x18\x1b[0m\x1b[?25h\x1b[?1049l', deadline=time.monotonic() + 1)
        with contextlib.suppress(OSError, ValueError):
            signal.set_wakeup_fd(old_wake)
        for sig, handler in previous.items():
            with contextlib.suppress(OSError, ValueError, TypeError):
                signal.signal(sig, handler if handler is not None else signal.SIG_DFL)
        for fd in (rfd, wfd, inp, out):
            with contextlib.suppress(OSError):
                os.close(fd)
    return None, printed
