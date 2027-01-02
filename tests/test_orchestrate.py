"""Offline tests for `crosstalk run/status/resume` using fake `claude` and `codex` executables.
No real agent, network or user setting is touched."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from crosstalk import orchestrate as o  # noqa: E402
from crosstalk import usage as _usage  # noqa: E402


def isolated_env(tmp, bin_dir):
    """Env for a CLI process that can't see the real HOME, quota caches, exhaustion marks or CLIs."""
    t = Path(tmp)
    home = t / 'home'
    home.mkdir(exist_ok=True)
    return {'HOME': str(home), 'XDG_CACHE_HOME': str(home / '.cache'),
            'XDG_STATE_HOME': str(home / '.local' / 'state'),
            'CODEX_HOME': str(t / 'nocodex'), 'CLAUDE_CONFIG_DIR': str(t / 'noclaude'),
            'CROSSTALK_CLAUDE_USAGE': str(t / 'none.json'), 'CROSSTALK_USAGE_DIR': str(t / 'usage'),
            'CROSSTALK_CODEX_BIN': str(Path(bin_dir) / 'codex'),
            'CROSSTALK_CLAUDE_BIN': str(Path(bin_dir) / 'claude')}


class isolated_process:
    """Apply isolated_env to this process, including usage paths fixed at import and its snapshot cache."""
    def __init__(self, tmp, bin_dir):
        self.env = isolated_env(tmp, bin_dir)

    def __enter__(self):
        self._old_env = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self._old_attrs = {k: getattr(_usage, k) for k in ('HOME', 'CODEX_HOME', 'CLAUDE_PROJECTS')}
        _usage.HOME = Path(self.env['HOME'])
        _usage.CODEX_HOME = Path(self.env['CODEX_HOME'])
        _usage.CLAUDE_PROJECTS = Path(self.env['CLAUDE_CONFIG_DIR']) / 'projects'
        self._old_snap = dict(_usage._snap)
        _usage._snap.update(at=0.0, val=None)
        _usage._file_cache.clear()
        return self

    def __exit__(self, *exc):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k, v in self._old_attrs.items():
            setattr(_usage, k, v)
        _usage._snap.clear()
        _usage._snap.update(self._old_snap)
        _usage._file_cache.clear()

FAKE = r'''#!@PY@
import json, os, re, sys, time
from pathlib import Path
t0 = time.time()
agent = os.path.basename(sys.argv[0])
text = sys.stdin.read()
role = re.search(r'ROLE: (\w+)', text).group(1)
m = re.search(r'^Current step: (.+?) \((?:small|substantial)\)$', text, re.M)
step = m.group(1) if m else None
log = Path(os.environ['FAKE_LOG'])
prior = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
n = sum(1 for p in prior if p['role'] == role and p['step'] == step and (step or p['agent'] == agent))
sc = json.loads(Path(os.environ['FAKE_SCENARIO']).read_text())
seq = (sc.get(f'{agent}:{role}:{step}') or sc.get(f'{role}:{step}') or sc.get(f'{agent}:{role}')
       or sc.get(role) or [{}])
r = seq[min(n, len(seq) - 1)]
out, code = r.get('out', 'SUMMARY: ok\nVERIFIED: pass - tests pass\nNEXT: none'), r.get('code', 0)
if r.get('barrier'):          # wait until `need` processes reached the same barrier: proves overlap
    bar = Path(os.environ['FAKE_BAR'])
    (bar / f'{r["barrier"]}.{agent}.{os.getpid()}').write_text('x')
    while len(list(bar.glob(r['barrier'] + '.*'))) < r.get('need', 2):
        if time.time() - t0 > 10:
            out, code = 'NO-OVERLAP', 9
            break
        time.sleep(0.02)
time.sleep(r.get('sleep', 0))
for name, body in (r.get('write') or {}).items():
    Path(name).write_text(body)
with log.open('a') as fh:
    fh.write(json.dumps(dict(agent=agent, role=role, step=step, argv=sys.argv[1:], cwd=os.getcwd(),
                             depth=os.environ.get('CROSSTALK_RUN_DEPTH'), stdin_has_goal='Goal:' in text,
                             rework='Review notes' in text, interrupted_note='interrupted' in text,
                             text=text, t0=t0, t1=time.time())) + '\n')
sys.stdout.write(out.replace('@STEP@', step or ''))
sys.stderr.write(r.get('err', ''))
sys.exit(code)
'''

PLAN = json.dumps({'steps': [
    {'title': 'Tweak docs', 'size': 'small', 'instructions': 'fix a typo'},
    {'title': 'Build feature', 'size': 'substantial', 'instructions': 'implement it'}]})
QUOTA = {'code': 1, 'out': '', 'err': 'ERROR: You have hit your usage limit. Try again later.'}
NOW = time.time()


def win(left, age=60):
    return {'pct': 100.0 - left, 'resets_at': NOW + 3600, 'seen_at': time.time() - age, 'source': 'test'}


def snap(codex=80, claude=80, codex_wk=90, claude_wk=90):
    return {'codex': codex if codex is None or isinstance(codex, dict) else win(codex),
            'claude': claude if claude is None or isinstance(claude, dict) else win(claude),
            'codex_wk': win(codex_wk) if codex_wk is not None else None,
            'claude_wk': win(claude_wk) if claude_wk is not None else None}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.project, self.bin, self.statedir = t / 'proj', t / 'bin', t / 'state'
        self.project.mkdir()
        self.bin.mkdir()
        (self.project / 'a.txt').write_text('hello')
        self.log, self.scn = t / 'log.jsonl', t / 'scenario.json'
        (t / 'bar').mkdir()
        self.env = {'FAKE_LOG': str(self.log), 'FAKE_SCENARIO': str(self.scn), 'CROSSTALK_STATE_DIR': str(self.statedir),
                    'FAKE_BAR': str(t / 'bar')}
        cleared = ['CROSSTALK_RUN_DEPTH', 'CROSSTALK_CLAUDE_BIN', 'CROSSTALK_CODEX_BIN']
        self._old = {k: os.environ.get(k) for k in list(self.env) + cleared}
        os.environ.update(self.env)
        for k in cleared:
            os.environ.pop(k, None)
        self.installed = set()
        self.install('codex', 'claude')
        self.scenario({'planner': [{'out': PLAN}], 'reviewer': [{'out': 'looks right\nVERDICT: pass\nNOTES: ok'}],
                       'transfer': [{'out': 'ACK: lead. Taking over.'}]})
        self.snap = snap()
        self.lines = []

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def install(self, *agents):
        for a in agents:
            p = self.bin / a
            p.write_text(FAKE.replace('@PY@', sys.executable))
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
            self.installed.add(a)

    def scenario(self, d, **more):
        d = dict(d, **more)
        self.scn.write_text(json.dumps(d))
        self.cur = d

    def update(self, **kv):
        self.scenario(self.cur, **kv)

    def which(self, name):
        p = self.bin / name
        return str(p) if name in self.installed and p.exists() else None

    def coord(self):
        return o.Coordinator(self.project, out=self.lines.append, snap_fn=lambda: self.snap, which=self.which)

    def calls(self, **match):
        if not self.log.exists():
            return []
        rows = [json.loads(l) for l in self.log.read_text().splitlines()]
        return [r for r in rows if all(r.get(k) == v for k, v in match.items())]

    def state(self):
        return o.load_state(self.project)


