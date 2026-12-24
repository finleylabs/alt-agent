"""Tests for alt-agent config edit (skills/alt-agent/scripts/alt_agent_config.py): the text editing, the agents'
model lists (from fake agents), where model and effort are written, saving, and one run of the terminal UI in a
pseudo-terminal.

Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / 'skills' / 'alt-agent' / 'scripts'
TOOL = SCRIPTS / 'alt-agent'


def load(name, path, loader=None):
    loader = loader or importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


C = load('alt_agent_config_t', SCRIPTS / 'alt_agent_config.py')
AA = load('alt_agent_main_t', TOOL)
BUILTIN = AA.DEFAULT_CONFIG   # its profiles are all commented out
# what most tests edit: the 0.7.0 example config, with a codex profile enabled and commented-out examples
DEFAULT = (Path(__file__).parent / 'config-fixture.toml').read_text(encoding='utf-8')


class EditorTest(unittest.TestCase):
    def test_set_keeps_comments_and_columns(self):
        ed = C.Editor(DEFAULT)
        ed.set(None, 'wait', '120s')
        ed.set(None, 'selectable', ['codex', 'pi'])
        lines = ed.text().splitlines()
        self.assertIn('wait       = "120s"          # longest single wait', '\n'.join(lines))
        old = next(ln for ln in DEFAULT.splitlines() if ln.startswith('selectable'))
        new = next(ln for ln in lines if ln.startswith('selectable'))
        self.assertEqual(new.index('#'), old.index('#'))   # the comment keeps its column while it fits
        self.assertEqual(len(lines), len(DEFAULT.splitlines()))
        self.assertEqual(ed.data()['selectable'], ['codex', 'pi'])
        ed.set(None, 'selectable', ['codex', 'a-longer-name'])   # too long for the column: one space before it
        self.assertIn('selectable = ["codex", "a-longer-name"] # profiles', ed.text())

    def test_placeholder_uncommented_and_new_key_inserted(self):
        ed = C.Editor(DEFAULT)
        ed.set('codex', 'model', 'm-1')
        line = next(ln for ln in ed.text().splitlines() if ln.startswith('model'))
        old = next(ln for ln in DEFAULT.splitlines() if ln.startswith('# model  = "..."'))
        self.assertTrue(line.startswith('model    = "m-1"'))   # the "# model = ..." line, value aligned with the others
        self.assertEqual(line.index('#'), old.index('# if unset'))
        self.assertNotIn('# model  = "..."', ed.text())
        ed.set('codex', 'version', '1')                 # no line yet: after the section's last key
        body = ed.text().split('[profiles.codex]\n', 1)[1].split('\n\n', 1)[0].splitlines()
        self.assertEqual(body[-1], 'version = "1"')
        ed.unset('codex', 'version')
        ed.unset('codex', 'model')
        self.assertEqual(ed.data(), tomllib.loads(DEFAULT))

    def test_placeholder_only_from_own_block(self):
        # further down a section come other things' comments (the commented-out examples): never uncomment those
        ed = C.Editor(DEFAULT)
        ed.set('codex', 'command', '/opt/codex')
        body = ed.text().split('[profiles.codex]\n', 1)[1].split('\n\n', 1)[0]
        self.assertIn('command = "/opt/codex"', body)
        self.assertIn('# command  = "pi -p --session-id {session} {mode}"', ed.text())

    def test_add_in_place_rename_remove(self):
        ed = C.Editor(DEFAULT)
        blk = C.example_block(ed.text(), 'pi')
        self.assertTrue(blk[3])
        ed.add_table('pi', blk[2], (blk[0], blk[1]))   # the commented-out example becomes the profile in place
        self.assertEqual(ed.text().count('[profiles.pi]'), 1)
        self.assertNotIn('# [profiles.pi]', ed.text())
        self.assertEqual(len(ed.text().splitlines()), len(DEFAULT.splitlines()))
        src = C.example_block(DEFAULT, 'claude-code')
        ed.add_table('cc', src[2])                       # another name: appended
        self.assertTrue(ed.text().endswith('[profiles.cc]\n' + ''.join(src[2])))
        self.assertEqual(ed.data()['profiles']['cc']['executor'], 'claude')
        ed.rename_table('cc', 'cc2')
        self.assertIn('[profiles.cc2]', ed.text())
        ed.remove_table('cc2')
        self.assertFalse(ed.text().endswith('\n\n'))
        self.assertNotIn('cc2', ed.data()['profiles'])
        with self.assertRaises(C.EditError):
            ed.add_table('pi', src[2])
        with self.assertRaises(C.EditError):
            ed.add_table('bad name', src[2])

    def test_layouts_it_cannot_change_are_refused(self):
        text = 'default = "a"\n[profiles.a]\nexecutor = "codex"\nargs = [\n  "-x",\n]\n'
        ed = C.Editor(text)
        with self.assertRaises(C.EditError):
            ed.set('a', 'args', ['-y'])
        dotted = 'default = "a"\nprofiles.a.executor = "codex"\n'
        with self.assertRaises(C.EditError):
            C.Editor(dotted).set('a', 'note', 'x')
        self.assertEqual(ed.text(), text)   # nothing changed

    def test_values_round_trip(self):
        ed = C.Editor(DEFAULT)
        for v in ['a "quoted" # not a comment \\ x', 'tab\there\x7fdel', '中文 note', 7, 2.5, True,
                  ['-c', 'k="v"'], {'plan': '--x', 'danger': ''}]:
            ed.set('codex', 'note', v)
            self.assertEqual(ed.data()['profiles']['codex']['note'], v)
        self.assertEqual(C.parse_value('["a", "b"]'), ['a', 'b'])
        with self.assertRaises(C.EditError):
            C.parse_value('[unclosed')


class AgentsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='alt-agent-cfg-')
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def fake(self, name, script):
        p = self.tmp / name
        p.write_text('#!/bin/sh\n' + script)
        p.chmod(0o755)
        return str(p)

    def test_codex_catalog(self):
        data = {'models': [
            {'slug': 'm-a', 'display_name': 'M A', 'visibility': 'list', 'default_reasoning_level': 'low',
             'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'high'}]},
            {'slug': 'm-h', 'visibility': 'hide', 'supported_reasoning_levels': []},
            {'no-slug': True}]}
        b = self.fake('codex', '[ "$1 $2" = "debug models" ] && cat <<"EOF"\n%s\nEOF\n' % json.dumps(data))
        models, err = C.codex_catalog(b)
        self.assertIsNone(err)
        self.assertEqual([(m.value, m.label, m.hidden, m.efforts, m.default_effort) for m in models],
                         [('m-a', 'M A', False, ['low', 'high'], 'low'), ('m-h', '', True, [], None)])
        models, err = C.codex_catalog(self.fake('codex2', 'echo boom >&2; exit 3\n'))
        self.assertEqual(models, [])
        self.assertIn('boom', err)

    def test_claude_catalog(self):
        help_text = '''Options:
  --effort <level>                      Effort level for the current session
                                        (low, medium, high)
  --model <model>                       Model for the current session. Use an
                                        alias for the latest model (e.g.
                                        'fable', 'opus', or 'sonnet') or a
                                        model's full name.
  -n, --name <name>                     Set a display name
'''
        models, efforts, err = C.claude_catalog(self.fake('claude', 'cat <<"EOF"\n%sEOF\n' % help_text))
        self.assertIsNone(err)
        self.assertEqual([m.value for m in models], ['fable', 'opus', 'sonnet'])
        self.assertEqual(efforts, ['low', 'medium', 'high'])

    def test_agy_catalog(self):
        # one line per model and effort, grouped into the base model with its efforts (as --model and --effort
        # take them); ids without an effort, or whose label does not name it, stay as they are
        script = '''[ "$1 $2" = "--gemini_dir /g" ] || { echo "Error: Please sign in to view available models." >&2; exit 1; }
printf 'Fetching available models...\\ngem-a-high\\tGem A (High)\\ngem-b \\t Gem B \\ngem-a-low\\tGem A (Low)\\n'
printf 'orch-neon\\tOrchestrator (Neon)\\nodd-max\\tOdd model\\n'
'''
        b = self.fake('agy', script)
        models, efforts, err = C.agy_catalog(b, ['--effort', 'high', '--gemini_dir', '/g'])
        self.assertEqual((efforts, err), (None, None))   # efforts per model
        self.assertEqual([(m.value, m.label, m.efforts) for m in models],
                         [('gem-a', 'Gem A', ['low', 'high']), ('gem-b', 'Gem B', []),
                          ('orch-neon', 'Orchestrator (Neon)', []), ('odd-max', 'Odd model', [])])
        models, efforts, err = C.agy_catalog(b)   # where it is signed in matters: without --gemini_dir it is not
        self.assertEqual((models, efforts), ([], None))
        self.assertIn('Please sign in', err)
        self.assertEqual((C.agy_effort_suffix('gemini-4-neon-xhigh'), C.agy_effort_suffix('orch-neon')), ('xhigh', None))
        # where agy is signed in: the last --gemini_dir (one dash or two), whatever else args holds
        self.assertEqual(C.agy_dir_args(['--effort', 'high', '--gemini_dir=/a', '-gemini-dir', '/g']), ['-gemini-dir', '/g'])
        self.assertEqual(C.agy_dir_args(['--gemini_dir', '/a', '--gemini_dir=/b']), ['--gemini_dir=/b'])
        self.assertEqual(C.agy_dir_args(['--effort', 'high']), [])
        # agy takes -effort and -model with one dash too, and keeps the last; an edit removes every spelling
        args = ['-effort', 'low', '--effort=high', '-model', 'gem-a']
        self.assertEqual(C.flag_value(args, '--effort', 'agy'), 'high')
        self.assertEqual(C.with_flag(args, '--effort', 'max', 'agy'), ['-model', 'gem-a', '--effort', 'max'])
        self.assertEqual(C.args_model(args, 'agy'), ('-model gem-a', 'gem-a'))
        self.assertEqual(C.flag_value(['-effort', 'low'], '--effort', 'claude'), None)   # claude: two dashes only
        p = {'executor': 'agy', 'model': 'gem-b', 'args': ['--effort', 'low']}
        self.assertEqual((C.kind_of(p), C.binary_of(p, 'agy'), C.model_of(p, 'agy'), C.effort_of(p, 'agy')),
                         ('agy', 'agy', 'gem-b', 'low'))

    def test_agy_effort_follows_the_model(self):
        text = DEFAULT + '\n[profiles.gem]\nexecutor = "agy"\nmodel    = "gem-a"\nargs     = ["--effort", "high"]\n'
        models = [C.Model('gem-a', efforts=['low', 'high']), C.Model('gem-b', efforts=['low']), C.Model('orch')]
        for index in (2, 3):   # gem-b, orch: high is not one of their efforts, so it goes with the switch
            ui = make_ui(text)
            ui.catalog = lambda kind, binary, p=None: (models, None, None, 'test')
            ui.choose = lambda *a, **k: ('enter', index)
            ui.pick_model('gem', ui.ed.data()['profiles']['gem'], 'agy', 'agy')
            self.assertEqual(ui.ed.data()['profiles']['gem']['args'], [])
            self.assertIn('effort high is not offered by', ui.msg)
        ui = make_ui(text)
        offered = []
        ui.catalog = lambda kind, binary, p=None: (models, None, None, 'test')
        ui.choose = lambda title, rows, *a, **k: (offered.extend(r[0] for r in rows), ('back', 0))[1]
        ui.pick_effort('gem', ui.ed.data()['profiles']['gem'], 'agy', 'agy')
        self.assertEqual(offered, ['(unset)', 'low', 'high *'])   # the model's own levels
        ui = make_ui(text.replace('"gem-a"', '"gem-a-high"').replace('["--effort", "high"]', '[]'))
        ui.pick_effort('gem', ui.ed.data()['profiles']['gem'], 'agy', 'agy')   # the id names its effort already
        self.assertIn('the model gem-a-high names its own effort; pick its base model', ui.msg)

    def test_pi_catalog(self):
        script = '''case "$1" in
--list-models) printf 'provider  model     context\\nprov-a    m-one     1M\\nprov-b    m-two     2M\\n' ;;
--help) printf '  --thinking <level>             Set thinking level: off, low, high\\n  --other\\n' ;;
esac
'''
        models, efforts, err = C.pi_catalog(self.fake('pi', script))
        self.assertIsNone(err)
        self.assertEqual([(m.value, m.label) for m in models], [('prov-a/m-one', 'context 1M'), ('prov-b/m-two', 'context 2M')])
        self.assertEqual(efforts, ['off', 'low', 'high'])

    def test_agents_run_without_the_terminal(self):
        out, err = C.run_cmd(['sh', '-c', '(: < /dev/tty) 2>/dev/null && echo tty || echo none'], 10)
        self.assertEqual((out.strip(), err), ('none', None))

    def test_version_and_missing_agent(self):
        self.assertEqual(C.version_of(self.fake('x', 'echo; echo "x 1.2"\n')), (True, 'x 1.2'))
        ok, why = C.version_of(str(self.tmp / 'missing'))
        self.assertFalse(ok)
        self.assertIn('not found', why)

    def test_where_model_and_effort_go(self):
        args = ['--keep', '-c', 'model_reasoning_effort="low"', '--config=model_reasoning_effort=high']
        self.assertEqual(C.codex_effort(args), 'low')
        self.assertEqual(C.codex_with_effort(args, 'max'), ['--keep', '-c', 'model_reasoning_effort="max"'])
        self.assertEqual(C.codex_with_effort(args, None), ['--keep'])
        self.assertEqual(C.with_flag(['--a', '--effort', 'low', '--effort=x'], '--effort', 'high'), ['--a', '--effort', 'high'])
        self.assertEqual(C.flag_value(['--effort=max'], '--effort'), 'max')
        t = 'pi -p --session-id {session} {mode}'
        t2 = C.template_with(t, '--model', 'prov/m 1')
        self.assertEqual(t2, "pi --model 'prov/m 1' -p --session-id {session} {mode}")
        self.assertEqual(C.template_value(t2, '--model'), 'prov/m 1')
        self.assertEqual(C.template_with(t2, '--model', 'p/x'), 'pi --model p/x -p --session-id {session} {mode}')
        self.assertEqual(C.template_with(t2, '--model', None), t)
        self.assertEqual(C.template_with('FOO=1 /opt/bin/pi -p', '--thinking', 'low'), 'FOO=1 /opt/bin/pi --thinking low -p')
        with self.assertRaises(C.EditError):
            C.template_with('ssh box agent -p', '--model', 'x')
        self.assertEqual(C.kind_of({'executor': 'command', 'command': '/usr/local/bin/pi -p'}), 'pi')
        self.assertEqual(C.kind_of({'executor': 'command', 'command': 'pipx run x'}), 'other')
        self.assertEqual(C.binary_of({'executor': 'codex', 'command': '~/bin/codex'}, 'codex'),
                         os.path.expanduser('~/bin/codex'))

    def test_write_config_backup_symlink(self):
        real = self.tmp / 'dotfiles' / 'alt.toml'
        real.parent.mkdir()
        real.write_text('old\n')
        real.chmod(0o640)
        link = self.tmp / 'home' / 'config.toml'
        link.parent.mkdir()
        link.symlink_to(real)
        C.write_config(link, 'new\n')
        self.assertTrue(link.is_symlink())
        self.assertEqual(real.read_text(), 'new\n')
        self.assertEqual(Path(str(real) + '.bak').read_text(), 'old\n')
        self.assertEqual(real.stat().st_mode & 0o777, 0o640)
        fresh = self.tmp / 'new-home' / 'config.toml'
        C.write_config(fresh, 'x = 1\n')
        self.assertEqual(fresh.read_text(), 'x = 1\n')
        self.assertFalse(Path(str(fresh) + '.bak').exists())
        self.assertEqual([p.name for p in fresh.parent.iterdir()], ['config.toml'])   # no temporary file left

    def test_config_problem(self):
        self.assertIsNone(AA.config_problem(DEFAULT))
        self.assertIn('default is no longer used', AA.config_problem(DEFAULT.replace('selectable', 'default = "codex"\nselectable', 1)))
        self.assertIn('selectable is empty', AA.config_problem(DEFAULT.replace('selectable = ["codex"]', 'selectable = []')))
        self.assertIn('no profile is set up yet', AA.config_problem(BUILTIN))
        self.assertIn('cannot parse', AA.config_problem('x = = 1'))


class FakeTerm:
    def size(self):
        return os.terminal_size((120, 30))

    def __getattr__(self, name):   # drawing does nothing
        return lambda *a, **k: None


def make_ui(text, path='/nonexistent/config.toml'):
    return C.UI(FakeTerm(), C.Editor(text), path, DEFAULT, AA.config_problem, text)


def with_pi():
    """The default config with its pi example enabled in place."""
    ed = C.Editor(DEFAULT)
    blk = C.example_block(DEFAULT, 'pi')
    ed.add_table('pi', blk[2], (blk[0], blk[1]))
    return ed.text()


PI = with_pi()


class ReviewFixesTest(unittest.TestCase):
    """Problems found in review: each would break a working profile or lose the user's changes."""

    def test_non_string_args_do_not_crash(self):
        p = {'executor': 'claude', 'args': ['--max-turns', 5]}
        self.assertIsNone(C.effort_of(p, 'claude'))
        self.assertIsNone(C.str_args(p))
        ui = make_ui(DEFAULT)
        ui.ask = lambda *a, **k: '["--max-turns", 5]'
        ui.edit_field('codex', tomllib.loads(DEFAULT)['profiles']['codex'], 'args')
        self.assertIn('array of strings', ui.msg)
        self.assertEqual(ui.ed.text(), DEFAULT)      # nothing committed

    def test_template_word_stops_at_shell_operators(self):
        t = 'if pi -p {mode} --model old; then echo done >&2; fi'
        new = C.template_with(t, '--model', 'p/new')
        self.assertEqual(new, 'if pi -p {mode} --model p/new; then echo done >&2; fi')
        self.assertEqual(C.template_value(t, '--model'), 'old')
        self.assertEqual(subprocess.run(['bash', '-n', '-c', new]).returncode, 0)

    def test_pi_templates_change_together_or_not_at_all(self):
        self.assertIn('[profiles.pi]', PI)
        multi = PI.replace('resume   = "pi -p --session {session} {mode}"', 'resume   = """\npi -p --session {session} {mode}"""')
        ui = make_ui(multi)
        p = ui.ed.data()['profiles']['pi']
        self.assertFalse(ui.do('x', ui.set_templates, 'pi', p, '--model', 'a/b'))   # resume cannot be edited
        self.assertEqual(ui.ed.text(), multi)                                        # so command is not either
        ui = make_ui(PI.replace('pi -p --session-id', 'pi --provider openai --model gpt-4o -p --session-id')
                       .replace('pi -p --session {', 'pi --provider openai --model gpt-4o -p --session {'))
        p = ui.ed.data()['profiles']['pi']
        self.assertTrue(ui.do('x', ui.set_templates, 'pi', p, '--model', None, ('--provider',)))
        p = ui.ed.data()['profiles']['pi']
        self.assertEqual((p['command'], p['resume']), ('pi -p --session-id {session} {mode}', 'pi -p --session {session} {mode}'))
        self.assertIn('can no longer be resumed', ui.msg)

    def pick(self, ui, models, index):
        ui.catalog = lambda kind, binary, p=None: (models, None, None, 'test')
        ui.choose = lambda *a, **k: ('enter', index)
        ui.pick_model('codex', ui.ed.data()['profiles']['codex'], 'codex', 'codex')

    def test_model_already_in_args_is_not_doubled(self):
        ui = make_ui(DEFAULT.replace('args     = []', 'args     = ["--model", "old"]'))
        before = ui.ed.text()
        self.pick(ui, [C.Model('new')], 1)
        self.assertIn('args already sets the model (--model old)', ui.msg)
        self.assertEqual(ui.ed.text(), before)

    def test_unsupported_effort_cleared_with_model_switch(self):
        ui = make_ui(DEFAULT.replace('args     = []', 'args     = ["-c", "model_reasoning_effort=\\"ultra\\""]'))
        self.pick(ui, [C.Model('m-55', efforts=['low', 'xhigh'])], 1)
        p = ui.ed.data()['profiles']['codex']
        self.assertEqual((p['model'], p['args']), ('m-55', []))
        self.assertIn('effort ultra is not offered by m-55', ui.msg)
        self.assertIn('can no longer be resumed', ui.msg)       # both notes: the model and args changed
        ui = make_ui(DEFAULT.replace('args     = []', 'args     = ["-c", "model_reasoning_effort=\\"low\\""]'))
        self.pick(ui, [C.Model('m-55', efforts=['low', 'xhigh'])], 1)   # supported: kept
        self.assertEqual(ui.ed.data()['profiles']['codex']['args'], ['-c', 'model_reasoning_effort="low"'])

    def test_save_rechecks_the_file_after_confirmation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            path.write_text(DEFAULT)
            ui = make_ui(DEFAULT, str(path))
            ui.ed.set(None, 'wait', '90s')

            def other_editor_saves_meanwhile(*a, **k):
                path.write_text(DEFAULT.replace('max_rounds = 5', 'max_rounds = 9'))
                return 'save'
            ui.review = other_editor_saves_meanwhile
            self.assertFalse(ui.save())
            self.assertIn('changed on disk', ui.msg)
            self.assertIn('max_rounds = 9', path.read_text())   # the other save is kept


