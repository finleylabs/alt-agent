"""alt-agent config edit: an interactive editor for alt-agent's config file (up / down to move, Enter to open).
It draws inline below the cursor, the way npx prompts do, rather than taking over the screen.

Loaded only by `alt-agent config edit`; the rest of alt-agent never imports it. alt-agent passes in what it needs
(the built-in default config and a validation function), so this file does not import alt-agent.

Editing changes only the lines a change touches, so comments and layout stay as they are. Each change is checked by
parsing the edited text and comparing it with the intended result; a layout the editor cannot change safely (a value
spanning several lines, dotted keys, ...) is refused, to be edited by hand. Before saving, the whole config is
validated; the previous file is kept as config.toml.bak and the new one is written atomically.

The agents' model lists come from the agents themselves: `codex debug models`, `claude --help` (its aliases),
`agy models` and `pi --list-models`. Model and effort are written to existing fields: codex / claude / agy use model
and args (-c model_reasoning_effort=... / --effort), pi's --model and --thinking go into its command and resume
templates. A profile that runs on another machine (transport) is not asked for anything: nothing here connects to it.
"""
import codecs
import contextlib
import difflib
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import tomllib
import tty
import unicodedata
from pathlib import Path

BARE = re.compile(r'^[A-Za-z0-9_-]+$')
KEYLINE = re.compile(r'^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)(.*)$')
TABLE = re.compile(r'^\s*\[')
COMMENT = re.compile(r'^(\s*)#\s?')
# agent -> the example profile in the default config it starts from
AGENTS = {'codex': 'astra', 'claude': 'opus', 'agy': 'hydrogen', 'pi': 'deepseek', 'other': 'my-cli'}
NATIVE = ('codex', 'claude', 'agy')   # agents with their own executor (model and args fields)
REMOTE = NATIVE                       # agents that can run through a transport
REMOTE_MODES = {'agy': ('plan', 'danger')}   # those that take only some modes there
TEXT_FIELDS = ('command', 'resume', 'model', 'codex_profile', 'transport', 'note')
MODES = ('plan', 'edit', 'auto', 'danger')
RESUMED_NOTE = 'note: conversations started before this change can no longer be resumed'
CANNOT = 'this part of the file has a layout the editor cannot change safely; edit the file by hand'


class EditError(Exception):
    pass


# --------------------------------------------------------------------------- TOML text editing

def toml_str(s):
    # JSON string escapes are valid TOML basic-string escapes; DEL must be escaped in TOML but not in JSON
    return json.dumps(s, ensure_ascii=False).replace('\x7f', '\\u007f')


def toml_value(v):
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return toml_str(v)
    if isinstance(v, list):
        return '[' + ', '.join(toml_value(x) for x in v) + ']'
    if isinstance(v, dict):
        if not v:
            return '{}'
        return '{ ' + ', '.join('%s = %s' % (k if BARE.match(k) else toml_str(k), toml_value(x)) for k, x in v.items()) + ' }'
    raise EditError('cannot write a value of type %s' % type(v).__name__)


def show_value(v):
    """A value for display: as TOML, or as Python prints it when the editor cannot write its type (e.g. a date)."""
    try:
        return toml_value(v)
    except EditError:
        return str(v)


def parse_value(text):
    """A value typed by the user, read as TOML (e.g. ["a", "b"] or { plan = "" })."""
    try:
        return tomllib.loads('x = ' + text)['x']
    except tomllib.TOMLDecodeError as e:
        raise EditError('not a valid TOML value: %s' % e)


def _parses(v):
    try:
        tomllib.loads('x = ' + v)
        return True
    except tomllib.TOMLDecodeError:
        return False


def split_value(rest):
    """rest: the text after `key =` on one line. Returns (value, tail), tail being the spacing and comment after the
    value; None if the value does not end on this line."""
    for i, ch in enumerate(rest):
        if ch == '#' and _parses(rest[:i]):
            v = rest[:i].rstrip()
            return v, rest[len(v):]
    v = rest.rstrip()
    return (v, rest[len(v):]) if _parses(v) else None


def _ending(line):
    return line[len(line.rstrip('\r\n')):] or '\n'


def _key_of(line):
    m = KEYLINE.match(line.rstrip('\r\n'))
    return m.group(2) if m else None


def _uncomment(line):
    return COMMENT.sub(r'\1', line, count=1)


def replace_value(raw, value, commented=False):
    """The line with its value replaced. The value and the trailing comment keep their columns where they fit; a
    commented-out line is uncommented, padding the separator by the width of the removed comment marker."""
    line = _uncomment(raw) if commented else raw
    m = KEYLINE.match(line.rstrip('\r\n'))
    sv = split_value(m.group(4)) if m else None
    if not sv:
        raise EditError(CANNOT)
    sep = ' ' * (len(raw) - len(line)) + m.group(3)
    head = m.group(1) + m.group(2) + sep + toml_value(value)
    comment = sv[1].lstrip()
    if not comment:
        return head + _ending(raw)
    col = dwidth(m.group(1) + m.group(2) + sep + sv[0]) + len(sv[1]) - len(comment)
    return head + ' ' * max(1, col - dwidth(head)) + comment + _ending(raw)


def kind_name(table):
    """(kind, name) of a table argument: a profile's name, or ('transports', name)."""
    return table if isinstance(table, tuple) else ('profiles', table)


class Editor:
    """The config text as lines, with edits that touch only the affected lines. A table argument is a profile's
    name, ('transports', name), or None for the top level."""

    def __init__(self, text):
        if text and not text.endswith('\n'):
            text += '\n'
        tomllib.loads(text)   # the caller reports a file that does not parse
        self.lines = text.splitlines(keepends=True)

    def text(self):
        return ''.join(self.lines)

    def data(self):
        return tomllib.loads(self.text())

    def _commit(self, lines, expect):
        try:
            got = tomllib.loads(''.join(lines))
        except tomllib.TOMLDecodeError:
            got = None
        if got != expect:
            raise EditError(CANNOT)
        self.lines = lines

    def _section(self, lines, table):
        """(first body line, end) of a table, or of the top level (before any table) when table is None."""
        heads = [i for i, ln in enumerate(lines) if TABLE.match(ln)]
        if table is None:
            return 0, heads[0] if heads else len(lines)
        kind, name = kind_name(table)
        if not BARE.match(name):
            raise EditError(CANNOT)
        pat = re.compile(r'^\s*\[\s*%s\s*\.\s*%s\s*\]\s*(#.*)?$' % (kind, re.escape(name)))
        found = [i for i in heads if pat.match(lines[i].rstrip('\r\n'))]
        if len(found) != 1:
            raise EditError(CANNOT)
        later = [i for i in heads if i > found[0]]
        return found[0] + 1, later[0] if later else len(lines)

    @staticmethod
    def _active(lines, start, end, key):
        hits = [i for i in range(start, end) if _key_of(lines[i]) == key]
        if len(hits) > 1:
            raise EditError(CANNOT)
        return hits[0] if hits else None

    @staticmethod
    def _commented(lines, start, end, key):
        """A commented-out `# key = value` line in the section's own block (up to its first blank line), e.g. the
        placeholder for an optional field. Further down, comments belong to other things (such as the examples)."""
        for i in range(start, end):
            if not lines[i].strip():
                return None
            if COMMENT.match(lines[i]):
                ln = _uncomment(lines[i])
                m = KEYLINE.match(ln.rstrip('\r\n'))
                if m and m.group(2) == key and split_value(m.group(4)):
                    return i
        return None

    def _table(self, data, table):
        if table is None:
            return data
        kind, name = kind_name(table)
        sects = data.get(kind)
        sect = sects.get(name) if isinstance(sects, dict) else None
        if not isinstance(sect, dict):
            raise EditError('there is no %s %r' % (kind[:-1], name))
        return sect

    def check_new(self, table):
        """Refuse a name that a new (or renamed) table cannot have."""
        kind, name = kind_name(table)
        if not BARE.match(name):
            raise EditError('a %s name may contain only letters, digits, - and _' % kind[:-1])
        sects = self.data().get(kind, {})
        if not isinstance(sects, dict):
            raise EditError(CANNOT)
        if name in sects:
            raise EditError('%s %r already exists' % (kind[:-1], name))

    def set(self, table, key, value):
        """Set key in table: the line is replaced in place (keeping its comment), a commented-out placeholder is turned
        into it, or a new line goes after the section's last key."""
        expect = self.data()
        self._table(expect, table)[key] = value
        lines = list(self.lines)
        start, end = self._section(lines, table)
        i = self._active(lines, start, end, key)
        if i is not None:
            lines[i] = replace_value(lines[i], value)
        else:
            i = self._commented(lines, start, end, key)
            if i is not None:
                lines[i] = replace_value(lines[i], value, commented=True)
            else:
                keys = [j for j in range(start, end) if _key_of(lines[j])]
                lines.insert(keys[-1] + 1 if keys else start, '%s = %s\n' % (key, toml_value(value)))
        self._commit(lines, expect)

    def unset(self, table, key):
        expect = self.data()
        sect = self._table(expect, table)
        if key not in sect:
            return
        del sect[key]
        lines = list(self.lines)
        start, end = self._section(lines, table)
        i = self._active(lines, start, end, key)
        if i is None:
            raise EditError(CANNOT)
        del lines[i]
        self._commit(lines, expect)

    def add_table(self, table, body, replace=None):
        """Add a table with body (key lines, comments kept). replace: (start, end) of a commented-out example in this
        file to turn into the table in place; otherwise it is appended."""
        self.check_new(table)
        kind, name = kind_name(table)
        expect = self.data()
        try:
            expect.setdefault(kind, {})[name] = tomllib.loads(''.join(body))
        except tomllib.TOMLDecodeError:
            raise EditError(CANNOT)
        new = ['[%s.%s]\n' % (kind, name)] + list(body)
        lines = list(self.lines)
        if replace:
            lines[replace[0]:replace[1]] = new
        else:
            if lines and lines[-1].strip():
                lines.append('\n')
            lines += new
        self._commit(lines, expect)

    def remove_table(self, table):
        """Delete the table header and its lines up to the last key; comments around it stay."""
        kind, name = kind_name(table)
        expect = self.data()
        self._table(expect, table)
        del expect[kind][name]
        lines = list(self.lines)
        start, end = self._section(lines, table)
        keys = [j for j in range(start, end) if _key_of(lines[j])]
        head = start - 1
        del lines[head:(keys[-1] + 1) if keys else start]
        if 0 < head < len(lines) and not lines[head - 1].strip() and not lines[head].strip():
            del lines[head]   # no doubled blank line where the table was
        while head >= len(lines) and lines and not lines[-1].strip():
            lines.pop()       # nor trailing blank lines when it was the last table
        if not expect[kind] and not any(re.match(r'^\s*\[\s*%s\s*\]' % kind, ln) for ln in lines):
            del expect[kind]  # the last of its kind: without a [profiles] / [transports] header, the parent goes too
        self._commit(lines, expect)

    def rename_table(self, table, new):
        kind, old = kind_name(table)
        self.check_new((kind, new))
        expect = self.data()
        self._table(expect, table)
        expect[kind] = {(new if k == old else k): v for k, v in expect[kind].items()}
        lines = list(self.lines)
        start, _ = self._section(lines, table)
        lines[start - 1] = re.sub(r'(\.\s*)%s(\s*\])' % re.escape(old), lambda m: m.group(1) + new + m.group(2),
                                  lines[start - 1], count=1)
        self._commit(lines, expect)


