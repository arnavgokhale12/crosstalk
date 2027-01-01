"""Regression: a clean `VERIFIED: unclear` (e.g. the agent's python3/git were denied) with a user --check
runs that check exactly once on the current files before pausing, never replays the write, and proceeds on
pass. Plus the explicit CROSSTALK_CLAUDE_SKIP_PERMISSIONS=1 opt-in for Claude executor jobs only.
Offline: fake CLIs and a local check script; no real agent, network or user setting."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_orchestrate import Base, o  # noqa: E402
from test_verification import Check  # noqa: E402
from crosstalk import wake as wk  # noqa: E402

DENIED = {'out': 'SUMMARY: edited\nVERIFIED: unclear - python3 and git were denied, could not run tests\nNEXT: none',
          'write': {'a.txt': 'edited'}}
DENIED_PASS = {'out': 'SUMMARY: edited\nVERIFIED: pass - edits made; python3 permission denied\nNEXT: none',
               'write': {'b.txt': 'new'}}


class _Fixture(Check):
    """The check fixture from test_verification without inheriting (and re-running) its tests."""


for _n in [n for n in vars(Check) if n.startswith('test_')]:
    setattr(_Fixture, _n, None)


class UnclearRunsCheck(_Fixture):
    def test_denied_outcomes_are_unclear(self):
        for text in ('pass - python3 denied', 'pass - git not permitted', 'ok, but permission denied for pytest',
                     'unclear - commands not allowed'):
            self.assertEqual(o.verify_outcome(text), 'unclear', text)
        self.assertEqual(o.verify_outcome('pass - 12 tests, 0 failures'), 'pass')

    def test_lead_unclear_with_changes_checks_once_and_proceeds(self):
        self.update(**{'codex:executor': [DENIED]})
        self.assertEqual(self.coord().start('goal', check=self.cmd), 0, self.lines)
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)      # write not replayed
        self.assertEqual(len(self.checks()), 2)                                      # step 1 once, step 2 once
        s1 = self.state()['steps'][0]
        self.assertEqual(s1['state'], 'done')
        self.assertEqual((s1['verification']['level'], s1['verification']['reported']), ('independent', 'unclear'))
        self.assertNotIn('auto_check', s1)
        self.assertEqual((self.project / 'a.txt').read_text(), 'edited')

    def test_delegated_claude_denied_validation_checks_then_review(self):
        self.update(**{'claude:executor': [DENIED_PASS]})
        self.assertEqual(self.coord().start('goal', check=self.cmd), 0, self.lines)
        self.assertEqual(len(self.calls(agent='claude', role='executor')), 1)
        self.assertEqual(len(self.calls(role='reviewer')), 1)                        # still reviewed by the lead
        s2 = self.state()['steps'][1]
        self.assertEqual((s2['state'], s2['verification']['level']), ('done', 'independent'))
        self.assertEqual(s2['verification']['reported'], 'unclear')

    def test_pass_with_a_check_not_run_lets_the_users_check_decide(self):
        said = 'pass - ran test_a.py (61 tests); all passed. The full test suite was not run.'
        self.assertEqual(o.verify_outcome(said), 'unclear')
        self.update(**{'codex:executor': [dict(DENIED, out=f'SUMMARY: edited\nVERIFIED: {said}\nNEXT: none')]})
        self.assertEqual(self.coord().start('goal', check=self.cmd), 0, self.lines)
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)      # write not replayed
        s1 = self.state()['steps'][0]
        self.assertEqual((s1['state'], s1['verification']['level'], s1['verification']['reported']),
                         ('done', 'independent', 'unclear'))

    def test_pass_that_mentions_a_failure_still_pauses_without_a_check(self):
        self.update(**{'codex:executor': [dict(DENIED, out='SUMMARY: edited\nVERIFIED: pass - 61 passed, 2 failed, '
                                                           'full suite not run\nNEXT: none')]})
        self.assertNotEqual(self.coord().start('goal', check=self.cmd), 0)
        self.assertEqual(self.checks(), [])
        st = self.state()
        self.assertEqual((st['status'], st['steps'][0]['state']), ('paused', 'unverified'))

    def test_unclear_without_changes_checks_current_files_no_replay(self):
        self.update(**{'codex:executor': [{'out': 'SUMMARY: already fine\nVERIFIED: unclear - git denied'}]})
        self.assertEqual(self.coord().start('goal', check=self.cmd), 0, self.lines)
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)
        self.assertEqual(self.state()['status'], 'done')

    def test_unclear_check_fail_pauses_after_exactly_one_check(self):
        self.mode.write_text('fail')
        self.update(**{'codex:executor': [DENIED]})
        self.assertEqual(self.coord().start('goal', check=self.cmd), 2)
        st = self.state()
        s1 = st['steps'][0]
        self.assertEqual(len(self.checks()), 1)
        self.assertEqual(len(self.calls(role='executor')), 1)
        self.assertEqual(s1['state'], 'unverified')
        self.assertIn('required check failed (exit 1)', st['pause_reason'])
        self.assertFalse(self.calls(step='Build feature'))
        with self.assertRaises(wk.Refused):                         # wake never resumes it unattended
            wk.check_checkpoint(self.project)
        self.mode.write_text('pass')
        self.assertEqual(self.coord().resume(), 0, self.lines)     # user resume: recheck, no rewrite
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)

    def test_resumed_run_with_saved_check_runs_it_on_unclear(self):
        # a later `resume` (as wake runs it: no --check argument) uses the check saved in the checkpoint
        self.update(**{'codex:executor': [{'out': 'SUMMARY: x\nBLOCKED: which file?'}, DENIED]})
        self.assertEqual(self.coord().start('goal', check=self.cmd), 2)
        self.assertEqual(self.checks(), [])
        self.assertEqual(self.coord().resume(answer='a.txt'), 0, self.lines)
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 2)    # blocked try + one write
        self.assertEqual(len(self.checks()), 2)                                      # step 1 once, step 2 once
        self.assertEqual(self.state()['steps'][0]['verification']['level'], 'independent')

    def test_unclear_without_check_still_pauses(self):
        self.update(**{'codex:executor': [DENIED]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        self.assertEqual(st['steps'][0]['state'], 'unverified')
        self.assertIn('verification unclear', st['pause_reason'])
        self.assertEqual(self.checks(), [])

    def test_fail_blocked_missing_and_partial_do_not_auto_check(self):
        cases = [
            ({'out': 'SUMMARY: x\nVERIFIED: fail - 2 tests failed', 'write': {'a.txt': 'e'}}, 'unverified'),
            ({'out': 'SUMMARY: x\nBLOCKED: need a decision', 'write': {'a.txt': 'e'}}, 'interrupted'),
            ({'out': 'SUMMARY: x\nBLOCKED: need a decision'}, 'blocked'),
            ({'out': 'SUMMARY: x', 'write': {'a.txt': 'e'}}, 'unverified'),               # missing VERIFIED
            ({'out': 'no report at all', 'write': {'a.txt': 'e'}}, 'interrupted'),       # unknown partial write
            ({'code': 3, 'err': 'crash', 'write': {'a.txt': 'e'}}, 'interrupted'),
        ]
        for reply, state in cases:
            with self.subTest(reply=reply):
                self.tearDown()
                self.setUp()
                self.update(**{'codex:executor': [reply]})
                self.assertEqual(self.coord().start('goal', check=self.cmd), 2)
                self.assertEqual(self.state()['steps'][0]['state'], state)
                self.assertEqual(self.checks(), [])
                self.assertEqual(len(self.calls(role='executor')), 1)


class SkipPermissions(Base):
    def setUp(self):
        super().setUp()
        self._old[o.SKIP_PERMISSIONS_ENV] = os.environ.pop(o.SKIP_PERMISSIONS_ENV, None)

    def test_opt_in_value_is_exact_and_not_nested(self):
        E, D = o.SKIP_PERMISSIONS_ENV, o.DEPTH_ENV
        for env in ({}, {E: ''}, {E: '0'}, {E: 'true'}, {E: 'yes'}, {E: ' 1'}, {E: '1'}, {E: '1', D: '1'}):
            self.assertFalse(o.claude_skip_permissions(env), env)                  # no project: never
            self.assertFalse(o.claude_skip_permissions(env, project=self.project), env)   # untrusted: never
        from unittest import mock
        with mock.patch('crosstalk.permissions.trusted_project', lambda p: True):
            self.assertTrue(o.claude_skip_permissions({}, project=self.project))
            self.assertTrue(o.claude_skip_permissions({E: '1'}, project=self.project))
            for env in ({E: '0'}, {D: '1'}):
                self.assertFalse(o.claude_skip_permissions(env, project=self.project), env)

    def test_build_argv_flags(self):
        a = o.build_argv('claude', 'claude', 'executor', '/p', skip_permissions=True)
        self.assertIn('--dangerously-skip-permissions', a)
        self.assertNotIn('--permission-mode', a)                     # never both
        for role in ('planner', 'researcher', 'reviewer', 'transfer'):
            a = o.build_argv('claude', 'claude', role, '/p', skip_permissions=True)
            self.assertNotIn('--dangerously-skip-permissions', a)
            self.assertEqual(a[a.index('--permission-mode') + 1], 'plan')
        a = o.build_argv('claude', 'claude', 'executor', '/p')
        self.assertEqual(a[a.index('--permission-mode') + 1], 'acceptEdits')
        self.assertNotIn('--dangerously-skip-permissions', a)
        c = o.build_argv('codex', 'codex', 'executor', '/p', 'o', skip_permissions=True)
        self.assertFalse(any('dangerous' in x or 'bypass' in x for x in c))

    def test_child_env_never_passes_opt_in(self):
        os.environ[o.SKIP_PERMISSIONS_ENV] = '1'
        env = o.child_env()
        self.assertNotIn(o.SKIP_PERMISSIONS_ENV, env)
        self.assertEqual(env[o.DEPTH_ENV], '1')

    def dangerous(self, c):
        return '--dangerously-skip-permissions' in c['argv']

    def trusted(self):
        from unittest import mock
        m = mock.patch('crosstalk.permissions.trusted_project', lambda p: True)
        m.start()
        self.addCleanup(m.stop)

    def test_run_with_opt_in_only_claude_executor(self):
        self.trusted()
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        ex = self.calls(agent='claude', role='executor')
        self.assertTrue(ex and all(self.dangerous(c) and '--permission-mode' not in c['argv'] for c in ex))
        others = [c for c in self.calls() if not (c['agent'] == 'claude' and c['role'] == 'executor')]
        self.assertTrue(others and not any(self.dangerous(c) for c in others))
        self.assertNotIn(o.SKIP_PERMISSIONS_ENV + '"', (o.run_dir(self.project) / 'state.json').read_text()
                         .replace(o.SKIP_PERMISSIONS_ENV + '=1', ''))

    def test_claude_lead_read_and_review_never_skip(self):
        self.trusted()
        import json
        plan = json.dumps({'steps': [{'title': 'Look', 'size': 'small', 'kind': 'read', 'deps': []},
                                     {'title': 'Edit', 'size': 'small', 'deps': [1]}]})
        self.update(planner=[{'out': plan}])
        self.assertEqual(self.coord().start('goal', lead='claude', direct=True), 0, self.lines)
        for c in self.calls(agent='claude'):
            self.assertEqual(self.dangerous(c), c['role'] == 'executor', (c['role'], c['argv']))
        self.assertTrue(self.calls(agent='claude', role='researcher'))

    def test_default_never_skips(self):
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        self.assertFalse(any(self.dangerous(c) for c in self.calls()))


if __name__ == '__main__':
    unittest.main()
