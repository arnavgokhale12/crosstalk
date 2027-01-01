"""Offline tests for `crosstalk wake`. No real agent, model, network or user setting is touched:
quota snapshots and the resume call are mocked; the background test points both CLI binaries at
paths that do not exist, so the resumed run pauses before starting any agent."""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from crosstalk import cli, locks, wake as w  # noqa: E402
from crosstalk import orchestrate as o  # noqa: E402

NOW = 1_800_000_000.0
CAPACITY_PAUSE = dict(pause_reason='no usable CLI: codex exhausted (5h 0% left); claude exhausted (5h 1% left)',
                      next='wait for capacity, then `crosstalk resume`')


def entry(pct, resets_in, seen_ago=60, now=NOW):
    return dict(pct=pct, resets_at=now + resets_in, seen_at=now - seen_ago)


def snap_out(c5=3600, k5=7200, cwk=None, kwk=None, now=NOW):
    """Both 5h windows used up; weekly fine unless given."""
    return {'codex': entry(100, c5, now=now), 'claude': entry(99, k5, now=now),
            'codex_wk': entry(100, cwk, now=now) if cwk else entry(40, 5 * 86400, now=now),
            'claude_wk': entry(100, kwk, now=now) if kwk else entry(50, 4 * 86400, now=now)}


class Clock:
    def __init__(self, t=NOW, jumps=None):
        self.t, self.jumps, self.slept = t, dict(jumps or {}), []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s + self.jumps.pop(len(self.slept), 0)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.project = self.tmp / 'proj'
        self.project.mkdir()
        self.env = dict(os.environ)
        os.environ['CROSSTALK_STATE_DIR'] = str(self.tmp / 'state')
        for k in (w.DEPTH_ENV, w.WAKE_ENV, w.JOB_ENV):
            os.environ.pop(k, None)
        self.out = []
        self.fired = []

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def P(self):
        return w.paths(self.project)

    def state(self, status='paused', steps=None, blocks=None, **kw):
        st = dict(version=1, project=str(self.project.resolve()), goal='secret goal text', preferred='auto',
                  direct=False, lead='codex', owner=None, status=status, steps=steps if steps is not None else [
                      dict(title='one', size='small', instructions='x', state='done', owner='codex', summary='',
                           verified='', attempts=1, fallbacks=0, reworks=0),
                      dict(title='two', size='substantial', instructions='y', state='pending', owner=None,
                           summary='', verified='', attempts=0, fallbacks=0, reworks=0)],
                  decisions=[], transfers=0, blocks=blocks or {}, created_at=NOW - 100)
        st.update(CAPACITY_PAUSE if status == 'paused' else dict(pause_reason='', next='step 2'))
        st.update(kw)
        d = o.run_dir(self.project)
        d.mkdir(parents=True, exist_ok=True)
        (d / 'state.json').write_text(json.dumps(st))
        return st

    def fire(self, project):
        self.fired.append(str(project))
        return 0

    def arm(self, snap=None, clock=None, **kw):
        clock = clock or Clock()
        kw.setdefault('fire', self.fire)
        kw.setdefault('tick', 10)
        return w.arm(self.project, out=self.out.append, clock=clock,
                     snap_fn=lambda: snap if snap is not None else snap_out(), sleep=clock.sleep, **kw)

    def job(self):
        return json.loads(self.P()['job'].read_text())


class TimeParsing(unittest.TestCase):
    def test_at_hhmm_next_occurrence_and_full_date(self):
        now = datetime(2026, 12, 15, 14, 0).timestamp()
        self.assertEqual(w.parse_at('15:30', now), datetime(2026, 12, 15, 15, 30).timestamp())
        self.assertEqual(w.parse_at('09:00', now), datetime(2026, 12, 16, 9, 0).timestamp())
        self.assertEqual(w.parse_at('2026-12-18 07:05', now), datetime(2026, 12, 18, 7, 5).timestamp())
        with self.assertRaises(w.Refused):
            w.parse_at('soon', now)

    def test_in_durations(self):
        self.assertEqual(w.parse_in('45m'), 2700)
        self.assertEqual(w.parse_in('1h30m'), 5400)
        for bad in ('', 'two hours', '5'):
            with self.assertRaises(w.Refused):
                w.parse_in(bad)