def example_block(text, name):
    """Example profile `name` in text: (header line, end, body lines, commented) for an active [profiles.name] or a
    commented-out # [profiles.name]; the body runs to the first blank line. None if absent or not parseable."""
    lines = text.splitlines(keepends=True)
    active = re.compile(r'^\[profiles\.%s\]\s*$' % re.escape(name))
    commented = re.compile(r'^#\s?\[profiles\.%s\]\s*$' % re.escape(name))
    for i, ln in enumerate(lines):
        is_comment = bool(commented.match(ln))
        if not (is_comment or active.match(ln)):
            continue
        j, body = i + 1, []
        while j < len(lines) and lines[j].strip() and not TABLE.match(lines[j]):
            if is_comment and not COMMENT.match(lines[j]):
                break
            body.append(_uncomment(lines[j]) if is_comment else lines[j])
            j += 1
        try:
            tomllib.loads(''.join(body))
        except tomllib.TOMLDecodeError:
            return None
        return i, j, body, is_comment
    return None


# --------------------------------------------------------------------------- agents: kind, models, efforts

def kind_of(p):
    """codex / claude / agy / pi / other."""
    if p.get('executor') in NATIVE:
        return p['executor']
    return 'pi' if _pi_word(str(p.get('command') or '')) else 'other'


OPERATORS = ';&|<>()'


def shell_words(t):
    """(start, end) of each shell word in t, outside quotes: quoted text stays inside its word, and whitespace or an
    operator (; & | < > ( )) ends a word."""
    words, i, n = [], 0, len(t)
    while i < n:
        if t[i].isspace() or t[i] in OPERATORS:
            i += 1
            continue
        start = i
        while i < n and not (t[i].isspace() or t[i] in OPERATORS):
            if t[i] in '\'"':
                quote, i = t[i], i + 1
                while i < n and t[i] != quote:
                    i += 2 if quote == '"' and t[i] == '\\' else 1
                i += 1
            else:
                i += 2 if t[i] == '\\' else 1
        words.append((start, min(i, n)))
    return words


def _pi_word(t):
    """(start, end) of the word that runs pi (pi or a path ending in /pi), or None."""
    return next(((a, b) for a, b in shell_words(t) if re.fullmatch(r'(?:\S*/)?pi', t[a:b])), None)


def binary_of(p, kind):
    if kind in NATIVE:
        return os.path.expanduser(p.get('command') or kind)
    t = p.get('command') or ''
    w = _pi_word(t) if kind == 'pi' else None
    return t[w[0]:w[1]] if w else None


