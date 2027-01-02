"""Offline tests for the capacity policy (conserve 40, hand over at 15, protect at 10, secondary first,
former lead kept in reserve, bounded swaps) and default bounded wake with safe re-arm. Fake CLIs, fake
quota snapshots and a fake clock only: no model call, no background timer, no real usage file."""
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_orchestrate as t  # noqa: E402
import test_wake as tw  # noqa: E402
from test_orchestrate import o, snap, win, H_of, PLAN  # noqa: E402
from crosstalk import wake as w  # noqa: E402

READS = json.dumps({'steps': [
    {'title': 'Look A', 'size': 'substantial', 'kind': 'read', 'instructions': 'read a', 'deps': []},
    {'title': 'Look B', 'size': 'substantial', 'kind': 'read', 'instructions': 'read b', 'deps': []}]})


class SecondaryFirst(t.Base):
    def ex(self, size, s, direct=False, lead='codex'):
        return o.choose_executor(size, lead, H_of(self.coord(), s), direct)

    def test_small_step_goes_to_healthier_known_secondary(self):
        ex, why, delegated = self.ex('small', snap(codex=50, claude=80))
        self.assertEqual((ex, delegated), ('claude', True), why)
        self.assertIn('more capacity', why)

    def test_lead_keeps_small_step_on_tie_unknown_or_weaker_secondary(self):
        self.assertEqual(self.ex('small', snap(codex=80, claude=80))[0], 'codex')            # tie
        self.assertEqual(self.ex('small', snap(codex=90, claude=80))[0], 'codex')            # lead higher
        self.assertEqual(self.ex('small', snap(codex=50, claude=None, claude_wk=None))[0], 'codex')  # unknown
        self.assertEqual(self.ex('small', snap(codex=None, codex_wk=None, claude=80))[0], 'codex')   # lead unknown
        self.assertEqual(self.ex('small', snap(codex=50, claude=14))[0], 'codex')   # low secondary is not healthy

    def test_direct_opts_out(self):
        self.assertEqual(self.ex('small', snap(codex=50, claude=80), direct=True)[0], 'codex')

    def test_run_spends_secondary_before_lead(self):
        self.snap = snap(codex=50, claude=80)
        self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual([s['owner'] for s in st['steps']], ['claude', 'claude'])
        self.assertEqual({c['role'] for c in self.calls(agent='codex')}, {'planner', 'reviewer'})
        self.assertEqual(st['lead'], 'codex')                                    # --lead respected

    def test_busy_secondary_does_not_pull_weaker_lead_into_parallel_reads(self):
        self.update(planner=[{'out': READS}], researcher=[{'out': 'SUMMARY: read', 'sleep': 0.3}])
        self.snap = snap(codex=50, claude=80)
        self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        self.assertEqual([s['owner'] for s in self.state()['steps']], ['claude', 'claude'])
        self.assertFalse(self.calls(agent='codex', role='researcher'))

    def test_stronger_lead_still_helps_parallel_reads(self):
        self.update(planner=[{'out': READS}],
                    researcher=[{'out': 'SUMMARY: read', 'barrier': 'r', 'need': 2}])
        self.snap = snap(codex=90, claude=80)
        self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        self.assertEqual(sorted(s['owner'] for s in self.state()['steps']), ['claude', 'codex'])


