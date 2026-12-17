"""Offline tests: automatic return of the lead to the preferred CLI (explicit --lead codex|claude).
Fake `codex`/`claude` executables only (see test_orchestrate.FAKE); no real agent, network or setting."""
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import orchestrate as o  # noqa: E402
from test_orchestrate import PLAN, QUOTA, Base, isolated_process, win  # noqa: E402

ACK = [{'out': 'ACK: lead. Taking over.'}]


def entry(left, age=60, reset_in=3600, exhausted=False):
    e = {'pct': 100.0 - left, 'resets_at': time.time() + reset_in, 'seen_at': time.time() - age, 'source': 'test'}
    if exhausted:
        e['exhausted'] = True
    return e


def snapshot(**kw):
    """codex/claude/codex_wk/claude_wk: a number (% left, fresh), an entry dict, or None (missing)."""
    out = {}
    for k in ('codex', 'claude', 'codex_wk', 'claude_wk'):
        v = kw.get(k, 80 if '_wk' not in k else 90)
        out[k] = entry(v) if isinstance(v, (int, float)) else v
    return out


class ReturnBase(Base):
    def setUp(self):
        super().setUp()
        self.snaps = None      # callable: () -> snapshot, may look at the fake call log

    def coord(self):
        fn = (lambda: self.snaps()) if self.snaps else (lambda: self.snap)
        return o.Coordinator(self.project, out=self.lines.append, snap_fn=fn, which=self.which,
                             wake_fn=lambda project, at: 0)

    def after(self, role, before, then, agent=None):
        """Snapshot `before` until the fake CLI log shows a `role` call (optionally by `agent`), then `then`."""
        match = {'role': role, **({'agent': agent} if agent else {})}
        self.snaps = lambda: then if self.calls(**match) else before

    def transfers(self, agent=None):
        return self.calls(role='transfer', **({'agent': agent} if agent else {}))

    def ret(self):
        return self.state()['return']

    def paused_state(self, lead='claude', pref='codex', reset_at=None, window='5h', **ret_kw):
        """A paused checkpoint after an initial fallback: `lead` leads, `pref` is preferred, plan made."""
        c = self.coord()
        st = c.new_state('ship it', pref, lead, False, True, wake=False)
        steps, _ = o.parse_plan(PLAN)
        st.update(steps=steps, status='paused', pause_reason='nothing can run (wait for capacity)',
                  next='wait for capacity, then `crosstalk resume`')
        st['return'].update(pending=True, window=window, reset_at=reset_at, since=time.time() - 7200, **ret_kw)
        o.save_state(st)
        return st


class InitialFallbackAndReturn(ReturnBase):
    def run_direction(self, pref):
        sub = o.other(pref)
        low = snapshot(**{pref: 3})            # preferred 5h window at 3% (<= WARN), other has headroom
        self.after('planner', low, snapshot())  # preferred recovers (fresh, both windows) after planning
        rc = self.coord().start('ship it', lead=pref)
        self.assertEqual(rc, 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], pref)
        self.assertEqual(self.calls(role='planner')[0]['agent'], sub)       # fallback planned
        self.assertEqual([c['agent'] for c in self.transfers()], [pref])    # exactly one return ACK
        self.assertIn('read-only' if pref == 'codex' else 'plan', self.transfers()[0]['argv'])
        ret = st['return']
        self.assertEqual((ret['returns'], ret['pending'], ret['window']), (1, False, '5h'))
        self.assertEqual(ret['last']['result'], 'acknowledged')
        self.assertEqual(ret['last']['basis'], 'fresh usage')
        self.assertEqual(st['transfers'], 0)        # returns are counted apart from fallback transfers
        self.assertTrue(any(f'lead returned {sub} -> {pref}' in d for d in st['decisions']))
        # the delegated step is reviewed by the returned lead
        self.assertTrue(all(c['agent'] == pref for c in self.calls(role='reviewer')))

    def test_codex_preferred_returns(self):
        self.run_direction('codex')

    def test_claude_preferred_returns(self):
        self.run_direction('claude')

    def test_intent_persisted_at_start(self):
        self.snap = snapshot(codex=12)                 # low (<= 15%), never recovers
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'claude')
        ret = st['return']
        self.assertTrue(ret['pending'])
        self.assertEqual(ret['window'], '5h')
        self.assertAlmostEqual(ret['reset_at'], self.snap['codex']['resets_at'], delta=1)
        self.assertEqual(self.transfers(), [])
        self.assertIn('codex is low', ret['waiting'])

    def test_unavailable_at_start_then_installed(self):
        self.installed.discard('codex')
        self.snaps = lambda: snapshot()
        orig = self.which
        self.which = lambda n: (orig(n) if n != 'codex' or self.calls(role='planner') else None)
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['return']['window'], 'CLI unavailable')
        self.assertIsNone(st['return']['reset_at'])
        self.assertEqual(st['lead'], 'claude')          # codex never came back on PATH
        self.installed.add('codex')

    def test_unavailable_at_start_returns_when_available(self):
        state = {'on': False}
        orig = self.which
        self.which = lambda n: orig(n) if n != 'codex' or state['on'] else None
        self.snaps = lambda: (state.update(on=bool(self.calls(role='planner'))) or snapshot())
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'codex')
        self.assertEqual(st['return']['window'], 'CLI unavailable')
        self.assertEqual(len(self.transfers('codex')), 1)