class FullCycle(Base):
    def test_plan_delegate_review_done(self):
        rc = self.coord().start('ship the feature', lead='auto')
        self.assertEqual(rc, 0, self.lines)
        st = self.state()
        self.assertEqual(st['status'], 'done')
        self.assertEqual(st['lead'], 'codex')
        small, big = st['steps']
        self.assertEqual((small['owner'], small['state']), ('codex', 'done'))
        self.assertEqual((big['owner'], big['state']), ('claude', 'done'))
        roles = [(c['agent'], c['role']) for c in self.calls()]
        self.assertEqual(roles, [('codex', 'planner'), ('codex', 'executor'), ('claude', 'executor'),
                                 ('codex', 'reviewer')])
        for c in self.calls():
            self.assertEqual(c['cwd'], str(self.project.resolve()))
            self.assertEqual(c['depth'], '1')
            self.assertTrue(c['stdin_has_goal'])
            self.assertFalse(any('dangerous' in a or 'bypass' in a.lower() or a == '--trust' for a in c['argv']))
        plan = self.calls(role='planner')[0]['argv']
        self.assertIn('read-only', plan)
        self.assertEqual(self.calls(agent='codex', role='executor')[0]['argv'][:3], ['exec', '--sandbox', 'workspace-write'])
        self.assertIn('acceptEdits', self.calls(agent='claude', role='executor')[0]['argv'])
        self.assertIn('read-only', self.calls(role='reviewer')[0]['argv'])
        self.assertTrue(any('delegated to claude' in l for l in self.lines))

    def test_checkpoint_private_outside_repo_bounded(self):
        self.update(**{'claude:executor': [{'out': 'x' * 5000 + '\nSUMMARY: ' + 'y' * 3000 + '\nVERIFIED: ok'}]})
        self.coord().start('goal')
        d = o.run_dir(self.project)
        self.assertNotIn(str(self.project.resolve()), str(d))
        f = d / 'state.json'
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(self.state()['status'], 'done')
        self.assertLessEqual(len(self.state()['steps'][1]['summary']), o.SUMMARY_LEN)
        self.assertFalse(list(self.project.glob('*state*')))
        self.assertFalse(list(d.glob('*.tmp')))

    def test_status_command(self):
        self.coord().start('goal')
        out = []
        self.assertEqual(o.status(self.project, out=out.append, snap_fn=lambda: self.snap), 0)
        text = '\n'.join(out)
        self.assertIn('status: done', text)
        self.assertIn('Build feature', text)

    def test_rework_then_pass(self):
        self.update(reviewer=[{'out': 'VERDICT: fail\nNOTES: missing test'}, {'out': 'VERDICT: pass'}])
        self.assertEqual(self.coord().start('goal'), 0)
        ex = self.calls(agent='claude', role='executor')
        self.assertEqual(len(ex), 2)
        self.assertTrue(ex[1]['rework'])

    def test_review_fails_twice_pauses(self):
        self.update(reviewer=[{'out': 'VERDICT: fail\nNOTES: wrong'}])
        self.assertEqual(self.coord().start('goal'), 2)
        self.assertEqual(self.state()['status'], 'paused')
        self.assertEqual(len(self.calls(agent='claude', role='executor')), 2)