class ProtectAndRetire(t.Base):
    def test_protected_lead_never_plans(self):
        c = self.coord()
        st = c.new_state('goal', 'codex', 'codex', False, True)
        self.snap = snap(codex=9, claude=9)
        with self.assertRaises(o.Paused):
            c.plan(st)
        self.assertEqual(self.calls(), [])
        self.assertIn('capacity protected', st['pause_reason'])

    def test_protected_lead_review_waits(self):
        # lead drops to 9% after the delegated write: no review call, pause for capacity
        c = self.coord()
        c.snap_fn = lambda: snap(codex=9, claude=80) if self.calls(agent='claude', role='executor') else snap()
        self.update(planner=[{'out': json.dumps({'steps': [{'title': 'Big', 'size': 'substantial',
                                                            'instructions': 'x'}]})}])
        c.start('goal', lead='codex', no_return=True)
        self.assertFalse(self.calls(agent='codex', role='reviewer'))

    def test_former_lead_kept_in_reserve_after_handover(self):
        # codex leads, then falls to 8% (protected): claude takes over with ACK and does the work itself
        c = self.coord()
        c.snap_fn = lambda: snap(codex=8, claude=80) if self.calls(role='planner') else snap()
        self.assertEqual(c.start('goal', lead='codex', no_return=True), 0, self.lines)
        st = self.state()
        self.assertEqual((st['lead'], st['transfers']), ('claude', 1))
        self.assertIn('codex', st['retired'])
        self.assertEqual({x['agent'] for x in self.calls(role='executor')}, {'claude'})
        self.assertTrue(any('kept in reserve' in d for d in st['decisions']))

    def test_retirement_lifts_only_when_known_healthy_or_reset(self):
        now = time.time()
        st = dict(lead='claude', retired={'codex': dict(reset=now + 3600)})
        H = H_of(self.coord(), snap(codex=12))
        self.assertEqual(o.retire(dict(H), st, now)['codex']['status'], 'retired')
        H = H_of(self.coord(), snap(codex=None, codex_wk=None))                     # unknown: still retired
        self.assertEqual(o.retire(dict(H), st, now)['codex']['status'], 'retired')
        H = H_of(self.coord(), snap(codex=60))                                       # known healthy
        self.assertEqual(o.retire(dict(H), st, now)['codex']['status'], 'ok')
        H = H_of(self.coord(), snap(codex=12))
        self.assertEqual(o.retire(dict(H), st, now + 3601)['codex']['status'], 'low')   # reset passed
        self.assertFalse(o.workable(dict(status='retired', left=12.0)))
        self.assertFalse(o.usable(dict(status='retired', left=12.0)))

    def test_lead_swapping_is_bounded(self):
        # every reading makes the current lead low and the other healthy: at most MAX_TRANSFERS swaps
        def flip():
            st = self.state()
            lead = (st or {}).get('lead', 'codex')
            return snap(**{lead: 12, o.other(lead): 80})
        c = self.coord()
        c.snap_fn = flip
        self.assertEqual(c.start('goal', lead='codex', no_return=True), 2, self.lines)
        st = self.state()
        self.assertEqual(st['transfers'], o.MAX_TRANSFERS)
        self.assertIn('transfer limit', st['pause_reason'])
        self.assertLessEqual(len(self.calls(role='transfer')), o.MAX_TRANSFERS)


class WakeDefault(t.Base):
    def parse(self, *extra):
        got = {}
        with mock.patch.object(o.Coordinator, 'start', lambda self, *a, **kw: got.update(kw) or 0):
            o.main(['run', 'goal', '--project', str(self.project), *extra])
        return got

    def test_cli_default_on_and_no_wake_opt_out(self):
        self.assertEqual((self.parse()['wake'], self.parse()['no_wake']), (True, False))
        got = self.parse('--no-wake')
        self.assertEqual((got['wake'], got['no_wake']), (False, True))
        self.assertTrue(self.parse('--wake')['wake'])                    # old flag still accepted

    def test_no_wake_refuses_when_both_out_and_writes_nothing(self):
        self.snap = snap(codex=0, claude=1)
        with self.assertRaises(o.Refused):
            self.coord().start('goal', wake=True, no_wake=True)
        self.assertIsNone(self.state())

    def test_wake_at_with_no_wake_schedules_but_will_not_rearm(self):
        calls = []
        c = o.Coordinator(self.project, out=self.lines.append, snap_fn=lambda: self.snap, which=self.which,
                          wake_fn=lambda p, at: calls.append(at) or 0)
        self.assertEqual(c.start('goal', wake_at='23:59', no_wake=True), 0)
        self.assertEqual(calls, ['23:59'])                                # explicit schedule preserved
        self.assertFalse(self.state()['wake'])

    def test_run_arm_limit(self):
        c = o.Coordinator(self.project, out=self.lines.append, snap_fn=lambda: self.snap, which=self.which,
                          wake_fn=lambda p, at: 0)
        st = c.new_state('goal', 'codex', 'codex', False, True, wake=True)
        st.update(status='paused', pause_reason='no usable CLI: capacity', next='wait for capacity', wakes=o.MAX_WAKES)
        o.save_state(st)
        self.assertFalse(c.arm_wake(st))
        self.assertTrue(any('limit reached' in l for l in self.lines))