class BothWindows(ReturnBase):
    def test_weekly_low_never_returns(self):
        low = snapshot(codex_wk=3)
        self.after('planner', low, snapshot(codex=95, codex_wk=4))   # 5h fresh but weekly still exhausted-ish
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'claude')
        self.assertEqual(st['return']['window'], 'weekly')
        self.assertEqual(self.transfers(), [])

    def test_weekly_fresh_below_headroom_waits(self):
        self.after('planner', snapshot(codex=8), snapshot(codex=95, codex_wk=39))
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        self.assertEqual(self.state()['lead'], 'claude')
        self.assertEqual(self.transfers(), [])
        self.assertIn('below the 40% headroom', self.ret()['waiting'])

    def test_both_windows_limiting_uses_later_reset(self):
        both = snapshot(codex=entry(2, reset_in=1800), codex_wk=entry(1, reset_in=86400))
        self.snap = both
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        ret = self.ret()
        self.assertEqual(ret['window'], '5h + weekly')
        self.assertAlmostEqual(ret['reset_at'], both['codex_wk']['resets_at'], delta=1)

    def test_one_window_stale_before_reset_no_probe(self):
        self.after('planner', snapshot(codex=3), snapshot(codex=95, codex_wk=entry(90, age=99999)))
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        self.assertEqual(self.transfers(), [])
        self.assertIn('expected back after', self.ret()['waiting'])


class ProbeAfterReset(ReturnBase):
    def stale(self):
        return snapshot(codex=None, codex_wk=entry(90, age=99999))     # headless: no fresh telemetry

    def test_probe_once_after_known_reset(self):
        self.snap = self.stale()
        reset = time.time() - 60
        self.paused_state(reset_at=reset)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'codex')
        self.assertEqual(len(self.transfers('codex')), 1)
        ret = st['return']
        self.assertEqual((ret['probes'], ret['probed'], ret['returns']), (1, reset, 1))
        self.assertEqual(ret['last']['basis'], 'probe after reset')

    def test_no_probe_before_reset(self):
        self.snap = self.stale()
        self.paused_state(reset_at=time.time() + 3600)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.state()['lead'], 'claude')
        self.assertEqual(self.transfers(), [])

    def test_no_probe_on_unknown_reset(self):
        self.snap = self.stale()
        self.paused_state(reset_at=None, window='quota failure')
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.transfers(), [])
        self.assertIn('reset is unknown: no probe', self.ret()['waiting'])

    def test_weekly_used_up_stale_reading_blocks_probe(self):
        self.snap = snapshot(codex=None, codex_wk=entry(0, age=99999, reset_in=86400))
        self.paused_state(reset_at=time.time() - 60)       # the 5h reset passed, the weekly one did not
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.state()['lead'], 'claude')

    def test_active_block_prevents_probe(self):
        self.snap = self.stale()
        self.paused_state(reset_at=time.time() - 60)
        st = self.state()
        st['blocks'] = {'codex': time.time() + 3600}
        o.save_state(st)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.transfers(), [])