def run_cmd(cmd, timeout, stderr=False):
    """(stdout, None) or (None, reason); stderr=True: stdout and stderr together. The command runs without the
    editor's terminal (a session of its own): agy queries the terminal through /dev/tty, whose answers would land
    in the editor's input."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           errors='replace', start_new_session=True)
    except FileNotFoundError:
        return None, '%s not found' % cmd[0]
    except subprocess.TimeoutExpired:
        return None, '%s timed out after %ds' % (' '.join(cmd), timeout)
    except OSError as e:
        return None, '%s: %s' % (cmd[0], e)
    if r.returncode != 0:
        lines = (r.stderr or r.stdout).strip().splitlines()
        return None, '%s exited with %d%s' % (' '.join(cmd), r.returncode, ': ' + lines[-1] if lines else '')
    return (r.stdout + r.stderr if stderr else r.stdout), None


def version_of(binary):
    out, err = run_cmd([binary, '--version'], 10)
    if err:
        return False, err
    return True, next((ln.strip() for ln in out.splitlines() if ln.strip()), '(no version output)')


def effort_levels(models, value):
    """The effort levels open to a codex or agy model: its own when the catalog lists it; when the model is not set
    (the agent's own configuration chooses it) or unknown, only the levels every catalog model offers."""
    m = next((m for m in models if m.value == value), None)
    if m:
        return m.efforts
    return [e for e in (models[0].efforts if models else []) if all(e in x.efforts for x in models)]


class Model:
    def __init__(self, value, label='', hidden=False, efforts=(), default_effort=None):
        self.value, self.label, self.hidden = value, label, hidden
        self.efforts, self.default_effort = list(efforts), default_effort


def _help_option(text, option):
    """The help paragraph of an option: its line and the indented continuation lines after it."""
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if re.match(r'^\s*(-\w,\s*)?%s\b' % re.escape(option), ln):
            out = [ln]
            for nxt in lines[i + 1:]:
                if not nxt.strip() or re.match(r'^\s*-', nxt):
                    break
                out.append(nxt)
            return ' '.join(s.strip() for s in out)
    return ''


def codex_catalog(binary):
    out, err = run_cmd([binary, 'debug', 'models'], 30)
    if err:
        return [], err
    try:
        raw = json.loads(out)
        items = raw.get('models', []) if isinstance(raw, dict) else raw
        models = []
        for m in items:
            if not isinstance(m, dict) or not isinstance(m.get('slug'), str):
                continue
            efforts = [e.get('effort') for e in m.get('supported_reasoning_levels') or []
                       if isinstance(e, dict) and isinstance(e.get('effort'), str)]
            models.append(Model(m['slug'], m.get('display_name') or '', m.get('visibility') not in (None, 'list'),
                                efforts, m.get('default_reasoning_level')))
        return models, None
    except (ValueError, AttributeError) as e:
        return [], 'cannot read the model list from %s debug models: %s' % (binary, e)


def claude_catalog(binary):
    """claude has no model list command: its --help names the aliases (the latest model of each family)."""
    out, err = run_cmd([binary, '--help'], 20)
    if err:
        return [], [], err
    aliases = re.findall(r"'([A-Za-z][\w.-]*)'", _help_option(out, '--model'))
    paren = re.search(r'\(([^)]*)\)', _help_option(out, '--effort'))
    efforts = [e.strip() for e in paren.group(1).split(',') if e.strip()] if paren else []
    return [Model(a, 'alias for the latest %s model' % a) for a in dict.fromkeys(aliases)], efforts, None


def agy_dir_args(args):
    """The flag that says where agy keeps its sign-in (--gemini_dir, one dash or two), as given; the last one, as agy
    keeps the last."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a.startswith('-') and a.lstrip('-').split('=', 1)[0] in ('gemini_dir', 'gemini-dir'):
            if '=' in a:
                out = [a]
            elif i + 1 < len(args):
                out, i = [a, args[i + 1]], i + 1
        i += 1
    return out


AGY_LEVELS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')


def agy_effort_suffix(model):
    """The effort a model id names itself (gemini-4-neon-high: high), else None. agy refuses such an id with
    --effort: the effort goes either in the id or in --effort, with the base id."""
    m = re.search(r'-(%s)$' % '|'.join(AGY_LEVELS), model or '')
    return m.group(1) if m else None


def agy_catalog(binary, args=()):
    """agy models lists `id<TAB>label` lines, one per model and effort (gemini-4-neon-high, Gemini 4 Neon (High)); it
    needs agy's sign-in, which args may locate with --gemini_dir. They are grouped into the base model with its
    efforts (gemini-4-neon: low ... xhigh), the way --model and --effort take them; ids without an effort stay as
    they are. Efforts are per model (None for the catalog as a whole), as for codex."""
    out, err = run_cmd([binary, *agy_dir_args(list(args)), 'models'], 60)
    if err:
        return [], None, err
    models, by_base = [], {}
    for ln in out.splitlines():
        if not ln.strip() or ln.startswith('Fetching'):
            continue
        value, label = ([x.strip() for x in ln.split('\t', 1)] + [''])[:2]
        level = agy_effort_suffix(value)
        if level and label.lower().endswith('(%s)' % level):
            base = value[:-len(level) - 1]
            if base not in by_base:
                by_base[base] = Model(base, label[:-len(level) - 2].strip())
                models.append(by_base[base])
            by_base[base].efforts.append(level)
        else:
            models.append(Model(value, label))
    for m in by_base.values():
        m.efforts.sort(key=AGY_LEVELS.index)
    if not models:
        return [], None, 'no models listed by %s models' % binary
    return models, None, None


def pi_catalog(binary):
    out, err = run_cmd([binary, '--list-models'], 60)
    if err:
        return [], [], err
    models, header = [], None
    for ln in out.splitlines():
        cols = ln.split()
        if not cols:
            continue
        if header is None:
            if cols[0] == 'provider' and len(cols) > 1 and cols[1] == 'model':
                header = cols
            continue
        if len(cols) >= 2:
            rest = '  '.join('%s %s' % (h, v) for h, v in zip(header[2:], cols[2:]))
            models.append(Model('%s/%s' % (cols[0], cols[1]), rest))
    help_out, _ = run_cmd([binary, '--help'], 20)
    m = re.search(r':\s*([\w-]+(?:\s*,\s*[\w-]+)+)\s*$', _help_option(help_out or '', '--thinking'))
    efforts = [e.strip() for e in m.group(1).split(',')] if m else []
    if not models:
        return [], efforts, 'no models listed by %s --list-models' % binary
    return models, efforts, None


# Where model and effort live, per agent. codex / claude / agy: the model field and args; pi: its command templates.

def _config_key(arg):
    return arg.split('=', 1)[0].strip()


def codex_effort(args):
    for i, a in enumerate(args):
        v = args[i + 1] if a in ('-c', '--config') and i + 1 < len(args) else a[9:] if a.startswith('--config=') else None
        if v and _config_key(v) == 'model_reasoning_effort' and '=' in v:
            return v.split('=', 1)[1].strip().strip('"\'')
    return None


def codex_with_effort(args, level):
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a in ('-c', '--config') and i + 1 < len(args) and _config_key(args[i + 1]) == 'model_reasoning_effort':
            i += 2
            continue
        if a.startswith('--config=') and _config_key(a[9:]) == 'model_reasoning_effort':
            i += 1
            continue
        out.append(a)
        i += 1
    return out + (['-c', 'model_reasoning_effort="%s"' % level] if level else [])


def spellings(flag, kind):
    """How a --flag may be written: agy (Go flags) also takes it with one dash."""
    return (flag, flag[1:]) if kind == 'agy' else (flag,)


def flag_value(args, flag, kind=None):
    """The value the flag has in args: the last one given, as the agents keep the last."""
    value = None
    for i, a in enumerate(args):
        for f in spellings(flag, kind):
            if a == f and i + 1 < len(args):
                value = args[i + 1]
            elif a.startswith(f + '='):
                value = a[len(f) + 1:]
    return value


def with_flag(args, flag, value, kind=None):
    names = spellings(flag, kind)
    out, i = [], 0
    while i < len(args):
        if args[i] in names:
            i += 2
            continue
        if not any(args[i].startswith(f + '=') for f in names):
            out.append(args[i])
        i += 1
    return out + ([flag, value] if value else [])


def _flag_span(t, flag):
    """(start, end, value) of `flag value` or `flag=value` as shell words (not inside quotes); None if absent.
    More than one occurrence is ambiguous and refused."""
    words = shell_words(t)
    hits = [n for n, (a, b) in enumerate(words) if t[a:b] == flag or t[a:b].startswith(flag + '=')]
    if not hits:
        return None
    if len(hits) > 1:
        raise EditError('%s appears more than once in the command; edit it by hand' % flag)
    n = hits[0]
    a, b = words[n]
    if t[a:b] != flag:
        raw, end = t[a + len(flag) + 1:b], b
    elif n + 1 < len(words):
        raw, end = t[words[n + 1][0]:words[n + 1][1]], words[n + 1][1]
    else:
        raise EditError('%s has no value in the command; edit it by hand' % flag)
    try:
        value = shlex.split(raw)[0]
    except (ValueError, IndexError):
        value = raw
    return a, end, value


def template_value(t, flag):
    try:
        span = _flag_span(t or '', flag)
    except EditError:
        return None
    return span[2] if span else None


def bash_ok(t):
    try:
        return subprocess.run(['bash', '-n', '-c', t], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return True   # cannot check here: do not block the edit for that


def template_with(t, flag, value):
    """Replace, add (after the pi word) or remove `flag value` in a command template. Refused when the result would
    no longer be valid bash (an argument written as $(...) and the like): such commands are edited by hand."""
    span = _flag_span(t, flag)
    part = '%s %s' % (flag, shlex.quote(value)) if value else ''
    if span:
        a, b, _ = span
        if part:
            new = t[:a] + part + t[b:]
        else:   # remove it with the whitespace before it
            new = t[:len(t[:a].rstrip())] + t[b:]
    elif not value:
        return t
    else:
        w = _pi_word(t)
        if not w:
            raise EditError('cannot find where to add %s in the command; edit it by hand' % flag)
        new = t[:w[1]] + ' ' + part + t[w[1]:]
    if new != t and bash_ok(t) and not bash_ok(new):
        raise EditError('changing %s would break the shell syntax of the command; edit it by hand' % flag)
    return new


def args_model(args, kind):
    """(the argument as written, the model) when args set the model natively, else None."""
    flags = ('--model', '-m') if kind == 'codex' else spellings('--model', kind)
    found = None   # the last one given, as the agents keep the last
    for i, a in enumerate(args or []):
        for f in flags:
            if a == f and i + 1 < len(args):
                found = '%s %s' % (f, args[i + 1]), args[i + 1]
            elif a.startswith(f + '='):
                found = a, a[len(f) + 1:]
        if kind == 'codex' and a.startswith('-m') and len(a) > 2 and not a.startswith('-m='):
            found = a, a[2:]
    return found


def str_args(p):
    """The profile's args when they are all strings (as validation requires), else None."""
    args = p.get('args', [])
    return args if isinstance(args, list) and all(isinstance(a, str) for a in args) else None


def model_of(p, kind):
    """The model in effect: pi's --model; for codex / claude / agy the model field, else a model set in args."""
    if kind == 'pi':
        return template_value(p.get('command'), '--model')
    return p.get('model') or (args_model(str_args(p), kind) or (None, None))[1]


def effort_of(p, kind):
    if kind == 'codex':
        return codex_effort(str_args(p) or [])
    if kind in ('claude', 'agy'):
        return flag_value(str_args(p) or [], '--effort', kind)
    return template_value(p.get('command'), '--thinking') if kind == 'pi' else None


# --------------------------------------------------------------------------- files

def read_disk(path):
    try:
        return Path(path).read_text(encoding='utf-8')
    except FileNotFoundError:
        return None


def write_config(path, text):
    """Keep the previous file as <file>.bak, then replace atomically. A symlinked config is written through."""
    target = Path(os.path.realpath(path))
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    mode = 0o600
    if target.exists():
        mode = target.stat().st_mode & 0o777
        bak = Path(str(target) + '.bak')
        shutil.copyfile(target, bak)
        os.chmod(bak, mode)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix='.%s.' % target.name, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def button_line(buttons, focus):
    """A blank line, then the buttons side by side; focus is the index of the highlighted one (None: none). Only the
    focused button is coloured; the > in front of it marks it without colour too."""
    parts = [('  ', '')]
    for j, x in enumerate(buttons):
        parts += [('   ', '')] * (j > 0) + [(('>[ %s ]' if j == focus else ' [ %s ]') % x, 'focus' if j == focus else '')]
    return [('', ''), (parts, '')]


def changed_lines(old, new):
    """Indexes of the lines in new that are added or changed compared with old."""
    sm = difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(), autojunk=False)
    return {j for op, _, _, j1, j2 in sm.get_opcodes() if op in ('replace', 'insert') for j in range(j1, j2)}


# --------------------------------------------------------------------------- terminal UI

def dwidth(s):
    return sum(2 if unicodedata.east_asian_width(c) in ('W', 'F') else 0 if unicodedata.combining(c) else 1 for c in s)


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


def wrap(text, w, first='? ', rest='  '):
    """text broken at spaces into lines of at most w columns: the first starts with first, the others with rest.
    A word longer than a line is left whole (drawing cuts it)."""
    lines, line, empty = [], first, True
    for word in text.split(' '):
        if not empty and dwidth(line + ' ' + word) > w:
            lines.append(line)
            line = rest + word
        else:
            line += ('' if empty else ' ') + word
        empty = False
    return lines + [line]


STYLES = {'bold': '1', 'dim': '2', 'cyan': '36', 'green': '32', 'yellow': '33', 'red': '31', 'focus': '1;36'}


