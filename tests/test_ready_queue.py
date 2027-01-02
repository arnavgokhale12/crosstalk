"""Offline tests for scripts/ready_queue.py. Fake runner / fake `claude` executable only:
no real agent, network, timer or write outside temp dirs."""
import importlib.util
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('ready_queue', ROOT / 'scripts' / 'ready_queue.py')
rq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rq)

NOW = 1_800_000_000.0


def win(left, age=30, reset_in=3600, **kw):
    return dict(pct=100.0 - left, seen_at=NOW - age, resets_at=NOW + reset_in, **kw)


def snap(h5=80, wk=90):
    return {'claude': win(h5) if isinstance(h5, (int, float)) else h5,
            'claude_wk': win(wk, reset_in=86400) if isinstance(wk, (int, float)) else wk,
            'codex': None, 'codex_wk': None}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.state = self.tmp / 'state'
        self.work = self.tmp / 'work'
        self.work.mkdir()
        env = {k: v for k, v in os.environ.items() if k not in (rq.WORKER_ENV, rq.DEPTH_ENV)}
        env['CROSSTALK_LOCAL_AUTO'] = '0'       # never reach a real local model from these tests
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.q = rq.Queue(self.state)
        rq.init(self.q)
        self.calls = []

    def runner(self, code=0, out='findings', timeout=False, error=None):
        def run(argv, cwd, t):
            self.calls.append((argv, cwd, dict(self.q.load()['jobs'][0])))
            return {'code': code, 'out': out, 'err': '', 'timeout': timeout, 'error': error}
        return run

    def tick(self, snapshot=None, **kw):
        kw.setdefault('runner', self.runner())
        return rq.tick(self.q, snapshot=lambda: snapshot or snap(), binary='/bin/claude-fake', now=NOW, **kw)

    def jobs(self):
        return {j['id']: j for j in self.q.load()['jobs']}