class AckFailures(ReturnBase):
    def test_no_ack_keeps_healthy_lead_and_stops(self):
        self.update(**{'codex:transfer': [{'out': 'I would rather not.'}]})
        self.after('planner', snapshot(codex=3), snapshot())
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'claude')
        self.assertEqual(st['status'], 'done')
        self.assertEqual(len(self.transfers('codex')), 1)           # not retried at later checkpoints
        self.assertIn('without an exact `ACK: lead`', st['return']['stopped'])
        self.assertTrue(st['return']['last']['result'].startswith('failed'))

    def test_probe_exit_failure_keeps_lead(self):
        self.update(**{'codex:transfer': [{'code': 3, 'out': '', 'err': 'boom'}]})
        self.snap = snapshot(codex=None, codex_wk=None)
        self.paused_state(reset_at=time.time() - 60)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        st = self.state()
        self.assertEqual((st['lead'], st['status']), ('claude', 'done'))
        self.assertEqual(len(self.transfers('codex')), 1)
        self.assertIn('exit 3', st['return']['stopped'])

    def test_probe_quota_failure_gates_until_new_reset(self):
        self.update(**{'codex:transfer': [{'code': 1, 'out': '',
                                           'err': 'Claude AI usage limit reached|%d' % int(time.time() + 7200)}]})
        self.snap = snapshot(codex=None, codex_wk=None)
        self.paused_state(reset_at=time.time() - 60)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'claude')
        self.assertEqual(len(self.transfers('codex')), 1)
        self.assertGreater(st['return']['gate'], time.time() + 3600)
        self.assertIsNone(st['return']['stopped'])
        self.assertEqual(st['return']['window'], 'quota failure')


class RestartIdempotence(ReturnBase):
    def test_probe_not_repeated_after_crash(self):
        """A probe saved as pending (crash mid-call) is never sent again for the same reset."""
        self.snap = snapshot(codex=None, codex_wk=None)
        reset = time.time() - 60
        self.paused_state(reset_at=reset, probed=reset, probes=1,
                          last=dict(at=time.time() - 30, basis='probe after reset', result='pending', why='x'))
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.transfers(), [])
        self.assertIn('already probed once', self.ret()['waiting'])

    def test_failed_return_not_retried_on_resume(self):
        self.update(**{'codex:transfer': [{'out': 'no'}]}, **{'claude:executor:Build feature': [QUOTA]})
        self.snap = snapshot(codex=None, codex_wk=None)
        self.paused_state(reset_at=time.time() - 60)
        st = self.state()
        st['steps'][1]['owner'] = None
        o.save_state(st)
        self.coord().resume()
        self.assertEqual(len(self.transfers('codex')), 1)
        st = self.state()
        if st['status'] != 'done':                 # resume again (as a wake would): still no second probe
            self.update(**{'claude:executor:Build feature': [{}]})
            self.coord().resume()
        self.assertEqual(len(self.transfers('codex')), 1)
        self.assertEqual(self.state()['lead'], 'claude')

    def test_resume_twice_after_return_is_stable(self):
        self.snap = snapshot()
        self.paused_state(reset_at=time.time() - 60)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.coord().resume(), 0)          # done: no action
        self.assertEqual(len(self.transfers()), 1)
        self.assertEqual(self.state()['lead'], 'codex')

    def test_done_job_untouched(self):
        self.snap = snapshot()
        st = self.paused_state(reset_at=time.time() - 60)
        st['status'] = 'done'
        for s in st['steps']:
            s['state'] = 'done'
        o.save_state(st)
        self.assertEqual(self.coord().resume(), 0)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.state()['lead'], 'claude')

    def test_interrupted_and_blocked_not_auto_resumed(self):
        self.snap = snapshot()
        st = self.paused_state(reset_at=time.time() - 60)
        st['steps'][0].update(state='interrupted', owner='claude')
        o.save_state(st)
        self.assertEqual(self.coord().resume(), 2)
        self.assertEqual(self.calls(), [])
        st = self.state()
        st['steps'][0].update(state='blocked', blocked='which file?')
        st['steps'][1]['deps'] = [1]
        o.save_state(st)
        self.assertEqual(self.coord().resume(), 2)
        self.assertEqual(self.transfers(), [])      # nothing runnable: no return attempt
        self.assertEqual(self.state()['lead'], 'claude')

    def test_wake_style_resume_returns(self):
        """A --wake resume (paused, both down earlier) picks the return up at its first checkpoint."""
        self.snap = snapshot()
        st = self.paused_state(reset_at=time.time() - 60)
        st.update(wake=True, wake_armed=True)
        o.save_state(st)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.state()['lead'], 'codex')
        self.assertEqual(len(self.transfers('codex')), 1)


