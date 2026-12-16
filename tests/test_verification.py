"""M1 regressions: no false completion (structured VERIFIED, optional user --check) and provider
limit detection that ignores generic 429 / rate-limit text. Offline: fake CLIs from test_orchestrate,
a local check script, no real agent, network or user setting."""
import json
import shlex
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_orchestrate import Base, PLAN, o  # noqa: E402
from crosstalk import wake as wk  # noqa: E402

CHECK = r'''import json, os, sys, time
from pathlib import Path
mode = Path(os.environ['CHECK_MODE']).read_text().strip()
t0 = time.time()
print('SECRET-TOKEN-123 check output')          # must never reach the checkpoint or the log
if mode == 'sleep':
    time.sleep(30)
if mode == 'slow':
    time.sleep(0.4)
with open(os.environ['CHECK_LOG'], 'a') as fh:
    fh.write(json.dumps(dict(t0=t0, t1=time.time(), cwd=os.getcwd(), argv=sys.argv[1:])) + '\n')
sys.exit(0 if mode in ('pass', 'slow') else 1)
'''

FAIL_LEAD = {'out': 'SUMMARY: tweaked\nVERIFIED: fail - 2 tests failed\nNEXT: fix', 'write': {'a.txt': 'edited'}}
EPOCH = int(time.time()) + 3 * 3600


class VerifyOutcome(unittest.TestCase):
    def test_outcomes(self):
        cases = {'pass - 14 tests': 'pass', 'PASS': 'pass', 'passed: pytest -q, 0 failures': 'pass', 'ok': 'pass',
                 'fail - 2 tests failed': 'fail', 'Failed: lint': 'fail', 'unclear - no tests exist': 'unclear',
                 'tests pass': 'unclear', 'tests fail': 'unclear', 'pass, but 2 tests failed': 'unclear',
                 'pass (could not run integration tests)': 'unclear', 'skipped': 'unclear', '': 'missing',
                 'passing grade': 'unclear'}
        for text, want in cases.items():
            self.assertEqual(o.verify_outcome(text), want, text)

    def test_parse_check(self):
        c = o.parse_check('python3 -m pytest -q "a b"')
        self.assertEqual(c['argv'], ['python3', '-m', 'pytest', '-q', 'a b'])
        self.assertEqual((c['timeout'], c['source']), (o.CHECK_TIMEOUT, 'user --check'))
        for bad, t in (('', None), ('   ', None), ('pytest "unclosed', None), ('pytest', 0), ('pytest', -1),
                       ('pytest', float('inf')), ('pytest', float('nan')), ('pytest', 99999)):
            with self.assertRaises(o.Refused, msg=(bad, t)):
                o.parse_check(bad, t)


class ProviderLimit(unittest.TestCase):
    POSITIVE = [  # (exit code, stdout, stderr): wording as the CLIs print it
        (0, f'Claude AI usage limit reached|{EPOCH}', ''),
        (1, f'Claude AI usage limit reached|{EPOCH}', ''),
        (0, '5-hour limit reached ∙ resets 3pm', ''),
        (1, '', "You've hit your limit · resets 10:50pm (America/Chicago)"),
        (1, '', "ERROR: You've hit your usage limit. Upgrade to Pro (https://openai.com/chatgpt/pricing) "
                'or try again in 2 hours 3 minutes.'),
        (0, '', '■ You’ve hit your usage limit. Try again in 4 days 2 hours.'),
        (1, '', 'ERROR: exceeded retry limit, last status: 429 Too Many Requests'),
        (1, 'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"..."}}', ''),
        (1, '', 'ERROR: Quota exceeded. Check your plan and billing details.'),
    ]
    NEGATIVE = [
        (0, 'SUMMARY: retry on HTTP 429 rate limit added\nVERIFIED: pass - 429 test passes\nNEXT: none', ''),
        (0, 'SUMMARY: documented "usage limit reached" handling\nVERIFIED: pass', ''),
        (0, 'x' * 700 + '\nYou have hit your usage limit (quoting the docs)', ''),
        (1, 'FAILED tests/test_api.py::test_retry - assert 429 == 200\n'
            'E   requests.exceptions.HTTPError: 429 Client Error: Too Many Requests\n1 failed', 'tests failed'),
        (1, '', 'rate limit exceeded in test_rate_limit\nAssertionError: expected 429'),
        (1, "You've hit your usage limit\n" + '\n'.join(f'test line {i}' for i in range(20)), 'pytest exit 1'),
        (0, 'The API says: quota exceeded sometimes; we handle it.', ''),
    ]

    def test_positive(self):
        for code, out, err in self.POSITIVE:
            self.assertTrue(o.provider_limit(code, out, err), (code, out, err))

    def test_negative(self):
        for code, out, err in self.NEGATIVE:
            self.assertFalse(o.provider_limit(code, out, err), (code, out[:80], err))