class Term:
    """Inline drawing below the cursor, the way npx prompts work: no full-screen mode. Each prompt redraws only its
    own lines; finished steps leave a line in the scrollback. Keys are read one at a time (cbreak mode)."""

    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.drawn = 0      # lines in the current block
        self.at = 0         # the block line the cursor is on
        self.pending = ''
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.color = not os.environ.get('NO_COLOR')

    def size(self):
        return shutil.get_terminal_size((80, 24))

    def write(self, s):
        sys.stdout.write(s)
        sys.stdout.flush()

    def styled(self, text, style):
        return '\x1b[%sm%s\x1b[0m' % (STYLES[style], text) if style and self.color else text

    def line(self, text, style, w):
        """One line cut to w columns: text is a string in style, or a list of (text, style) parts."""
        if isinstance(text, str):
            return self.styled(fit(text, w), style)
        out = []
        for part, st in text:
            shown = fit(part, w)
            out.append(self.styled(shown, st))
            w -= dwidth(shown)
            if shown != part:
                break
        return ''.join(out)

    def clear(self):
        if self.drawn:
            self.write('\r' + ('\x1b[%dA' % self.at if self.at else '') + '\x1b[J')
            self.drawn = self.at = 0

    def draw(self, lines, cursor=None):
        """lines: (text, style) pairs, each cut to the terminal width; text may be a list of (text, style) parts.
        cursor: (line, column) to show the cursor at."""
        cols, rows = self.size()
        lines = lines[:max(1, rows - 1)]   # never taller than the screen, or the next redraw could not erase it all
        # One write per frame, drawn over the old one: each line clears what is left of the old line after it
        # (\e[K), and \e[J then clears old lines below the new block. Erasing first and drawing in a second write
        # let the terminal show the empty block in between, which flickers. \e[?2026h/l (synchronized output) asks
        # the terminal to show the frame at once; terminals that do not know it ignore it.
        frame = '\x1b[?2026h\x1b[?25l\r' + ('\x1b[%dA' % self.at if self.drawn and self.at else '')
        frame += '\x1b[K\n'.join(self.line(t, s, cols - 1) for t, s in lines) + '\x1b[K\x1b[J'
        self.drawn, self.at = len(lines), len(lines) - 1
        if cursor:
            line, col = cursor
            up = self.at - line
            frame += ('\x1b[%dA' % up if up > 0 else '') + '\r' + ('\x1b[%dC' % col if col else '') + '\x1b[?25h'
            self.at = line
        self.write(frame + '\x1b[?2026l')

    def log(self, text, style=''):
        """A line that stays in the scrollback, above the current block."""
        self.clear()
        self.write(self.styled(fit(text, self.size().columns - 1), style) + '\n')

    def getch(self, timeout=None):
        while not self.pending:
            if timeout is not None and not select.select([self.fd], [], [], timeout)[0]:
                return None
            data = os.read(self.fd, 256)
            if not data:
                raise EOFError
            self.pending += self.decoder.decode(data)
        c, self.pending = self.pending[0], self.pending[1:]
        return c

    def key(self):
        c = self.getch()
        if c == '\x1b':
            nxt = self.getch(0.05)
            if nxt is None:
                return 'esc'
            if nxt not in '[O':
                return ''   # Alt+key: ignored
            seq = ''
            while True:
                c = self.getch(0.05)
                if c is None:
                    break
                seq += c
                if c.isalpha() or c == '~':
                    break
            return {'A': 'up', 'B': 'down', 'C': 'right', 'D': 'left', 'H': 'home', 'F': 'end', '1~': 'home',
                    '7~': 'home', '4~': 'end', '8~': 'end', '3~': 'delete', '5~': 'pgup', '6~': 'pgdn'}.get(seq, '')
        return {'\r': 'enter', '\n': 'enter', '\x7f': 'backspace', '\x08': 'backspace', '\x15': 'ctrl-u'}.get(c, c)


HOST_HELP = ('host: a Host from your ssh config, or user@host (ssh runs without asking for a password, so a key must '
             'be set up)')
ROOT_HELP = ('workdir_root: the directory there that holds your projects and worktrees, e.g. /srv/code; --workdir must lie '
             'under it and may be relative to it (empty: any directory)')
LIMIT_HELP = ('time limit: how long a round submitted with --async may run there before it is stopped, e.g. 30m or 8h; at least '
              '1m (empty: as long as it needs). ask --time-limit sets it for one round')


def modes_there(p):
    """The modes a profile may take where it runs."""
    return REMOTE_MODES.get(p.get('executor'), MODES) if p.get('transport') else MODES


def unused(base, names):
    """base, or base-2, base-3, ... when taken."""
    name, n = base, 2
    while name in names:
        name, n = '%s-%d' % (base, n), n + 1
    return name