class ReviewFixesRound2Test(unittest.TestCase):
    def test_template_edit_refused_when_it_would_break_bash(self):
        t = 'pi -p {mode} --model $(cat .pi-model)'
        with self.assertRaises(C.EditError):
            C.template_with(t, '--model', 'p/new')
        self.assertEqual(C.template_with('pi -p {mode} --model $HOME/m', '--model', 'p/new'), 'pi -p {mode} --model p/new')

    def test_model_in_args_is_recognised(self):
        self.assertEqual(C.args_model(['-mold'], 'codex'), ('-mold', 'old'))
        self.assertEqual(C.args_model(['--model=x'], 'claude'), ('--model=x', 'x'))
        self.assertIsNone(C.args_model(['-mold'], 'claude'))
        p = {'executor': 'codex', 'args': ['-m', 'gpt-x']}
        self.assertEqual(C.model_of(p, 'codex'), 'gpt-x')
        ui = make_ui(DEFAULT.replace('args     = []', 'args     = ["-mold"]'))
        before = ui.ed.text()
        ReviewFixesTest.pick(self, ui, [C.Model('new')], 1)
        self.assertIn('args already sets the model (-mold)', ui.msg)
        self.assertEqual(ui.ed.text(), before)

    def test_args_cannot_add_a_second_model(self):
        ui = make_ui(DEFAULT)
        ui.ed.set('codex', 'model', 'new')
        before = ui.ed.text()
        ui.ask = lambda *a, **k: '["--model", "old"]'
        ui.edit_field('codex', ui.ed.data()['profiles']['codex'], 'args')
        self.assertIn('while the model field is new', ui.msg)
        self.assertEqual(ui.ed.text(), before)

    def test_effort_levels_follow_a_model_set_in_args(self):
        ui = make_ui(DEFAULT.replace('args     = []', 'args     = ["--model", "m-55"]'))
        ui.catalog = lambda kind, binary, p=None: ([C.Model('m-55', efforts=['low', 'xhigh']), C.Model('m-6', efforts=['ultra'])],
                                           None, None, 'test')
        offered = []
        ui.choose = lambda title, rows, *a, **k: (offered.extend(r[0] for r in rows), ('back', 0))[1]
        ui.pick_effort('codex', ui.ed.data()['profiles']['codex'], 'codex', 'codex')
        self.assertEqual(offered, ['(unset)', 'low', 'xhigh'])

    def test_bare_custom_pi_model_keeps_its_provider(self):
        text = PI.replace('pi -p --session-id', 'pi --provider company --model old -p --session-id') \
                 .replace('pi -p --session {', 'pi --provider company --model old -p --session {')
        ui = make_ui(text)
        ui.catalog = lambda kind, binary, p=None: ([], [], None, 'test')
        answers = iter([('enter', 1)])   # rows: (unset), custom...
        ui.choose = lambda *a, **k: next(answers)
        ui.ask = lambda *a, **k: 'my-deployment'
        ui.pick_model('pi', ui.ed.data()['profiles']['pi'], 'pi', 'pi')
        p = ui.ed.data()['profiles']['pi']
        self.assertIn('--provider company --model my-deployment', p['command'])
        self.assertIn('--provider company --model my-deployment', p['resume'])

    def test_remove_and_rename_change_everything_or_nothing(self):
        selectable = PI.replace('selectable = ["codex"]', 'selectable = ["codex", "pi"]')
        # removal: the table ends in a value spanning lines, so it cannot be removed; selectable must stay as it was
        text = selectable.replace('note     = "Light and fast; use it for quick questions, lookups and small edits; '
                                  'its strength depends on the model it is set to"', 'note     = """\nLight and fast"""')
        ui = make_ui(text)
        ui.choose = lambda *a, **k: ('remove', 0)
        self.assertFalse(ui.remove('pi', ui.ed.data()))
        self.assertEqual(ui.ed.text(), text)
        # rename: selectable spans lines, so its reference cannot be updated; the table keeps its name too
        text = PI.replace('selectable = ["codex"]', 'selectable = [\n  "codex",\n  "pi",\n]')
        ui = make_ui(text)
        ui.ask = lambda *a, **k: 'pi2'
        self.assertIsNone(ui.rename('pi', ui.ed.data()))
        self.assertEqual(ui.ed.text(), text)
        ui = make_ui(selectable)
        ui.ask = lambda *a, **k: 'pi2'
        self.assertEqual(ui.rename('pi', ui.ed.data()), 'pi2')
        self.assertEqual(ui.ed.data()['selectable'], ['codex', 'pi2'])
        self.assertIn('[profiles.pi2]', ui.ed.text())