class Rearm(tw.Base):
    """A run-armed wake fires, the resumed run pauses again for capacity, and the same process re-arms
    for the next known reset: bounded, strictly later targets, never for unsafe pauses."""

    def setUp(self):
        super().setUp()
        self.shift, self.late, self.wake_on = 0, None, True

    def snap(self):
        """Fresh readings (seen a minute ago) with absolute resets: both 5h windows used up."""
        now, NOW = self.clock.t, tw.NOW
        extra = 10 ** 5 if self.late and now >= self.late else 0
        e = lambda pct, reset: dict(pct=pct, resets_at=reset, seen_at=now - 60)   # noqa: E731
        return {'codex': e(100, NOW + 3600 + self.shift + extra), 'claude': e(99, NOW + 7200 + self.shift + extra),
                'codex_wk': e(40, NOW + 5 * 86400), 'claude_wk': e(50, NOW + 4 * 86400)}

    def fire_repause(self, project, **kw):
        self.fired.append(self.clock.t)
        self.shift += 7200                    # the resumed run used the new capacity; next reset is later
        self.state(wake=self.wake_on, **kw)    # resume paused again for capacity
        return 2

    def go(self, auto=True, fire=None, **st):
        self.clock = tw.Clock()
        self.wake_on = st.pop('wake', True)
        self.state(wake=self.wake_on, **st)
        return w.arm(self.project, out=self.out.append, clock=self.clock, snap_fn=self.snap,
                     sleep=self.clock.sleep, tick=600, auto=auto, fire=fire or self.fire_repause)

    def test_rearms_for_later_reset_and_stops_at_limit(self):
        self.assertEqual(self.go(), 2)
        self.assertEqual(len(self.fired), 1 + w.MAX_REARMS)
        self.assertEqual(self.fired, sorted(set(self.fired)))             # strictly later each time
        j = self.job()
        self.assertEqual((j['rearms'], j['status']), (w.MAX_REARMS, 'finished'))
        self.assertIn('limit', j['rearm'])
        self.assertTrue(any('re-armed 1/' in l for l in self.out))

    def test_manual_wake_never_rearms(self):
        self.go(auto=False)
        self.assertEqual(len(self.fired), 1)
        self.assertIn('by hand', self.job()['rearm'])

    def test_run_with_wake_off_never_rearms(self):
        self.go(wake=False)
        self.assertEqual(len(self.fired), 1)
        self.assertIn('--no-wake', self.job()['rearm'])

    def test_unsafe_repause_never_rearms(self):
        for kw in (dict(pause_reason='BLOCKED: step 2: needs a password', next='answer'),
                   dict(pause_reason='claude planning failed (exit 1)', next='check the CLI'),
                   dict(steps=[dict(title='w', size='small', state='interrupted', instructions='')])):
            self.fired.clear()
            self.go(fire=lambda p, kw=kw: self.fire_repause(p, **kw))
            self.assertEqual(len(self.fired), 1, kw)
            self.assertTrue(self.job()['rearm'].startswith('not re-armed'), kw)

    def test_capacity_available_now_is_not_rearmed(self):
        def fire(p):
            self.fired.append(1)
            self.shift = -10 ** 6                  # resets already passed: capacity unknown/now, no guess
            self.state(wake=True)
            return 2
        self.go(fire=fire)
        self.assertEqual(len(self.fired), 1)

    def test_reset_not_after_last_target_is_not_rearmed(self):
        self.clock = tw.Clock()
        self.state(wake=True)
        p = self.P()
        job = dict(id='a1', auto=True, rearms=0, target=tw.NOW + 10 ** 5, expires=tw.NOW + 10 ** 5 + 3600)
        w.write_json(p['job'], job)
        self.assertIsNone(w.rearm(self.project, job, p, self.out.append, self.clock, self.snap))
        self.assertIn('not after', self.job()['rearm'])

    def test_completed_or_failed_resume_never_rearms(self):
        for code in (0, 1):
            self.fired.clear()
            self.go(fire=lambda p, code=code: self.fired.append(1) or code)
            self.assertEqual(len(self.fired), 1)
            self.assertEqual((self.job()['rearms'], self.job().get('rearm')), (0, None))

    def test_rearmed_job_checks_capacity_again_at_target(self):
        def fire(p):
            self.fired.append(1)
            self.shift += 7200
            self.late = self.clock.t + 3600        # by the next target, new readings show both still out
            self.state(wake=True)
            return 2
        self.go(fire=fire)
        # still out at the re-armed target: not fired then, but re-armed again for the next reset (review
        # P18), within the same re-arm limit
        self.assertTrue(any('both CLIs still out' in l for l in self.out))
        self.assertEqual(len(self.fired), 2)
        self.assertEqual(self.job()['rearms'], w.MAX_REARMS)

    def test_cancel_file_stops_rearm(self):
        def fire(p):
            self.fired.append(1)
            self.shift += 7200
            self.state(wake=True)
            self.P()['cancel'].touch()
            return 2
        self.go(fire=fire)
        self.assertEqual(len(self.fired), 1)


if __name__ == '__main__':
    unittest.main()