class Check(Base):
    def setUp(self):
        super().setUp()
        t = Path(self.tmp.name)
        self.script, self.mode, self.clog = t / 'check.py', t / 'mode', t / 'check.jsonl'
        self.script.write_text(CHECK)
        self.mode.write_text('pass')
        self._old.update({k: None for k in ('CHECK_MODE', 'CHECK_LOG')})
        import os
        os.environ.update(CHECK_MODE=str(self.mode), CHECK_LOG=str(self.clog))
        self.cmd = f'{shlex.quote(sys.executable)} {shlex.quote(str(self.script))} --quick'

    def checks(self):
        return [json.loads(l) for l in self.clog.read_text().splitlines()] if self.clog.exists() else []

    def status_text(self):
        out = []
        o.status(self.project, out=out.append, snap_fn=lambda: self.snap)
        return '\n'.join(out)

    # --- structured VERIFIED (no --check) ---
    def test_lead_reported_failure_in_nonempty_verified_is_not_completion(self):
        self.update(**{'codex:executor': [FAIL_LEAD]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        s1 = st['steps'][0]
        self.assertEqual((s1['owner'], s1['state']), ('codex', 'unverified'))
        self.assertEqual(s1['verification']['reported'], 'fail')
        self.assertIn('verification fail', st['pause_reason'])
        self.assertEqual((self.project / 'a.txt').read_text(), 'edited')        # partial work kept
        self.assertFalse(self.calls(step='Build feature'))                     # dependent work blocked
        self.assertNotEqual(st['status'], 'done')

    def test_legacy_free_text_verified_is_unclear(self):
        self.update(**{'codex:executor': [{'out': 'SUMMARY: done\nVERIFIED: tests fail on CI'}]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        self.assertIn('verification unclear', st['pause_reason'])
        self.assertEqual(st['steps'][0]['state'], 'pending')      # nothing changed: safe to run again

    def test_missing_verified_with_changes_keeps_work_and_needs_choice(self):
        self.update(**{'codex:executor': [{'out': 'SUMMARY: did it', 'write': {'new.txt': 'x'}}, {}]})
        self.assertEqual(self.coord().start('goal'), 2)
        self.assertEqual(self.state()['steps'][0]['state'], 'unverified')
        self.assertEqual(self.coord().resume(), 2)                 # plain resume: no blind rerun
        self.assertIn('not verified', self.state()['pause_reason'])
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)
        self.assertEqual(self.coord().resume(cont=True), 0, self.lines)
        again = self.calls(role='executor', step='Tweak docs')
        self.assertEqual(len(again), 2)
        self.assertTrue(again[1]['interrupted_note'])

    def test_rework_reporting_failure_is_not_completion(self):
        self.update(reviewer=[{'out': 'VERDICT: fail\nNOTES: missing test'}],
                    **{'claude:executor': [{}, {'out': 'SUMMARY: tried\nVERIFIED: fail - new test fails'}]})
        self.assertEqual(self.coord().start('goal'), 2)
        s2 = self.state()['steps'][1]
        self.assertEqual(s2['state'], 'rework')
        self.assertEqual(s2['verification']['reported'], 'fail')
        self.assertEqual(len(self.calls(role='reviewer')), 1)       # never reviewed as if complete

    def test_status_says_agent_reported_only(self):
        self.coord().start('goal')
        text = self.status_text()
        self.assertIn('check:  none', text)
        self.assertIn('verification: agent-reported only: pass', text)

    # --- --check ---
    def test_check_runs_after_each_write_and_is_independent_evidence(self):
        self.assertEqual(self.coord().start('goal', check=self.cmd), 0, self.lines)
        runs = self.checks()
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]['cwd'], str(self.project.resolve()))
        self.assertEqual(runs[0]['argv'], ['--quick'])
        st = self.state()
        for s in st['steps']:
            self.assertEqual(s['verification']['level'], 'independent')
            self.assertEqual((s['verification']['check']['status'], s['verification']['check']['exit']), ('pass', 0))
        self.assertLess(self.calls(role='executor', step='Build feature')[0]['t0'], runs[1]['t0'])
        self.assertLess(runs[1]['t1'], self.calls(role='reviewer')[0]['t0'])    # check before review
        text = self.status_text()
        self.assertIn('independent check pass, exit 0', text)
        raw = (o.run_dir(self.project) / 'state.json').read_text() + '\n'.join(self.lines)
        self.assertNotIn('SECRET-TOKEN-123', raw)                   # check output is never recorded
        self.assertIn('After your reply, crosstalk runs the check', self.calls(role='executor')[0]['text'])

    def test_failed_check_blocks_then_resume_rechecks_without_redoing_edits(self):
        self.mode.write_text('fail')
        self.assertEqual(self.coord().start('goal', check=self.cmd), 2)
        st = self.state()
        self.assertEqual(st['steps'][0]['state'], 'unverified')
        self.assertIn('required check failed (exit 1)', st['pause_reason'])
        self.assertFalse(self.calls(step='Build feature'))
        with self.assertRaises(wk.Refused):                        # wake never resumes this
            wk.check_checkpoint(self.project)
        self.assertEqual(self.coord().resume(), 2)                 # still failing: blocked again
        self.assertEqual(len(self.checks()), 2)                    # one check per start/resume
        self.mode.write_text('pass')                               # the user corrects the cause
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)   # edits not repeated
        self.assertEqual(len(self.checks()), 4)                    # recheck step 1, then step 2
        self.assertEqual(self.state()['status'], 'done')

    def test_check_timeout_kills_and_blocks(self):
        self.mode.write_text('sleep')
        t = time.time()
        self.assertEqual(self.coord().start('goal', check=self.cmd, check_timeout=0.5), 2)
        self.assertLess(time.time() - t, 15)
        st = self.state()
        self.assertIn('timed out', st['pause_reason'])
        self.assertEqual(st['steps'][0]['verification']['check']['status'], 'timeout')

    def test_missing_check_command_blocks(self):
        self.assertEqual(self.coord().start('goal', check='definitely-not-a-command-xyz --x'), 2)
        self.assertIn('could not start', self.state()['pause_reason'])
        self.assertEqual(self.state()['steps'][0]['state'], 'unverified')

    def test_no_shell_interpretation(self):
        self.assertEqual(self.coord().start('goal', check=f'{self.cmd} ";" touch pwned'), 0, self.lines)
        self.assertEqual(self.checks()[0]['argv'], ['--quick', ';', 'touch', 'pwned'])
        self.assertFalse((self.project / 'pwned').exists())

    def test_dry_run_never_runs_check(self):
        self.assertEqual(self.coord().start('goal', dry=True, check=self.cmd), 0)
        self.assertEqual(self.checks(), [])
        self.assertTrue(any('would run your check (not now)' in l for l in self.lines))
        self.assertEqual(self.calls(), [])

    def test_no_write_overlaps_the_check(self):
        self.mode.write_text('slow')
        plan = json.dumps({'steps': [{'title': 'A', 'size': 'small', 'deps': []},
                                     {'title': 'B', 'size': 'substantial', 'deps': []},
                                     {'title': 'R', 'size': 'small', 'kind': 'read', 'deps': []}]})
        self.update(planner=[{'out': plan}])
        self.assertEqual(self.coord().start('goal', check=self.cmd), 0, self.lines)
        writes = self.calls(role='executor')
        self.assertEqual(len(self.checks()), 2)
        for c in self.checks():
            for w in writes:
                self.assertTrue(w['t1'] <= c['t0'] or w['t0'] >= c['t1'], (w['step'], c))

    def test_resume_check_verifies_kept_changes_without_rerunning_agent(self):
        self.update(**{'codex:executor': [FAIL_LEAD]})
        self.assertEqual(self.coord().start('goal'), 2)
        self.assertEqual(self.coord().resume(check=self.cmd), 0, self.lines)
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)
        v = self.state()['steps'][0]['verification']
        self.assertEqual((v['level'], v['reported']), ('independent', 'fail'))

    def test_cli_check_timeout_requires_check(self):
        self.assertEqual(o.main(['run', 'goal', '--dry-run', '--check-timeout', '5', '--project', str(self.project)]), 1)

    def test_wake_refuses_unapproved_check(self):
        self.update(executor=[{'code': 1, 'err': "ERROR: You've hit your usage limit."}])
        self.assertEqual(self.coord().start('goal'), 2)
        wk.check_checkpoint(self.project)                          # capacity pause: eligible
        st = self.state()
        st['check'] = {'argv': ['rm', '-rf', '.'], 'timeout': 5}    # not set with --check
        o.save_state(st)
        with self.assertRaises(wk.Refused):
            wk.check_checkpoint(self.project)