class OptOutAndSticky(ReturnBase):
    def test_no_return_flag(self):
        self.after('planner', snapshot(codex=3), snapshot())
        self.assertEqual(self.coord().start('ship it', lead='codex', no_return=True), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'claude')
        self.assertFalse(st['return']['enabled'])
        self.assertEqual(self.transfers(), [])
        out = []
        o.status(self.project, out=out.append, snap_fn=lambda: snapshot())
        self.assertIn('return: off (--no-return)', '\n'.join(out))

    def test_auto_is_sticky(self):
        self.after('planner', snapshot(codex=3), snapshot(claude=40))
        self.assertEqual(self.coord().start('ship it', lead='auto'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'claude')
        self.assertFalse(st['return']['enabled'])
        self.assertEqual(self.transfers(), [])

    def test_old_checkpoint_without_return(self):
        self.snap = snapshot()
        st = self.paused_state(reset_at=time.time() - 60)
        del st['return']
        o.save_state(st)
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.state()['lead'], 'claude')

    def test_cli_flag_parses(self):
        self.snap = snapshot()
        old = sys.stdout
        try:
            sys.stdout = open(os.devnull, 'w')
            with isolated_process(self.tmp.name, self.bin):
                rc = o.main(['run', 'x', '--lead', 'codex', '--no-return', '--dry-run', '--project', str(self.project)])
        finally:
            sys.stdout.close()
            sys.stdout = old
        self.assertEqual(rc, 0)


class HealthyLeadAndCriticalFallback(ReturnBase):
    def test_preferred_healthy_lead_stays(self):
        self.snap = snapshot(claude=3)
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        st = self.state()
        self.assertEqual(st['lead'], 'codex')
        self.assertFalse(st['return']['pending'])
        self.assertEqual(self.transfers(), [])

    def test_fallback_lead_healthy_still_returns(self):
        """The fallback lead is healthy: the preferred one still gets it back (saving the reserve)."""
        self.after('planner', snapshot(codex=3, claude=95), snapshot(claude=95))
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        self.assertEqual(self.state()['lead'], 'codex')

    def test_critical_fallback_after_return_preserved(self):
        rec, crit = snapshot(), snapshot(codex=1)
        # codex low at start -> claude leads; codex recovers after planning -> returns;
        # codex drops to 1% after its first executor call -> normal critical fallback to claude
        self.snaps = lambda: (crit if self.calls(agent='codex', role='executor') else
                              rec if self.calls(role='planner') else snapshot(codex=3))
        rc = self.coord().start('ship it', lead='codex')
        st = self.state()
        self.assertIn(rc, (0, 2), self.lines)
        self.assertEqual(st['return']['returns'], 1)
        self.assertEqual(st['lead'], 'claude')
        self.assertEqual(st['transfers'], 1)
        self.assertTrue(st['return']['pending'])
        self.assertEqual([c['agent'] for c in self.transfers()], ['codex', 'claude'])

    def test_both_down_persists_window_and_reset(self):
        self.snap = snapshot(codex=2, claude=0)
        rc = self.coord().start('ship it', lead='codex', wake=True)
        self.assertEqual(rc, 2)
        ret = self.ret()
        self.assertEqual(ret['window'], '5h')
        self.assertAlmostEqual(ret['reset_at'], self.snap['codex']['resets_at'], delta=1)
        self.assertEqual(self.calls(), [])

    def test_mid_run_both_down_persists(self):
        down = snapshot(codex=1, claude=1)
        self.after('executor', snapshot(), down)
        self.assertEqual(self.coord().start('ship it', lead='codex'), 2, self.lines)
        st = self.state()
        self.assertEqual(st['status'], 'paused')
        self.assertEqual(st['return']['window'], '5h')
        self.assertIsNotNone(st['return']['reset_at'])