class Inference(unittest.TestCase):
    F = 3 * 3600

    def test_earliest_agent_reset_wins(self):
        R = w.readiness(snap_out(c5=3600, k5=7200), {}, NOW, self.F)
        self.assertEqual(R['codex'][0], NOW + 3600)
        self.assertEqual(R['claude'][0], NOW + 7200)

    def test_weekly_dominates(self):
        R = w.readiness(snap_out(c5=3600, cwk=3 * 86400), {}, NOW, self.F)
        self.assertEqual(R['codex'][0], NOW + 3 * 86400)
        self.assertIn('weekly', R['codex'][1])

    def test_unknown_and_stale_are_not_resets(self):
        s = snap_out()
        s['codex_wk'] = None
        s['claude_wk'] = entry(30, 86400, seen_ago=5 * 3600)   # not used up, but stale: unknown
        R = w.readiness(s, {}, NOW, self.F)
        self.assertIsNone(R['codex'][0])
        self.assertIsNone(R['claude'][0])

    def test_used_up_window_counts_even_if_old(self):
        s = snap_out()
        s['codex'] = entry(100, 1800, seen_ago=5 * 3600)
        self.assertEqual(w.readiness(s, {}, NOW, self.F)['codex'][0], NOW + 1800)

    def test_run_quota_block_extends_ready(self):
        R = w.readiness(snap_out(c5=600), {'codex': NOW + 9000}, NOW, self.F)
        self.assertEqual(R['codex'][0], NOW + 9000)

    def test_confirmed_limit_with_unknown_reset_is_out_not_a_reset(self):
        s = snap_out()
        s['codex'] = dict(pct=100.0, resets_at=None, seen_at=NOW, exhausted=True)
        t, note, out = w.agent_ready('codex', s, {}, NOW, self.F)
        self.assertEqual((t, out), (None, True))
        self.assertIn('reset unknown', note)
        self.assertTrue(w.all_out(w.readiness(s, {}, NOW, self.F)))

    def test_out_floor_is_the_ten_percent_protect_line(self):
        s = snap_out()
        s['codex'] = entry(89.5, 3600)                    # 10.5% left: has capacity
        self.assertEqual(w.readiness(s, {}, NOW, self.F)['codex'][:3:2], (NOW, False))
        s['codex'] = entry(90, 3600)                      # exactly 10% left: out until its reset
        self.assertEqual(w.readiness(s, {}, NOW, self.F)['codex'][0], NOW + 3600)
        s['codex'] = entry(98.5, 3600)
        self.assertEqual(w.readiness(s, {}, NOW, self.F)['codex'][0], NOW + 3600)

    def test_run_scoped_zero_block_is_ignored(self):
        R = w.readiness(snap_out(c5=600), {'codex': 0}, NOW, self.F)
        self.assertEqual(R['codex'][0], NOW + 600)


class Eligibility(Base):
    def test_capacity_pause_is_eligible(self):
        self.state()
        st, sha = w.check_checkpoint(self.project)
        self.assertEqual(len(sha), 64)

    def test_refusals(self):
        cases = [
            dict(status='done'),
            dict(status='running'),
            dict(pause_reason='claude blocked on step 2: which database?', next='resolve it, then `crosstalk resume`'),
            dict(pause_reason='interrupted by user', next='inspect the working tree, then `crosstalk resume`'),
            dict(pause_reason='codex hit a quota limit during step 2 after changing files; not retrying blindly',
                 next='inspect the working tree, then `crosstalk resume --continue-interrupted`'),
            dict(pause_reason='codex step 2 failed (exit 1)', next='fix the cause, then `crosstalk resume`'),
            dict(steps=[dict(title='two', size='small', instructions='', state='interrupted')]),
        ]
        for kw in cases:
            with self.subTest(kw=kw):
                self.state(**kw)
                with self.assertRaises(w.Refused):
                    w.check_checkpoint(self.project)

    def test_missing_checkpoint(self):
        with self.assertRaises(w.Refused):
            w.check_checkpoint(self.project)

    def test_scheduled_goal_is_eligible_only_before_planning(self):
        sched = dict(pause_reason='scheduled start at tue 11:30pm (--wake-at 23:30); no agent started now',
                     next='the wake timer starts it at tue 11:30pm; or `crosstalk resume`', scheduled=True)
        self.state(steps=[], **sched)
        w.check_checkpoint(self.project)
        self.state(**sched)                               # has steps: the scheduled flag no longer counts
        with self.assertRaises(w.Refused):
            w.check_checkpoint(self.project)