class DryRun(Base):
    def test_no_calls_no_checkpoint(self):
        self.assertEqual(self.coord().start('goal', dry=True), 0)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.state())
        self.assertFalse(o.run_dir(self.project).exists())
        text = '\n'.join(self.lines)
        self.assertIn('dry run', text)
        self.assertIn('substantial steps -> claude', text)

    def test_cli_entry_dry_run(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / 'src'), **isolated_env(self.tmp.name, self.bin))
        p = subprocess.run([sys.executable, '-c', 'from crosstalk.cli import main; main()', 'run', 'goal',
                            '--dry-run', '--lead', 'claude', '--project', str(self.project)],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('claude leads (preferred, unknown)', p.stdout)
        self.assertEqual(self.calls(), [])

    def test_cli_dry_runs_ignore_synthetic_outer_exhaustion(self):
        """Both CLIs marked exhausted in the caller's HOME/cache must not reach isolated CLI runs."""
        outer = Path(self.tmp.name) / 'outer'
        cache = outer / '.cache' / 'crosstalk'
        cache.mkdir(parents=True)
        now = time.time()
        for a in ('codex', 'claude'):
            (cache / f'exhausted-{a}.json').write_text(json.dumps(dict(
                agent=a, window='five_hour', resets_at=now + 3 * 3600, marked_at=now, source='synthetic', version=1)))
        leak = {'HOME': str(outer), 'XDG_CACHE_HOME': str(outer / '.cache'), 'CROSSTALK_USAGE_DIR': str(cache),
                'CROSSTALK_CLAUDE_USAGE': str(cache / 'claude-usage.json')}
        old = {k: os.environ.get(k) for k in leak}
        os.environ.update(leak)
        try:
            _usage._snap.update(at=0.0, val=None)
            seen = _usage.snapshot(now)
            self.assertTrue(seen['codex'].get('exhausted') and seen['claude'].get('exhausted'))  # state is live
            env = dict(os.environ, PYTHONPATH=str(ROOT / 'src'), **isolated_env(self.tmp.name, self.bin))
            p = subprocess.run([sys.executable, '-c', 'from crosstalk.cli import main; main()', 'run', 'goal',
                                '--dry-run', '--lead', 'claude', '--project', str(self.project)],
                               capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn('claude leads (preferred, unknown)', p.stdout)
            self.assertNotIn('exhausted', p.stdout)
            with isolated_process(self.tmp.name, self.bin):
                iso = _usage.snapshot()
                self.assertFalse(any((iso.get(a) or {}).get('exhausted') for a in ('codex', 'claude')), iso)
                out = []
                with mock.patch('builtins.print', side_effect=lambda *a, **k: out.append(' '.join(map(str, a)))):
                    rc = o.main(['run', 'x', '--lead', 'codex', '--no-return', '--dry-run',
                                 '--project', str(self.project)])
                self.assertEqual(rc, 0)
                self.assertTrue(any('codex leads' in l for l in out), out)
                self.assertFalse(any('exhausted' in l for l in out), out)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            _usage._snap.update(at=0.0, val=None)
        self.assertEqual(self.calls(), [])


class Routing(Base):
    def test_preferred_lead_honored(self):
        self.coord().start('goal', lead='claude')
        self.assertEqual(self.state()['lead'], 'claude')
        self.assertEqual(self.calls()[0]['agent'], 'claude')
        self.assertEqual(self.state()['steps'][1]['owner'], 'codex')

    def test_low_preferred_lead_is_kept_above_warn_and_conserves(self):
        # An explicit lead stays lead above the 15% handoff line and conserves instead:
        # below its 40% delegation threshold it delegates even the small step.
        self.snap = snap(codex=16)
        self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'codex')
        self.assertEqual(st['transfers'], 0)
        self.assertFalse(any('warning' in d for d in st['decisions']))
        self.assertEqual([s['owner'] for s in st['steps']], ['claude', 'claude'])
        self.assertEqual({c['role'] for c in self.calls(agent='codex')}, {'planner', 'reviewer'})

    def test_single_cli(self):
        self.installed.discard('claude')
        self.assertEqual(self.coord().start('goal'), 0)
        self.assertEqual({c['agent'] for c in self.calls()}, {'codex'})
        self.assertFalse(self.calls(role='reviewer'))

    def test_direct_mode_never_delegates(self):
        self.coord().start('goal', direct=True)
        self.assertEqual({c['agent'] for c in self.calls()}, {'codex'})

    def test_stale_usage_is_unknown_not_low(self):
        self.snap = snap(codex=win(5, age=o.FRESH + 10), codex_wk=None)
        H = self.coord().healths()
        self.assertEqual(H['codex']['status'], 'unknown')
        self.assertIn('stale', H['codex']['note'])

    def test_reserve_keeps_small_step_off_low_lead(self):
        self.snap = snap(codex=20)
        H = self.coord().healths()
        ex, why, delegated = o.choose_executor('small', 'codex', H, direct=False)
        self.assertEqual(ex, 'claude')
        self.assertTrue(delegated)

    def test_lead_reevaluated_before_each_step_with_ack(self):
        c = self.coord()
        calls = {'n': 0}

        def snap_fn():
            calls['n'] += 1
            return snap(codex=5) if calls['n'] > 3 else snap()
        c.snap_fn = snap_fn
        self.assertEqual(c.start('goal'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'claude')
        self.assertEqual(st['transfers'], 1)
        self.assertEqual(len(self.calls(agent='claude', role='transfer')), 1)

    def test_transfer_without_ack_pauses(self):
        self.update(transfer=[{'out': 'sure, whatever'}])
        self.snap = snap(codex=1)
        c = self.coord()
        c.snap_fn = (lambda it=iter([snap()] * 3): (lambda: next(it, snap(codex=1))))()
        self.assertEqual(c.start('goal'), 2)
        self.assertIn('acknowledge', self.state()['pause_reason'])

    def test_no_ping_pong(self):
        H = {'codex': dict(status='ok', left=80, note='', path='x'), 'claude': dict(status='ok', left=90, note='', path='y')}
        self.assertEqual(o.choose_lead('codex', H, current='claude')[0], 'claude')


class QuotaAndErrors(Base):
    def test_quota_before_writes_falls_back_once(self):
        self.update(**{'claude:executor': [QUOTA]})
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['steps'][1]['owner'], 'codex')
        self.assertEqual(st['steps'][1]['fallbacks'], 1)
        self.assertEqual(st['blocks'].get('claude'), 0)
        self.assertEqual(len(self.calls(agent='claude', role='executor')), 1)

    def test_quota_after_writes_pauses_without_retry(self):
        self.update(**{'claude:executor': [dict(QUOTA, write={'half.txt': 'partial'})]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        self.assertEqual(st['steps'][1]['state'], 'interrupted')
        self.assertIn('not retrying blindly', st['pause_reason'])
        self.assertEqual(len(self.calls(role='executor', step='Build feature')), 1)

    def test_both_quota_pauses_bounded(self):
        self.update(executor=[QUOTA])
        self.assertEqual(self.coord().start('goal', direct=False), 2)
        self.assertLessEqual(len(self.calls(role='executor')), 2)

    def test_planning_quota_moves_lead_with_ack(self):
        self.update(**{'codex:planner': [QUOTA]})
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'claude')
        self.assertEqual(len(self.calls(agent='claude', role='transfer')), 1)

    def test_non_quota_error_pauses(self):
        self.update(**{'claude:executor': [{'code': 3, 'err': 'segfault'}]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        self.assertEqual(st['status'], 'paused')
        self.assertIn('exit 3', st['pause_reason'])
        self.assertEqual(st['steps'][1]['state'], 'pending')

    def test_unparseable_plan_pauses(self):
        self.update(planner=[{'out': 'I think we should just do it'}])
        self.assertEqual(self.coord().start('goal'), 2)
        self.assertIn('no usable plan', self.state()['pause_reason'])

    def test_blocked_reply_pauses(self):
        self.update(**{'claude:executor': [{'out': 'BLOCKED: needs a database password'}]})
        self.assertEqual(self.coord().start('goal'), 2)
        self.assertIn('database password', self.state()['pause_reason'])

    def test_missing_verdict_pauses(self):
        self.update(reviewer=[{'out': 'hmm, not sure'}])
        self.assertEqual(self.coord().start('goal'), 2)
        self.assertIn('no clear verdict', self.state()['pause_reason'])


class Resume(Base):
    def test_resume_skips_completed_steps(self):
        self.update(**{'claude:executor': [{'code': 3, 'err': 'boom'}, {}]})
        self.assertEqual(self.coord().start('goal'), 2)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.state()['status'], 'done')
        self.assertEqual(len(self.calls(role='planner')), 1)
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)

    def test_interrupted_requires_explicit_continue(self):
        self.update(**{'claude:executor': [dict(QUOTA, write={'half.txt': 'partial'}), {}]})
        self.coord().start('goal')
        self.assertEqual(self.coord().resume(), 2)
        self.assertEqual(len(self.calls(agent='claude', role='executor')), 1)
        self.assertEqual(self.coord().resume(cont=True), 0, self.lines)
        last = self.calls(agent='claude', role='executor')[-1]
        self.assertTrue(last['interrupted_note'])
        self.assertEqual(self.state()['status'], 'done')

    def test_resume_review_only(self):
        self.update(reviewer=[{'code': 2, 'err': 'net down'}, {'out': 'VERDICT: pass'}])
        self.coord().start('goal')
        self.assertEqual(self.state()['steps'][1]['state'], 'review')
        self.assertEqual(self.coord().resume(), 0)
        self.assertEqual(len(self.calls(agent='claude', role='executor')), 1)

    def test_unfinished_run_blocks_new_run_unless_fresh(self):
        self.update(planner=[{'out': 'nope'}])
        self.coord().start('goal')
        with self.assertRaises(o.Refused):
            self.coord().start('other goal')
        self.update(planner=[{'out': PLAN}])
        self.assertEqual(self.coord().start('other goal', fresh=True), 0)
        self.assertEqual(len(list(o.run_dir(self.project).glob('state.*.json'))), 1)

    def test_resume_dry_run_calls_nothing(self):
        self.update(**{'claude:executor': [{'code': 3}]})
        self.coord().start('goal')
        n = len(self.calls())
        self.assertEqual(self.coord().resume(dry=True), 0)
        self.assertEqual(len(self.calls()), n)


def hold(test, path):
    """Hold the kernel lock at `path` for the rest of `test`, as a live run or wake would."""
    from crosstalk import locks
    lock = locks.FileLock(path).acquire()
    test.addCleanup(lock.release)
    return lock


class LocksAndRecursion(Base):
    def test_live_lock_refuses(self):
        d = o.run_dir(self.project)
        d.mkdir(parents=True)
        hold(self, d / 'lock')
        with self.assertRaises(o.Refused):
            self.coord().start('goal')
        self.assertEqual(self.calls(), [])

    def test_stale_lock_taken_over_and_released(self):
        d = o.run_dir(self.project)
        d.mkdir(parents=True)
        p = subprocess.Popen([sys.executable, '-c', 'pass'])
        p.wait()
        (d / 'lock').write_text(json.dumps({'pid': p.pid}))      # a dead holder's file, lock not held
        self.assertEqual(self.coord().start('goal'), 0)
        from crosstalk import locks
        self.assertIsNone(locks.holder(d / 'lock'))              # released (the file stays)

    def test_recursion_refused(self):
        os.environ['CROSSTALK_RUN_DEPTH'] = '1'
        with self.assertRaises(o.Refused):
            self.coord().start('goal')
        with self.assertRaises(o.Refused):
            self.coord().resume()
        self.assertEqual(self.calls(), [])


def plan(*steps):
    return json.dumps({'steps': [dict(title=t, size=size, kind=kind, deps=deps, instructions=t)
                                 for t, size, kind, deps in steps]})


def overlap(a, b):
    return a['t0'] < b['t1'] and b['t0'] < a['t1']


class Parallel(Base):
    def test_research_overlaps_then_dependent_waits_with_answers(self):
        self.update(planner=[{'out': plan(('Survey A', 'small', 'read', []), ('Survey B', 'small', 'read', []),
                                          ('Build', 'substantial', 'write', [1, 2]))}],
                    researcher=[{'barrier': 'r', 'out': 'SUMMARY: answer-@STEP@\nNEXT: none'}])
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        a, b = self.calls(step='Survey A')[0], self.calls(step='Survey B')[0]
        self.assertNotEqual(a['agent'], b['agent'])            # one call per agent
        self.assertTrue(overlap(a, b), 'research did not run concurrently')
        build = self.calls(role='executor', step='Build')[0]
        self.assertGreaterEqual(build['t0'], max(a['t1'], b['t1']))   # waited for both results
        self.assertIn('answer-Survey A', build['text'])
        self.assertIn('answer-Survey B', build['text'])
        self.assertIn('read-only', a['argv'] if a['agent'] == 'codex' else ['read-only'])
        self.assertIn('plan', b['argv'] if b['agent'] == 'claude' else ['plan'])
        self.assertEqual(self.state()['status'], 'done')

    def test_read_overlaps_one_writer(self):
        self.update(planner=[{'out': plan(('Look', 'small', 'read', []), ('Make', 'substantial', 'write', []))}],
                    researcher=[{'barrier': 'rw'}], **{'claude:executor': [{'barrier': 'rw'}]})
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        r, w = self.calls(step='Look')[0], self.calls(role='executor', step='Make')[0]
        self.assertTrue(overlap(r, w))
        self.assertEqual((r['agent'], w['agent']), ('codex', 'claude'))
        self.assertTrue(any('parallel with' in l for l in self.lines))

    def test_never_two_writers(self):
        self.update(planner=[{'out': plan(('W1', 'small', 'write', []), ('W2', 'substantial', 'write', []))}],
                    executor=[{'sleep': 0.3}])
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        w1, w2 = self.calls(role='executor', step='W1')[0], self.calls(role='executor', step='W2')[0]
        self.assertFalse(overlap(w1, w2))

    def test_parallel_disabled_is_serial(self):
        self.update(planner=[{'out': plan(('R1', 'small', 'read', []), ('R2', 'small', 'read', []))}],
                    researcher=[{'sleep': 0.3}])
        self.assertEqual(self.coord().start('goal', parallel=False), 0, self.lines)
        self.assertFalse(self.state()['parallel'])
        r1, r2 = self.calls(step='R1')[0], self.calls(step='R2')[0]
        self.assertFalse(overlap(r1, r2))

    def test_direct_stays_serial_on_lead(self):
        self.update(planner=[{'out': plan(('R1', 'small', 'read', []), ('R2', 'substantial', 'read', []))}],
                    researcher=[{'sleep': 0.2}])
        self.assertEqual(self.coord().start('goal', direct=True), 0, self.lines)
        self.assertEqual({c['agent'] for c in self.calls()}, {'codex'})
        self.assertFalse(overlap(self.calls(step='R1')[0], self.calls(step='R2')[0]))

    def test_malformed_dependencies_pause(self):
        for bad in ([{'title': 'a', 'deps': [2]}, {'title': 'b'}],      # forward
                    [{'title': 'a', 'deps': [1]}],                       # self
                    [{'title': 'a'}, {'title': 'b', 'deps': ['1']}],     # not an id
                    [{'title': 'a', 'kind': 'maybe'}]):
            steps, err = o.parse_plan(json.dumps({'steps': bad}))
            self.assertIsNone(steps)
            self.assertTrue(err)
        self.update(planner=[{'out': json.dumps({'steps': [{'title': 'a', 'deps': [3]}]})}])
        self.assertEqual(self.coord().start('goal'), 2)
        self.assertIn('dependency 3', self.state()['pause_reason'])
        self.assertFalse(self.calls(role='executor'))

    def test_omitted_deps_are_serial(self):
        steps, _ = o.parse_plan(PLAN)
        self.assertEqual([s['deps'] for s in steps], [[], [1]])
        self.assertEqual([s['kind'] for s in steps], ['write', 'write'])

    def test_blocked_lets_independent_work_finish_then_resume_with_answer(self):
        self.update(planner=[{'out': plan(('Ask', 'small', 'read', []), ('Other', 'small', 'read', []),
                                          ('Use', 'small', 'write', [1]))}],
                    **{'researcher:Ask': [{'out': 'BLOCKED: which database?'},
                                          {'out': 'SUMMARY: going with the answer\nNEXT: none'}]})
        self.assertEqual(self.coord().start('goal'), 2, self.lines)
        st = self.state()
        self.assertIn('which database', st['pause_reason'])
        self.assertEqual([s['state'] for s in st['steps']], ['blocked', 'done', 'pending'])
        out = []
        o.status(self.project, out=out.append, snap_fn=lambda: self.snap)
        text = '\n'.join(out)
        self.assertIn('BLOCKED: which database?', text)
        self.assertIn('waiting on step 1', text)
        self.assertEqual(self.coord().resume(answer='use sqlite'), 0, self.lines)
        self.assertIn('use sqlite', self.calls(step='Ask')[-1]['text'])
        self.assertEqual(len(self.calls(step='Other')), 1)       # completed work is not redone
        self.assertEqual(self.state()['status'], 'done')

    def test_missing_verified_is_not_completion(self):
        self.update(**{'claude:executor': [{'out': 'SUMMARY: did it'}]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        self.assertIn('VERIFIED', st['pause_reason'])
        self.assertEqual(st['steps'][1]['state'], 'pending')
        self.assertFalse(self.calls(role='reviewer'))

    def test_bare_ack_is_not_acceptance(self):
        self.update(transfer=[{'out': 'ACK'}])
        c = self.coord()
        c.snap_fn = (lambda it=iter([snap()] * 3): (lambda: next(it, snap(codex=1))))()
        self.assertEqual(c.start('goal'), 2)
        self.assertIn('acknowledge', self.state()['pause_reason'])


class LeadAndQuota(Base):
    def test_auto_ranks_capacity(self):
        self.snap = snap(codex=40, claude=90)
        self.coord().start('goal')
        self.assertEqual(self.state()['lead'], 'claude')

    def test_explicit_lead_honored_over_capacity(self):
        self.snap = snap(codex=40, claude=90)
        self.coord().start('goal', lead='codex')
        self.assertEqual(self.state()['lead'], 'codex')

    def test_five_hour_quota_marks_exhausted_and_falls_back(self):
        from unittest import mock
        err = "You've hit your 5-hour limit · resets 10:50pm (America/Chicago)"
        self.update(**{'claude:executor': [{'code': 1, 'err': err}]})
        with mock.patch.object(o.usage, 'mark_exhausted', create=True) as m:
            self.assertEqual(self.coord().start('goal'), 0, self.lines)
        m.assert_called_once()
        agent, reset = m.call_args[0]
        self.assertEqual(agent, 'claude')
        self.assertTrue(reset is None or reset > time.time())
        self.assertEqual(self.state()['steps'][1]['owner'], 'codex')

    def test_quota_reset_parse(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime(2026, 12, 15, 20, 0, tzinfo=ZoneInfo('America/Chicago')).timestamp()
        ts = o.quota_reset('resets 10:50pm (America/Chicago)', now)
        self.assertEqual(ts - now, 2 * 3600 + 50 * 60)
        self.assertIsNone(o.quota_reset('resets 10:50pm', now))                     # no zone: unreliable
        self.assertIsNone(o.quota_reset('resets 9am (America/Chicago)', now))       # > 5h away
        self.assertIsNone(o.quota_reset('resets 10:50pm (Mars/Base)', now))


def H_of(c, s):
    c.snap_fn = lambda: s
    return c.healths()


class ReservePolicy(Base):
    """Lead conserves (delegates below 40%, transfers at <= 15% to 40% headroom, protected at <= 10%);
    secondary until depleted."""

    def lead(self, s, pref='codex', current=None):
        return o.choose_lead(pref, H_of(self.coord(), s), current=current)

    def test_policy_constants_are_shared(self):
        from crosstalk import usage, wake, tui
        self.assertEqual((usage.DELEGATE_BELOW, usage.SUCCESSOR_HEADROOM, usage.WARN_LEFT, usage.PROTECT_LEFT,
                          usage.DEPLETED_LEFT), (40.0, 40.0, 15.0, 10.0, 0.0))
        self.assertEqual((o.RESERVE, o.HEADROOM, o.WARN, o.PROTECT, o.EXHAUSTED), (40.0, 40.0, 15.0, 10.0, 0.0))
        self.assertEqual(wake.BLOCK_BELOW, o.PROTECT)
        self.assertEqual((tui.WARN_AT, tui.SAVE_AT), (o.WARN, o.PROTECT))

    def test_status_boundaries(self):
        cases = ((15.5, 'ok'), (15.0, 'low'), (10.5, 'low'), (10.0, 'critical'), (0.5, 'critical'), (0, 'exhausted'))
        for left, want in cases:
            H = H_of(self.coord(), snap(codex=left))
            self.assertEqual(H['codex']['status'], want, left)

    def test_delegation_and_headroom_boundaries(self):
        for left, keeps in ((40, True), (39.5, False)):
            H = H_of(self.coord(), snap(codex=left, claude=0))
            ex, why, _ = o.choose_executor('substantial', 'codex', H, False)
            self.assertEqual(ex, 'codex' if keeps else None, (left, why))
        self.assertEqual(self.lead(snap(codex=12, claude=40))[0], 'claude')      # exactly 40% is headroom
        a, why = self.lead(snap(codex=12, claude=39.5))
        self.assertEqual(a, 'codex')
        self.assertIn('no known headroom', why)

    def test_statuses_and_weekly(self):
        H = H_of(self.coord(), snap(codex=80, codex_wk=12, claude=4))
        self.assertEqual((H['codex']['status'], H['codex']['left']), ('low', 12))    # weekly counts
        self.assertEqual(H['claude']['status'], 'critical')
        H = H_of(self.coord(), snap(codex=0, claude=16))
        self.assertEqual((H['codex']['status'], H['claude']['status']), ('exhausted', 'ok'))

    def test_stale_after_ten_minutes(self):
        self.assertEqual(o.FRESH, 600)
        fresh = H_of(self.coord(), snap(codex=win(50, age=590), codex_wk=None))
        stale = H_of(self.coord(), snap(codex=win(50, age=610), codex_wk=None))
        self.assertEqual(fresh['codex']['status'], 'ok')
        self.assertEqual((stale['codex']['status'], stale['codex']['left']), ('unknown', None))

    def test_confirmed_or_used_up_stays_out_until_reset(self):
        confirmed = {'pct': 100.0, 'resets_at': None, 'seen_at': time.time(), 'marked_at': time.time() - 99,
                     'exhausted': True, 'source': 'override'}
        H = H_of(self.coord(), snap(codex=confirmed, claude=win(0, age=7200)))
        self.assertEqual(H['codex']['status'], 'exhausted')
        self.assertIn('reset unknown', H['codex']['note'])
        self.assertEqual(H['claude']['status'], 'exhausted')       # 0% left, stale reading, reset in future

    def test_explicit_lead_kept_above_fifteen_then_hands_over(self):
        self.assertEqual(self.lead(snap(codex=16, claude=90))[0], 'codex')
        self.assertEqual(self.lead(snap(codex=15, claude=90))[0], 'claude')     # proactive at <= 15%

    def test_low_lead_hands_over_only_with_headroom(self):
        self.assertEqual(self.lead(snap(codex=12, claude=80))[0], 'claude')
        a, why = self.lead(snap(codex=12, claude=20))
        self.assertEqual(a, 'codex')
        self.assertIn('no known headroom', why)
        self.assertEqual(self.lead(snap(codex=12, claude=None, claude_wk=None))[0], 'codex')  # unknown != headroom

    def test_protected_lead_hands_to_healthy_or_nobody(self):
        self.assertEqual(self.lead(snap(codex=1.5, claude=None, claude_wk=None))[0], 'claude')
        a, why = self.lead(snap(codex=1.5, claude=4))
        self.assertIsNone(a)                               # low peer is not healthy enough to take over
        self.assertIn('protected', why)
        self.assertEqual(self.lead(snap(codex=1.5, claude=90), current='codex')[0], 'claude')

    def test_auto_never_picks_protected(self):
        self.assertEqual(o.choose_lead('auto', H_of(self.coord(), snap(codex=1, claude=12)))[0], 'claude')
        self.assertIsNone(o.choose_lead('auto', H_of(self.coord(), snap(codex=1, claude=8)))[0])   # both <= 10
        self.assertIsNone(o.choose_lead('auto', H_of(self.coord(), snap(codex=1, claude=0)))[0])

    def test_secondary_used_until_depleted(self):
        for left in (20, 4, 0.5):
            H = H_of(self.coord(), snap(codex=80, claude=left))
            ex, why, delegated = o.choose_executor('substantial', 'codex', H, False)
            self.assertEqual((ex, delegated), ('claude', True), (left, why))
        H = H_of(self.coord(), snap(codex=80, claude=0))
        self.assertEqual(o.choose_executor('substantial', 'codex', H, False)[0], 'codex')

    def test_lead_keeps_reserve_when_secondary_is_out(self):
        H = H_of(self.coord(), snap(codex=20, claude=0))
        ex, why, _ = o.choose_executor('substantial', 'codex', H, False)
        self.assertIsNone(ex)
        self.assertIn('reserve', why)
        self.assertEqual(o.choose_executor('small', 'codex', H, False)[0], 'codex')
        H = H_of(self.coord(), snap(codex=1.5, claude=0))
        self.assertIsNone(o.choose_executor('small', 'codex', H, False)[0])      # protected
        self.assertIsNone(o.choose_executor('small', 'codex', H, True)[0])       # even in direct mode

    def test_known_low_secondary_completes_run_with_warning(self):
        self.snap = snap(codex=80, claude=1)
        self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['steps'][1]['owner'], 'claude')
        self.assertTrue(any('warning: claude (secondary)' in d and 'until depleted' in d for d in st['decisions']))

    def test_warns_at_fifteen(self):
        self.snap = snap(codex=12, claude=20)
        self.coord().start('goal', lead='codex')
        st = self.state()
        self.assertTrue(any('warning: codex (lead) is low' in d for d in st['decisions']))
        self.assertEqual(sum('warning: codex' in d for d in st['decisions']), 1)    # once, not per step

    def test_nothing_runnable_pauses_without_busy_loop(self):
        self.snap = snap(codex=20, claude=0)
        t0 = time.time()
        self.assertEqual(self.coord().start('goal', lead='codex'), 2, self.lines)
        self.assertLess(time.time() - t0, 10)
        st = self.state()
        self.assertIn('reserve', st['pause_reason'])
        self.assertEqual([c['role'] for c in self.calls()], ['planner', 'executor'])   # small step only
        self.assertEqual(st['steps'][0]['owner'], 'codex')

    def test_protected_lead_without_healthy_peer_refuses_start(self):
        self.snap = snap(codex=1.5, claude=4)
        with self.assertRaises(o.Refused):
            self.coord().start('goal', lead='codex')
        self.assertEqual(self.calls(), [])

    def test_quota_block_with_unknown_reset_entry_does_not_crash(self):
        confirmed = {'pct': 100.0, 'resets_at': None, 'seen_at': time.time(), 'exhausted': True, 'source': 'x'}
        c = self.coord()
        st = {'blocks': {}}
        c.snap_fn = lambda: snap(claude=confirmed)
        c.block(st, 'claude', {'out': '', 'err': 'usage limit'})
        self.assertEqual(st['blocks']['claude'], 0)


class FakeWake:
    """Arms the real wake (offline): readiness from the test snapshot, a fake background spawn."""

    def __init__(self, t):
        self.t, self.calls, self.snap = t, [], None

    def __call__(self, project, at):
        from crosstalk import wake as w
        self.calls.append(at)

        def spawn(project, p):
            j = json.loads(p['job'].read_text())
            j['status'] = 'waiting'
            w.write_json(p['job'], j)
            if p.get('lock_fd') is not None:     # as the child's inherited copy: the wake lock stays held
                keep = os.dup(p['lock_fd'])
                self.t.addCleanup(os.close, keep)
            return os.getpid()
        return w.arm(project, at=at, background=True, out=self.t.lines.append,
                     snap_fn=lambda: self.snap or self.t.snap, spawn=spawn)


class WakeOnRun(Base):
    def setUp(self):
        super().setUp()
        from crosstalk import wake as w
        self.w = w
        os.environ.pop(w.WAKE_ENV, None)
        self.fake = FakeWake(self)

    def coord(self):
        return o.Coordinator(self.project, out=self.lines.append, snap_fn=lambda: self.snap, which=self.which,
                             wake_fn=self.fake)

    def job(self):
        p = self.w.paths(self.project)['job']
        return json.loads(p.read_text()) if p.exists() else None

    def sha(self):
        import hashlib
        return hashlib.sha256((o.run_dir(self.project) / 'state.json').read_bytes()).hexdigest()

    def test_start_with_both_exhausted_saves_checkpoint_and_arms_once(self):
        self.snap = snap(codex=0, claude=1)
        self.assertEqual(self.coord().start('goal', wake=True), 2, self.lines)
        self.assertEqual(self.calls(), [])                               # no agent call until reset
        st = self.state()
        self.assertEqual((st['status'], st['steps'], st['wake_armed']), ('paused', [], True))
        j = self.job()
        self.assertEqual(j['status'], 'waiting')
        self.assertAlmostEqual(j['target'], NOW + 3600 + self.w.GRACE, delta=5)
        self.assertEqual(j['checkpoint_sha'], self.sha())                # armed on the saved checkpoint
        self.w.check_checkpoint(self.project)                            # eligible as-is

    def test_without_wake_both_exhausted_refuses_and_writes_nothing(self):
        self.snap = snap(codex=0, claude=1)
        with self.assertRaises(o.Refused):
            self.coord().start('goal')
        self.assertIsNone(self.state())

    def test_capacity_pause_mid_run_arms_then_resume_does_not_rearm(self):
        out = snap(codex=0, claude=0)
        self.snap = snap()
        c = self.coord()
        c.snap_fn = lambda: out if self.calls(role='planner') else self.snap
        self.fake.snap = out
        self.assertEqual(c.start('goal', wake=True), 2, self.lines)
        self.assertEqual([x['role'] for x in self.calls()], ['planner'])
        st = self.state()
        self.assertTrue(st['wake_armed'], self.lines)
        self.assertEqual(self.job()['checkpoint_sha'], self.sha())
        self.assertEqual(len(self.fake.calls), 1)
        self.snap = out
        self.assertEqual(self.coord().resume(), 2)
        self.assertEqual(len(self.fake.calls), 1)                        # never a second simultaneous timer
        self.assertTrue(any('already armed for this project' in l for l in self.lines))

    def test_blocked_pause_never_arms(self):
        self.update(**{'claude:executor': [{'out': 'BLOCKED: needs a password'}]})
        self.assertEqual(self.coord().start('goal', wake=True), 2)
        self.assertEqual(self.fake.calls, [])
        self.assertIsNone(self.job())
        self.assertTrue(any('wake: not armed' in l for l in self.lines))

    def test_interrupted_pause_never_arms(self):
        self.update(**{'claude:executor': [dict(QUOTA, write={'half.txt': 'partial'})]})
        self.assertEqual(self.coord().start('goal', wake=True), 2)
        self.assertIsNone(self.job())

    def test_completed_run_never_arms(self):
        self.assertEqual(self.coord().start('goal', wake=True), 0)
        self.assertIsNone(self.job())

    def test_unknown_reset_is_not_armed(self):
        self.snap = snap(codex=0, claude=1)
        self.snap['codex_wk'] = self.snap['claude_wk'] = None            # weekly unknown: no inferred reset
        self.assertEqual(self.coord().start('goal', wake=True), 2)
        self.assertIsNone(self.job())
        self.assertFalse(self.state()['wake_armed'])
        self.assertTrue(any('wake not armed' in d for d in self.state()['decisions']))

    def test_inside_wake_job_never_rearms(self):
        os.environ[self.w.WAKE_ENV] = '1'
        try:
            self.snap = snap(codex=0, claude=1)
            self.assertEqual(self.coord().start('goal', wake=True), 2)
        finally:
            os.environ.pop(self.w.WAKE_ENV, None)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.state()['status'], 'paused')

    def test_wake_at_schedules_goal_from_scratch_without_agents(self):
        self.assertEqual(self.coord().start('goal', wake_at='23:59'), 0, self.lines)
        self.assertEqual(self.calls(), [])
        st = self.state()
        self.assertEqual((st['status'], st['scheduled'], st['steps']), ('paused', True, []))
        j = self.job()
        self.assertEqual(j['target'], self.w.parse_at('23:59', time.time()))
        self.assertEqual(j['checkpoint_sha'], self.sha())
        self.assertEqual(self.fake.calls, ['23:59'])
        # later, the wake fires `crosstalk resume`: the provisional lead is chosen with no transfer call
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.state()['status'], 'done')
        self.assertFalse(self.calls(role='transfer'))
        self.assertFalse(self.state()['scheduled'])

    def test_changed_task_is_refused_at_fire_time(self):
        self.coord().start('goal', wake_at='23:59')
        self.update(planner=[{'out': 'nope'}])
        self.coord().start('another goal', fresh=True)                   # different task replaces it
        self.assertNotEqual(self.job()['checkpoint_sha'], self.sha())   # the armed wake will refuse
        with self.assertRaises(self.w.Refused):
            self.w.check_checkpoint(self.project)

    def test_wake_at_dry_run_writes_nothing(self):
        self.assertEqual(self.coord().start('goal', wake_at='23:59', dry=True), 0)
        self.assertIsNone(self.state())
        self.assertFalse(o.run_dir(self.project).exists())
        self.assertTrue(any('--wake-at 23:59' in l and 'no agent starts now' in l for l in self.lines))
        self.assertEqual(self.fake.calls, [])

    def test_wake_dry_run_both_exhausted(self):
        self.snap = snap(codex=0, claude=1)
        self.assertEqual(self.coord().start('goal', wake=True, dry=True), 0)
        self.assertFalse(o.run_dir(self.project).exists())
        self.assertTrue(any('would save a planning checkpoint' in l for l in self.lines))

    def test_bad_wake_at_refused(self):
        with self.assertRaises(o.Refused):
            self.coord().start('goal', wake_at='soon')
        self.assertIsNone(self.state())

    def test_cli_wake_at_dry_run(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / 'src'), CODEX_HOME=str(Path(self.tmp.name) / 'nocodex'),
                   CROSSTALK_CLAUDE_USAGE=str(Path(self.tmp.name) / 'none.json'),
                   CROSSTALK_USAGE_DIR=str(Path(self.tmp.name) / 'usage'),
                   CROSSTALK_CODEX_BIN=str(self.bin / 'codex'), CROSSTALK_CLAUDE_BIN=str(self.bin / 'claude'))
        p = subprocess.run([sys.executable, '-c', 'from crosstalk.cli import main; main()', 'run', 'goal',
                            '--wake-at', '06:30', '--dry-run', '--project', str(self.project)],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('--wake-at 06:30', p.stdout)
        self.assertEqual(self.calls(), [])
        self.assertFalse(o.run_dir(self.project).exists())

    def test_status_shows_wake(self):
        self.coord().start('goal', wake_at='23:59')
        out = []
        o.status(self.project, out=out.append, snap_fn=lambda: self.snap)
        self.assertTrue(any(f'armed 1/{o.MAX_WAKES}' in l for l in out), out)


class RuntimeDag(Base):
    """Review P21 (TST-06): dependencies are honoured while running, not only when the plan is parsed."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()                # never the real trust file or config
        self.addCleanup(home.cleanup)
        # Patched before Base.setUp, so the cleanup (after Base.tearDown) restores the caller's env.
        for p in (mock.patch.dict(os.environ, HOME=home.name, XDG_CONFIG_HOME=str(Path(home.name) / '.config')),
                  mock.patch.dict(o.LAST_SAVED)):
            p.start()
            self.addCleanup(p.stop)
        super().setUp()

    def diamond(self, slow):
        steps = plan(('Root', 'small', 'read', []), ('Left', 'small', 'read', [1]),
                     ('Right', 'small', 'read', [1]), ('Join', 'small', 'read', [2, 3]))   # a read: any idle agent
        self.update(planner=[{'out': steps}],
                    researcher=[{'out': 'SUMMARY: answer-@STEP@\nNEXT: none'}],
                    **{f'researcher:{slow}': [{'sleep': 0.6, 'out': 'SUMMARY: answer-@STEP@\nNEXT: none'}]})
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        root, left, right = (self.calls(step=t)[0] for t in ('Root', 'Left', 'Right'))
        join = self.calls(step='Join')[0]
        self.assertGreaterEqual(min(left['t0'], right['t0']), root['t1'])
        self.assertGreaterEqual(join['t0'], max(left['t1'], right['t1']))   # waited for the slow branch
        self.assertIn('answer-Left', join['text'])
        self.assertIn('answer-Right', join['text'])
        self.assertEqual([len(self.calls(step=t)) for t in ('Root', 'Left', 'Right')], [1, 1, 1])

    def test_diamond_waits_for_a_slow_left_branch(self):
        self.diamond('Left')

    def test_diamond_waits_for_a_slow_right_branch(self):
        self.diamond('Right')

    def test_depends_on_is_an_alias_at_runtime(self):
        # Third names only First: without the alias it would get the implicit [2] and wait for Second.
        self.update(planner=[{'out': json.dumps({'steps': [
            {'title': 'First', 'size': 'small', 'kind': 'read', 'deps': [], 'instructions': 'x'},
            {'title': 'Second', 'size': 'small', 'kind': 'read', 'deps': [1], 'instructions': 'y'},
            {'title': 'Third', 'size': 'small', 'kind': 'read', 'depends_on': [1], 'instructions': 'z'}]})}],
                    researcher=[{'out': 'SUMMARY: done-@STEP@\nNEXT: none'}],
                    **{'researcher:Second': [{'barrier': 'st', 'out': 'SUMMARY: done-@STEP@\nNEXT: none'}],
                       'researcher:Third': [{'barrier': 'st', 'out': 'SUMMARY: done-@STEP@\nNEXT: none'}]})
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        self.assertEqual([s['deps'] for s in self.state()['steps']], [[], [1], [1]])
        a, b, c = (self.calls(step=t)[0] for t in ('First', 'Second', 'Third'))
        self.assertGreaterEqual(c['t0'], a['t1'])
        self.assertTrue(overlap(b, c), 'Third waited for Second')
        self.assertIn('done-First', c['text'])

    def test_null_deps_are_serial_and_empty_deps_are_independent(self):
        def run(deps):
            steps = [{'title': t, 'size': 'small', 'kind': 'read', 'instructions': t, 'deps': deps}
                     for t in ('One', 'Two')]
            self.update(planner=[{'out': json.dumps({'steps': steps})}],
                        researcher=[{'barrier': 'r', 'out': 'SUMMARY: ok\nNEXT: none'}] if deps == [] else
                        [{'sleep': 0.2, 'out': 'SUMMARY: ok\nNEXT: none'}])
            self.assertEqual(self.coord().start('goal', fresh=True) if self.state() else self.coord().start('goal'),
                             0, self.lines)
            return self.calls(step='One')[-1], self.calls(step='Two')[-1], [s['deps'] for s in self.state()['steps']]
        a, b, deps = run(None)
        self.assertEqual(deps, [[], [1]])
        self.assertGreaterEqual(b['t0'], a['t1'])            # Two after One, not merely apart
        a, b, deps = run([])
        self.assertEqual(deps, [[], []])
        self.assertTrue(overlap(a, b), 'independent reads did not run at the same time')


if __name__ == '__main__':
    unittest.main()