class ReviewFixesRound3Test(unittest.TestCase):
    def test_flags_inside_quotes_are_not_arguments(self):
        t = 'pi -p --system-prompt "Explain --model options carefully." --model old {mode}'
        self.assertEqual(C.template_value(t, '--model'), 'old')
        self.assertEqual(C.template_with(t, '--model', 'p/new'),
                         'pi -p --system-prompt "Explain --model options carefully." --model p/new {mode}')
        self.assertEqual(C.template_with(t, '--model', None), 'pi -p --system-prompt "Explain --model options carefully." {mode}')
        with self.assertRaises(C.EditError):   # twice: which one is meant is unclear
            C.template_with('pi --model a -p --model b', '--model', 'c')
        self.assertEqual(C.kind_of({'executor': 'command', 'command': 'echo "pi" | other'}), 'other')

    def pi_ui(self, command):
        text = PI.replace('"pi -p --session-id {session} {mode}"', toml_str(command + ' -p --session-id {session} {mode}')) \
                 .replace('"pi -p --session {session} {mode}"', toml_str(command + ' -p --session {session} {mode}'))
        ui = make_ui(text)
        ui.catalog = lambda kind, binary, p=None: ([C.Model('anthropic/claude-x')], [], None, 'test')
        return ui, text

    def test_api_key_blocks_model_changes(self):
        ui, text = self.pi_ui('pi --provider openai --model gpt-4o --api-key "$OPENAI_API_KEY"')
        ui.choose = lambda *a, **k: ('enter', 1)
        ui.pick_model('pi', ui.ed.data()['profiles']['pi'], 'pi', 'pi')
        self.assertIn('--api-key', ui.msg)
        self.assertEqual(ui.ed.text(), text)

    def test_typed_model_keeps_provider_listed_model_drops_it(self):
        ui, _ = self.pi_ui('pi --provider openrouter --model openai/gpt-4o')
        ui.choose = lambda *a, **k: ('enter', 2)          # rows: (unset), anthropic/claude-x, custom...
        ui.ask = lambda *a, **k: 'openai/gpt-4o-mini'
        ui.pick_model('pi', ui.ed.data()['profiles']['pi'], 'pi', 'pi')
        self.assertIn('--provider openrouter --model openai/gpt-4o-mini', ui.ed.data()['profiles']['pi']['command'])
        ui, _ = self.pi_ui('pi --provider openrouter --model openai/gpt-4o')
        ui.choose = lambda *a, **k: ('enter', 1)
        ui.pick_model('pi', ui.ed.data()['profiles']['pi'], 'pi', 'pi')
        p = ui.ed.data()['profiles']['pi']
        self.assertEqual(p['command'], 'pi --model anthropic/claude-x -p --session-id {session} {mode}')
        self.assertEqual(p['resume'], 'pi --model anthropic/claude-x -p --session {session} {mode}')

    def test_effort_levels_when_codex_chooses_the_model(self):
        ui = make_ui(DEFAULT)   # no model: codex's own configuration decides it
        ui.catalog = lambda kind, binary, p=None: ([C.Model('a', efforts=['low', 'high', 'ultra']), C.Model('b', efforts=['low', 'high'])],
                                           None, None, 'test')
        offered = []
        ui.choose = lambda title, rows, *a, **k: (offered.extend(r[0] for r in rows), ('back', 0))[1]
        ui.pick_effort('codex', ui.ed.data()['profiles']['codex'], 'codex', 'codex')
        self.assertEqual(offered, ['(unset)', 'low', 'high'])


    def test_unsetting_the_model_clears_an_effort_not_every_model_offers(self):
        ui = make_ui(DEFAULT.replace('args     = []', 'args     = ["-c", "model_reasoning_effort=\\"ultra\\""]'))
        ui.ed.set('codex', 'model', 'a')
        models = [C.Model('a', efforts=['low', 'ultra']), C.Model('b', efforts=['low', 'xhigh'])]
        ReviewFixesTest.pick(self, ui, models, 0)          # (unset)
        p = ui.ed.data()['profiles']['codex']
        self.assertNotIn('model', p)
        self.assertEqual(p['args'], [])
        self.assertIn('effort ultra is not offered by every model codex may choose', ui.msg)
        self.assertEqual(C.effort_levels(models, None), ['low'])
        ui = make_ui(DEFAULT.replace('args     = []', 'args     = ["-c", "model_reasoning_effort=\\"ultra\\""]'))
        ui.ed.set('codex', 'model', 'a')
        ReviewFixesTest.pick(self, ui, [], 0)              # no catalog (e.g. a timeout), then (unset): cleared too
        self.assertEqual(ui.ed.data()['profiles']['codex']['args'], [])
        ui = make_ui(DEFAULT.replace('args     = []', 'args     = ["-c", "model_reasoning_effort=\\"ultra\\""]'))
        ui.choose, ui.ask = (lambda *a, **k: ('enter', 1)), (lambda *a, **k: 'm-x')
        ui.catalog = lambda kind, binary, p=None: ([], None, 'timed out', 'test')
        ui.pick_model('codex', ui.ed.data()['profiles']['codex'], 'codex', 'codex')   # a typed model: kept as set
        self.assertEqual(ui.ed.data()['profiles']['codex']['args'], ['-c', 'model_reasoning_effort="ultra"'])
        self.assertEqual(C.effort_levels(models, 'a'), ['low', 'ultra'])