class UI:
    def __init__(self, term, ed, path, default_text, check, disk):
        self.t, self.ed, self.path, self.default_text, self.check = term, ed, path, default_text, check
        self.disk = disk                 # the file's text when opened (None: no file yet)
        self.base = ed.text()            # what saving compares against
        self.msg = '' if disk is not None else 'no config file yet: editing the built-in default; Save creates the file'
        self.done = ''                   # what the last action did (green); msg: a refusal, problem or note (yellow)
        self.problem = check(ed.text())
        self.cache = {}
        self.had_file, self.saved = disk is not None, False

    # ---- prompts

    def note(self):
        parts = [(self.done, 'green')] * bool(self.done) + [(('; ' if self.done else '') + self.msg, 'yellow')] * bool(self.msg)
        if parts:
            return [([('  ', '')] + parts, '')]
        return [('  ! ' + self.problem, 'red')] if self.problem else []

    def key(self):
        k = self.t.key()
        self.msg = self.done = ''
        return k

    def flash(self, text):
        self.t.draw([(text, 'dim')])

    def choose(self, title, rows, cur=0, hint='', keys=(), buttons=('Save', 'Back'), save_here=True):
        """rows: (label, value, selectable), then a line of buttons side by side. up / down move through the rows
        and onto the buttons, left / right between buttons. Returns (action, row index): 'enter' for a row, a
        button's name in lower case, or one of keys; Esc acts as Back (or Exit). With save_here, the Save button
        saves on the spot and the list stays open."""
        sel = [i for i, r in enumerate(rows) if r[2]]
        cur = cur if cur in sel else (sel[0] if sel else 0)
        bar, b = not sel, 0          # on the button line, and which button
        top = 0
        names = [x.lower() for x in buttons]
        esc = 'back' if 'back' in names else 'exit' if 'exit' in names else None
        hint = hint or ('up/down move  left/right buttons' if sel else 'left/right move') + '  Enter choose' + ('  Esc ' + esc if esc else '')
        while True:
            cols, height = self.t.size()
            head = [(t, 'bold') for t in wrap(title, cols - 1)] + [('  ' + hint, 'dim')]
            body = max(3, height - 5 - len(head))
            top = min(max(top, cur - body + 1), cur)
            lw = min(max([dwidth(r[0]) for r in rows] + [0]) + 3, max(10, cols // 3))
            out = list(head)
            for i in range(top, min(len(rows), top + body)):
                label, value, ok = rows[i]
                shown = fit(label, lw - 1)
                here = i == cur and not bar
                text = ('> ' if here else '  ') + shown + ' ' * (lw - dwidth(shown)) + (value or '')
                out.append((text, 'cyan' if here else ('' if ok else 'dim')))
            if len(rows) > body:
                out.append(('  (%d-%d of %d)' % (top + 1, min(len(rows), top + body), len(rows)), 'dim'))
            out += button_line(buttons, b if bar else None)
            self.t.draw(out + self.note())
            k = self.key()
            if k in ('left', 'right') and bar:
                b = max(0, min(len(buttons) - 1, b + (1 if k == 'right' else -1)))
            elif k in ('up', 'k') and bar:
                bar = not sel
            elif k in ('down', 'j') and sel and not bar and cur == sel[-1]:
                bar, b = True, 0
            elif k in ('up', 'k', 'down', 'j', 'pgup', 'pgdn', 'home', 'end') and sel and not bar:
                pos = sel.index(cur)
                step = {'up': -1, 'k': -1, 'down': 1, 'j': 1, 'pgup': -body, 'pgdn': body}.get(k)
                pos = 0 if k == 'home' else len(sel) - 1 if k == 'end' else max(0, min(len(sel) - 1, pos + step))
                cur = sel[pos]
            elif k == 'enter' and not bar:
                return 'enter', cur
            elif k == 'enter':
                if names[b] == 'save' and save_here:
                    self.save()
                    continue
                return names[b], cur
            elif k in keys:
                return k, cur
            elif k == 'esc' and esc:
                return esc, cur

    def review(self, title, lines, buttons=('Save', 'Back'), top=0):
        """Text taller than the screen (the config to save) in a scrolling window, with buttons. Returns the chosen
        button's name in lower case; Esc is Back. The whole block is erased afterwards, so nothing is left behind."""
        b = 0
        names = [x.lower() for x in buttons]
        while True:
            cols, height = self.t.size()
            out = [(t, 'bold') for t in wrap(title, cols - 1)]
            out.append(('  up/down scroll  left/right move  Enter choose  Esc back', 'dim'))
            body = max(3, height - 4 - len(out))
            top = max(0, min(top, len(lines) - body))
            out += [('  ' + text, style) for text, style in lines[top:top + body]]
            if len(lines) > body:
                out.append(('  (lines %d-%d of %d)' % (top + 1, min(len(lines), top + body), len(lines)), 'dim'))
            self.t.draw(out + button_line(buttons, b) + self.note())
            k = self.key()
            if k in ('left', 'right'):
                b = max(0, min(len(buttons) - 1, b + (1 if k == 'right' else -1)))
            elif k in ('up', 'k', 'down', 'j', 'pgup', 'pgdn', 'home', 'end'):
                top = {'up': top - 1, 'k': top - 1, 'down': top + 1, 'j': top + 1, 'pgup': top - body,
                       'pgdn': top + body, 'home': 0, 'end': len(lines)}[k]
            elif k == 'enter':
                return names[b]
            elif k == 'esc':
                return 'back'

    def ask(self, title, initial='', help=''):
        """One line of text; None if cancelled."""
        buf, pos = list(initial), len(initial)
        while True:
            cols = self.t.size().columns
            text = ''.join(buf)
            start = 0
            while dwidth(text[start:pos]) > cols - 5:
                start += 1
            out = [(t, 'bold') for t in wrap(title, cols - 1)]
            out += [('  ' + (help or 'Enter confirm  Esc cancel  Ctrl-U clear'), 'dim'), ('> ' + text[start:], 'cyan')]
            self.t.draw(out + self.note(), cursor=(len(out) - 1, 2 + dwidth(text[start:pos])))
            k = self.key()
            if k == 'enter':
                return ''.join(buf)
            if k == 'esc':
                return None
            if k == 'backspace' and pos:
                del buf[pos - 1]
                pos -= 1
            elif k == 'delete' and pos < len(buf):
                del buf[pos]
            elif k == 'left':
                pos = max(0, pos - 1)
            elif k == 'right':
                pos = min(len(buf), pos + 1)
            elif k == 'home':
                pos = 0
            elif k == 'end':
                pos = len(buf)
            elif k == 'ctrl-u':
                buf, pos = [], 0
            elif len(k) == 1 and k.isprintable():
                buf.insert(pos, k)
                pos += 1

    def checklist(self, title, options, chosen):
        picked, cur = set(chosen), 0
        while True:
            rows = [('[%s] %s' % ('x' if o in picked else ' ', o), '', True) for o in options]
            k, cur = self.choose(title, rows, cur, keys=(' ',), buttons=('Done', 'Back'),
                                 hint='up/down move  Enter or Space toggle  left/right buttons  Esc back')
            if k in ('enter', ' '):
                picked ^= {options[cur]}
            elif k == 'done':
                return [o for o in chosen if o in picked] + [o for o in options if o in picked and o not in chosen]
            else:
                return None

    # ---- changes

    def do(self, label, fn, *args):
        before = self.session_fields()
        try:
            fn(*args)
        except EditError as e:
            self.msg = str(e)
            return False
        self.problem = self.check(self.ed.text())
        self.done = 'changed: ' + label   # msg keeps any note the change left
        after = self.session_fields()
        if not self.msg and any(name in after and after[name] != fields for name, fields in before.items()):
            self.msg = RESUMED_NOTE
        return True

    def session_fields(self):
        """{profile: the fields alt-agent compares before resuming one of its conversations}: the binary or command
        templates, the model, the codex profile, the args and where its transport leads (not the transport's name,
        workdir_root, time_limit or async), and a command profile's modes (part of its command line); with the defaults alt-agent fills in,
        so writing out a default (args = []) is no change."""
        try:
            profiles = self.ed.data().get('profiles', {})
        except tomllib.TOMLDecodeError:
            return {}
        transports = self.transports()
        out = {}
        for name, p in profiles.items() if isinstance(profiles, dict) else ():
            if isinstance(p, dict):
                native, cmd, where = p.get('executor') in NATIVE, p.get('command'), p.get('transport')
                if native:   # ~ in a remote command is that machine's home
                    cmd = (cmd if where else os.path.expanduser(cmd)) if isinstance(cmd, str) and cmd else None
                t = transports.get(where) if isinstance(where, str) else None
                if isinstance(t, dict):
                    ssh = t.get('ssh') or None
                    where = (t.get('type'), t.get('host'), os.path.expanduser(ssh) if isinstance(ssh, str) else ssh,
                             t.get('ssh_options', []))
                out[name] = {'command': cmd, 'resume': p.get('resume'), 'model': p.get('model'),
                             'codex_profile': p.get('codex_profile'), 'transport': where, 'args': p.get('args', [])}
                if not native:
                    out[name]['modes'] = p.get('modes')
        return out

    def set(self, table, key, value):
        """Set (or, with value None, remove) a top-level key or a table's field."""
        where = key if table is None else '%s.%s.%s' % (*kind_name(table), key)
        if value is None:
            return self.do('%s removed' % where, self.ed.unset, table, key)
        return self.do('%s = %s' % (where, show_value(value)), self.ed.set, table, key, value)

    def dirty(self):
        return self.ed.text() != self.base

    def save(self):
        """Show the changes, ask, write. Returns whether the file now holds the edited config."""
        if self.problem:
            self.msg = 'cannot save: ' + self.problem
            return False
        if not self.dirty() and self.disk is not None:
            self.msg = 'no changes to save'
            return True
        try:
            disk = read_disk(self.path)
        except (OSError, UnicodeDecodeError) as e:
            self.msg = 'cannot read %s: %s' % (self.path, e)
            return False
        if not self.unchanged_on_disk():
            return False
        changed = changed_lines(self.disk or '', self.ed.text())
        lines = [(ln, 'green' if n in changed else 'dim' if ln.lstrip().startswith('#') else '')
                 for n, ln in enumerate(self.ed.text().splitlines())]
        k = self.review('Save this config to %s? (changed lines in green)' % self.path, lines,
                        top=min(changed, default=0) - 2)
        if k != 'save':
            self.msg = 'not saved'
            return False
        if not self.unchanged_on_disk():   # again: another editor may have saved while this one was asking
            return False
        try:
            write_config(self.path, self.ed.text())
        except OSError as e:
            self.msg = 'could not save: %s' % e
            return False
        self.saved = True
        self.done = 'saved'
        self.disk = self.base = self.ed.text()
        return True

    def unchanged_on_disk(self):
        try:
            disk = read_disk(self.path)
        except (OSError, UnicodeDecodeError) as e:
            self.msg = 'cannot read %s: %s' % (self.path, e)
            return False
        if disk != self.disk:
            self.msg = '%s changed on disk since the editor opened it; exit and run alt-agent config edit again' % self.path
            return False
        return True

    def finish(self):
        """The one line left in the scrollback when the editor closes: what happened to the file."""
        self.t.clear()
        bak = ' (the previous version is in %s.bak)' % os.path.realpath(self.path) if self.had_file else ''
        if self.dirty():
            self.t.log('exited without saving' + ('; earlier changes were saved to %s%s' % (self.path, bak)
                                                    if self.saved else ''), 'yellow')
        elif self.saved:
            self.t.log('saved %s%s' % (self.path, bak), 'green')

    def leave(self):
        """Exit: returns whether to leave the editor."""
        if not self.dirty():
            self.t.clear()
            return True
        k, _ = self.choose('You have unsaved changes', [], buttons=('Save and exit', 'Exit without saving', 'Back'),
                           save_here=False)
        if k == 'save and exit':
            return self.save()
        return k == 'exit without saving'

    def version(self, binary):
        if binary not in self.cache:
            self.cache[binary] = version_of(binary)
        return self.cache[binary]

    def catalog(self, kind, binary, p=None):
        """(models, efforts or None (per model), error, source)."""
        if (p or {}).get('transport'):   # its executor is on another machine: nothing here to ask
            return [], None, 'it runs on another machine (transport %s): type the model by hand' % p['transport'], 'none'
        args = tuple(agy_dir_args(str_args(p or {}) or [])) if kind == 'agy' else ()   # agy: where it is signed in
        key = ('catalog', kind, binary, args)
        if key not in self.cache:
            self.flash('Asking %s for its models...' % binary)
            if kind == 'codex':
                models, err = codex_catalog(binary)
                self.cache[key] = (models, None, err, '%s debug models' % binary)
            elif kind == 'claude':
                models, efforts, err = claude_catalog(binary)
                self.cache[key] = (models, efforts, err, 'the aliases in %s --help' % binary)
            elif kind == 'agy':
                models, efforts, err = agy_catalog(binary, args)
                self.cache[key] = (models, efforts, err, '%s models' % binary)
            else:
                models, efforts, err = pi_catalog(binary)
                self.cache[key] = (models, efforts, err, '%s --list-models' % binary)
        return self.cache[key]

    # ---- screens

    def run(self):
        cur = 0
        while True:
            d = self.ed.data()
            profiles = d.get('profiles', {}) if isinstance(d.get('profiles'), dict) else {}
            ret = d.get('retention', {}) if isinstance(d.get('retention'), dict) else {}
            top = [('selectable', ', '.join(map(str, d.get('selectable', []))) or '(none)'),
                   ('wait', str(d.get('wait', '60s'))), ('max_rounds', str(d.get('max_rounds', 5))),
                   ('context_warn', str(d.get('context_warn', '100KB'))),
                   ('record', str(d.get('record', 'full'))),
                   ('retention', '%s days, log %s' % (ret.get('days', 30), ret.get('log_max', '1MB')))]
            if 'default' in d:   # from an older version: there is no default any more, every call names a profile
                top.append(('default', 'no longer used: Enter removes it'))
            names = list(profiles)
            rows = [(k, v, True) for k, v in top] + [('', '', False)]
            rows += [(n, str(profiles[n].get('note', '')) if isinstance(profiles[n], dict) else '', True) for n in names]
            rows.append(('+ add profile', '', True))
            adding = len(rows) - 1
            transports = list(self.transports())
            rows += [('', '', False)] + [(n, self.transport_text(n), True) for n in transports]
            rows.append(('+ add transport', 'another machine for codex, claude and agy profiles to run on, over ssh', True))
            title = 'alt-agent config  %s%s' % (self.path, '  (modified)' if self.dirty() else '')
            k, cur = self.choose(title, rows, cur, buttons=('Save', 'Exit'))
            if k == 'exit':
                if self.leave():
                    return
            elif cur < len(top):
                self.edit_top(top[cur][0], d, names)
            elif cur < adding:
                self.profile(names[cur - len(top) - 1])
            elif cur == adding:
                self.add_profile(names)
            elif cur < len(rows) - 1:
                self.transport(transports[cur - adding - 2])
            else:
                name = self.add_transport()
                if name:
                    self.transport(name)

    def edit_top(self, key, d, names):
        if key == 'default':
            self.set(None, 'default', None)
        elif key == 'selectable':
            r = self.checklist('selectable: the profiles the AI may pick with --profile', names, d.get('selectable', []))
            if r is not None:
                self.set(None, 'selectable', r)
        elif key == 'record':
            opts = [('full', 'keep the input, logs and output of finished tasks'),
                    ('lean', 'keep only meta.json and, for done tasks, reply.md')]
            k, i = self.choose('record', [(a, b, True) for a, b in opts], 0 if d.get('record', 'full') == 'full' else 1)
            if k == 'enter':
                self.set(None, 'record', opts[i][0])
        elif key == 'wait':
            v = self.ask('wait: the longest single wait of ask / review / wait (e.g. 60s, 2m); keep it below '
                         'the host\'s shell timeout', str(d.get('wait', '60s')))
            if v is not None and v.strip():
                self.set(None, 'wait', int(v) if v.strip().isdigit() else v.strip())
        elif key == 'max_rounds':
            v = self.ask('max_rounds: the most rounds per conversation (first call plus resumes)', str(d.get('max_rounds', 5)))
            if v is not None:
                if v.strip().isdigit():
                    self.set(None, 'max_rounds', int(v))
                else:
                    self.msg = 'max_rounds must be a whole number'
        elif key == 'context_warn':
            v = self.ask('context_warn: for profiles with files = "none", the --context size of one round above which '
                         'alt-agent adds a note (e.g. 100KB, 1MB)', str(d.get('context_warn', '100KB')))
            if v is not None and v.strip():
                self.set(None, 'context_warn', v.strip())
        elif key == 'retention':
            self.edit_retention(d)

    def edit_retention(self, d):
        ret = dict(d.get('retention', {})) if isinstance(d.get('retention'), dict) else {}
        k, i = self.choose('retention', [('days', str(ret.get('days', 30)) + '  (task records older than this are removed)', True),
                                         ('log_max', str(ret.get('log_max', '1MB')) + '  (longest kept log per task)', True)])
        if k != 'enter':
            return
        if i == 0:
            v = self.ask('retention.days', str(ret.get('days', 30)))
            if v is None:
                return
            try:
                ret['days'] = int(v) if v.strip().isdigit() else float(v)
            except ValueError:
                self.msg = 'days must be a number'
                return
        else:
            v = self.ask('retention.log_max (e.g. 1MB, 512KB)', str(ret.get('log_max', '1MB')))
            if v is None:
                return
            ret['log_max'] = v.strip()
        self.set(None, 'retention', ret)

    def profile(self, name):
        cur = 0
        while True:
            d = self.ed.data()
            p = d.get('profiles', {}).get(name)
            if not isinstance(p, dict):
                return
            # a value of the wrong type is shown as text, to be corrected here (the check says what is wrong); the
            # edits compare with the raw value, so typing the same text corrects it
            raw = p
            p = {k: str(v) if k in TEXT_FIELDS and not isinstance(v, str) else v for k, v in p.items()}
            kind = kind_of(p)
            remote = p.get('transport')
            binary = None if remote else binary_of(p, kind)   # a remote command is not run here
            items = []
            if kind != 'other':
                items += [('model', model_of(p, kind) or '(%s\'s own default)' % kind, 'model'),
                          ('effort', effort_of(p, kind) or '(default)', 'effort')]
            if kind == 'codex':
                items.append(('codex profile', str(p.get('codex_profile') or '(none: codex\'s base config)'), 'codex_profile'))
            if kind in REMOTE or 'transport' in p:   # where it is refused, shown to clear it
                items.append(('transport', str(p.get('transport') or '(none: runs on this machine)'), 'transport'))
            if kind in NATIVE:
                items.append(('command', p.get('command') or '(%s on PATH%s)' % (kind, ' there' if remote else ''), 'executable'))
            items.append(('note', str(p.get('note', '')), 'note'))
            if not remote:
                items.append(('files', 'none (cannot see local files)' if p.get('files') == 'none' else 'local', 'files'))
            elif 'files' in p:   # refused with a transport: the helper works on that machine's files
                items.append(('files', '%s  (does not apply with a transport: Enter removes it)' % p['files'], 'drop_files'))
            if p.get('executor') in NATIVE:
                modes = p.get('modes')
                items += [('modes', ', '.join(map(str, modes)) if isinstance(modes, list) and modes else
                           'all (%s)' % ', '.join(modes_there(p)) if modes is None else show_value(modes), 'allowed_modes'),
                          ('args', show_value(p.get('args', [])), 'args')]
            else:
                items += [('command', str(p.get('command', '')), 'command'),
                          ('resume', str(p.get('resume') or '(none: cannot resume)'), 'resume'),
                          ('modes', show_value(p.get('modes', {})), 'modes')]
            items += [('', '', None), ('rename', '', 'rename'), ('remove profile', '', 'remove')]
            if remote:
                where = 'runs on another machine (transport %s; alt-agent doctor checks it)' % remote
            elif binary:
                ok, ver = self.version(binary)
                where = '%s %s' % (ver, 'ok' if ok else '(not usable here)')
            else:
                where = 'a bash command template'
            title = 'profile %s  -  executor %s  -  %s' % (name, p.get('executor'), where)
            k, cur = self.choose(title, [(a, b, c is not None) for a, b, c in items], cur)
            if k != 'enter':
                return
            act = items[cur][2]
            if act == 'remove':
                if self.remove(name, d):
                    return
            elif act == 'rename':
                name = self.rename(name, d) or name
            elif act == 'model':
                self.pick_model(name, p, kind, binary)
            elif act == 'effort':
                self.pick_effort(name, p, kind, binary)
            elif act == 'transport':
                self.pick_transport(name, raw)
            elif act == 'drop_files':
                self.set(name, 'files', None)
            else:
                self.edit_field(name, raw, act)

    def edit_field(self, name, p, field):
        if field == 'note':
            v = self.ask('note: what the helper is good at, when to use it, its limits (shown to the AI)', str(p.get('note', '')))
            if v is not None:
                self.set(name, 'note', v if v.strip() else None)
        elif field == 'files':
            opts = [('local', 'the helper can see the files of the main session (the default)'),
                    ('none', 'it cannot (another machine without a shared mount, or no tools): alt-agent tells it so, '
                             'refuses review for it and notes large --context attachments')]
            k, i = self.choose('files', [(a, b, True) for a, b in opts], 1 if p.get('files') == 'none' else 0)
            if k == 'enter':
                self.set(name, 'files', None if i == 0 else 'none')
        elif field == 'codex_profile':
            v = self.ask('codex profile: codex runs with --profile <name>, layering $CODEX_HOME/<name>.config.toml over '
                         'its base config (e.g. another provider); empty: none', str(p.get('codex_profile') or ''))
            if v is not None and (v.strip() or None) != p.get('codex_profile'):   # also clears an invalid ""
                self.set(name, 'codex_profile', v.strip() or None)
        elif field == 'allowed_modes':
            offered = modes_there(p)
            current = p.get('modes') if isinstance(p.get('modes'), list) else offered
            r = self.checklist('modes: the modes the AI may choose for %s with --mode' % name, list(offered),
                               [m for m in offered if m in current])
            if r is not None:
                if not r:
                    self.msg = 'keep at least one mode'
                else:
                    # all of them needs no list, except where fewer than all are offered: a list there keeps
                    # limiting the profile when it moves to this machine
                    every = set(r) == set(offered) and (offered == MODES or p.get('modes') is None)
                    self.set(name, 'modes', None if every else [m for m in offered if m in r])
        elif field == 'executable':
            v = self.ask('command: the %s executable to run%s' % (p['executor'], (
                ' on that machine, best its full path there, e.g. ~/.local/bin/%s (empty: %s on its PATH)' if p.get('transport') else
                ', a path or a name on PATH (empty: %s)').replace('%s', p['executor'])), str(p.get('command') or ''))
            if v is not None:
                self.set(name, 'command', v.strip() or None)
        elif field in ('args', 'modes'):
            help = ('extra native arguments, as a TOML array, e.g. ["--foo", "bar"]' if field == 'args' else
                    'the supported modes and the arguments {mode} becomes, as a TOML table, e.g. { plan = "--read-only" }')
            v = self.ask('%s: %s' % (field, help), show_value(p.get(field, [] if field == 'args' else {})))
            if v is not None:
                try:
                    value = parse_value(v)
                except EditError as e:
                    self.msg = str(e)
                    return
                if field == 'args' and not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
                    self.msg = 'args must be an array of strings, e.g. ["--max-turns", "5"]'
                elif field == 'args' and p.get('model') and args_model(value, kind_of(p)):
                    self.msg = 'these args set the model (%s) while the model field is %s; keep one of them' % (
                        args_model(value, kind_of(p))[0], p['model'])
                elif field == 'modes' and not (isinstance(value, dict) and all(isinstance(x, str) for x in value.values())):
                    self.msg = 'modes must be a table of strings, e.g. { plan = "--read-only" }'
                else:
                    self.set(name, field, value)
        elif field in ('command', 'resume'):
            help = ('the bash command for a first round ({session}, {mode} are replaced)' if field == 'command' else
                    'the bash command for a resumed round (empty: the profile cannot resume)')
            v = self.ask('%s: %s' % (field, help), str(p.get(field) or ''))
            if v is not None and v != (p.get(field) or ''):
                self.set(name, field, v if v.strip() else None)

    def set_templates(self, name, p, flag, value, drop=()):
        """Set `flag value` (and remove the flags in drop) in both templates: staged on a copy and committed only
        when both edits succeed, so the first round and resumes never disagree."""
        staged = Editor(self.ed.text())
        for field in ('command', 'resume'):
            if p.get(field):
                new = p[field]
                for f in drop:
                    new = template_with(new, f, None)
                new = template_with(new, flag, value)
                if new != p[field]:
                    staged.set(name, field, new)
        if staged.lines != self.ed.lines:
            self.ed.lines = staged.lines

    def pick_model(self, name, p, kind, binary):
        models, _, err, source = self.catalog(kind, binary, p)
        current = model_of(p, kind)
        hidden, custom = False, False
        while True:
            shown = [m for m in models if hidden or not m.hidden or m.value == current]
            rows = [('(unset)', 'use %s\'s own default' % kind, True)]
            rows += [(m.value + (' *' if m.value == current else ''), m.label, True) for m in shown]
            extra = (['hidden'] if not hidden and any(m.hidden for m in models) else []) + ['custom']
            rows += [('show hidden models', '', True)] * ('hidden' in extra) + [('custom...', 'type a model name', True)]
            if err:
                self.msg = 'could not list models: %s' % err
            at = 1 + [m.value for m in shown].index(current) if current in [m.value for m in shown] else 0
            k, i = self.choose('model for %s  (from %s)' % (name, source), rows, at)
            if k != 'enter':
                return
            if i == 0:
                value = None
            elif i <= len(shown):
                value = shown[i - 1].value
            elif extra[i - 1 - len(shown)] == 'hidden':
                hidden = True
                continue
            else:
                value = self.ask('model name for %s' % name, current or '')
                if value is None or not value.strip():
                    continue
                value, custom = value.strip(), True
            break
        if kind == 'pi':
            if any(template_value(p.get(f), '--api-key') for f in ('command', 'resume')):
                self.msg = 'the command passes --api-key, which belongs to its current provider; change the model by hand'
                return
            # a model picked from the list is provider/model, and no model needs no provider: --provider goes;
            # a model typed in by hand keeps it (it may be an ID served by that provider)
            drop = ('--provider',) if not value or not custom else ()
            self.do('profiles.%s command: --model %s' % (name, value or '(removed)'), self.set_templates, name, p,
                    '--model', value, drop)
            return
        args = str_args(p)
        native = args_model(args, kind)
        if native:
            self.msg = 'args already sets the model (%s); remove it from args first' % native[0]
            return
        effort = codex_effort(args or []) if kind == 'codex' else flag_value(args or [], '--effort', kind) if kind == 'agy' else None
        allowed = effort_levels(models, value) if kind in ('codex', 'agy') else []
        # agy refuses --effort with a model that takes none or names its own (typed in): cleared then too
        refused = (allowed or not value or kind == 'agy') and effort not in allowed
        if p.get('transport'):   # the levels there are unknown, which is no reason to drop one: only a sure conflict
            refused = kind == 'agy' and agy_effort_suffix(value)
        if effort and refused:
            # the override would be rejected with this model (or, with no model and no catalog, cannot be checked):
            # clear it in the same edit, and say so
            def both():
                staged = Editor(self.ed.text())
                if value:
                    staged.set(name, 'model', value)
                else:
                    staged.unset(name, 'model')
                staged.set(name, 'args', codex_with_effort(args, None) if kind == 'codex' else with_flag(args, '--effort', None, kind))
                self.ed.lines = staged.lines
            if self.do('profiles.%s.model = %s, effort %s cleared' % (name, toml_value(value) if value else '(unset)', effort), both):
                self.msg = '; '.join(filter(None, ['effort %s is not offered by %s, so it was cleared; pick another under '
                                                   'effort' % (effort, value or 'every model %s may choose' % kind), self.msg]))
            return
        self.set(name, 'model', value)

    def pick_effort(self, name, p, kind, binary):
        if kind == 'agy' and agy_effort_suffix(model_of(p, kind)):
            self.msg = ('the model %s names its own effort; pick its base model to set one' % model_of(p, kind))
            return
        if kind in NATIVE and p.get('transport'):   # nothing here knows that machine's levels
            v = self.ask('effort: the reasoning effort for %s, e.g. low, medium, high (its levels depend on the model on that '
                         'machine; empty: the default)' % name, effort_of(p, kind) or '')
            if v is not None and (v.strip() or None) != effort_of(p, kind):
                if str_args(p) is None:
                    self.msg = 'args must be an array of strings before an effort can be set'
                else:
                    self.set(name, 'args', codex_with_effort(str_args(p), v.strip() or None) if kind == 'codex' else
                             with_flag(str_args(p), '--effort', v.strip() or None, kind))
            return
        models, efforts, err, source = self.catalog(kind, binary, p)
        default = None
        if efforts is None:   # codex, agy: the levels of the chosen model, else every level any model offers
            m = next((m for m in models if m.value == model_of(p, kind)), None)
            efforts, default = effort_levels(models, model_of(p, kind)), m.default_effort if m else None
            if not m:
                self.msg = self.msg or 'the model is not set here, so only the levels every model offers are listed'
        if not efforts:
            self.msg = 'could not list effort levels%s' % (': %s' % err if err else '')
            return
        current = effort_of(p, kind)
        rows = [('(unset)', 'use the default' + (' (%s for this model)' % default if default else ''), True)]
        rows += [(e + (' *' if e == current else ''), 'the model\'s default' if e == default else '', True) for e in efforts]
        k, i = self.choose('effort for %s  (from %s)' % (name, source), rows,
                           1 + efforts.index(current) if current in efforts else 0)
        if k != 'enter':
            return
        level = efforts[i - 1] if i else None
        if kind in NATIVE and str_args(p) is None:
            self.msg = 'args must be an array of strings before an effort can be set'
        elif kind == 'codex':
            self.set(name, 'args', codex_with_effort(str_args(p), level))
        elif kind in ('claude', 'agy'):
            self.set(name, 'args', with_flag(str_args(p), '--effort', level, kind))
        else:
            self.do('profiles.%s command: --thinking %s' % (name, level or '(removed)'), self.set_templates, name, p, '--thinking', level)

    def add_profile(self, names):
        rows = []
        self.flash('Looking for installed agents...')
        for agent in ('codex', 'claude', 'agy', 'pi'):
            ok, ver = self.version(agent)
            rows.append((agent, ver if ok else 'not found here (%s)' % ver, True))
        rows.append(('other', 'a bash command template (any CLI, ssh, your own script)', True))
        k, i = self.choose('add profile - choose an agent', rows)
        if k != 'enter':
            return
        agent = rows[i][0]
        example = AGENTS[agent]
        name = self.ask('profile name (letters, digits, - and _)', unused(example, names))
        if not name or not name.strip():
            return
        name = name.strip()
        here = example_block(self.ed.text(), example)
        if here and here[3]:   # a commented-out example in this file: enable it in place when the name matches
            body, replace = here[2], ((here[0], here[1]) if name == example else None)
        else:
            src = example_block(self.default_text, example)
            body, replace = (src[2] if src else ['executor = "%s"\n' % (agent if agent in NATIVE else 'command')]), None
        if self.do('added profile %s' % name, self.ed.add_table, name, body, replace):
            self.msg = 'add it to selectable to let the AI pick it'
            self.profile(name)

    def remove(self, name, d):
        what = 'delete its table from the file' + (' and drop it from selectable' if name in d.get('selectable', []) else '')
        k, _ = self.choose('Remove profile %s? (%s)' % (name, what), [], buttons=('Remove', 'Back'), save_here=False)
        if k != 'remove':
            return False
        def remove_all():   # the table and the reference together, or nothing
            staged = Editor(self.ed.text())
            if name in d.get('selectable', []):
                staged.set(None, 'selectable', [s for s in d['selectable'] if s != name])
            staged.remove_table(name)
            self.ed.lines = staged.lines
        return self.do('removed profile %s' % name, remove_all)

    def rename(self, name, d):
        new = self.ask('new name for %s (letters, digits, - and _)' % name, name)
        if not new or new.strip() == name:
            return None
        new = new.strip()
        def rename_all():   # the table and every reference together, or nothing
            staged = Editor(self.ed.text())
            staged.rename_table(name, new)
            if name in d.get('selectable', []):
                staged.set(None, 'selectable', [new if s == name else s for s in d['selectable']])
            self.ed.lines = staged.lines
        if not self.do('renamed profile %s to %s' % (name, new), rename_all):
            return None
        self.msg = '; '.join(filter(None, [self.msg, 'conversations started under %s can no longer be resumed' % name]))
        return new

    # ---- transports

    def transports(self):
        t = self.ed.data().get('transports')
        return t if isinstance(t, dict) else {}

    def transport_users(self, name):
        profiles = self.ed.data().get('profiles')
        return [n for n, p in profiles.items() if isinstance(p, dict) and p.get('transport') == name] \
            if isinstance(profiles, dict) else []

    def transport_text(self, name):
        t = self.transports().get(name)
        if not isinstance(t, dict):
            return '(not a table)'
        users = self.transport_users(name)
        return '%s to %s%s  (%s)' % (t.get('type'), t.get('host'), ', under %s' % t['workdir_root'] if t.get('workdir_root') else '',
                                     'used by ' + ', '.join(users) if users else 'not used')

    def transport(self, name):
        cur = 0
        while True:
            t = self.transports().get(name)
            if not isinstance(t, dict):
                return
            table, users = ('transports', name), self.transport_users(name)
            items = [('host', str(t.get('host', '')), 'host'),
                     ('workdir_root', str(t.get('workdir_root') or '(none: --workdir may name any directory there)'), 'workdir_root'),
                     ('time limit', '(none)' if t.get('time_limit') is None else str(t['time_limit']), 'time_limit'),
                     ('ssh options', show_value(t.get('ssh_options', [])), 'ssh_options'),
                     ('ssh command', str(t.get('ssh') or '(ssh on PATH)'), 'ssh'),
                     ('--async rounds', 'not allowed' if t.get('async') is False else 'allowed', 'async'),
                     ('', '', None), ('rename', '', 'rename'), ('remove transport', '', 'remove')]
            title = 'transport %s  -  %s  -  %s' % (
                name, t.get('type'), 'used by %s (alt-agent doctor checks it)' % ', '.join(users) if users else
                'not used yet: choose it as the transport of a codex, claude or agy profile')
            k, cur = self.choose(title, [(a, b, c is not None) for a, b, c in items], cur)
            if k != 'enter':
                return
            act = items[cur][2]
            if act == 'remove':
                if self.remove_transport(name, users):
                    return
            elif act == 'rename':
                name = self.rename_transport(name, users) or name
            elif act == 'async':
                self.set(table, 'async', None if t.get('async') is False else False)
            elif act == 'ssh_options':
                v = self.ask('ssh options: extra ssh arguments before the host, as a TOML array, e.g. ["-p", "2222"]; '
                             'better kept in your ssh config', show_value(t.get('ssh_options', [])))
                if v is None:
                    continue
                try:
                    value = parse_value(v) if v.strip() else []
                except EditError as e:
                    self.msg = str(e)
                    continue
                if not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
                    self.msg = 'ssh options must be an array of strings, e.g. ["-p", "2222"]'
                elif value != t.get('ssh_options', []):
                    self.set(table, 'ssh_options', value or None)
            else:
                v = self.ask({'host': HOST_HELP, 'workdir_root': ROOT_HELP, 'time_limit': LIMIT_HELP,
                              'ssh': 'ssh command: the ssh program to run (empty: ssh on PATH)'}[act], '' if t.get(act) is None else str(t[act]))
                if v is None or (v.strip() or None) == t.get(act):
                    continue
                if act == 'host' and not v.strip():
                    self.msg = 'a transport needs a host'
                else:
                    self.set(table, act, v.strip() or None)

    def ask_transport(self):
        """Ask for a new transport. Returns (name, its key lines), or None."""
        name = self.ask('transport name (letters, digits, - and _)', unused('devbox', self.transports()))
        if not name or not name.strip():
            return None
        name = name.strip()
        try:
            self.ed.check_new(('transports', name))   # before the other questions
        except EditError as e:
            self.msg = str(e)
            return None
        host = self.ask(HOST_HELP)
        if host is None:
            return None
        if not host.strip():
            self.msg = 'nothing added: a transport needs a host'
            return None
        root = self.ask(ROOT_HELP)
        if root is None:
            return None
        body = ['type = "ssh"\n', 'host = %s\n' % toml_str(host.strip())]
        if root.strip():
            body.append('workdir_root = %s\n' % toml_str(root.strip()))
        return name, body

    def add_transport(self):
        """Ask for a new transport and add it. Returns its name, or None."""
        new = self.ask_transport()
        return new[0] if new and self.do('added transport %s' % new[0], self.ed.add_table, ('transports', new[0]), new[1]) else None

    def pick_transport(self, name, p):
        """Choose where a profile runs: this machine, or one of the transports (or a new one)."""
        current, able = p.get('transport'), kind_of(p) in REMOTE
        names = list(self.transports()) if able else []
        rows = [('(this machine)', '', True)]
        if able:
            rows += [(n, self.transport_text(n), True) for n in names] + [('+ add transport', '', True)]
        title = 'transport: where %s runs' % name if able else \
            'transport: only codex, claude and agy profiles can have one; choose (this machine) to remove it from %s' % name
        k, i = self.choose(title, rows, names.index(current) + 1 if current in names else 0)
        if k != 'enter':
            return
        added = self.ask_transport() if i > len(names) else None
        if i > len(names) and not added:
            return
        new = added[0] if added else names[i - 1] if i else None
        drop = bool(new) and 'files' in p   # it says whether the helper sees this machine's files: refused with a transport
        modes, there = p.get('modes'), modes_there({**p, 'transport': new})
        cap = isinstance(modes, list) and any(m not in there for m in modes)   # e.g. edit for agy: refused there
        if new == current and not added and not drop and not cap:
            return
        def change():   # everything, or nothing
            staged = Editor(self.ed.text())
            if added:
                staged.add_table(('transports', new), added[1])
            if new is None:
                staged.unset(name, 'transport')
            elif new != current:
                staged.set(name, 'transport', new)
            if drop:
                staged.unset(name, 'files')
            if cap:   # never more than it had: plan alone if nothing is left
                staged.set(name, 'modes', [m for m in there if m in modes] or ['plan'])
            self.ed.lines = staged.lines
        label = '%sprofiles.%s.transport %s%s%s' % (
            'added transport %s, ' % new if added else '', name, '= ' + toml_str(new) if new else 'removed',
            ', files removed' if drop else '', ', modes limited to what %s takes there' % kind_of(p) if cap else '')
        if self.do(label, change) and able and bool(new) != bool(current):
            self.msg = '; '.join(filter(None, ['check command: it is now looked up on %s' % (
                'that machine (best its full path there)' if new else 'this machine'), self.msg]))

    def remove_transport(self, name, users):
        if users:   # removing it from them too would quietly move them to this machine
            self.msg = 'in use: first change the transport of %s' % ', '.join(users)
            return False
        k, _ = self.choose('Remove transport %s? (delete its table from the file)' % name, [], buttons=('Remove', 'Back'),
                           save_here=False)
        return k == 'remove' and self.do('removed transport %s' % name, self.ed.remove_table, ('transports', name))

    def rename_transport(self, name, users):
        new = self.ask('new name for %s (letters, digits, - and _)' % name, name)
        if not new or not new.strip() or new.strip() == name:
            return None
        new = new.strip()
        def rename_all():   # the table and every reference together, or nothing
            staged = Editor(self.ed.text())
            staged.rename_table(('transports', name), new)
            for user in users:
                staged.set(user, 'transport', new)
            self.ed.lines = staged.lines
        return new if self.do('renamed transport %s to %s' % (name, new), rename_all) else None


def run(path, default_text, check):
    """Open the editor. check(text) returns None or what is wrong with the config. Returns None, or an error message
    when the editor cannot start."""
    try:
        disk = read_disk(path)
    except (OSError, UnicodeDecodeError) as e:
        return 'cannot read %s: %s' % (path, e)
    try:
        ed = Editor(disk if disk is not None else default_text)
    except tomllib.TOMLDecodeError as e:
        return 'cannot parse %s: %s; fix it by hand first' % (path, e)
    term = Term()
    try:
        saved = termios.tcgetattr(term.fd)
    except termios.error as e:
        return 'config edit needs a terminal: %s' % e
    ui = UI(term, ed, str(path), default_text, check, disk)

    def stop(signum, frame):
        raise KeyboardInterrupt

    # Ctrl-\ (SIGQUIT), kill (SIGTERM) and a closed terminal (SIGHUP) leave like Ctrl-C: through the cleanup below
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGQUIT, signal.SIGHUP)}
    try:
        tty.setcbreak(term.fd, termios.TCSANOW)   # TCSANOW: keys typed while starting up are kept, not flushed
        try:
            ui.run()
        except (KeyboardInterrupt, EOFError):   # leave without saving
            pass
        finally:
            with contextlib.suppress(Exception):
                ui.finish()
    finally:
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(term.fd, termios.TCSADRAIN, saved)
        with contextlib.suppress(OSError):
            term.write('\x1b[?25h')
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return None