class Arming(Base):
    def test_dry_run_writes_nothing_and_never_fires(self):
        self.state()
        self.assertEqual(self.arm(dry=True), 0)
        self.assertFalse(self.P()['job'].exists())
        self.assertIsNone(locks.holder(self.P()['lock']))
        self.assertEqual(self.fired, [])
        self.assertTrue(any('dry run' in s for s in self.out))
        self.assertTrue(any('never --continue-interrupted' in s for s in self.out))

    def test_refuses_when_reset_unknown_for_both(self):
        self.state()
        with self.assertRaises(w.Refused) as cm:
            self.arm(snap={})
        self.assertIn('unknown', str(cm.exception))

    def test_refuses_when_capacity_now(self):
        self.state()
        s = snap_out()
        s['claude'] = entry(20, 3600)
        with self.assertRaises(w.Refused):
            self.arm(snap=s)

    def test_explicit_at_overrides_unknown(self):
        self.state()
        self.assertEqual(self.arm(snap={}, in_='30m', dry=True), 0)

    def test_target_bounds(self):
        self.state()
        with self.assertRaises(w.Refused):
            self.arm(in_='9d', dry=True)
        with self.assertRaises(w.Refused):
            self.arm(in_='1h', at='10:00', dry=True)

    def test_recursion_guards(self):
        self.state()
        for k in (w.DEPTH_ENV, w.WAKE_ENV):
            with self.subTest(env=k):
                os.environ[k] = '1'
                with self.assertRaises(w.Refused):
                    self.arm(dry=True)
                del os.environ[k]

    def test_lock_prevents_duplicates(self):
        self.state()
        lock = w.WakeLock(self.P()['lock']).acquire()
        try:
            with self.assertRaises(w.Refused):
                self.arm()
        finally:
            lock.release()
        self.assertEqual(self.fired, [])

    def test_stale_lock_is_taken_over(self):
        self.state()
        d = self.P()['dir']
        d.mkdir(parents=True, exist_ok=True)
        self.P()['lock'].write_text(json.dumps({'pid': 999_999_9}))
        self.assertEqual(self.arm(), 0)
        self.assertIsNone(locks.holder(self.P()['lock']))


