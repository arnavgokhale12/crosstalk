"""M2 recovery rehearsal, offline (docs/recovery-rehearsal.md). Fake `claude`/`codex` stand-ins from
test_orchestrate, private temp project + state dir per test, a fake wake clock. No real agent, network,
user setting or provider call.

Reused rather than duplicated (already covered elsewhere):
  test_orchestrate.Resume.test_interrupted_requires_explicit_continue   partial write -> --continue-interrupted
  test_orchestrate.Parallel.test_blocked_lets_independent_work_finish_then_resume_with_answer
  test_orchestrate.WakeOnRun.test_blocked_pause_never_arms / test_interrupted_pause_never_arms
  test_wake.Firing.test_changed_checkpoint_refused / test_cancel_marker_stops_wait / test_ctrl_c_cancels
This file adds the end-to-end recovery cases on a real coordinator checkpoint."""
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_orchestrate import Base, QUOTA, o, plan, snap  # noqa: E402
from crosstalk import wake as w  # noqa: E402

DEP_PLAN = plan(('Survey', 'small', 'read', []), ('Build', 'substantial', 'write', [1]))
ANSWER = {'out': 'SUMMARY: answer-@STEP@ uses port 8123\nNEXT: none'}
ONE_EDIT = {'out': 'SUMMARY: built\nVERIFIED: pass - 1 test passed\nNEXT: none', 'write': {'out.txt': 'one change\n'}}


def git(project, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'commit.gpgsign=false',
                           '-c', 'core.hooksPath=/dev/null', *args],
                          cwd=str(project), capture_output=True, text=True, timeout=30)


class Recovery(Base):
    def status_text(self):
        out = []
        o.status(self.project, out=out.append, snap_fn=lambda: self.snap)
        return '\n'.join(out)

    def assert_not_wake_eligible(self):
        with self.assertRaises(w.Refused):
            w.check_checkpoint(self.project)