class LimitsInRun(Base):
    def test_exit_zero_claude_limit_falls_back_before_writes(self):
        self.update(**{'claude:executor': [{'code': 0, 'out': f'Claude AI usage limit reached|{EPOCH}'}]})
        self.assertEqual(self.coord().start('goal'), 0, self.lines)
        st = self.state()
        self.assertEqual((st['steps'][1]['owner'], st['steps'][1]['fallbacks']), ('codex', 1))
        self.assertEqual(st['blocks']['claude'], EPOCH)

    def test_limit_after_partial_change_pauses_once_neutrally(self):
        self.update(**{'claude:executor': [{'code': 0, 'out': '5-hour limit reached ∙ resets 3pm',
                                            'write': {'half.txt': 'partial'}}]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        self.assertEqual(st['steps'][1]['state'], 'interrupted')
        self.assertIn('origin unknown', st['pause_reason'])
        self.assertNotIn('after changing files', st['pause_reason'])
        self.assertEqual(len(self.calls(role='executor', step='Build feature')), 1)
        self.assertTrue((self.project / 'half.txt').exists())

    def test_failing_test_429_is_not_a_provider_limit(self):
        self.update(**{'claude:executor': [{'code': 1, 'out': 'FAILED test_api.py::test_retry - assert 429 == 200\n'
                                                           'E   HTTPError: 429 Too Many Requests (rate limit)'}]})
        self.assertEqual(self.coord().start('goal'), 2)
        st = self.state()
        self.assertIn('exit 1', st['pause_reason'])
        self.assertNotIn('claude', st['blocks'])
        self.assertFalse(self.calls(agent='codex', role='executor', step='Build feature'))   # no fallback

    def test_unknown_origin_edit_on_error_described_neutrally(self):
        self.update(**{'claude:executor': [{'code': 3, 'err': 'crash', 'write': {'other.txt': 'who?'}}]})
        self.assertEqual(self.coord().start('goal'), 2)
        reason = self.state()['pause_reason']
        self.assertIn('project files changed during step 2/2 "Build feature" (origin unknown)', reason)


if __name__ == '__main__':
    unittest.main()