class Firing(Base):
    def test_foreground_fires_once_after_inferred_reset(self):
        self.state()
        clock = Clock()
        snaps = [snap_out(c5=600, k5=7200), {}]           # at arm: both out; at fire: unknown (no recheck block)
        code = w.arm(self.project, out=self.out.append, clock=clock, snap_fn=lambda: snaps.pop(0),
                     sleep=clock.sleep, fire=self.fire, tick=60)
        self.assertEqual(code, 0)
        self.assertEqual(self.fired, [str(self.project.resolve())])
        self.assertGreaterEqual(clock.t, NOW + 600 + w.GRACE)
        self.assertTrue(all(s <= 60 for s in clock.slept))    # only clock checks, bounded
        j = self.job()
        self.assertEqual((j['status'], j['result_code']), ('finished', 0))
        self.assertNotIn('secret goal', self.P()['job'].read_text())
        self.assertEqual(oct(self.P()['job'].stat().st_mode & 0o777), '0o600')
        self.assertIsNone(locks.holder(self.P()['lock']))
        with self.assertRaises(w.Refused):               # fires only once
            w.execute_job(self.project, out=self.out.append, clock=clock, sleep=clock.sleep, fire=self.fire)
        self.assertEqual(len(self.fired), 1)

    def test_laptop_sleep_detected_and_rechecked(self):
        self.state()
        clock = Clock(jumps={2: 5000})                  # second sleep "lasts" 5000s longer
        self.arm(snap=snap_out(c5=3000), clock=clock, in_='2h', tick=60)
        self.assertTrue(any('sleep or clock change' in s for s in self.out))
        self.assertEqual(len(self.fired), 1)

    def test_oversleep_past_expiry_does_not_fire(self):
        self.state()
        clock = Clock(jumps={1: 20 * 3600})
        self.assertEqual(self.arm(clock=clock, in_='10m', tick=60), 1)
        self.assertEqual(self.fired, [])
        self.assertEqual(self.job()['status'], 'expired')

    def test_changed_checkpoint_refused(self):
        self.state()
        clock = Clock()

        def sleep_and_edit(s):
            clock.sleep(s)
            if len(clock.slept) == 1:
                self.state(pause_reason=CAPACITY_PAUSE['pause_reason'] + ' (edited)')
        code = w.arm(self.project, in_='5m', out=self.out.append, clock=clock, snap_fn=lambda: {},
                     sleep=sleep_and_edit, fire=self.fire, tick=60)
        self.assertEqual(code, 1)
        self.assertEqual(self.fired, [])
        self.assertIn('changed', self.job()['note'])

    def test_became_ineligible_refused(self):
        self.state()
        clock = Clock()

        def sleep_and_block(s):
            clock.sleep(s)
            self.state(pause_reason='claude blocked: which API?', next='resolve it, then `crosstalk resume`')
        code = w.arm(self.project, in_='5m', out=self.out.append, clock=clock, snap_fn=lambda: {},
                     sleep=sleep_and_block, fire=self.fire, tick=600)
        self.assertEqual((code, self.fired, self.job()['status']), (1, [], 'refused'))

    def test_still_out_at_fire_time_skips(self):
        self.state()
        clock = Clock()
        code = w.arm(self.project, in_='10m', out=self.out.append, clock=clock,
                     snap_fn=lambda: snap_out(c5=86400, k5=86400, now=clock.t),
                     sleep=clock.sleep, fire=self.fire, tick=600)
        self.assertEqual((code, self.fired, self.job()['status']), (1, [], 'skipped'))

    def test_confirmed_unknown_reset_both_still_out_skips(self):
        self.state()
        clock = Clock()
        gone = dict(pct=100.0, resets_at=None, seen_at=NOW, exhausted=True)
        s = snap_out()
        s['codex'], s['claude'] = gone, dict(gone)
        code = w.arm(self.project, in_='10m', out=self.out.append, clock=clock, snap_fn=lambda: s,
                     sleep=clock.sleep, fire=self.fire, tick=600)
        self.assertEqual((code, self.fired, self.job()['status']), (1, [], 'skipped'))
        self.assertIn('reset unknown', self.job()['note'])

    def test_arms_for_known_reset_when_other_is_confirmed_unknown(self):
        self.state()
        s = snap_out(k5=5400)
        s['codex'] = dict(pct=100.0, resets_at=None, seen_at=NOW, exhausted=True)
        self.assertEqual(self.arm(snap=s, dry=True), 0)
        self.assertTrue(any('target' in l and w.when(NOW + 5400 + w.GRACE) in l for l in self.out), self.out)

    def test_cancel_marker_stops_wait(self):
        self.state()
        clock = Clock()

        def sleep_then_cancel(s):
            clock.sleep(s)
            self.P()['cancel'].touch()
        code = w.arm(self.project, in_='1h', out=self.out.append, clock=clock, snap_fn=lambda: {},
                     sleep=sleep_then_cancel, fire=self.fire, tick=60)
        self.assertEqual((code, self.fired, self.job()['status']), (0, [], 'cancelled'))
        self.assertFalse(self.P()['cancel'].exists())

    def test_ctrl_c_cancels(self):
        self.state()

        def interrupt(s):
            raise KeyboardInterrupt
        code = w.arm(self.project, in_='1h', out=self.out.append, clock=Clock(), snap_fn=lambda: {},
                     sleep=interrupt, fire=self.fire)
        self.assertEqual((code, self.fired, self.job()['status']), (0, [], 'cancelled'))

    def test_resume_paused_again_is_recorded_not_retried(self):
        self.state()
        calls = []
        code = self.arm(snap={}, in_='1m', fire=lambda p: calls.append(p) or 2)
        self.assertEqual((code, len(calls), self.job()['note']), (2, 1, 'resume paused again'))