def toml_str(s):
    return json.dumps(s)


class LookTest(unittest.TestCase):
    """How screens read: cut text is marked, long titles wrap, only the focused button is coloured, and a change
    that went through reads differently from a refusal."""

    def test_fit_marks_a_cut(self):
        self.assertEqual(C.fit('abcdef', 6), 'abcdef')
        self.assertEqual(C.fit('abcdef', 4), 'abc…')
        self.assertEqual(C.fit('配置文件', 5), '配置…')
        self.assertEqual(C.fit('abc', 0), '')

    def test_wrap(self):
        self.assertEqual(C.wrap('wait: the longest wait', 12), ['? wait: the', '  longest', '  wait'])
        self.assertEqual(C.wrap('short', 40), ['? short'])

    def test_only_the_focused_button_is_coloured(self):
        _, (parts, _) = C.button_line(['Save', 'Back'], 1)
        self.assertEqual([p for p in parts if p[1]], [('>[ Back ]', 'focus')])
        _, (parts, _) = C.button_line(['Save', 'Back'], None)
        self.assertEqual([p for p in parts if p[1]], [])

    def test_segments_are_cut_to_the_width(self):
        t = C.Term.__new__(C.Term)
        t.color = False
        self.assertEqual(t.line([('ab', 'green'), ('cdef', 'yellow'), ('gh', '')], '', 5), 'abcd…')

    def test_every_commented_example_is_a_valid_profile(self):
        names = re.findall(r'^# \[profiles\.([\w-]+)\]', BUILTIN, re.M)
        self.assertEqual(names, ['astra', 'sol', 'opus', 'hydrogen', 'deepseek', 'remote-opus', 'sol-devbox', 'my-cli'])
        self.assertEqual(set(C.AGENTS.values()) - set(names), set())   # add profile starts from these examples
        # the transport the remote example runs on, uncommented with it
        transport = re.compile(r'^# (\[transports\.devbox\]\n)# (type .*\n)# (host .*\n)# (workdir_root .*\n)', re.M)
        self.assertRegex(BUILTIN, transport)
        for name in names:
            with self.subTest(name=name):
                text = transport.sub(r'\1\2\3\4', BUILTIN) if name == 'sol-devbox' else BUILTIN
                ed = C.Editor(text)
                blk = C.example_block(text, name)
                ed.add_table(name, blk[2], (blk[0], blk[1]))
                ed.set(None, 'selectable', [name])
                self.assertIsNone(AA.config_problem(ed.text()))

    def test_leftover_default_can_be_removed(self):
        # a config from an older version still has default: the editor shows it and Enter removes it
        old = DEFAULT.replace('selectable', 'default    = "codex"\nselectable', 1)
        ui = make_ui(old)
        self.assertIn('no longer used', ui.problem)
        ui.edit_top('default', ui.ed.data(), ['codex'])
        self.assertEqual(ui.ed.text(), DEFAULT)
        self.assertIsNone(ui.problem)

    def test_redraw_is_one_write_over_the_old_frame(self):
        # erasing in one write and drawing in the next let the terminal show the empty block: flicker
        t = C.Term.__new__(C.Term)
        t.color, t.drawn, t.at = False, 0, 0
        t.size = lambda: os.terminal_size((80, 24))
        writes = []
        t.write = writes.append
        t.draw([('a', ''), ('b', ''), ('c', '')])
        writes.clear()
        t.draw([('x', ''), ('y', '')])
        self.assertEqual(len(writes), 1)
        frame = writes[0]
        self.assertIn('\x1b[2A', frame)                          # back to the top of the old block
        self.assertLess(frame.index('x'), frame.index('\x1b[J'))  # old lines below are cleared after drawing
        self.assertNotIn('\x1b[J', frame[:frame.index('x')])

    def test_done_and_refusal_colours(self):
        ui = make_ui(DEFAULT)
        ui.set(None, 'wait', '90s')
        self.assertEqual(ui.note(), [([('  ', ''), ('changed: wait = "90s"', 'green')], '')])
        ui.done = ''
        ui.msg = 'max_rounds must be a whole number'
        self.assertEqual(ui.note(), [([('  ', ''), ('max_rounds must be a whole number', 'yellow')], '')])

    def test_command_change_notes_old_conversations(self):
        ui = make_ui(PI)
        ui.ask = lambda *a, **k: 'pi -p --session-id {session} {mode} --verbose'
        ui.edit_field('pi', ui.ed.data()['profiles']['pi'], 'command')
        self.assertTrue(ui.done.startswith('changed:'))
        self.assertIn('can no longer be resumed', ui.msg)

    def test_native_modes(self):
        # a native profile's modes: a checklist of the modes the AI may choose; all of them is the default (removed)
        ui = make_ui(DEFAULT)
        for picked, want in ((['edit', 'plan'], ['plan', 'edit']), (list(C.MODES), None)):
            ui.checklist = lambda *a, **k: picked
            ui.edit_field('codex', ui.ed.data()['profiles']['codex'], 'allowed_modes')
            self.assertEqual(ui.ed.data()['profiles']['codex'].get('modes'), want)
            self.assertIsNone(AA.config_problem(ui.ed.text()))
            self.assertNotIn('resumed', ui.msg)               # a cap does not change where a session goes
        ui.checklist = lambda *a, **k: []
        before = ui.ed.text()
        ui.edit_field('codex', ui.ed.data()['profiles']['codex'], 'allowed_modes')
        self.assertEqual((ui.ed.text(), ui.msg), (before, 'keep at least one mode'))

    def test_command_row_of_native_profiles(self):
        # named as in the config file; for a remote profile it is a path on that machine
        text = DEFAULT + '\n[transports.dev]\ntype = "ssh"\nhost = "devhost"\n'
        for executor in C.NATIVE:
            for remote in (False, True) if executor in C.REMOTE else (False,):
                ui = make_ui(text + '\n[profiles.p]\nexecutor = "%s"\n%s' % (executor, 'transport = "dev"\n' if remote else ''))
                ui.version = lambda b: (True, 'v1')
                asked, shown = [], []
                def choose(title, rows, *a, **k):
                    shown.append({r[0]: r[1] for r in rows})
                    return ('enter', [r[0] for r in rows].index('command')) if len(shown) == 1 else ('back', 0)
                ui.choose = choose
                ui.ask = lambda title, *a, **k: (asked.append(title), '~/bin/x')[1]
                ui.profile('p')
                self.assertEqual(shown[0]['command'], '(%s on PATH%s)' % (executor, ' there' if remote else ''))
                self.assertEqual(shown[1]['command'], '~/bin/x')
                self.assertEqual('on that machine' in asked[0], remote)
                self.assertEqual(ui.ed.data()['profiles']['p']['command'], '~/bin/x')
                self.assertIsNone(ui.problem)

    def test_remote_profile_runs_nothing_here(self):
        # a profile with a transport: its command is on another machine, so the editor asks it nothing here
        ui = make_ui(DEFAULT)
        self.assertEqual(ui.catalog('codex', None, {'transport': 'dev'})[:2], ([], None))
        self.assertIn('runs on another machine', ui.catalog('codex', None, {'transport': 'dev'})[2])

    def test_native_change_notes_old_conversations(self):
        # alt-agent refuses to resume a conversation after its profile's binary, model or args changed
        for field, value in (('args', ['-c', 'model_provider="other"']), ('model', 'm'), ('command', '/usr/bin/codex')):
            ui = make_ui(DEFAULT)
            ui.set('codex', field, value)
            self.assertTrue(ui.done.startswith('changed:'), field)
            self.assertIn('can no longer be resumed', ui.msg)
        ui = make_ui(DEFAULT)
        ui.set('codex', 'note', 'x')
        self.assertEqual(ui.msg, '')
        # writing out what alt-agent assumes anyway is no change: no args (args = []), no binary (command = "")
        for field, value in (('args', []), ('command', '')):
            ui = make_ui(DEFAULT.replace('args     = []', ''))
            ui.set('codex', field, value)
            self.assertTrue(ui.done.startswith('changed:'), field)
            self.assertEqual(ui.msg, '', field)
        # the codex profile chooses the config codex runs with (e.g. another provider)
        ui = make_ui(DEFAULT)
        ui.ask = lambda *a, **k: ' work '
        ui.edit_field('codex', ui.ed.data()['profiles']['codex'], 'codex_profile')
        self.assertEqual(ui.ed.data()['profiles']['codex']['codex_profile'], 'work')
        self.assertIsNone(AA.config_problem(ui.ed.text()))
        self.assertIn('can no longer be resumed', ui.msg)
        ui.ask = lambda *a, **k: ''
        ui.edit_field('codex', ui.ed.data()['profiles']['codex'], 'codex_profile')
        self.assertNotIn('codex_profile', ui.ed.data()['profiles']['codex'])
        ui = make_ui(DEFAULT.replace('args     = []', 'codex_profile = ""\nargs     = []', 1))   # an invalid empty one
        ui.ask = lambda *a, **k: ''
        ui.edit_field('codex', ui.ed.data()['profiles']['codex'], 'codex_profile')
        self.assertNotIn('codex_profile', ui.ed.data()['profiles']['codex'])
        self.assertIsNone(AA.config_problem(ui.ed.text()))
        # a command profile's modes are part of its command line
        ui = make_ui(PI)
        ui.set('pi', 'modes', {'plan': '--tools read'})
        self.assertIn('can no longer be resumed', ui.msg)

    def test_files_and_context_warn(self):
        ui = make_ui(PI)
        ui.choose = lambda *a, **k: ('enter', 1)
        ui.edit_field('pi', ui.ed.data()['profiles']['pi'], 'files')
        self.assertEqual(ui.ed.data()['profiles']['pi']['files'], 'none')
        self.assertIsNone(ui.problem)
        ui.choose = lambda *a, **k: ('enter', 0)               # local is the default: the field is removed
        ui.edit_field('pi', ui.ed.data()['profiles']['pi'], 'files')
        self.assertEqual(ui.ed.text(), PI)
        ui.ask = lambda *a, **k: '200KB'
        ui.edit_top('context_warn', ui.ed.data(), ['pi'])
        self.assertEqual(ui.ed.data()['context_warn'], '200KB')
        self.assertIsNone(ui.problem)
        ui.ask = lambda *a, **k: 'lots'
        ui.edit_top('context_warn', ui.ed.data(), ['pi'])
        self.assertIn('context_warn', ui.problem)              # saving is refused until it is fixed


