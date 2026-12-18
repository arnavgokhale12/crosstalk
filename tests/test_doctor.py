"""crosstalk doctor: temporary HOME and fixtures only. Nothing here runs a real CLI."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import agy_usage, cli, doctor, orchestrate, report, usage  # noqa: E402

HOOK = '/opt/py/bin/python3 -m crosstalk.usage statusline'
SECRET = 'sk-very-secret'


def no_process(*a, **k):
    raise AssertionError('doctor must not start a process or open a socket here')


def tree(root):
    """Every path under root with its type, mode, mtime and content."""
    out = {}
    for p in sorted(Path(root).rglob('*')):
        st = p.lstat()
        out[str(p)] = (st.st_mode, st.st_mtime_ns, p.read_bytes() if p.is_file() else None)
    return out


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home, self.proj, self.bin = (self.root / n for n in ('home', 'proj', 'bin'))
        for d in (self.home, self.proj, self.bin):
            d.mkdir()
        self.cache = self.home / '.cache/crosstalk/claude-usage.json'
        self.now = time.time()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('CROSSTALK_', 'XDG_')) and k not in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME')}
        env.update(HOME=str(self.home), PATH=str(self.bin), XDG_CACHE_HOME=str(self.home / '.cache'))
        self.patch(mock.patch.dict(os.environ, env, clear=True))
        self.patch(mock.patch.object(usage, 'CODEX_HOME', self.home / '.codex'))
        self.patch(mock.patch.object(usage, 'CLAUDE_PROJECTS', self.home / '.claude/projects'))
        self.patch(mock.patch.object(orchestrate, 'FRESH', float(usage.STALE)))
        for target in ('subprocess.Popen', 'subprocess.run', 'os.system', 'socket.socket'):
            self.patch(mock.patch(target, side_effect=no_process))
        usage._file_cache.clear()
        self.addCleanup(usage._file_cache.clear)

    def patch(self, p):
        p.start()
        self.addCleanup(p.stop)

    # fixtures
    def put(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    def install(self, *names):
        for n in names:
            (self.bin / n).write_text('#!/bin/sh\nexit 99\n')
            (self.bin / n).chmod(0o755)

    def rollout(self, age=30, name='a', **windows):
        rl = {'limit_id': 'codex'}
        for key, mins, win in (('primary', 300, 'five'), ('secondary', 10080, 'week')):
            if win in windows:
                pct, reset = windows[win]
                rl[key] = {'used_percent': pct, 'window_minutes': mins, 'resets_at': reset and self.now + reset}
        self.put(self.home / f'.codex/sessions/2027/01/15/rollout-{name}.jsonl', json.dumps(
            {'timestamp': self.now - age, 'type': 'event_msg',
             'payload': {'type': 'token_count', 'rate_limits': rl}}) + '\n')

    def claude(self, five=(20, 3600), week=(30, 86400), age=30):
        d = {'captured_at': self.now - age}
        for name, w in (('five_hour', five), ('seven_day', week)):
            if w:
                d[name] = {'used_percentage': w[0], 'resets_at': self.now + w[1], 'captured_at': self.now - age}
        self.put(self.cache, d)

    def status_line(self, command, path=None):
        self.put(path or self.home / '.claude/settings.json',
                 {'env': {'TOKEN': SECRET}, 'statusLine': {'type': 'command', 'command': command}})

    def healthy(self):
        self.install('codex', 'claude', 'agy')
        self.rollout(five=(10, 3600), week=(20, 86400))
        self.claude()
        self.status_line(HOOK)
        self.put(self.proj / 'HANDOFF.md', 'private note\n')
        self.put(report.checkpoint_path(self.proj), {'goal': 'private goal'})

    # runs
    def build(self, **k):
        return doctor.build(self.proj, now=self.now, **k)

    def run_cli(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            cli.main(['doctor', '--project', str(self.proj), *args])
        return cm.exception.code, buf.getvalue()

    def window(self, agent, window='five_hour', **k):
        return next(q for q in self.build(**k)['quotas'] if (q['agent'], q['window']) == (agent, window))


class Command(Base):
    def test_healthy_exits_0_and_changes_nothing(self):
        self.healthy()
        before = tree(self.root)
        code, txt = self.run_cli()
        jcode, js = self.run_cli('--json')
        self.assertEqual((code, jcode), (0, 0), txt)
        self.assertEqual(tree(self.root), before)
        self.assertIn('result: ok', txt)
        r = json.loads(js)
        self.assertEqual((r['status'], r['exit_code'], r['probed']), ('ok', 0, False))
        for private in (SECRET, 'private note', 'private goal', '/opt/py'):
            self.assertNotIn(private, txt + js)

    def test_empty_setup_fails_and_creates_nothing(self):
        before = tree(self.root)
        code, txt = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn('missing', txt)
        self.assertEqual(tree(self.root), before)

    def test_warnings_exit_1(self):
        self.healthy()
        (self.bin / 'agy').unlink()
        self.assertEqual(self.run_cli()[0], 1)

    def test_missing_project_directory(self):
        out = []
        self.assertEqual(doctor.main(['--json', '--project', str(self.root / 'nope')], out.append), 2)
        self.assertEqual(json.loads(out[0])['error'], 'project')

    def test_non_numeric_environment_setting(self):
        out = []
        import crosstalk
        with mock.patch.dict(sys.modules), mock.patch.dict(os.environ, CROSSTALK_USAGE_FRESH_SECS='soon'):
            saved = crosstalk.orchestrate
            del sys.modules['crosstalk.orchestrate'], crosstalk.orchestrate
            try:
                code = doctor.main(['--json', '--project', str(self.proj)], out.append)
            finally:
                crosstalk.orchestrate = saved
        self.assertEqual((code, json.loads(out[0])['error']), (2, 'environment'))


class Clis(Base):
    def test_paths_missing_and_override(self):
        self.install('codex', 'my-claude')
        os.environ['CROSSTALK_CLAUDE_BIN'] = str(self.bin / 'my-claude')
        os.environ['CROSSTALK_CODEX_BIN'] = 'nope'
        c = {x['name']: x for x in self.build()['clis']}
        self.assertEqual(c['claude']['path'], str(self.bin / 'my-claude'))
        self.assertEqual(c['claude']['override'], 'CROSSTALK_CLAUDE_BIN')
        self.assertEqual((c['codex']['state'], c['codex']['level']), ('missing', 'fail'))
        self.assertEqual((c['agy']['path'], c['agy']['level']), (None, 'warn'))


class Quotas(Base):
    def test_ok_has_age_source_and_left(self):
        self.rollout(five=(10, 3600))
        q = self.window('codex')
        self.assertEqual((q['state'], q['left_pct'], q['age_seconds'], q['source']),
                         ('ok', 90.0, 30, 'codex rollout'))
        self.assertEqual(self.window('codex', 'seven_day')['state'], 'absent')

    def test_stale_expired_exhausted_for_both(self):
        for age, pct, reset, want in ((601, 10, 3600, 'stale'), (30, 10, -5, 'expired'),
                                      (30, 100, 3600, 'exhausted'), (9000, 100, 3600, 'exhausted')):
            usage._file_cache.clear()
            self.rollout(age=age, five=(pct, reset))
            self.claude(five=(pct, reset), age=age)
            for agent in ('codex', 'claude'):
                q = self.window(agent)
                self.assertEqual((q['state'], q['level']), (want, 'warn'), agent)
                self.assertEqual(q['age_seconds'], age)
            if want == 'expired':
                self.assertIsNone(q['left_pct'])

    def test_newest_codex_reading_wins(self):
        self.rollout(age=30, name='a', five=(50, 3600))
        self.rollout(age=900, name='b', five=(10, 3600))
        self.assertEqual(self.window('codex')['left_pct'], 50.0)

    def test_malformed(self):
        self.rollout(five=(None, 3600), week=(10, None))
        self.assertEqual(self.window('codex')['state'], 'malformed')
        self.assertEqual(self.window('codex', 'seven_day')['state'], 'malformed')
        for raw in ('{oops', '[]', '{"five_hour": {"used_percentage": NaN}}', '{"five_hour": 3}',
                    '{"five_hour": {"resets_at": 9999999999}}'):
            self.put(self.cache, raw)
            self.assertEqual(self.window('claude')['state'], 'malformed', raw)

    def test_absent_and_unknown_age(self):
        self.assertEqual(self.window('claude')['state'], 'absent')
        self.assertIn('no Claude usage cache', self.window('claude')['note'])
        self.put(self.cache, {'five_hour': {'used_percentage': 5, 'resets_at': self.now + 60}})
        q = self.window('claude')
        self.assertEqual((q['state'], q['age_seconds']), ('stale', None))
        self.assertIn('capture time unknown', q['note'])
        self.claude(age=-5000)
        self.assertIn('future', self.window('claude')['note'])
        self.assertEqual(self.window('claude')['state'], 'stale')

    def test_confirmed_limit_with_unknown_reset(self):
        self.claude()
        self.put(usage.override_path('claude'), {'agent': 'claude', 'window': 'five_hour', 'resets_at': None,
                                                 'marked_at': self.now - 60, 'source': SECRET})
        q = self.window('claude')
        self.assertEqual((q['state'], q['left_pct'], q['resets_at'], q['note']),
                         ('exhausted', 0.0, None, 'reset unknown'))
        self.assertNotIn(SECRET, json.dumps(self.build()))
        self.assertEqual(self.window('claude', 'seven_day')['state'], 'ok')

    def test_malformed_limit_record_is_reported(self):
        self.claude()
        self.put(usage.override_path('claude'), '{')
        q = self.window('claude')
        self.assertEqual((q['state'], q['level']), ('ok', 'warn'))
        self.assertIn('limit record', q['note'])

    def test_different_freshness_limit_warns(self):
        self.assertEqual(self.build()['freshness']['level'], 'ok')
        with mock.patch.object(orchestrate, 'FRESH', 60.0):
            self.assertEqual(self.build()['freshness']['level'], 'warn')


class Probe(Base):
    def probe(self, stdout='', code=0, exc=None):
        self.install('agy')
        done = subprocess.CompletedProcess([], code, stdout, SECRET)
        with mock.patch('crosstalk.agy_usage.subprocess.run', side_effect=exc, return_value=done) as run:
            q = self.window('agy', 'seven_day', probe=True)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], [str(self.bin / 'agy'), 'usage', '--json'])
        self.assertNotIn(SECRET, json.dumps(q))
        return q

    @staticmethod
    def doc(status='SUCCESS', **bucket):
        b = dict({'id': 'gemini-weekly', 'window': 'weekly', 'remaining_fraction': 0.5}, **bucket)
        return json.dumps({'status': status, 'command': {'data': {'groups': [{'buckets': [b]}]}}})

    def test_not_probed_is_unknown_not_a_warning(self):
        q = self.window('agy', 'seven_day')          # Base forbids every process start
        self.assertEqual((q['state'], q['level']), ('unknown', 'info'))

    def test_success(self):
        q = self.probe(self.doc(reset_time='2099-01-01T00:00:00Z'))
        self.assertEqual((q['state'], q['left_pct'], q['level']), ('ok', 50.0, 'ok'))
        self.assertEqual(self.probe(self.doc())['note'], 'reset unknown')

    def test_each_failure_has_its_own_reason(self):
        cases = [(dict(exc=subprocess.TimeoutExpired('agy', 10, SECRET)), 'timeout', 'unknown'),
                 (dict(exc=OSError(SECRET)), 'could not start', 'unknown'),
                 (dict(stdout=SECRET, code=3), 'exit code 3', 'unknown'),
                 (dict(stdout=SECRET), 'unparseable output', 'malformed'),
                 (dict(exc=UnicodeDecodeError('utf-8', b'\xff', 0, 1, SECRET)), 'unparseable output', 'malformed'),
                 (dict(stdout=self.doc(status=SECRET)), 'status not SUCCESS', 'unknown'),
                 (dict(stdout=self.doc(id='other')), 'weekly bucket missing', 'absent'),
                 (dict(stdout=self.doc(remaining_fraction=SECRET)), 'malformed bucket', 'malformed')]
        for kw, reason, state in cases:
            q = self.probe(**kw)
            self.assertEqual((q['note'], q['state'], q['level']), (f'probe: {reason}', state, 'warn'))

    def test_absent_cli_starts_nothing(self):
        self.assertEqual(agy_usage.diagnose(), (None, agy_usage.ABSENT))
        self.assertEqual(self.window('agy', 'seven_day', probe=True)['state'], 'absent')


class StatusLine(Base):
    def check(self):
        return self.build()['status_line']

    def test_crosstalk_hook_is_ok_and_none_warns(self):
        self.assertEqual(self.check()['level'], 'warn')
        self.status_line(HOOK)
        s = self.check()
        self.assertEqual((s['level'], s['effective_scope']), ('ok', 'user'))

    def test_project_files_override_user(self):
        self.status_line(HOOK)
        self.status_line(f'/private/place/mine.sh --key {SECRET}', self.proj / '.claude/settings.json')
        s = self.check()
        self.assertEqual((s['level'], s['effective_scope']), ('warn', 'project'))
        self.assertIn('mine.sh', s['note'])
        self.assertNotIn(SECRET, json.dumps(s))
        self.assertNotIn('/private/place', json.dumps(s))
        self.status_line(HOOK, self.proj / '.claude/settings.local.json')
        self.assertEqual(self.check()['effective_scope'], 'project local')
        self.assertEqual(self.check()['level'], 'ok')

    def test_config_dir_and_malformed_files(self):
        os.environ['CLAUDE_CONFIG_DIR'] = str(self.root / 'cfg')
        self.status_line(HOOK, self.root / 'cfg/settings.json')
        self.assertEqual(self.check()['level'], 'ok')
        for raw in (f'{{"{SECRET}', '[]', '{"statusLine": "x"}'):
            self.put(self.proj / '.claude/settings.json', raw)
            s = self.check()
            self.assertEqual((s['level'], s['files'][1]['state']), ('warn', 'malformed'))
            self.assertNotIn(SECRET, json.dumps(s))

    def test_command_name_never_leaks(self):
        for cmd, want in (('/a/b/line.sh --x y', 'line.sh'), (f'KEY={SECRET} /a/tool', 'tool'),
                          (f'X=$(cat {SECRET} ) y', '(unnamed command)'), (f'"{SECRET}', '(unnamed command)'),
                          (f'$(echo {SECRET})', '(unnamed command)'), (f'KEY={SECRET}', '(unnamed command)')):
            self.assertEqual(doctor.command_name(cmd), want)


class Workflow(Base):
    def test_absent_is_info(self):
        r = self.build()
        for k in ('checkpoint', 'handoff'):
            self.assertEqual((r[k]['state'], r[k]['level']), ('absent', 'info'))

    def test_bad_files_fail(self):
        self.put(report.checkpoint_path(self.proj), '{' + SECRET)
        (self.proj / 'HANDOFF.md').write_bytes(b'\xff\xfe')
        r = self.build()
        for k in ('checkpoint', 'handoff'):
            self.assertEqual((r[k]['state'], r[k]['level']), ('unreadable', 'fail'))
        self.assertNotIn(SECRET, json.dumps(r))
        (self.proj / 'HANDOFF.md').unlink()
        (self.proj / 'HANDOFF.md').mkdir()
        self.assertEqual(self.build()['handoff']['level'], 'fail')

    def test_state_dir_inside_project_fails(self):
        os.environ['CROSSTALK_STATE_DIR'] = str(self.proj / 'state')
        self.assertEqual(self.build()['checkpoint']['state'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
