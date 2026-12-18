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
        ok = [snap(), snap(h5=11), snap(wk=1)]
        bad = {'unknown 5h': snap(h5=None), 'unknown wk': snap(wk=None), 'all unknown': None,
               'expired 5h': snap(h5=win(80, reset_in=-1)), 'stale 5h': snap(h5=win(80, age=601)),
               'no seen_at': snap(h5={'pct': 20, 'resets_at': NOW + 60}),
               'exhausted': snap(h5=win(80, exhausted=True)), 'low 5h': snap(h5=10),
               'zero wk': snap(wk=0), 'expired wk': snap(wk=win(50, reset_in=-1))}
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
        self.assertEqual(json.loads(self.q.mcp.read_text()), {'mcpServers': {}})
        self.assertFalse(any('dangerous' in a for a in argv))
        self.assertEqual(self.jobs()['a']['status'], 'pending')              # dry run changes nothing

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


if __name__ == '__main__':
    unittest.main()