DEV = '\n[transports.dev]   # the build machine\ntype = "ssh"\nhost = "devhost"   # in ~/.ssh/config\n'


class TransportTest(unittest.TestCase):
    """[transports.<name>] tables: added, changed, renamed and removed in the editor, and chosen for a profile."""

    def answers(self, ui, *asked, choose=()):
        asked, choose = list(asked), list(choose)
        ui.ask = lambda *a, **k: asked.pop(0)
        ui.choose = lambda *a, **k: choose.pop(0)

    def codex(self, ui):
        return ui.ed.data()['profiles']['codex']

    def test_tables(self):
        ed = C.Editor(DEFAULT + DEV + '\n[profiles.dev]   # same name, another kind\nexecutor = "codex"\n')
        table = ('transports', 'dev')
        ed.set(table, 'host', 'other')
        ed.set(table, 'workdir_root', '/srv/code')
        self.assertIn('host = "other"     # in ~/.ssh/config\nworkdir_root = "/srv/code"\n', ed.text())
        self.assertEqual(ed.data()['profiles']['dev'], {'executor': 'codex'})
        ed.unset(table, 'workdir_root')
        ed.rename_table(table, 'build')
        self.assertIn('[transports.build]   # the build machine\n', ed.text())
        self.assertIn('[profiles.dev]   # same name', ed.text())
        for name, why in (('build', 'already exists'), ('bad name', 'letters, digits')):
            with self.assertRaisesRegex(C.EditError, why):
                ed.add_table(('transports', name), ['type = "ssh"\n'])
        with self.assertRaisesRegex(C.EditError, 'no transport'):
            ed.set(table, 'host', 'x')
        ed.remove_table(('transports', 'build'))                 # the last one: no transports are left
        self.assertNotIn('transports', ed.data())
        self.assertEqual(ed.data()['profiles']['dev'], {'executor': 'codex'})
        ed = C.Editor('[transports]\n' + DEV)                   # with a header of its own, that stays
        ed.remove_table(table)
        self.assertEqual(ed.data(), {'transports': {}})
        ed = C.Editor('transports = { dev = { type = "ssh", host = "h" } }\n')   # inline: by hand only
        for change in (lambda: ed.set(table, 'host', 'x'), lambda: ed.remove_table(table),
                       lambda: ed.add_table(('transports', 'b'), ['type = "ssh"\n'])):
            before = ed.text()
            self.assertRaises(C.EditError, change)
            self.assertEqual(ed.text(), before)

    def test_add_and_choose_for_a_profile(self):
        ui = make_ui(DEFAULT)
        ui.set('codex', 'files', 'none')
        # chosen in the profile's transport row, whose list ends with "+ add transport"
        self.answers(ui, 'devbox', ' me@devhost ', '/srv/code', choose=[('enter', 1)])
        ui.pick_transport('codex', self.codex(ui))
        self.assertEqual(ui.ed.data()['transports'], {'devbox': {'type': 'ssh', 'host': 'me@devhost', 'workdir_root': '/srv/code'}})
        self.assertEqual(self.codex(ui)['transport'], 'devbox')
        self.assertNotIn('files', self.codex(ui))                # alt-agent refuses files with a transport
        self.assertIsNone(ui.problem)
        self.assertIn('files removed', ui.done)
        self.assertIn('full path there', ui.msg)
        self.assertIn('can no longer be resumed', ui.msg)
        self.assertEqual(ui.transport_text('devbox'), 'ssh to me@devhost, under /srv/code  (used by codex)')
        # the same again changes nothing; back to this machine
        before = ui.ed.text()
        self.answers(ui, choose=[('enter', 1)])
        ui.pick_transport('codex', self.codex(ui))
        self.assertEqual(ui.ed.text(), before)
        self.answers(ui, choose=[('enter', 0)])
        ui.pick_transport('codex', self.codex(ui))
        self.assertNotIn('transport', self.codex(ui))
        self.assertIn('this machine', ui.msg)

    def test_add_cancelled_or_refused(self):
        ui = make_ui(DEFAULT + DEV)
        before = ui.ed.text()
        for asked in ((None,), ('',), ('dev',), ('bad name',), ('b', None), ('b', ' '), ('b', 'h', None)):
            self.answers(ui, *asked)
            self.assertIsNone(ui.add_transport(), asked)
        self.assertEqual(ui.ed.text(), before)
        self.answers(ui, 'b', None, choose=[('enter', 2)])       # cancelled inside a profile's list: the profile stays
        ui.pick_transport('codex', self.codex(ui))
        self.assertEqual(ui.ed.text(), before)

    def test_choosing_changes_everything_or_nothing(self):
        # files written in a way the editor cannot remove: the new transport is not left behind without its profile
        for files in ('"files" = "none"', 'files = """\nnone"""'):
            ui = make_ui(DEFAULT.replace('[profiles.codex]\n', '[profiles.codex]\n%s\n' % files))
            before = ui.ed.text()
            self.answers(ui, 'devbox', 'devhost', '', choose=[('enter', 1)])
            ui.pick_transport('codex', self.codex(ui))
            self.assertEqual((ui.ed.text(), ui.msg, ui.done), (before, C.CANNOT, ''))
        # and a rename changes no profile when one of them cannot be changed
        ui = make_ui(DEFAULT.replace('[profiles.codex]\n', '[profiles.codex]\ntransport = "dev"\n') + DEV
                     + '\n[profiles.b]\nexecutor = "codex"\n"transport" = "dev"\n')
        before = ui.ed.text()
        self.answers(ui, 'build')
        self.assertIsNone(ui.rename_transport('dev', ui.transport_users('dev')))
        self.assertEqual((ui.ed.text(), ui.msg), (before, C.CANNOT))

    def test_conflicting_files_removed(self):
        text = DEFAULT.replace('[profiles.codex]\n', '[profiles.codex]\ntransport = "dev"\nfiles = "none"\n')
        for asked, choose, config in (((), 1, text + DEV),                  # the same transport chosen again
                                      (('dev', 'devhost', ''), 1, text)):   # one added under the name it already gives
            ui = make_ui(config)
            self.assertIsNotNone(ui.problem)
            self.answers(ui, *asked, choose=[('enter', choose)])
            ui.pick_transport('codex', self.codex(ui))
            self.assertEqual((self.codex(ui).get('files'), self.codex(ui)['transport'], ui.problem), (None, 'dev', None))
        ui = make_ui(text + DEV)                                             # or in the files row, where Enter removes it
        rows = []
        steps = [('enter', 6), ('back', 0)]
        ui.choose = lambda title, r, *a, **k: (rows.append(r), steps.pop(0))[1]
        ui.profile('codex')
        self.assertIn('Enter removes it', rows[0][6][1])
        self.assertIsNone(ui.problem)

    def test_transport_where_it_is_refused_can_be_cleared(self):
        for executor in ('executor = "command"\ncommand = "x"\nmodes = { plan = "" }',):
            ui = make_ui(DEFAULT + DEV + '\n[profiles.other]\n%s\ntransport = "dev"\n' % executor)
            self.assertIsNotNone(ui.problem)
            rows = []
            ui.choose = lambda title, r, *a, **k: (rows.append([x[0] for x in r]), ('back', 0))[1]
            ui.version = lambda b: (False, '')
            ui.profile('other')
            self.assertIn('transport', rows[0])
            ui.choose = lambda title, r, *a, **k: (rows.append([x[0] for x in r]), ('enter', 0))[1]
            ui.pick_transport('other', ui.ed.data()['profiles']['other'])
            self.assertEqual(rows[1], ['(this machine)'])
            self.assertIsNone(ui.problem)

    def test_agy_modes_on_a_transport(self):
        # agy takes plan and danger only on another machine: modes that name others are cut down, never widened
        for modes, want in (('', None), ('modes = ["plan", "edit", "danger"]\n', ['plan', 'danger']),
                            ('modes = ["edit"]\n', ['plan']), ('modes = ["danger"]\n', ['danger'])):
            ui = make_ui(DEFAULT + DEV + '\n[profiles.g]\nexecutor = "agy"\n' + modes)
            profile = lambda: ui.ed.data()['profiles']['g']
            self.answers(ui, choose=[('enter', 1)])
            ui.pick_transport('g', profile())
            self.assertEqual((profile()['transport'], profile().get('modes'), ui.problem), ('dev', want, None))
            self.assertEqual('modes limited' in ui.done, want is not None and str(want).replace("'", '"') not in modes)
        offered = []
        ui.checklist = lambda title, options, chosen: (offered.append((options, chosen)), ['plan', 'danger'])[1]
        ui.edit_field('g', profile(), 'allowed_modes')
        self.assertEqual((offered, profile()['modes']), ([(['plan', 'danger'], ['danger'])], ['plan', 'danger']))
        self.answers(ui, choose=[('enter', 0)])   # back on this machine it has the modes it was given, not all four
        ui.pick_transport('g', profile())
        self.assertEqual((profile().get('transport'), profile()['modes']), (None, ['plan', 'danger']))
        ui = make_ui(DEFAULT + DEV + '\n[profiles.g]\nexecutor = "agy"\ntransport = "dev"\n')
        ui.checklist = lambda title, options, chosen: chosen
        ui.edit_field('g', profile(), 'allowed_modes')
        self.assertNotIn('modes', profile())      # no list before, none now

    def test_remote_effort_is_typed(self):
        for executor, args in (('codex', ['-c', 'model_reasoning_effort="high"']), ('claude', ['--effort', 'high']),
                               ('agy', ['--effort', 'high'])):
            ui = make_ui(DEFAULT + DEV + '\n[profiles.r]\nexecutor = "%s"\ntransport = "dev"\n' % executor)
            profile = lambda: ui.ed.data()['profiles']['r']
            for typed, want in ((' high ', args), (None, args), ('', [])):
                self.answers(ui, typed)
                ui.pick_effort('r', profile(), executor, None)
                self.assertEqual(profile().get('args', []), want, (executor, typed))
            self.assertIsNone(ui.problem)

    def test_effort_of_a_command_profile_with_a_transport(self):
        # refused there anyway: its effort is part of the command, so args (which it has no row for) is never written
        ui = make_ui(DEFAULT + DEV + '\n[profiles.p]\nexecutor = "command"\ncommand = "pi -p --model a/b"\ntransport = "dev"\n')
        self.answers(ui)   # any question or list would fail
        ui.pick_effort('p', ui.ed.data()['profiles']['p'], 'pi', 'pi')
        self.assertNotIn('args', ui.ed.data()['profiles']['p'])
        self.assertIn('could not list effort levels', ui.msg)

    def test_remote_model_change_keeps_the_effort(self):
        # which levels a model takes there is unknown: only a model that names its own effort clears it
        for executor, args in (('codex', ['-c', 'model_reasoning_effort="high"']), ('agy', ['--effort', 'high'])):
            for typed, kept in (('m-1', True), ('m-2', True), (None, True), ('m-2-low', executor == 'codex')):
                ui = make_ui(DEFAULT + DEV + '\n[profiles.r]\nexecutor = "%s"\ntransport = "dev"\nmodel = "m-1"\nargs = %s\n'
                             % (executor, json.dumps(args)))
                self.answers(ui, *([typed] if typed else []), choose=[('enter', 1 if typed else 0)])
                ui.pick_model('r', ui.ed.data()['profiles']['r'], executor, None)
                p = ui.ed.data()['profiles']['r']
                self.assertEqual((p.get('model'), p['args'], ui.problem), (typed, args if kept else [], None), (executor, typed))

    def test_values_of_the_wrong_type_are_shown(self):
        ui = make_ui(DEFAULT.replace('[profiles.codex]\n', '[profiles.codex]\ntransport = "dev"\ncommand = 123\nmodel = 5\n')
                     .replace('args     = []', 'args     = 2026-01-01') + DEV + 'ssh_options = 2026-01-01\n')
        rows = []
        for screen, name in ((ui.transport, 'dev'), (ui.profile, 'codex')):
            ui.choose = lambda title, r, *a, **k: (rows.extend(r), ('back', 0))[1]
            screen(name)
        self.assertEqual([r[1] for r in rows if r[0] in ('ssh options', 'args')], ['2026-01-01'] * 2)
        self.assertTrue(all(isinstance(v, str) for _, v, _ in rows))
        self.answers(ui, '["-4"]', choose=[('enter', 3), ('back', 0)])       # and can be corrected
        ui.transport('dev')
        self.assertEqual(ui.ed.data()['transports']['dev']['ssh_options'], ['-4'])

    def test_values_of_the_wrong_type_are_corrected_by_the_same_text(self):
        # numbers where text belongs: choosing or typing what the row shows writes it as text
        text = DEFAULT.replace('[profiles.codex]\n', '[profiles.codex]\ntransport = 123\ncodex_profile = 45\ncommand = 67\n')
        ui = make_ui(text + DEV.replace('dev]', '123]'))
        self.assertIsNotNone(ui.problem)
        self.answers(ui, '45', '67', choose=[('enter', 2), ('enter', 3), ('enter', 1), ('enter', 4), ('back', 0)])
        ui.profile('codex')
        self.assertEqual([self.codex(ui)[k] for k in ('codex_profile', 'transport', 'command')], ['45', '123', '67'])
        self.assertIsNone(ui.problem)
        ui = make_ui(DEFAULT + '\n[profiles.c]\nexecutor = "command"\ncommand = 5\nmodes = { plan = "" }\n')
        self.answers(ui, '5', choose=[('enter', 2), ('back', 0)])
        ui.profile('c')
        self.assertEqual((ui.ed.data()['profiles']['c']['command'], ui.problem), ('5', None))

    def test_resumed_note_matches_alt_agent(self):
        # the note appears exactly when alt-agent would refuse a resume (exec_changes)
        home = os.path.expanduser('~')
        remote = DEFAULT.replace('[profiles.codex]\n', '[profiles.codex]\ntransport = "dev"\ncommand = "~/bin/codex"\n')
        dev, seen = ('transports', 'dev'), []
        for text, table, key, value in (
                (remote, dev, 'ssh', home + '/bin/ssh'), (remote, dev, 'ssh', '/usr/bin/ssh'), (remote, dev, 'ssh_options', ['-4']),
                (remote, dev, 'host', 'other'), (remote, dev, 'workdir_root', '/srv'), (remote, 'codex', 'command', home + '/bin/codex'),
                (DEFAULT, dev, 'host', 'other'), (DEFAULT, dev, 'ssh_options', ['-4'])):
            ui = make_ui(text + DEV + 'ssh = "~/bin/ssh"\n')
            snapshot = AA.exec_snapshot(AA.validate_config(ui.ed.data(), 'test')['profiles']['codex'])
            ui.set(table, key, value)
            changed = AA.exec_changes(AA.validate_config(ui.ed.data(), 'test')['profiles']['codex'], snapshot)
            self.assertEqual(C.RESUMED_NOTE in ui.msg, bool(changed), (table, key, value, changed))
            seen.append(bool(changed))
        self.assertEqual(seen, [False, True, True, True, False, True, False, False])

    def test_last_profile_removed(self):
        ui = make_ui('selectable = ["a"]\n\n[profiles.a]\nexecutor = "codex"\n')
        self.answers(ui, choose=[('remove', 0)])
        self.assertTrue(ui.remove('a', ui.ed.data()))
        self.assertEqual(ui.ed.data(), {'selectable': []})

    def test_unknown_transport_can_be_cleared(self):
        ui = make_ui(DEFAULT.replace('[profiles.codex]\n', '[profiles.codex]\ntransport = "gone"\n'))
        self.assertIn('nonexistent transport', ui.problem)
        self.answers(ui, choose=[('enter', 0)])
        ui.pick_transport('codex', self.codex(ui))
        self.assertIsNone(ui.problem)

    def test_change_rename_remove(self):
        ui = make_ui(DEFAULT.replace('[profiles.codex]\n', '[profiles.codex]\ntransport = "dev"\n') + DEV)
        self.assertIsNone(ui.problem)
        table = ('transports', 'dev')
        # what alt-agent compares before a resume: where the transport leads, not its name or workdir_root
        ui.set(table, 'workdir_root', '~/code')
        self.assertEqual((ui.done, ui.msg), ('changed: transports.dev.workdir_root = "~/code"', ''))
        ui.set(table, 'time_limit', '4h')
        self.assertEqual((ui.done, ui.msg), ('changed: transports.dev.time_limit = "4h"', ''))
        self.answers(ui, 'build')
        self.assertEqual(ui.rename_transport('dev', ui.transport_users('dev')), 'build')
        self.assertEqual((self.codex(ui)['transport'], ui.msg, ui.problem), ('build', '', None))
        ui.set(('transports', 'build'), 'host', 'other')
        self.assertIn('can no longer be resumed', ui.msg)
        # in use: not removed, which would leave the profile without its machine
        before = ui.ed.text()
        self.assertFalse(ui.remove_transport('build', ui.transport_users('build')))
        self.assertIn('in use', ui.msg)
        self.assertEqual(ui.ed.text(), before)
        ui.set('codex', 'transport', None)
        self.answers(ui, choose=[('remove', 0)])
        self.assertTrue(ui.remove_transport('build', ui.transport_users('build')))
        self.assertNotIn('transports', ui.ed.data())

    def test_screen(self):
        ui = make_ui(DEFAULT + DEV)
        steps = [(('enter', 0), 'other'), (('enter', 1), '/srv/code'), (('enter', 3), '["-p", "2222"]'), (('enter', 3), 'nope'),
                 (('enter', 3), '[1]'), (('enter', 0), ' '), (('enter', 4), '~/bin/ssh'), (('enter', 2), ' 30m '), (('enter', 1), None)]
        self.answers(ui, *[a for c, a in steps], choose=[*[c for c, _ in steps], ('enter', 5), ('back', 0)])   # the last: no --async
        ui.transport('dev')
        self.assertEqual(ui.ed.data()['transports']['dev'], {'type': 'ssh', 'host': 'other', 'workdir_root': '/srv/code',
                                                             'ssh_options': ['-p', '2222'], 'ssh': '~/bin/ssh',
                                                             'time_limit': '30m', 'async': False})
        self.assertIsNone(ui.problem)
        self.answers(ui, '30s', choose=[('enter', 2), ('back', 0)])      # too short: said so, and still to be corrected
        ui.transport('dev')
        self.assertIn('time_limit must be at least 1m', ui.problem)
        self.answers(ui, '', '', '', '', choose=[('enter', 1), ('enter', 2), ('enter', 3), ('enter', 4), ('enter', 5), ('back', 0)])   # emptied: the defaults
        ui.transport('dev')
        self.assertEqual(ui.ed.data()['transports']['dev'], {'type': 'ssh', 'host': 'other'})


