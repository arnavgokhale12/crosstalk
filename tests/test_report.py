"""Offline tests for `crosstalk report`: read-only, metadata only, unknown stays unknown.
No agent, network or user setting is touched; state lives in a temporary CROSSTALK_STATE_DIR."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from crosstalk import orchestrate as o, report as rp  # noqa: E402

SECRET = 'SECRET-PROMPT-/Users/someone/private/tokens.txt'


def full_state(project):
    """A realistic checkpoint as orchestrate writes it, with private free text in every text field."""
    st = dict(version=2, project=str(project), goal=f'goal {SECRET}', preferred='auto', direct=False,
              parallel=True, lead='claude', owner=None, running={}, status='paused',
              pause_reason=f'step 3/3 "{SECRET}": required check failed (exit 1); not marked complete',
              next=f'step 3: {SECRET}', decisions=[f'10:00 plan {SECRET}', '10:05 lead transferred codex -> claude'],
              transfers=1, blocks={'codex': 0}, created_at=1000.0, updated_at=1000.0 + 843,
              wake=False, wake_armed=False,
              check=dict(argv=['python3', '-m', 'pytest', SECRET], source='user --check', timeout=600))
    s1 = o.new_step(1, f'read {SECRET}', 'small', kind='read', deps=[])
    s1.update(state='done', owner='codex', attempts=1, summary=SECRET, result=SECRET)
    s2 = o.new_step(2, f'write {SECRET}', deps=[1])
    s2.update(state='done', owner='claude', attempts=2, fallbacks=1, summary=SECRET, verified=f'pass {SECRET}',
              touched=dict(paths=[f'src/{SECRET}.py', 'b.py'], more=0, unknown=False),
              verification=dict(reported='pass', level='independent',
                                check=dict(status='pass', exit=0, secs=1.25, at=1500.0, files_changed=False)))
    s3 = o.new_step(3, f'write {SECRET}', deps=[2])
    s3.update(state='unverified', owner='claude', attempts=1, reworks=1, verified=f'pass {SECRET}',
              touched=dict(paths=['c.py'], more=0, unknown=False),
              verification=dict(reported='pass', level='agent-reported',
                                check=dict(status='fail', exit=1, secs=3.0, at=1800.0, files_changed=False)))
    st['steps'] = [s1, s2, s3]
    return st


CLAIM_WORDS = re.compile(r'(?i)sav(?:e|ed|es|ing|ings)\b|cost|token|cheaper|faster|\$')
NOT_RECORDED_LINE = 'not recorded: provider tokens, cost, per-call durations, savings vs a single CLI'


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


class Base(unittest.TestCase):
    def assert_no_savings_claims(self, r, txt):
        """The report may only *disclaim* savings, cost and tokens, never quantify them.
        Text: the single fixed `not recorded:` line is the only place those words appear, and it holds no
        number. JSON: no field carries such a metric; the words appear only in the `not_recorded` list."""
        lines = txt.splitlines()
        self.assertEqual([ln for ln in lines if ln.startswith('not recorded:')], [NOT_RECORDED_LINE])
        for ln in lines:
            if ln != NOT_RECORDED_LINE:
                self.assertIsNone(CLAIM_WORDS.search(ln), ln)
        self.assertFalse(re.search(r'\d', NOT_RECORDED_LINE))
        self.assertEqual(r['not_recorded'], list(rp.NOT_RECORDED))
        for k in _keys(r):
            self.assertIsNone(CLAIM_WORDS.search(k), k)
        rest = json.dumps({k: v for k, v in r.items() if k != 'not_recorded'})
        self.assertIsNone(CLAIM_WORDS.search(rest), rest)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.project = base / 'proj'
        self.project.mkdir()
        self.env = mock.patch.dict(os.environ, {'CROSSTALK_STATE_DIR': str(base / 'state')})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def write(self, st=None, raw=None):
        d = o.run_dir(self.project)
        d.mkdir(parents=True, exist_ok=True)
        (d / 'state.json').write_text(raw if raw is not None else json.dumps(st))
        return d

    def run_report(self, *args):
        lines = []
        rc = rp.main(['--project', str(self.project), *args], out=lines.append)
        return rc, '\n'.join(lines)


class TestReport(Base):
    def test_text_and_json_exact_counts(self):
        self.write(full_state(self.project))
        rc, out = self.run_report('--json')
        self.assertEqual(rc, 0)
        r = json.loads(out)
        self.assertEqual(r['outcome'], 'paused')
        self.assertEqual(r['lead'], 'claude')
        self.assertEqual(r['owner'], 'none')
        self.assertEqual(r['transfers_acknowledged'], 1)
        self.assertEqual(r['quota_blocked_agents'], ['codex'])
        self.assertEqual(r['steps_total'], 3)
        self.assertEqual(r['steps_by_state'], {'done': 2, 'unverified': 1})
        self.assertEqual(r['steps_by_kind'], {'read': 1, 'write': 2})
        self.assertEqual(r['attempts_total'], 4)
        self.assertEqual(r['quota_fallbacks_total'], 1)
        self.assertEqual(r['reworks_total'], 1)
        self.assertEqual(r['files_changed_total'], 3)
        self.assertEqual(r['elapsed_secs'], 843.0)
        v = r['verification']
        self.assertEqual((v['write_steps'], v['independent_pass'], v['check_failed'],
                          v['claim_contradicted_by_check']), (2, 1, 1, 1))
        self.assertIn('step 3 is not verified', r['blocker'])
        self.assertIn('crosstalk resume', r['next_safe_action'])
        self.assertIn('provider tokens', r['not_recorded'])
        self.assertEqual(r['user_check'], 'set')
        self.assertIsNone(r['steps'][0]['verification'])     # read steps carry no claim
        rc, txt = self.run_report()
        self.assertEqual(rc, 0)
        for want in ('outcome: paused', 'transfers: 1 acknowledged', 'elapsed: 14m 03s',
                     'independent check pass 1', 'claimed pass but check failed 1', 'attempts 4',
                     'not recorded: provider tokens'):
            self.assertIn(want, txt)

    def test_no_private_text_leaks(self):
        self.write(full_state(self.project))
        for args in ((), ('--json',)):
            rc, out = self.run_report(*args)
            self.assertEqual(rc, 0)
            for bad in ('SECRET', '/Users/', 'pytest', 'tokens.txt', str(self.project), 'state.json'):
                self.assertNotIn(bad, out, (args, bad))

    def test_unknowns_stay_unknown(self):
        st = full_state(self.project)
        for k in ('created_at', 'transfers', 'blocks'):
            st.pop(k)
        del st['steps'][1]['attempts']
        st['steps'][2]['touched'] = dict(paths=['x'] * 20, more=4, unknown=False)
        self.write(st)
        r = json.loads(self.run_report('--json')[1])
        self.assertIsNone(r['elapsed_secs'])
        self.assertIsNone(r['transfers_acknowledged'])
        self.assertIsNone(r['quota_blocked_agents'])
        self.assertIsNone(r['attempts_total'])               # no partial sum presented as total
        self.assertIsNone(r['files_changed_total'])
        self.assertEqual(r['files_changed_at_least'], 22)
        txt = self.run_report()[1]
        self.assertIn('elapsed: unknown, not recorded', txt)
        self.assertIn('attempts unknown', txt)
        self.assertIn('at least 22 (exact count unknown)', txt)
        self.assert_no_savings_claims(r, txt)

    def files_report(self, st):
        self.write(st)
        rc, out = self.run_report('--json')
        self.assertEqual(rc, 0)
        rc2, txt = self.run_report()
        self.assertEqual(rc2, 0)
        for bad in ('SECRET', '/Users/', 'c.py', 'b.py', str(self.project)):
            self.assertNotIn(bad, out + txt, bad)
        r = json.loads(out)
        self.assert_no_savings_claims(r, txt)
        return r, txt

    def test_files_mixed_known_overflow_missing(self):
        """Exact, overflow (lower bound), explicit zero and missing evidence in one run, plus a read step."""
        st = full_state(self.project)
        s4 = o.new_step(4, f'write {SECRET}', deps=[3])
        s4.update(state='done', owner='codex', attempts=1, touched=dict(paths=['d.py'] * 20, more=5, unknown=False))
        s5 = o.new_step(5, f'write {SECRET}', deps=[4])
        s5.update(state='done', owner='codex', attempts=1, touched=dict(paths=[], more=0, unknown=False))
        s6 = o.new_step(6, f'write {SECRET}', deps=[5])
        s6.update(state='done', owner='codex', attempts=1)                       # no touched record
        st['steps'] += [s4, s5, s6]
        r, txt = self.files_report(st)
        self.assertIsNone(r['files_changed_total'])
        self.assertEqual(r['files_changed_at_least'], 2 + 1 + 20 + 0)
        self.assertEqual(r['files_changed_evidence'], {'recorded': 3, 'missing': 2, 'read_steps_excluded': 1})
        self.assertEqual([s['files_changed'] for s in r['steps']], [None, 2, 1, None, 0, None])
        self.assertEqual([s['files_changed_at_least'] for s in r['steps']], [None, 2, 1, 20, 0, None])
        self.assertEqual([s['files_changed_known'] for s in r['steps']], [None, True, True, False, True, False])
        self.assertIn('files changed at least 23 (exact count unknown) (no file evidence for 2 of 5 write steps)',
                      txt)
        for want in ('files 2', 'files 1', 'files >= 20', 'files 0', 'files unknown'):
            self.assertIn(want, txt)
        self.assertEqual(txt.count('files unknown'), 1)
        self.assertNotIn('files changed 23', txt)

    def test_files_legacy_checkpoint_is_unknown(self):
        """An earlier checkpoint without any `touched` field must not report 0 files changed."""
        st = full_state(self.project)
        for s in st['steps']:
            s.pop('touched', None)
        r, txt = self.files_report(st)
        self.assertIsNone(r['files_changed_total'])
        self.assertEqual(r['files_changed_at_least'], 0)
        self.assertEqual(r['files_changed_evidence'], {'recorded': 0, 'missing': 2, 'read_steps_excluded': 1})
        self.assertEqual([s['files_changed_known'] for s in r['steps']], [None, False, False])
        self.assertEqual([s['files_changed'] for s in r['steps']], [None, None, None])
        self.assertIn('files changed unknown (no file evidence for 2 of 2 write steps)', txt)
        self.assertNotIn('files changed 0', txt)
        self.assertNotIn('at least 0', txt)
        self.assertEqual(txt.count('files unknown'), 2)
        self.assertNotIn('files 0', txt)

    def test_files_partial_evidence_is_lower_bound(self):
        st = full_state(self.project)
        st['steps'][2].pop('touched')                         # step 2 recorded 2 paths, step 3 nothing
        r, txt = self.files_report(st)
        self.assertIsNone(r['files_changed_total'])
        self.assertEqual(r['files_changed_at_least'], 2)
        self.assertEqual(r['files_changed_evidence'], {'recorded': 1, 'missing': 1, 'read_steps_excluded': 1})
        self.assertEqual([s['files_changed_known'] for s in r['steps']], [None, True, False])
        self.assertIn('files changed at least 2 (exact count unknown) (no file evidence for 1 of 2 write steps)',
                      txt)
        self.assertNotIn('files changed 2', txt)
        self.assertIn('files 2', txt)
        self.assertIn('files unknown', txt)

    def test_files_known_zero_only_from_explicit_empty(self):
        st = full_state(self.project)
        for s in st['steps'][1:]:
            s['touched'] = dict(paths=[], more=0, unknown=False)
        r, txt = self.files_report(st)
        self.assertEqual(r['files_changed_total'], 0)
        self.assertEqual(r['files_changed_evidence'], {'recorded': 2, 'missing': 0, 'read_steps_excluded': 1})
        self.assertIn('files changed 0', txt)
        self.assertNotIn('unknown (no file evidence', txt)
        self.assertNotIn('files unknown', txt)
        # unknown=True or overflow with no listed paths is not a known zero
        self.assertEqual(rp.touched_count(dict(paths=[], more=0, unknown=True)), (None, 0))
        self.assertEqual(rp.touched_count(dict(paths=[], more=3)), (None, 0))
        self.assertEqual(rp.touched_count(None), (None, None))
        self.assertEqual(rp.touched_count({}), (None, None))
        self.assertEqual(rp.touched_count(dict(paths=[])), (None, 0))
        self.assertEqual(rp.touched_count(dict(paths=[], more=0)), (0, 0))

    def test_files_read_steps_excluded_not_zero(self):
        st = full_state(self.project)
        st['steps'] = st['steps'][:1]                         # only a read step
        r, txt = self.files_report(st)
        self.assertEqual(r['files_changed_total'], 0)         # sum over no write steps
        self.assertEqual(r['files_changed_evidence'], {'recorded': 0, 'missing': 0, 'read_steps_excluded': 1})
        self.assertIsNone(r['steps'][0]['files_changed_known'])
        self.assertNotIn('files unknown', txt)

    def test_missing_checkpoint(self):
        rc, out = self.run_report()
        self.assertEqual(rc, 1)
        self.assertIn('no coordinated run checkpoint', out)
        rc, out = self.run_report('--json')
        self.assertEqual((rc, json.loads(out)['error']), (1, 'no_checkpoint'))

    def test_malformed_checkpoints(self):
        for raw in ('{not json', '[1, 2]', '"x"', '\udcff'.encode('utf-8', 'surrogatepass').decode('latin-1')):
            self.write(raw=raw)
            rc, out = self.run_report('--json')
            self.assertEqual(rc, 2, raw)
            self.assertEqual(json.loads(out)['error'], 'malformed')
            rc, out = self.run_report()
            self.assertEqual(rc, 2)
            self.assertTrue(out.startswith('crosstalk report: checkpoint'))

    def test_wrong_types_degrade_per_field(self):
        st = dict(status='weird', lead=42, steps=[None, {'state': 'done', 'kind': 'write', 'attempts': -1,
                                                         'verification': 'junk', 'touched': 'x'}],
                  transfers='2', created_at='yesterday', updated_at=5.0, blocks=[], running='x', owner=7)
        self.write(st)
        rc, out = self.run_report('--json')
        self.assertEqual(rc, 0)
        r = json.loads(out)
        self.assertEqual((r['outcome'], r['lead'], r['owner']), ('unknown', 'unknown', 'unknown'))
        self.assertEqual(r['malformed_steps'], 1)
        self.assertIsNone(r['attempts_total'])
        self.assertEqual(r['verification']['unknown'], 1)
        self.assertIsNone(r['files_changed_total'])
        rc, txt = self.run_report()
        self.assertEqual(rc, 0)
        self.assertIn('malformed 1', txt)

    def test_steps_not_a_list(self):
        self.write(dict(status='running', steps='nope'))
        r = json.loads(self.run_report('--json')[1])
        self.assertIsNone(r['steps_total'])
        self.assertIn('step list missing or malformed', self.run_report()[1])

    def test_done_and_planning_checkpoint(self):
        st = full_state(self.project)
        st['steps'][2].update(state='done', verification=dict(reported='pass', level='agent-reported', check=None))
        st.update(status='done', pause_reason='', check=None)
        self.write(st)
        r = json.loads(self.run_report('--json')[1])
        self.assertIsNone(r['blocker'])
        self.assertEqual(r['verification']['agent_reported_pass_only'], 1)
        self.assertEqual(r['user_check'], 'none')
        # a scheduled planning checkpoint (no agent started)
        st = dict(version=2, status='paused', lead='codex', preferred='auto', provisional_lead=True, steps=[],
                  pause_reason='scheduled start at 07:00 (--wake-at 07:00); no agent started now', transfers=0,
                  created_at=10.0, updated_at=10.0)
        self.write(st)
        r = json.loads(self.run_report('--json')[1])
        self.assertEqual(r['blocker'], 'scheduled start (no agent started yet)')
        self.assertEqual(r['steps_total'], 0)
        self.assertIn('lead: codex (provisional)', self.run_report()[1])

    def test_blocker_classes(self):
        cases = [('interrupted', 'interrupted mid-write', '--continue-interrupted'),
                 ('blocked', 'reported BLOCKED', '--answer')]
        for state, blk, nxt in cases:
            st = full_state(self.project)
            st['steps'][2]['state'] = state
            st['steps'][2]['blocked'] = SECRET
            self.write(st)
            r = json.loads(self.run_report('--json')[1])
            self.assertIn(blk, r['blocker'])
            self.assertIn(nxt, r['next_safe_action'])
        reasons = [('interrupted by user', 'interrupted by user'),
                   (f'claude did not acknowledge the lead transfer ({SECRET})', 'not acknowledged'),
                   (f'codex planning failed (quota limit): {SECRET}', 'provider quota limit'),
                   (f'free text {SECRET}', 'free text and not shown')]
        for reason, want in reasons:
            st = full_state(self.project)
            st['steps'] = []
            st['pause_reason'] = reason
            self.write(st)
            rc, out = self.run_report('--json')
            self.assertIn(want, json.loads(out)['blocker'])
            self.assertNotIn('SECRET', out)

    def test_read_only(self):
        d = self.write(full_state(self.project))
        before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in d.iterdir()}
        proj_before = sorted(self.project.rglob('*'))
        with mock.patch.object(subprocess, 'Popen', side_effect=AssertionError('no process')), \
                mock.patch.object(o, 'call', side_effect=AssertionError('no agent')):
            self.assertEqual(self.run_report()[0], 0)
            self.assertEqual(self.run_report('--json')[0], 0)
        self.assertEqual(before, {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in d.iterdir()})
        self.assertEqual(proj_before, sorted(self.project.rglob('*')))

    def test_lock_and_archive_metadata(self):
        d = self.write(full_state(self.project))
        from crosstalk import locks
        lock = locks.FileLock(d / 'lock').acquire()
        self.addCleanup(lock.release)
        (d / 'state.1700000000.json').write_text('{}')
        r = json.loads(self.run_report('--json')[1])
        self.assertEqual(r['lock'], 'held')
        self.assertEqual(r['archived_runs'], 1)
        lock.release()
        (d / 'lock').write_text('garbage')                      # content never decides: the kernel lock does
        self.assertEqual(json.loads(self.run_report('--json')[1])['lock'], 'none')

    def test_cli_routes_report(self):
        self.write(full_state(self.project))
        env = dict(os.environ, PYTHONPATH=str(ROOT / 'src'))
        p = subprocess.run([sys.executable, '-m', 'crosstalk.cli', 'report', '--project', str(self.project), '--json'],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout)
        self.assertEqual(r['outcome'], 'paused')
        t = subprocess.run([sys.executable, '-m', 'crosstalk.cli', 'report', '--project', str(self.project)],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(t.returncode, 0, t.stderr)
        self.assertTrue(t.stdout.startswith('outcome: paused'))
        self.assert_no_savings_claims(r, t.stdout.rstrip('\n'))
        self.assertNotIn('SECRET', p.stdout + t.stdout)

    def test_real_orchestrate_checkpoint_roundtrip(self):
        """A checkpoint written by orchestrate.save_state itself is summarized."""
        st = full_state(self.project)
        o.save_state(st)
        r = json.loads(self.run_report('--json')[1])
        self.assertEqual(r['steps_total'], 3)
        self.assertIsNotNone(r['last_write_age_secs'])


if __name__ == '__main__':
    unittest.main()