class TestQueue(Base):
    def test_state_is_private_and_opt_in(self):
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.q.path.stat().st_mode), 0o600)
        other = rq.Queue(self.tmp / 'none')
        with self.assertRaises(rq.Refused):
            rq.tick(other, snapshot=snap, binary='x')

    def test_add_validates(self):
        rq.add_job(self.q, 'a', 'goal', self.work)
        for args in (('a', 'dup', self.work), ('bad id', 'g', self.work), ('b', '', self.work),
                     ('c', 'g', self.tmp / 'missing'), ('d', 'g', self.work, ['d'])):
            with self.assertRaises(rq.Refused, msg=args):
                rq.add_job(self.q, *args)

    def test_state_dir_must_be_outside_cwd_and_repo(self):
        with self.assertRaises(rq.Refused):
            rq.add_job(self.q, 'a', 'g', self.tmp)            # state is inside tmp
        with self.assertRaises(rq.Refused):
            rq.Queue(ROOT / '.rq')

    def test_not_ready_is_skipped_and_one_job_per_tick(self):
        rq.add_job(self.q, 'a', 'g', self.work)
        rq.add_job(self.q, 'b', 'g', self.work, ready=True)
        rq.add_job(self.q, 'c', 'g', self.work, ready=True)
        r = self.tick()
        self.assertEqual(r['ran'], 'b')
        self.assertEqual(len(self.calls), 1)
        j = self.jobs()
        self.assertEqual((j['a']['status'], j['b']['status'], j['c']['status']), ('pending', 'done', 'pending'))

    def test_blocked_deps_do_not_stall_independent_jobs(self):
        rq.add_job(self.q, 'paused', 'g', self.work)                       # not ready
        rq.add_job(self.q, 'dep', 'g', self.work, deps=['paused'], ready=True)
        rq.add_job(self.q, 'ghost', 'g', self.work, deps=['nope'], ready=True)
        rq.add_job(self.q, 'free', 'g', self.work, ready=True)
        r = self.tick()
        self.assertEqual(r['ran'], 'free')
        self.assertEqual(dict(r['blocked']), {'dep': 'paused pending', 'ghost': 'nope missing'})

    def test_deps_unlock_after_done(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        rq.add_job(self.q, 'b', 'g', self.work, deps=['a'], ready=True)
        self.assertEqual(self.tick()['ran'], 'a')
        self.assertEqual(self.tick()['ran'], 'b')
        self.assertEqual(self.tick()['reason'], 'no ready job')

    def test_running_committed_before_launch(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        self.tick()
        self.assertEqual(self.calls[0][2]['status'], 'running')

    def test_crash_mid_run_becomes_uncertain_never_replayed(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)

        def crash(*_a):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick(runner=crash)
        self.assertEqual(self.jobs()['a']['status'], 'running')
        r = self.tick()
        self.assertEqual(r['recovered'], ['a'])
        self.assertIsNone(r['ran'])
        self.assertEqual(self.jobs()['a']['status'], 'uncertain')
        self.assertEqual(self.calls, [])
        rq.set_field(self.q, 'a', status='pending')                       # explicit user requeue
        self.assertEqual(self.tick()['ran'], 'a')

    def test_result_classification(self):
        for jid, kw, want in (('t', dict(timeout=True, error='timeout'), 'uncertain'),
                              ('o', dict(error='no such file'), 'uncertain'),
                              ('f', dict(code=1), 'failed'),
                              ('e', dict(out='  '), 'failed')):
            rq.add_job(self.q, jid, 'g', self.work, ready=True)
            r = self.tick(runner=self.runner(**kw))
            self.assertEqual((r['ran'], r['status']), (jid, want))
        with self.assertRaises(rq.Refused):
            rq.set_field(self.q, 'a-missing', status='pending')

    def test_failed_dep_blocks(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        rq.add_job(self.q, 'b', 'g', self.work, deps=['a'], ready=True)
        self.tick(runner=self.runner(code=3))
        r = self.tick()
        self.assertIsNone(r['ran'])
        self.assertEqual(r['blocked'], [('b', 'a failed')])

    def test_report_private_outside_repo(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        r = self.tick()
        rep = Path(r['report'])
        self.assertTrue(rq._inside(rep, self.state))
        self.assertFalse(rq._inside(rep, ROOT))
        self.assertEqual(stat.S_IMODE(rep.stat().st_mode), 0o600)
        self.assertIn('findings', rep.read_text())

    def test_lock_excludes_concurrent_tick(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        with self.q.lock():
            with self.assertRaises(rq.Refused):
                self.tick()
        self.assertEqual(self.calls, [])

    def test_recursion_guard(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        for var in (rq.WORKER_ENV, rq.DEPTH_ENV):
            with mock.patch.dict(os.environ, {var: '1'}), self.assertRaises(rq.Refused):
                self.tick()
        self.assertEqual(self.calls, [])
        env = rq.worker_env()
        self.assertEqual((env[rq.WORKER_ENV], env[rq.DEPTH_ENV]), ('1', '1'))


class TestQuota(Base):
    def test_gate(self):
        ok = [snap(), snap(h5=11), snap(wk=11)]
        bad = {'unknown 5h': snap(h5=None), 'unknown wk': snap(wk=None), 'all unknown': None,
               'expired 5h': snap(h5=win(80, reset_in=-1)), 'stale 5h': snap(h5=win(80, age=601)),
               'no seen_at': snap(h5={'pct': 20, 'resets_at': NOW + 60}),
               'exhausted': snap(h5=win(80, exhausted=True)), 'low 5h': snap(h5=10),
               'zero wk': snap(wk=0), 'expired wk': snap(wk=win(50, reset_in=-1)),
               'low wk': snap(wk=10), 'stale wk': snap(wk=win(50, age=601, reset_in=86400)),
               'no seen_at wk': snap(wk={'pct': 20, 'resets_at': NOW + 86400}),
               'future 5h': snap(h5=win(80, age=-3600)), 'future wk': snap(wk=win(50, age=-3600, reset_in=86400))}
        for s in ok:
            self.assertTrue(rq.quota_ok(s, now=NOW)[0], s)
        for name, s in bad.items():
            self.assertFalse(rq.quota_ok(s, now=NOW)[0], name)

    def test_gate_blocks_dispatch_and_keeps_job_pending(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        r = self.tick(snapshot=snap(h5=None))
        self.assertIn('quota gate', r['reason'])
        self.assertEqual((self.calls, self.jobs()['a']['status']), ([], 'pending'))

    def test_no_quota_read_when_nothing_ready(self):
        def boom():
            raise AssertionError('read')
        self.assertEqual(rq.tick(self.q, snapshot=boom, binary='x', now=NOW)['reason'], 'no ready job')


class TestWorker(Base):
    def test_argv_read_only_and_no_dangerous_flags(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        r = self.tick(dry_run=True)
        argv = r['argv']
        self.assertEqual(argv[:2], ['/bin/claude-fake', '-p'])
        self.assertEqual(argv[3:], ['--permission-mode', 'plan', '--tools', 'Read,Grep,Glob',
                                    '--allowedTools', 'Read', 'Grep', 'Glob', '--strict-mcp-config',
                                    '--mcp-config', str(self.q.mcp)])
        self.assertFalse(any('dangerous' in a for a in argv))
        self.assertEqual(self.jobs()['a']['status'], 'pending')              # dry run changes nothing
        self.assertFalse(self.q.mcp.exists())                                # and writes no file
        self.tick()
        self.assertEqual(json.loads(self.q.mcp.read_text()), {'mcpServers': {}})

    def test_end_to_end_with_fake_claude(self):
        bindir = self.tmp / 'bin'
        bindir.mkdir()
        log = self.tmp / 'argv.json'
        fake = bindir / 'claude'
        fake.write_text('#!%s\nimport json, os, sys\n'
                        'json.dump({"argv": sys.argv[1:], "cwd": os.getcwd(), "worker": os.environ.get("%s")},'
                        ' open(%r, "w"))\nprint("report: ok")\n' % (sys.executable, rq.WORKER_ENV, str(log)))
        fake.chmod(0o755)
        rq.add_job(self.q, 'a', 'scan', self.work, ready=True)
        with mock.patch.dict(os.environ, {'CROSSTALK_CLAUDE_BIN': str(fake)}):
            r = rq.tick(self.q, snapshot=snap, now=NOW)
        self.assertEqual(r['status'], 'done')
        seen = json.loads(log.read_text())
        self.assertEqual(Path(seen['cwd']).resolve(), self.work)
        self.assertEqual(seen['worker'], '1')
        self.assertIn('--strict-mcp-config', seen['argv'])
        self.assertIn('report: ok', Path(r['report']).read_text())
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), [])   # nothing written in cwd

    def test_cli_smoke(self):
        d = ['--dir', str(self.state)]
        self.assertEqual(rq.main(d + ['add', '--id', 'x', '--goal', 'g', '--cwd', str(self.work)]), 0)
        self.assertEqual(rq.main(d + ['ready', 'x']), 0)
        self.assertEqual(rq.main(d + ['pause', 'x']), 0)
        self.assertFalse(self.jobs()['x']['ready'])
        self.assertEqual(rq.main(d + ['requeue', 'x']), 2)                  # pending, not requeueable



# ---------- trusted edit jobs ----------

sys.path.insert(0, str(ROOT / 'src'))
from crosstalk import orchestrate as o  # noqa: E402

CHECK = 'python3 -c "print(1)"'


class EditBase(Base):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / 'home'
        self.home.mkdir()
        self.ctstate = self.tmp / 'ct-state'
        p = mock.patch.dict(os.environ, {'HOME': str(self.home), 'CROSSTALK_STATE_DIR': str(self.ctstate)})
        p.start()
        self.addCleanup(p.stop)
        self.other = self.tmp / 'other'
        self.other.mkdir()
        self.trust(self.work, self.other)
        self.coord_calls = []

    def trust(self, *projects):
        f = self.home / '.config' / 'crosstalk' / 'trusted-executors'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(''.join(f'{Path(x).resolve()}\n' for x in projects))
        f.chmod(0o600)

    def add_edit(self, jid='e', cwd=None, **kw):
        kw.setdefault('ready', True)
        kw.setdefault('check', CHECK)
        rq.add_job(self.q, jid, kw.pop('goal', f'edit {jid}'), cwd or self.work, type='edit', **kw)

    def checkpoint(self, project, goal, status='done', steps=None, check=None, created=None, **more):
        st = dict(version=2, project=str(Path(project).resolve()), goal=goal, status=status,
                  created_at=created or time.time(), steps=steps if steps is not None else [],
                  decisions=[], check=check)
        st.update({'pause_reason': '', 'next': '', 'blocks': {}, **more})
        o.save_state(st)
        return st

    def step(self, state='done', check='pass', kind='write'):
        s = {'id': 1, 'title': 'do it', 'state': state, 'kind': kind, 'size': 'small'}
        if check:               # the coordinator records which command each step passed
            s['verification'] = {'check': {'status': check, 'argv': rq.parse_check_argv(CHECK)}}
        return s

    def user_check(self):
        return {'source': 'user --check', 'argv': ['python3', '-c', 'print(1)'], 'timeout': 600}

    def coord(self, status='done', steps=None, check='same', code=0, timeout=False, error=None, write=True, **more):
        def run(argv, cwd, t):
            self.coord_calls.append((argv, cwd, {j['id']: j['status'] for j in self.q.load()['jobs']}))
            if write:
                i = argv.index('--project')
                project = argv[i + 1]
                goal = argv[4] if argv[3] == 'run' else o.load_state(project)['goal']
                created = (o.load_state(project) or {}).get('created_at') if argv[3] == 'resume' else None
                token = (argv[argv.index('--run-token') + 1] if '--run-token' in argv else
                         (o.load_state(project) or {}).get('run_token'))       # as the coordinator saves it
                extra = dict({'run_token': token} if token else {}, **more)
                self.checkpoint(project, goal, status=status,
                                steps=[self.step()] if steps is None else steps,
                                check=self.user_check() if check == 'same' else check, created=created, **extra)
            return {'code': code, 'out': 'coordinator out', 'err': '', 'timeout': timeout, 'error': error}
        return run

    def etick(self, coord=None, snapshot=None, **kw):
        return rq.tick(self.q, snapshot=lambda: snapshot or snap(), binary='/bin/claude-fake', now=NOW,
                       runner=self.runner(), coord_runner=coord or self.coord(), **kw)


class TestEditAdd(EditBase):
    def test_add_requires_exact_trust_and_explicit_check(self):
        child = self.work / 'child'
        child.mkdir()
        with self.assertRaises(rq.Refused):
            self.add_edit('c', cwd=child)                              # trust is exact, never a parent
        with self.assertRaises(rq.Refused):
            self.add_edit('n', check=None)
        with self.assertRaises(rq.Refused):
            self.add_edit('q', check='"unclosed')
        with self.assertRaises(rq.Refused):
            rq.add_job(self.q, 'r', 'g', self.work, check=CHECK)     # research jobs take no check
        with self.assertRaises(rq.Refused):
            rq.add_job(self.q, 'x', 'g', self.work, type='deploy')
        with mock.patch.dict(os.environ, {rq.SKIP_ENV: '1'}):
            untrusted = self.tmp / 'untrusted'
            untrusted.mkdir()
            with self.assertRaises(rq.Refused):                        # the env override never grants trust
                self.add_edit('u', cwd=untrusted)
        self.add_edit('ok')
        j = self.jobs()['ok']
        self.assertEqual((j['type'], j['check']), ('edit', ['python3', '-c', 'print(1)']))

    def test_trust_file_must_be_owner_only(self):
        f = self.home / '.config' / 'crosstalk' / 'trusted-executors'
        f.chmod(0o644)
        with self.assertRaises(rq.Refused):
            self.add_edit()

    def test_legacy_jobs_are_research(self):
        data = self.q.load()
        data['jobs'].append({'id': 'old', 'goal': 'g', 'cwd': str(self.work), 'ready': True, 'deps': [],
                             'status': 'pending'})
        self.q.save(data)
        r = self.etick()
        self.assertEqual(r['ran'], 'old')
        self.assertEqual(self.coord_calls, [])
        self.assertEqual(len(self.calls), 1)


class TestEditArgv(EditBase):
    def test_dry_run_uses_coordinated_runner(self):
        self.add_edit()
        r = self.etick(dry_run=True)
        argv = r['argv']
        self.assertEqual(argv[:3], [sys.executable, '-c', rq.COORD_CODE])
        self.assertEqual(argv[3:-2], ['run', 'edit e', '--project', str(self.work), '--lead', 'claude', '--direct',
                                      '--no-parallel', '--no-wake', '--check', "python3 -c 'print(1)'"])
        self.assertEqual(argv[-2], '--run-token')                        # matches its checkpoint, never goal/time
        self.assertRegex(argv[-1], r'^[0-9a-f]{16}$')
        self.assertFalse(any('dangerous' in a or a == '--fresh' for a in argv))
        self.assertEqual((self.jobs()['e']['status'], self.coord_calls), ('pending', []))
        self.assertNotIn('last_tick', self.q.load())                    # dry run changes nothing

    def test_independent_argv_check_rejects_tampering(self):
        self.add_edit()
        job = self.jobs()['e']
        good = rq.build_coord_argv(job)
        self.assertTrue(rq.verify_coord_argv(good, job, False))
        bad = {
            'fresh': good + ['--fresh'],
            'bypass': good + ['--dangerously-skip-permissions'],
            'interrupted': rq.build_coord_argv(job, resume=True) + ['--continue-interrupted'],
            'project': [a if a != str(self.work) else str(self.other) for a in good],
            'check': good[:-1] + ['true'],
            'two checks': good + ['--check', 'true'],
            'lead': [a if a != 'claude' else 'codex' for a in good],
            'no direct': [a for a in good if a != '--direct'],
            'no no-wake': [a for a in good if a != '--no-wake'],
            'not coordinator': ['/bin/sh', '-c', 'x'] + good[3:],
            'goal': good[:4] + ['other goal'] + good[5:],
        }
        for name, argv in bad.items():
            resume = name == 'interrupted'
            with self.assertRaises(rq.Refused, msg=name):
                rq.verify_coord_argv(argv, job, resume)

    def test_goal_that_looks_like_a_flag_is_just_text(self):
        self.add_edit('f', goal='--fresh please')
        job = self.jobs()['f']
        self.assertTrue(rq.verify_coord_argv(rq.build_coord_argv(job), job, False))

    def test_coord_env_never_carries_bypass_or_depth(self):
        with mock.patch.dict(os.environ, {rq.SKIP_ENV: '1', rq.DEPTH_ENV: '1'}):
            env = rq.coord_env()
            wenv = rq.worker_env()
        self.assertNotIn(rq.SKIP_ENV, env)
        self.assertNotIn(rq.DEPTH_ENV, env)
        self.assertEqual(env[rq.WORKER_ENV], '1')
        self.assertTrue(env['PYTHONPATH'].startswith(str(ROOT / 'src')))
        self.assertNotIn(rq.SKIP_ENV, wenv)


class TestEditRun(EditBase):
    def test_done_needs_passing_independent_check(self):
        self.add_edit()
        r = self.etick()
        self.assertEqual((r['ran'], r['status']), ('e', 'done'))
        argv, cwd, during = self.coord_calls[0]
        self.assertEqual(during['e'], 'running')                       # committed before launch
        self.assertEqual(Path(cwd), self.q.dir)                        # never runs inside the project
        rep = Path(r['report']).read_text()
        self.assertIn('runner: crosstalk run', rep)
        self.assertIn('check: python3 -c', rep)
        self.assertTrue(self.jobs()['e']['run_created_at'])

    def test_unverified_results_are_never_done(self):
        cases = {
            'check failed': dict(status='paused', steps=[self.step(state='unverified', check='fail')],
                                 pause_reason='required check failed'),
            'other check': dict(check={'source': 'user --check', 'argv': ['true']}),
            'no check ran': dict(steps=[self.step(check=None)]),
            'no write step': dict(steps=[self.step(kind='read', check=None)]),
            'interrupted': dict(status='paused', steps=[self.step(state='interrupted', check=None)],
                                pause_reason='usage limit'),
            'blocked': dict(status='paused', steps=[self.step(state='blocked', check=None)],
                            pause_reason='BLOCKED: which file?'),
            'timeout': dict(timeout=True, error='timeout'),
        }
        for i, (name, kw) in enumerate(cases.items()):
            proj = self.tmp / f'p{i}'
            proj.mkdir()
            self.trust(self.work, self.other, *[self.tmp / f'p{k}' for k in range(i + 1)])
            self.add_edit(f'j{i}', cwd=proj)
            r = self.etick(coord=self.coord(**kw))
            self.assertEqual((r['ran'], r['status']), (f'j{i}', 'uncertain'), name)

    def test_no_run_started_is_failed(self):
        self.add_edit()
        r = self.etick(coord=self.coord(write=False, code=1))
        self.assertEqual(r['status'], 'failed')

    def test_crashed_edit_is_uncertain_and_never_replayed(self):
        self.add_edit()

        def crash(*_a):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.etick(coord=crash)
        r = self.etick()
        self.assertEqual((r['recovered'], r['ran']), (['e'], None))
        self.assertEqual(self.coord_calls, [])
        self.assertEqual(self.jobs()['e']['status'], 'uncertain')

    def test_capacity_pause_then_resume_own_checkpoint(self):
        self.add_edit()
        until = NOW + 3600
        r = self.etick(coord=self.coord(status='paused', steps=[self.step(), {
            'id': 2, 'title': 'more', 'state': 'pending', 'kind': 'write', 'size': 'small'}],
            pause_reason='claude out of capacity (usage limit), resets 5pm', next='wait for capacity, then resume',
            blocks={'claude': until}))
        self.assertEqual(r['status'], 'paused')
        self.assertEqual(r['next_eligible_at'], until)
        r = self.etick()                                               # before the known reset: waits
        self.assertIsNone(r['ran'])
        self.assertIn('paused for capacity until', dict(r['blocked'])['e'])
        self.assertEqual(r['next_eligible_at'], until)
        self.assertEqual(self.q.load()['last_tick']['next_eligible_at'], until)
        data = self.q.load()
        data["jobs"][0]["not_before"] = NOW - 1             # reset passed
        self.q.save(data)
        r = self.etick()
        self.assertEqual((r['ran'], r['action'], r['status']), ('e', 'resume', 'done'))
        self.assertEqual(self.coord_calls[-1][0][3], 'resume')
        self.assertNotIn('--continue-interrupted', self.coord_calls[-1][0])

    def test_paused_job_refuses_changed_checkpoint(self):
        self.add_edit()
        self.etick(coord=self.coord(status='paused', pause_reason='usage limit', next='wait for capacity'))
        self.checkpoint(self.work, 'edit e', status='paused', pause_reason='usage limit')   # someone restarted it
        r = self.etick()
        self.assertIsNone(r['ran'])
        self.assertIn('checkpoint changed', dict(r['blocked'])['e'])


def hold(test, path):
    """Hold the kernel lock at `path` for the rest of `test`, as a live run or wake would."""
    from crosstalk import locks
    lock = locks.FileLock(path).acquire()
    test.addCleanup(lock.release)
    return lock


class TestEditScheduling(EditBase):
    def test_locked_project_is_skipped_and_other_project_advances(self):
        self.add_edit('a', cwd=self.work)
        self.add_edit('b', cwd=self.other)
        d = o.run_dir(self.work)
        o._private_dir(d)
        hold(self, d / 'lock')
        r = self.etick()
        self.assertEqual(r['ran'], 'b')
        self.assertIn('coordinated run holds this project', dict(r['blocked'])['a'])
        self.assertEqual(self.jobs()['a']['status'], 'pending')

    def test_armed_wake_counts_as_lock(self):
        self.add_edit('a')
        d = o.run_dir(self.work)
        o._private_dir(d)
        hold(self, d / 'wake.lock')
        r = self.etick()
        self.assertIsNone(r['ran'])
        self.assertIn('armed wake', dict(r['blocked'])['a'])

    def test_stale_lock_does_not_block(self):
        self.add_edit('a')
        d = o.run_dir(self.work)
        o._private_dir(d)
        (d / 'lock').write_text(json.dumps({'pid': 999999999}))
        self.assertEqual(self.etick()['ran'], 'a')

    def test_foreign_unfinished_checkpoint_blocks_only_its_project(self):
        self.checkpoint(self.work, 'someone else', status='paused', pause_reason='usage limit')
        self.add_edit('a', cwd=self.work)
        rq.add_job(self.q, 'r', 'research', self.work, ready=True)
        r = self.etick()
        self.assertEqual(r['ran'], 'r')                                # research is read-only: still runs
        self.assertIn('unfinished coordinated run', dict(r['blocked'])['a'])

    def test_trust_removed_after_add_blocks_dispatch(self):
        self.add_edit('a')
        self.trust(self.other)
        r = self.etick()
        self.assertIsNone(r['ran'])
        self.assertIn('trusted-executors', dict(r['blocked'])['a'])
        self.assertEqual(r['reason'], 'every ready job is blocked')
        self.assertIn('unknown', r['next_eligible'])

    def test_quota_idle_records_durable_next_eligible_time(self):
        self.add_edit('a')
        low = snap(h5=5)
        r = self.etick(snapshot=low)
        self.assertIn('quota gate', r['reason'])
        self.assertEqual(r['next_eligible_at'], low['claude']['resets_at'])
        lt = self.q.load()['last_tick']
        self.assertEqual(lt['next_eligible_at'], low['claude']['resets_at'])
        r = self.etick(snapshot=snap(h5=None))
        self.assertIsNone(r['next_eligible_at'])
        self.assertIn('unknown', r['next_eligible'])                   # never guessed

    def test_weekly_reset_wins_when_weekly_is_used_up(self):
        s = snap(h5=50, wk=0)
        self.assertEqual(rq.quota_reset(s, NOW), s['claude_wk']['resets_at'])

    def test_status_is_actionable(self):
        self.add_edit('a')
        self.add_edit('b', ready=False)
        rq.add_job(self.q, 'c', 'g', self.work, deps=['zz'], ready=True)
        self.trust(self.other)
        self.etick()
        lines = []
        rq.print_status(self.q, out=lines.append)
        text = '\n'.join(lines)
        self.assertIn('blocked: project is not listed', text)
        self.assertIn('`ready b`', text)
        self.assertIn('blocked by deps: zz missing', text)
        self.assertIn('last tick', text)
        self.assertIn('next eligible: unknown', text)


FAKE_CLAUDE = r"""#!@PY@
import json, os, re, sys
from pathlib import Path
text = sys.stdin.read()
role = re.search(r'ROLE: (\w+)', text).group(1)
with open(os.environ['FAKE_LOG'], 'a') as fh:
    fh.write(json.dumps({'role': role, 'argv': sys.argv[1:], 'cwd': os.getcwd(),
                         'worker': os.environ.get('READY_QUEUE_WORKER'),
                         'depth': os.environ.get('CROSSTALK_RUN_DEPTH'),
                         'skip_env': os.environ.get('CROSSTALK_CLAUDE_SKIP_PERMISSIONS')}) + '\n')
if role == 'planner':
    print(json.dumps({'steps': [{'title': 'Write out.txt', 'size': 'small', 'instructions': 'create out.txt'}]}))
else:
    Path('out.txt').write_text('edited\n')
    print('SUMMARY: wrote out.txt\nVERIFIED: pass - file exists\nNEXT: none')
"""


class TestEditEndToEnd(EditBase):
    """Real coordinator subprocess, fake `claude` executable, isolated HOME and usage: no real agent."""

    def setUp(self):
        super().setUp()
        self.bin = self.tmp / 'bin'
        self.bin.mkdir()
        fake = self.bin / 'claude'
        fake.write_text(FAKE_CLAUDE.replace('@PY@', sys.executable))
        fake.chmod(0o755)
        self.log = self.tmp / 'fake.jsonl'
        env = {'HOME': str(self.home), 'XDG_CACHE_HOME': str(self.home / '.cache'),
               'XDG_STATE_HOME': str(self.home / '.local' / 'state'), 'CODEX_HOME': str(self.tmp / 'nocodex'),
               'CLAUDE_CONFIG_DIR': str(self.tmp / 'noclaude'), 'CROSSTALK_CLAUDE_USAGE': str(self.tmp / 'none.json'),
               'CROSSTALK_USAGE_DIR': str(self.tmp / 'usage'), 'CROSSTALK_CODEX_BIN': str(self.bin / 'codex'),
               'CROSSTALK_CLAUDE_BIN': str(fake), 'FAKE_LOG': str(self.log), rq.SKIP_ENV: '1'}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)

    def fake_calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def check(self):
        return f'{sys.executable} -c "import pathlib,sys; sys.exit(0 if pathlib.Path(\'out.txt\').exists() else 1)"'

    def test_trusted_edit_job_runs_through_coordinator_and_check(self):
        rq.add_job(self.q, 'e2e', 'create out.txt', self.work, type='edit', check=self.check(), ready=True)
        r = rq.tick(self.q, snapshot=snap, now=NOW, timeout=120)
        self.assertEqual(r['status'], 'done', Path(r['report']).read_text())
        self.assertEqual((self.work / 'out.txt').read_text(), 'edited\n')
        calls = self.fake_calls()
        self.assertEqual([c['role'] for c in calls], ['planner', 'executor'])
        ex = calls[1]
        self.assertIn('--dangerously-skip-permissions', ex['argv'])     # trusted project: the coordinator decides
        self.assertNotIn('--dangerously-skip-permissions', calls[0]['argv'])
        self.assertEqual((ex['worker'], ex['depth'], ex['skip_env']), ('1', '1', None))
        st = o.load_state(self.work)
        self.assertEqual(st['status'], 'done')
        self.assertEqual(st['steps'][0]['verification']['check']['status'], 'pass')
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), ['out.txt'])   # nothing else written

    def test_failing_check_leaves_job_uncertain(self):
        bad = f'{sys.executable} -c "import sys; sys.exit(3)"'
        rq.add_job(self.q, 'e2e', 'create out.txt', self.work, type='edit', check=bad, ready=True)
        r = rq.tick(self.q, snapshot=snap, now=NOW, timeout=120)
        self.assertEqual(r['status'], 'uncertain', Path(r['report']).read_text())
        self.assertEqual(o.load_state(self.work)['steps'][0]['state'], 'unverified')
        r = rq.tick(self.q, snapshot=snap, now=NOW)                    # never retried by the queue
        self.assertIsNone(r['ran'])
        self.assertEqual(len([c for c in self.fake_calls() if c['role'] == 'executor']), 1)

    def test_untrusted_project_never_reaches_coordinator(self):
        rq.add_job(self.q, 'e2e', 'create out.txt', self.work, type='edit', check=self.check(), ready=True)
        self.trust(self.other)
        r = rq.tick(self.q, snapshot=snap, now=NOW)
        self.assertIsNone(r['ran'])
        self.assertEqual(self.fake_calls(), [])
        self.assertIsNone(o.load_state(self.work))


class TestDrain(EditBase):
    def setUp(self):
        super().setUp()
        self.said = []

    def drain(self, snapshot=None, coord=None, runner=None, **kw):
        s = snapshot or snap()
        return rq.drain(self.q, snapshot=s if callable(s) else lambda: s, notify=self.said.append, now=NOW,
                        binary='/bin/claude-fake', runner=runner or self.runner(),
                        coord_runner=coord or self.coord(), **kw)

    def patch_job(self, jid, **kw):
        data = self.q.load()
        rq.find(data, jid).update(kw)
        self.q.save(data)

    def test_completion_starts_the_next_job_in_the_same_drain(self):
        self.add_edit('first')
        self.add_edit('second', deps=['first'])
        rq.add_job(self.q, 'review', 'g', self.work, deps=['second'], ready=True)
        r = self.drain()
        self.assertEqual(r['ran'], [('first', 'done'), ('second', 'done'), ('review', 'done')])
        self.assertEqual(r['state'], 'empty')
        during = self.coord_calls[1][2]                     # the second write started only after the first ended
        self.assertEqual((during['first'], during['second']), ('done', 'running'))

    def test_uncertain_edit_is_not_replayed_and_stops_dependents(self):
        self.add_edit('first')
        self.add_edit('second', deps=['first'])
        rq.add_job(self.q, 'free', 'g', self.other, ready=True)
        bad = self.coord(timeout=True, error='timeout')
        r = self.drain(coord=bad)
        self.assertEqual(r['ran'], [('first', 'uncertain'), ('free', 'done')])
        self.assertEqual(r['state'], 'blocked')
        self.assertIn('first uncertain', r['detail'])
        self.assertEqual((self.drain()['ran'], len(self.coord_calls)), ([], 1))

    def test_uncertain_edit_blocks_independent_edits_in_that_project_only(self):
        self.add_edit('a')
        self.add_edit('same')
        self.add_edit('elsewhere', cwd=self.other)
        self.patch_job('a', status='uncertain')
        self.assertEqual(self.drain()['ran'], [('elsewhere', 'done')])
        rq.set_field(self.q, 'a', ready=False)              # reviewed
        self.assertEqual(self.drain()['ran'], [('same', 'done')])

    def test_empty_unapproved_and_single_alert(self):
        self.add_edit('later', ready=False)
        r = self.drain()
        self.assertEqual((r['state'], r['ran']), ('empty', []))
        self.assertIn('not approved yet: later', r['detail'])
        self.drain()
        self.assertEqual(len(self.said), 1)

    def test_blocked_is_not_reported_as_quota_and_does_not_refresh(self):
        self.add_edit('a')
        self.trust(self.other)
        r = self.drain(snapshot=snap(h5=None), refresh=lambda: self.fail('refreshed for a blocked job'))
        self.assertEqual(r['state'], 'blocked')
        self.assertIn('trusted-executors', r['detail'])

    def test_known_limit_is_quota_even_when_stale(self):
        self.add_edit('a')
        s = snap(h5=win(0, age=9999))
        r = self.drain(snapshot=s, refresh=lambda: self.fail('refreshed during a known limit'))
        self.assertEqual((r['state'], r['next_at']), ('quota', s['claude']['resets_at']))
        self.assertEqual(self.jobs()['a']['status'], 'pending')

    def test_stale_usage_is_unknown_until_refreshed(self):
        self.add_edit('a')
        now = [snap(h5=win(80, age=9999))]
        self.assertEqual(self.drain(snapshot=lambda: now[0])['state'], 'quota_unknown')
        r = self.drain(snapshot=lambda: now[0], refresh=lambda: now.__setitem__(0, snap()))
        self.assertEqual(r['ran'], [('a', 'done')])

    def test_refreshed_usage_is_seen_in_the_same_process(self):
        cache = self.tmp / 'usage.json'

        def reading(age):
            t = time.time()
            cache.write_text(json.dumps({'version': 2, 'captured_at': t - age, **{
                k: dict(used_percentage=10, resets_at=t + 7200, captured_at=t - age)
                for k in ('five_hour', 'seven_day')}}))
        with mock.patch.dict(os.environ, {'CROSSTALK_CLAUDE_USAGE': str(cache), 'CROSSTALK_USAGE_DIR': str(self.tmp / 'u'),
                                          'CODEX_HOME': str(self.tmp / 'nocodex'),
                                          'CLAUDE_CONFIG_DIR': str(self.tmp / 'noclaude')}):
            reading(9999)
            self.assertEqual(rq.quota_state(rq.read_snapshot(), time.time(), 0)[0], 'quota_unknown')
            reading(0)
            self.assertEqual(rq.quota_state(rq.read_snapshot(), time.time(), 0)[0], 'ok')

    def test_edit_keeps_the_coordinator_reserve(self):
        self.add_edit('a')
        self.assertEqual(self.drain(snapshot=snap(h5=5), min_left=0)['state'], 'quota')
        self.assertEqual(self.coord_calls, [])

    def limit(self):
        return snap(h5=win(0, exhausted=True))

    def test_research_limit_waits_then_retries_once(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        rq.add_job(self.q, 'after', 'g', self.work, deps=['r'], ready=True)
        hit = self.runner(code=1, out=rq.LIMIT_TEXT + ' resets 3am')
        live = [snap()]

        def run(*a):
            live[0] = self.limit()
            return hit(*a)
        r = self.drain(snapshot=lambda: live[0], runner=run)
        self.assertEqual((r['state'], self.jobs()['r']['status']), ('quota', 'quota_wait'))
        self.patch_job('r', retry_after=NOW - 1)
        live[0] = snap()
        r = self.drain(snapshot=lambda: live[0], runner=run)       # limited again: no second automatic retry
        self.assertEqual((r['state'], self.jobs()['r']['status']), ('blocked', 'failed'))
        self.assertEqual(len(self.calls), 2)

    def test_quota_retry_waits_for_a_used_up_weekly_window(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        hit = self.runner(code=1, out=rq.LIMIT_TEXT + ' resets 3am')
        both = snap(h5=win(0, exhausted=True), wk=win(0, reset_in=86400))   # weekly used up for a day
        live = [snap()]

        def run(*a):
            live[0] = both
            return hit(*a)
        self.drain(snapshot=lambda: live[0], runner=run)
        self.assertEqual(self.jobs()['r']['status'], 'quota_wait')
        self.assertEqual(self.jobs()['r']['retry_after'], NOW + 86400 + rq.RETRY_BUFFER)

    def test_quota_retry_uses_the_configured_reserve(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        hit = self.runner(code=1, out=rq.LIMIT_TEXT + ' resets 3am')
        both = snap(h5=win(0, exhausted=True), wk=win(15, reset_in=86400))   # 15% weekly, under a 20% reserve
        live = [snap()]

        def run(*a):
            live[0] = both
            return hit(*a)
        self.drain(snapshot=lambda: live[0], runner=run, min_left=20)
        self.assertEqual(self.jobs()['r']['retry_after'], NOW + 86400 + rq.RETRY_BUFFER)

    def test_edit_is_never_put_in_quota_wait(self):
        self.add_edit('a')
        rep = self.q.reports / 'a.md'
        rq.write_private(rep, '## Output\n\n' + rq.LIMIT_TEXT)
        for st in ('failed', 'uncertain'):
            self.patch_job('a', status=st, note='exit 1', report=str(rep))
            self.assertEqual(self.drain(snapshot=self.limit())['state'], 'blocked')
            self.assertEqual(self.jobs()['a']['status'], st)

    def test_abandoned_running_job_is_reported_not_replayed(self):
        self.add_edit('a')
        self.patch_job('a', status='running')
        r = self.drain()
        self.assertEqual((r['state'], self.jobs()['a']['status'], self.coord_calls), ('blocked', 'uncertain', []))

    def test_live_tick_means_busy(self):
        self.add_edit('a')
        with self.q.lock():
            self.assertEqual(self.drain()['state'], 'busy')
        self.assertEqual((self.jobs()['a']['status'], self.coord_calls), ('pending', []))

    def test_capacity_pause_without_reset_is_not_hammered(self):
        self.add_edit('a')
        pause = self.coord(status='paused', pause_reason='usage limit', next='wait for capacity')
        with mock.patch.object(rq.time, 'time', return_value=NOW):
            r = self.drain(coord=pause)
            self.assertEqual((r['ran'], r['state'], r['next_at']), ([('a', 'paused')], 'quota', NOW + rq.RECHECK))
            self.assertEqual(self.drain(coord=pause)['ran'], [])
        self.assertEqual(len(self.coord_calls), 1)

    def test_unreadable_files_stop_dispatch(self):
        self.add_edit('a')
        d = o.run_dir(self.work)
        o._private_dir(d)
        (d / 'state.json').write_text('{')
        self.assertIn('unreadable', self.drain()['detail'])
        self.q.path.write_text('{')
        with self.assertRaises(rq.Refused):
            self.drain()

    def test_timeout_stops_the_whole_process_group(self):
        mark = self.tmp / 'pid'
        child = f'import os, time, pathlib; pathlib.Path({str(mark)!r}).write_text(str(os.getpid())); time.sleep(600)'
        code = f'import subprocess, sys; print("up", flush=True); subprocess.run([sys.executable, "-c", {child!r}])'
        r = rq._run([sys.executable, '-c', code], self.tmp, 5, dict(os.environ))
        self.assertTrue(r['timeout'])
        self.assertIn('up', r['out'])
        pid, deadline = int(mark.read_text()), time.monotonic() + 30
        while rq.probe(pid)[0] != 'gone' and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(rq.probe(pid)[0], 'gone', 'a grandchild outlived the timeout')


class TestDrainEndToEnd(TestEditEndToEnd):
    def test_finished_edit_triggers_the_dependent_edit(self):
        for jid, deps in (('one', []), ('two', ['one'])):
            rq.add_job(self.q, jid, f'create out.txt ({jid})', self.work, deps=deps, type='edit',
                       check=self.check(), ready=True)
        r = rq.drain(self.q, snapshot=snap, now=NOW, timeout=120)
        self.assertEqual((r['ran'], r['state']), ([('one', 'done'), ('two', 'done')], 'empty'))
        self.assertEqual([c['role'] for c in self.fake_calls()], ['planner', 'executor'] * 2)


if __name__ == '__main__':
    unittest.main()