class TerminalTest(unittest.TestCase):
    KEYS = {'DOWN': '\x1b[B', 'UP': '\x1b[A', 'RIGHT': '\x1b[C', 'DOWN-APP': '\x1bOB', 'HOME': '\x1b[H', 'END': '\x1b[F', 'ENTER': '\r', 'ESC': '\x1b',
            'CTRL-U': '\x15'}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='alt-agent-tui-')
        self.home = Path(self._tmp.name).resolve() / 'data'   # e.g. macOS: /var is a link to /private/var
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def drive(self, keys, timeout=20, env=None):
        """Run `alt-agent config edit` in a pseudo-terminal, type keys, return (exit code, output)."""
        env = {**{k: v for k, v in os.environ.items() if k not in ('ALT_AGENT_DEPTH', 'LC_ALL')},
               'ALT_AGENT_HOME': str(self.home), 'TERM': 'xterm', 'ESCDELAY': '25', 'LANG': 'C.UTF-8', **(env or {})}
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execve(sys.executable, [sys.executable, str(TOOL), 'config', 'edit'], env)
            finally:
                os._exit(127)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 120, 0, 0))
        out = bytearray()

        def drain(seconds):
            end = time.time() + seconds
            while time.time() < end:
                if select.select([fd], [], [], 0.05)[0]:
                    try:
                        out.extend(os.read(fd, 65536))
                    except OSError:
                        time.sleep(0.05)

        try:
            end = time.time() + 10
            while b'add profile' not in out and time.time() < end:   # the first screen is up
                drain(0.1)
            for k in keys:
                os.write(fd, self.KEYS.get(k, k).encode())
                drain(0.3)
            end = time.time() + timeout
            while time.time() < end:
                done, status = os.waitpid(pid, os.WNOHANG)
                if done:
                    return os.waitstatus_to_exitcode(status), out.decode(errors='replace')
                drain(0.1)
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            self.fail('the editor did not exit; output:\n%s' % out.decode(errors='replace')[-2000:])
        finally:
            os.close(fd)

    def test_change_and_save(self):
        (self.home / 'config.toml').write_text(DEFAULT)
        # down from the last row reaches the buttons [ Save ] [ Exit ]; the save question has [ Save ] [ Back ]
        code, out = self.drive(['DOWN-APP', 'ENTER', 'CTRL-U', '9', '0', 's', 'ENTER',
                                'END', 'DOWN', 'ENTER', 'ENTER', 'RIGHT', 'ENTER'])
        self.assertEqual(code, 0)
        self.assertNotIn('\x1b[?1049h', out)                 # inline: no switch to the alternate screen
        self.assertIn('changed: wait = "90s"', out)          # a passing note, not a line left in the scrollback
        self.assertIn('saved %s' % (self.home / 'config.toml'), out)
        self.assertIn('Save this config to', out)               # the whole config is shown before saving
        self.assertIn('max_rounds = 5', out)
        self.assertEqual((self.home / 'config.toml').read_text(), DEFAULT.replace('wait       = "60s" ', 'wait       = "90s" '))
        self.assertEqual((self.home / 'config.toml.bak').read_text(), DEFAULT)

    def test_add_transport_and_use_it(self):
        (self.home / 'config.toml').write_text(DEFAULT)
        code, out = self.drive(['END', 'ENTER', 'CTRL-U', 'dev', 'ENTER', 'devhost', 'ENTER', '/srv/code', 'ENTER',   # + add transport
                                'ESC', 'HOME', *['DOWN'] * 6, 'ENTER',          # the codex profile, after the 6 settings
                                *['DOWN'] * 3, 'ENTER', 'DOWN', 'ENTER',        # its transport row: dev, below (this machine)
                                'ESC', 'END', 'DOWN', 'ENTER', 'ENTER', 'RIGHT', 'ENTER'])
        self.assertEqual(code, 0)
        self.assertIn('ssh to devhost, under /srv/code', out)
        text = (self.home / 'config.toml').read_text()
        self.assertTrue(text.endswith('\n[transports.dev]\ntype = "ssh"\nhost = "devhost"\nworkdir_root = "/srv/code"\n'), text[-200:])
        self.assertEqual(C.tomllib.loads(text)['profiles']['codex']['transport'], 'dev')
        self.assertIsNone(AA.config_problem(text))

    def test_quit_without_saving_and_no_file_yet(self):
        code, out = self.drive(['DOWN', 'ENTER', 'CTRL-U', '5', 'ENTER', 'END', 'DOWN', 'RIGHT', 'ENTER',
                                'RIGHT', 'ENTER'])
        self.assertEqual(code, 0)
        self.assertIn('You have unsaved changes', out)
        self.assertIn('exited without saving', out)
        self.assertEqual(list(self.home.iterdir()), [])   # nothing written

    def test_any_terminal_type_and_locale(self):
        # plain ANSI sequences: no terminfo entry is needed, and the locale does not matter
        env = {'TERM': 'xterm-no-such-terminal', 'LANG': 'xx_YY.UTF-8', 'LC_ALL': 'xx_YY.UTF-8'}
        (self.home / 'config.toml').write_text(DEFAULT)   # the built-in default sets up no profile, so it cannot be saved as is
        code, out = self.drive(['DOWN', 'DOWN', 'ENTER', 'CTRL-U', '7', 'ENTER', 'ESC', 'ENTER', 'ENTER'], env=env)
        self.assertIn('Save and exit', out)   # Esc on the main menu = Exit; with changes it asks, Save and exit first
        self.assertEqual(code, 0, out[-2000:])
        self.assertNotIn('Traceback', out)
        self.assertIn('max_rounds = 7', (self.home / 'config.toml').read_text())

    def test_ctrl_c_quits_without_saving(self):
        (self.home / 'config.toml').write_text(DEFAULT)
        code, out = self.drive(['DOWN', 'ENTER', 'CTRL-U', '5', 'ENTER', '\x03'])
        self.assertEqual(code, 0)
        self.assertIn('exited without saving', out)
        self.assertNotIn('Traceback', out)
        self.assertEqual((self.home / 'config.toml').read_text(), DEFAULT)

    def test_terminal_restored_after_sigterm_and_sigquit(self):
        for sig in (signal.SIGTERM, signal.SIGQUIT):
            pid, fd = pty.fork()
            if pid == 0:
                env = {**os.environ, 'ALT_AGENT_HOME': str(self.home), 'TERM': 'xterm'}
                env.pop('ALT_AGENT_DEPTH', None)
                try:
                    os.execve(sys.executable, [sys.executable, str(TOOL), 'config', 'edit'], env)
                finally:
                    os._exit(127)
            try:
                out = bytearray()
                end = time.time() + 10
                while b'add profile' not in out and time.time() < end:
                    if select.select([fd], [], [], 0.1)[0]:
                        out.extend(os.read(fd, 65536))
                self.assertIn(b'add profile', out)
                os.kill(pid, sig)
                end = time.time() + 10
                while time.time() < end:
                    done, status = os.waitpid(pid, os.WNOHANG)
                    if done:
                        break
                    if select.select([fd], [], [], 0.1)[0]:
                        with contextlib.suppress(OSError):
                            out.extend(os.read(fd, 65536))
                self.assertTrue(done, 'the editor did not exit on %s' % sig)
                lflag = termios.tcgetattr(fd)[3]
                self.assertTrue(lflag & termios.ECHO and lflag & termios.ICANON, 'terminal left in cbreak mode')
                self.assertTrue(out.rstrip().endswith(b'\x1b[?25h'), 'cursor left hidden')
            finally:
                os.close(fd)

    def test_needs_a_terminal(self):
        r = subprocess.run([sys.executable, str(TOOL), 'config', 'edit'], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env={**{k: v for k, v in os.environ.items() if k != 'ALT_AGENT_DEPTH'},
                                                          'ALT_AGENT_HOME': str(self.home)})
        self.assertEqual(r.returncode, 2)
        self.assertIn('needs a terminal', r.stderr)


if __name__ == '__main__':
    unittest.main()