class Display(ReturnBase):
    def test_dry_run_shows_return(self):
        self.snap = snapshot(codex=12)
        self.assertEqual(self.coord().start('ship it', lead='codex', dry=True), 0)
        text = '\n'.join(self.lines)
        self.assertIn('return: on · claude leads now; codex (preferred) is low: limiting 5h', text)
        self.assertEqual(self.calls(), [])
        self.lines.clear()
        self.assertEqual(self.coord().start('ship it', lead='auto', dry=True), 0)
        self.assertIn('return: off (--lead auto', '\n'.join(self.lines))

    def test_status_and_resume_dry_run(self):
        self.snap = snapshot(codex=None, codex_wk=None)
        self.paused_state(reset_at=time.time() - 60)
        out = []
        o.status(self.project, out=out.append, snap_fn=lambda: self.snap)
        text = '\n'.join(out)
        self.assertIn('return: pending: codex (preferred) gets the lead back from claude', text)
        self.assertIn('limiting: 5h', text)
        self.assertEqual(self.coord().resume(dry=True), 0)
        self.assertIn('would send one bounded read-only ACK probe to codex', '\n'.join(self.lines))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.ret()['probes'], 0)

    def test_return_decision_pure(self):
        now = time.time()
        H = {a: dict(agent=a, path='/x', status='ok', left=80.0, note='') for a in o.AGENTS}
        ret = o.new_return('codex')
        ret.update(pending=True, reset_at=now - 1)
        self.assertEqual(o.return_decision(ret, 'claude', H, snapshot(), now)[0], 'return')
        self.assertEqual(o.return_decision(ret, 'claude', H, {}, now)[0], 'probe')
        self.assertEqual(o.return_decision(dict(ret, reset_at=now + 60), 'claude', H, {}, now)[0], 'wait')
        self.assertEqual(o.return_decision(dict(ret, returns=o.MAX_RETURNS), 'claude', H, snapshot(), now)[0], 'off')
        self.assertEqual(o.return_decision(dict(ret, probes=o.MAX_PROBES), 'claude', H, {}, now)[0], 'off')
        self.assertEqual(o.return_decision(ret, 'codex', H, snapshot(), now)[0], 'off')
        self.assertEqual(o.return_decision(o.new_return('auto'), 'claude', H, snapshot(), now)[0], 'off')


class StrictAck(ReturnBase):
    GOOD = ['ACK: lead', 'ACK: lead.', 'ACK: lead. Taking over.', 'ACK: lead\nTaking over now.',
            '**ACK:** lead\nReady.', 'Thanks.\nACK: lead\nI have the plan.', 'ACK: lead\nACK: lead']
    BAD = ['', 'ACK', 'ACK:', 'ACK: lead declined', 'ACK: lead?', 'ACK: leader', 'ACK: lead, but no',
           'ACK: lead. Taking over later', 'ACK: none', 'ACK: lead\nACK: no', 'ACK: lead\nBLOCKED: busy',
           'ACK: lead\nI decline.', 'ACK: lead\nI cannot take this.', 'ACK: lead\nI do not accept.',
           'NACK: lead', 'lead accepted', 'sure, ACK: lead']

    def test_validator(self):
        for t in self.GOOD:
            self.assertTrue(o.ack_lead(t), t)
        for t in self.BAD:
            self.assertFalse(o.ack_lead(t), t)

    def test_transfer_prompt_asks_for_standalone_line(self):
        text = o.ROLE_TEXT['transfer']
        self.assertIn('on its own line', text)
        self.assertIn('separate line', text)

    def test_return_rejects_trailing_words(self):
        for out in ('ACK: lead declined', 'ACK: lead?'):
            with self.subTest(out=out):
                self.setUp()
                self.update(**{'codex:transfer': [{'out': out}]})
                self.after('planner', snapshot(codex=3), snapshot())
                self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
                st = self.state()
                self.assertEqual(st['lead'], 'claude')
                self.assertEqual(len(self.transfers('codex')), 1)
                self.assertIn('without an exact `ACK: lead`', st['return']['stopped'])

    def test_fallback_transfer_rejects_trailing_words(self):
        from test_orchestrate import snap
        for out in ('ACK: lead declined', 'ACK: lead\nBLOCKED: busy'):
            with self.subTest(out=out):
                self.setUp()
                self.update(transfer=[{'out': out}])
                c = self.coord()
                c.snap_fn = (lambda it=iter([snap()] * 3): (lambda: next(it, snap(codex=1))))()
                self.assertEqual(c.start('goal'), 2, self.lines)
                st = self.state()
                self.assertIn('acknowledge', st['pause_reason'])
                self.assertEqual((st['lead'], st['transfers']), ('codex', 0))

    def test_interrupted_return_not_retried_on_fresh_capacity(self):
        """A return saved as pending (crash mid-call) is never resent, even once usage is fresh."""
        self.snap = snapshot()
        self.paused_state(attempts=1, last=dict(at=time.time() - 30, basis='fresh usage',
                                                result='pending', why='x'))
        for _ in range(2):
            self.coord().resume()
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.state()['lead'], 'claude')
        self.assertIn('interrupted', self.ret()['waiting'])
        H = {a: dict(agent=a, path='/x', status='ok', left=80.0, note='') for a in o.AGENTS}
        ret = dict(o.new_return('codex'), last=dict(result='pending'))
        self.assertEqual(o.return_decision(ret, 'claude', H, snapshot(), time.time())[0], 'off')


if __name__ == '__main__':
    unittest.main()