class InterruptedWrites(Recovery):
    def setUp(self):
        super().setUp()
        self.has_git = git(self.project, 'init', '-q').returncode == 0
        if self.has_git:
            git(self.project, 'add', '-A')
            git(self.project, 'commit', '-q', '-m', 'baseline')

    def test_partial_write_pauses_keeps_change_no_replacement_writer(self):
        self.update(**{'claude:executor': [dict(QUOTA, write={'a.txt': 'hello\npartial'})]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        s2 = st['steps'][1]
        self.assertEqual((s2['state'], s2['fallbacks'], s2.get('force')), ('interrupted', 0, None))
        self.assertIn('not retrying blindly', st['pause_reason'])
        self.assertIn('origin unknown', st['pause_reason'])
        self.assertNotIn('claude changed', st['pause_reason'])
        self.assertEqual(len(self.calls(role='executor', step='Build feature')), 1)
        self.assertFalse(self.calls(agent='codex', role='executor', step='Build feature'))   # no replacement
        self.assertEqual((self.project / 'a.txt').read_text(), 'hello\npartial')            # kept as left
        if self.has_git:
            diff = git(self.project, 'diff', '--', 'a.txt').stdout
            self.assertEqual(diff.count('+partial'), 1)
        self.assertEqual(s2['touched']['paths'], ['a.txt'])
        self.assertIn('files changed: a.txt (origin unknown)', self.status_text())
        self.assert_not_wake_eligible()
        n = len(self.calls())
        self.assertEqual(self.coord().resume(), 2)                     # plain resume never continues it
        self.assertEqual(len(self.calls()), n)
        self.update(**{'claude:executor': [{}]})
        self.assertEqual(self.coord().resume(cont=True), 0, self.lines)
        last = self.calls(role='executor', step='Build feature')[-1]
        self.assertEqual(last['agent'], 'claude')
        self.assertIn('Handoff: step 2 files changed so far: a.txt (origin unknown)', last['text'])
        self.assertIn('Handoff: previous pause:', last['text'])
        self.assertIn('Handoff: step 2 last attempt stopped: claude hit a provider limit', last['text'])
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)          # finished work kept

    def test_unrelated_external_edit_pauses_without_retry_or_blame(self):
        bar = Path(os.environ['FAKE_BAR'])
        self.update(**{'claude:executor': [dict(QUOTA, barrier='ext')]})

        def user_edits_unrelated_file():                 # while the executor is running, not by it
            for _ in range(500):
                if list(bar.glob('ext.claude.*')):
                    (self.project / 'notes.md').write_text('my own notes')
                    (bar / 'ext.user.0').write_text('x')
                    return
                time.sleep(0.02)
        t = threading.Thread(target=user_edits_unrelated_file)
        t.start()
        self.assertEqual(self.coord().start('goal'), 2)
        t.join(15)
        st = self.state()
        s2 = st['steps'][1]
        self.assertEqual(s2['state'], 'interrupted')
        self.assertIn('origin unknown', st['pause_reason'])
        self.assertNotIn('falling back', ' '.join(st['decisions']))
        self.assertFalse(self.calls(agent='codex', role='executor', step='Build feature'))
        self.assertEqual(len(self.calls(role='executor', step='Build feature')), 1)
        self.assertEqual((self.project / 'notes.md').read_text(), 'my own notes')
        self.assertEqual((self.project / 'a.txt').read_text(), 'hello')
        self.assertEqual(s2['touched']['paths'], ['notes.md'])
        if self.has_git:
            self.assertEqual(git(self.project, 'status', '--porcelain').stdout.split(), ['??', 'notes.md'])
        self.assert_not_wake_eligible()

    def test_touched_evidence_is_bounded(self):
        many = {f'f{i:02d}.txt': 'x' for i in range(o.TOUCH_MAX + 10)}
        many['L' * 200 + '.txt'] = 'x'
        self.update(**{'claude:executor': [dict(QUOTA, write=many)]})
        self.assertEqual(self.coord().start('goal'), 2)
        t = self.state()['steps'][1]['touched']
        self.assertEqual(len(t['paths']), o.TOUCH_MAX)
        self.assertEqual(t['more'], 11)
        self.assertTrue(all(len(p) <= o.TOUCH_PATH_LEN for p in t['paths']))
        self.assertIn('+11 more (origin unknown)', self.status_text())


class PreWriteFallback(Recovery):
    """Doc steps 2-3: a limit before any write moves only that step, once; the finished read is kept."""

    def run_direction(self, lead):
        sec = o.other(lead)
        chk = f'{shlex.quote(sys.executable)} -c "import sys; sys.exit(0)"'
        self.update(planner=[{'out': DEP_PLAN}], researcher=[ANSWER],
                    **{f'{sec}:executor:Build': [QUOTA], f'{lead}:executor:Build': [ONE_EDIT]})
        self.assertEqual(self.coord().start('goal', lead=lead, check=chk), 0, self.lines)
        st = self.state()
        survey, build = st['steps']
        self.assertEqual(st['lead'], lead)
        self.assertEqual(len(self.calls(role='researcher', step='Survey')), 1)          # read not repeated
        self.assertEqual(survey['state'], 'done')
        self.assertIn('answer-Survey', survey['result'])
        ex = self.calls(role='executor', step='Build')
        self.assertEqual([c['agent'] for c in ex], [sec, lead])                        # exactly one replacement
        self.assertIn('answer-Survey uses port 8123', ex[1]['text'])                   # dependency answer kept
        self.assertEqual((build['owner'], build['fallbacks'], build['state']), (lead, 1, 'done'))
        self.assertTrue(any(f'{sec} hit a quota limit before changing files; falling back to {lead}' in d
                            for d in st['decisions']))
        self.assertIn(sec, st['blocks'])
        self.assertEqual((self.project / 'out.txt').read_text(), 'one change\n')       # one copy of the change
        v = build['verification']
        self.assertEqual((v['level'], v['check']['status'], v['check']['exit']), ('independent', 'pass', 0))
        self.assertEqual(st['transfers'], 0)

    def test_codex_lead_claude_limited_falls_back_to_codex(self):
        self.run_direction('codex')

    def test_claude_lead_codex_limited_falls_back_to_claude(self):
        self.run_direction('claude')


class BlockedBranch(Recovery):
    def test_answer_reaches_only_the_blocked_branch(self):
        self.update(planner=[{'out': plan(('Ask', 'small', 'read', []), ('Other', 'small', 'read', []),
                                          ('Use', 'small', 'write', [1]))}],
                    **{'researcher:Ask': [{'out': 'BLOCKED: which database?'},
                                          {'out': 'SUMMARY: chose-the-db\nNEXT: none'}]})
        self.assertEqual(self.coord().start('goal'), 2, self.lines)
        self.assertEqual([s['state'] for s in self.state()['steps']], ['blocked', 'done', 'pending'])
        self.assertFalse(self.calls(step='Use'))                                       # dependent waits
        self.assert_not_wake_eligible()
        self.assertEqual(self.coord().resume(answer='use sqlite'), 0, self.lines)
        got = {c['step'] for c in self.calls() if 'use sqlite' in c['text']}
        self.assertEqual(got, {'Ask'})
        self.assertIn('chose-the-db', self.calls(role='executor', step='Use')[0]['text'])
        self.assertFalse(any('User note' in c['text'] for c in self.calls()))
        self.assertEqual(len(self.calls(step='Other')), 1)
        self.assertEqual(self.state()['status'], 'done')


class Clock:
    def __init__(self):
        self.t, self.slept = time.time(), []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


class WakeOnRealCheckpoint(Recovery):
    """Doc step 5 end to end: both out -> one wake on the coordinator's own checkpoint."""

    def setUp(self):
        super().setUp()
        os.environ.pop(w.WAKE_ENV, None)
        self.out_snap = snap(codex=0, claude=1)
        self.snap = self.out_snap
        self.clock, self.fired, self.during = Clock(), [], None

    def tearDown(self):
        os.environ.pop(w.WAKE_ENV, None)
        super().tearDown()

    def fire(self, project):
        self.fired.append(len(self.calls()))
        self.snap = snap()                               # capacity is back at the reset
        os.environ[w.WAKE_ENV] = '1'                     # as default_fire does
        try:
            return self.coord().resume()
        finally:
            os.environ.pop(w.WAKE_ENV, None)

    def sleep(self, s):
        self.assertEqual(self.calls(), [], 'agent started before the wake target')
        self.clock.sleep(s)
        if self.during and len(self.clock.slept) == 1:
            self.during()

    def wake_fn(self, project, at):
        return w.arm(project, at=at, out=self.lines.append, clock=self.clock, snap_fn=lambda: self.snap,
                     sleep=self.sleep, fire=self.fire, tick=600)

    def start(self):
        c = o.Coordinator(self.project, out=self.lines.append, snap_fn=lambda: self.snap, which=self.which,
                          wake_fn=self.wake_fn)
        return c.start('goal', wake=True)

    def job(self):
        return json.loads(w.paths(self.project)['job'].read_text())

    def test_zero_calls_before_target_then_exactly_one_resume(self):
        self.start()
        self.assertEqual(self.fired, [0])                                   # nothing ran before firing
        self.assertGreaterEqual(self.clock.t, self.job()['target'])
        self.assertGreater(len(self.clock.slept), 1)
        j = self.job()
        self.assertEqual((j['status'], j['result_code']), ('finished', 0))
        self.assertEqual(self.state()['status'], 'done')
        self.assertEqual(len(self.calls(role='planner')), 1)
        with self.assertRaises(w.Refused):                                  # fires only once
            w.execute_job(self.project, out=self.lines.append, clock=self.clock, sleep=self.clock.sleep,
                          fire=self.fire)
        self.assertEqual(len(self.fired), 1)

    def test_manual_resume_changes_checkpoint_and_timer_refuses(self):
        self.during = lambda: self.assertEqual(self.coord().resume(), 2)    # still out: pauses again
        self.start()
        self.assertEqual(self.fired, [])
        self.assertEqual(self.calls(), [])
        j = self.job()
        self.assertEqual(j['status'], 'refused')
        self.assertIn('changed', j['note'])
        self.assertTrue(any('already armed once' in l for l in self.lines))  # manual resume did not re-arm

    def test_cancel_before_target_runs_nothing_and_keeps_checkpoint(self):
        self.during = lambda: w.cancel(self.project, out=self.lines.append, wait=0)
        self.start()
        self.assertEqual((self.fired, self.calls(), self.job()['status']), ([], [], 'cancelled'))
        st = self.state()
        self.assertEqual((st['status'], st['steps']), ('paused', []))


if __name__ == '__main__':
    unittest.main()