class CliAndStatus(Base):
    def setUp(self):
        super().setUp()
        self._snap = w.usage.snapshot
        w.usage.snapshot = lambda now=None: {}          # never read real local quota files

    def tearDown(self):
        w.usage.snapshot = self._snap
        super().tearDown()

    def test_cli_dispatch_dry_run(self):
        self.state()
        with self.assertRaises(SystemExit) as cm:
            cli.main(['wake', '--project', str(self.project), '--in', '20m', '--dry-run'])
        self.assertEqual(cm.exception.code, 0)
        self.assertFalse(self.P()['job'].exists())

    def test_cli_refusal_exit_code(self):
        self.state(status='done')
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            cli.main(['wake', '--project', str(self.project), '--in', '20m', '--dry-run'])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn('already finished', err.getvalue())

    def test_status_and_cancel_without_job(self):
        self.assertEqual(w.status(self.project, out=self.out.append), 1)
        self.assertEqual(w.cancel(self.project, out=self.out.append), 1)

    def test_cancel_stale_job(self):
        self.state()
        w.write_json(self.P()['job'], dict(status='waiting', target=NOW, expires=NOW, source='x'))
        self.assertEqual(w.cancel(self.project, out=self.out.append), 0)
        self.assertEqual(self.job()['status'], 'cancelled')


class Background(Base):
    """A real detached process, kept offline: no agent binary exists, so the run pauses at once."""

    def setUp(self):
        super().setUp()
        os.environ.update(CROSSTALK_WAKE_TICK='0.1', CODEX_HOME=str(self.tmp / 'nocodex'),
                          CROSSTALK_CLAUDE_USAGE=str(self.tmp / 'none.json'),
                          CROSSTALK_CODEX_BIN=str(self.tmp / 'missing-codex'),
                          CROSSTALK_CLAUDE_BIN=str(self.tmp / 'missing-claude'))
        self.state()

    def wait_status(self, want, secs=15):
        end = time.time() + secs
        while time.time() < end:
            j = json.loads(self.P()['job'].read_text())
            if j['status'] in want:
                return j
            time.sleep(0.1)
        self.fail(f'status never reached {want}: {j}')

    def test_background_fires_once_offline(self):
        code = w.arm(self.project, in_='2s', background=True, out=self.out.append, snap_fn=lambda: {})
        self.assertEqual(code, 0, self.out)
        j = self.wait_status({'finished', 'refused', 'skipped'})
        self.assertEqual((j['status'], j['result_code']), ('finished', 2))   # resume paused: no CLI on PATH
        log = self.P()['log'].read_text()
        self.assertIn('firing once', log)
        self.assertEqual(oct(self.P()['log'].stat().st_mode & 0o777), '0o600')
        self.assertEqual(json.loads(self.P()['state'].read_text())['status'], 'paused')
        end = time.time() + 5
        while locks.holder(self.P()['lock']) is not None and time.time() < end:
            time.sleep(0.05)
        self.assertIsNone(locks.holder(self.P()['lock']))

    def test_background_status_cancel_and_duplicate(self):
        self.assertEqual(w.arm(self.project, in_='1h', background=True, out=self.out.append,
                               snap_fn=lambda: {}), 0, self.out)
        pid = w.lock_pid(self.P()['lock'])
        self.assertTrue(w.alive(pid))
        with self.assertRaises(w.Refused):
            w.arm(self.project, in_='2h', background=True, out=self.out.append, snap_fn=lambda: {})
        lines = []
        w.status(self.project, out=lines.append)
        self.assertTrue(any('alive' in s for s in lines), lines)
        self.assertTrue(any('unchanged' in s for s in lines), lines)
        self.assertEqual(w.cancel(self.project, out=self.out.append, wait=10), 0)
        self.assertEqual(self.job()['status'], 'cancelled')
        end = time.time() + 5
        while w.alive(pid) and time.time() < end:
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            time.sleep(0.05)
        self.assertFalse(w.alive(pid))


if __name__ == '__main__':
    unittest.main()
