"""Offline tests for 5h window history and sessions. State lives in a temporary CROSSTALK_STATE_DIR;
no agent, provider, network or user setting is touched."""
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from crosstalk import cli, orchestrate as o, windows as w  # noqa: E402

H = 3600
T0 = 1_800_000_000.0          # a codex window starts here
SECRET = 'SECRET-PROMPT-/Users/someone/private'


def e(pct, reset, seen, **kw):
    return dict(pct=pct, resets_at=reset, seen_at=seen, source='test', **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'state'
        cache = Path(self.tmp.name) / 'cache'
        self.env = mock.patch.dict(os.environ, {'CROSSTALK_STATE_DIR': str(self.root),
                                                'XDG_CACHE_HOME': str(cache)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def rec(self, snap, now, evidence=False):
        return w.record(snap, now=now, evidence=evidence)

    def write_run(self, name, steps, status='running', updated=T0, owner='codex', pause=None):
        d = self.root / 'runs' / f'proj-{name:0>12}'
        d.mkdir(parents=True, exist_ok=True)
        st = dict(version=2, goal=SECRET, status=status, lead='codex', owner=owner, steps=[],
                  created_at=T0 - H, updated_at=updated, pause_reason=pause)
        for i, (state, who) in enumerate(steps, 1):
            s = o.new_step(i, f'title {SECRET}', kind='read')
            s.update(state=state, owner=who, summary=SECRET)
            st['steps'].append(s)
        (d / 'state.json').write_text(json.dumps(st))


class Observations(Base):
    def test_window_keyed_by_provider_reset_and_latest_lowest_kept(self):
        reset = T0 + 5 * H
        self.rec({'codex': e(10, reset, T0 + 60)}, T0 + 61)
        self.rec({'codex': e(40, reset + 30, T0 + 2 * H)}, T0 + 2 * H)    # jitter: same window
        self.rec({'codex': e(40, reset, T0 + 2 * H)}, T0 + 2 * H + 5)       # cached duplicate ignored
        r = w.report(now=T0 + 2 * H + 60)
        self.assertEqual(len(r['windows']), 1)
        v = r['windows'][0]
        self.assertEqual((v['agent'], v['start'], v['reset']), ('codex', T0, reset))
        self.assertEqual((v['left'], v['lowest_left'], v['readings']), (60, 60, 2))
        self.assertEqual(v['observed'], T0 + 2 * H)
        self.assertEqual(v['status'], 'active')
        self.assertEqual(v['used_observed'], 30)
        json.dumps(r)

    def test_untrustworthy_readings_rejected(self):
        now = T0 + H
        self.rec({'codex': e(None, T0 + 5 * H, now),                    # no percent
                  'claude': e(20, T0 + 30 * H, now)}, now)              # reset beyond a 5h window
        self.rec({'codex': e(20, T0 + 5 * H, now + 3600)}, now)         # seen in the future
        self.rec({'claude': e(20, now - 10, now - 20)}, now)            # already reset? seen < reset ok
        self.rec({'codex': e(20, now - 50, now - 10)}, now)             # seen after reset
        r = w.report(now=now)
        self.assertEqual([(v['agent'], v['reset']) for v in r['windows']], [('claude', now - 10)])

    def test_stale_ended_and_no_fake_reset(self):
        reset = T0 + 5 * H
        self.rec({'claude': e(30, reset, T0 + H)}, T0 + H)
        r = w.report(now=T0 + H + w.STALE + 1)
        self.assertEqual(r['windows'][0]['status'], 'stale')
        self.assertEqual(r['current']['claude']['status'], 'stale')
        r = w.report(now=reset + 60)                                    # after reset, nothing new
        self.assertEqual(len(r['windows']), 1)
        self.assertIn('not final', r['windows'][0]['status'])
        self.assertFalse(r['windows'][0]['final'])
        self.assertEqual(r['windows'][0]['left'], 70)                    # last seen, not 100
        self.assertEqual(r['current']['claude'], {'status': 'unknown', 'left': None, 'reset': None, 'age': None})
        self.assertEqual(r['current']['codex']['status'], 'unknown')
        self.assertIn('weekly', r['current']['agy']['status'])
        self.assertFalse(any(v['agent'] == 'agy' for v in r['windows']))

    def test_limit_marker_is_final_zero(self):
        reset = T0 + 5 * H
        self.rec({'codex': e(100.0, reset, T0 + 4 * H, exhausted=True, marked_at=T0 + 3 * H)}, T0 + 4 * H)
        v = w.report(now=reset + 1)['windows'][0]
        self.assertEqual((v['left'], v['final'], v['observed']), (0, True, T0 + 3 * H))
        self.assertIn('final 0% left', v['status'])

    def test_missing_agent_and_empty_snapshot(self):
        self.assertEqual(self.rec({}, T0), [])
        self.assertEqual(self.rec(None, T0), [])
        self.assertEqual(self.rec({'codex': None, 'claude': 'junk'}, T0), [])
        r = w.report(now=T0)
        self.assertEqual((r['windows'], r['sessions'], r['goals'], r['focus']), ([], [], [], ''))
        self.assertIn('none observed yet', w.render(r))


class Timeline(Base):
    def test_offset_windows_roll_without_double_counting(self):
        c1, c2 = T0 + 5 * H, T0 + 10 * H                # codex: T0..+5h, +5h..+10h
        k1 = T0 + 7 * H                                  # claude offset: +2h..+7h
        self.rec({'codex': e(0, c1, T0 + 60)}, T0 + 60)
        self.rec({'claude': e(10, k1, T0 + 2 * H + 60)}, T0 + 2 * H + 60)
        self.rec({'claude': e(30, k1, T0 + 4 * H)}, T0 + 4 * H)          # +20 in session 1
        self.rec({'codex': e(50, c1, T0 + 4 * H + 60)}, T0 + 4 * H + 60)
        self.rec({'codex': e(5, c2, T0 + 5 * H + 60),                    # codex rolled over
                  'claude': e(60, k1, T0 + 6 * H)}, T0 + 6 * H)           # +30 in session 2
        self.rec({'claude': e(5, T0 + 12 * H, T0 + 8 * H)}, T0 + 8 * H)  # claude rolled too
        r = w.report(now=T0 + 8 * H)
        ss = r['sessions']
        # claude's second window (+7h..+12h) keeps its uncovered tail after codex as its own session
        self.assertEqual([(s['start'], s['end'], s['anchor']) for s in ss],
                         [(c2, T0 + 12 * H, 'claude'), (T0 + 5 * H, c2, 'codex'), (T0, c1, 'codex')])
        ss = ss[1:]
        self.assertIn('claude used 30% ', ss[0]['summary'])
        self.assertIn('claude used 20% ', ss[1]['summary'])
        self.assertIn('codex used 50% ', ss[1]['summary'])
        self.assertEqual(ss[0]['status'], 'current')
        self.assertEqual([v['reset'] for v in r['windows']], sorted((v['reset'] for v in r['windows']), reverse=True))
        self.assertEqual(len(r['windows']), 4)

    def test_first_reporter_anchors_when_codex_absent(self):
        k = T0 + 5 * H
        self.rec({'claude': e(10, k, T0 + H)}, T0 + H)
        self.rec({'claude': e(10, k, T0 + 2 * H)}, T0 + 2 * H)            # idle: no change
        r = w.report(now=T0 + 2 * H)
        s = r['sessions'][0]
        self.assertEqual((s['start'], s['end'], s['anchor']), (T0, k, 'claude'))
        self.assertIn('no quota use observed', s['summary'])
        self.assertIn('not confirmed idle', s['summary'])             # run/scout evidence never read
        self.assertEqual(s['agents'], [])
        self.assertIn('claude has 90% of its five-hour window left', s['handoff'])
        self.assertIn('weekly not checked', s['handoff'])
        # a later codex window overlapping claude's does not create a second overlapping session
        self.rec({'codex': e(0, T0 + 7 * H, T0 + 2 * H + 1)}, T0 + 2 * H + 1)
        ss = w.report(now=T0 + 3 * H)['sessions']
        spans = sorted((s['start'], s['end']) for s in ss)
        self.assertTrue(all(a[1] <= b[0] for a, b in zip(spans, spans[1:])))
        self.assertEqual(ss[0]['anchor'], 'codex')
        self.assertEqual(spans, [(T0, T0 + 2 * H), (T0 + 2 * H, T0 + 7 * H)])   # claude's head kept

    def test_goals_focus_handoff_carry_forward(self):
        c1, c2 = T0 + 5 * H, T0 + 10 * H
        self.rec({'codex': e(10, c1, T0 + H)}, T0 + H)
        w.annotate(goals=['ship windows', 'ship windows', '\x1b[31mtests\x1b[0m\n'], focus='windows API',
                   handoff='claude: wire TUI', now=T0 + H)
        r = w.report(now=T0 + H)
        self.assertEqual(r['goals'], ['ship windows', 'tests'])
        self.assertEqual((r['focus'], r['handoff']), ('windows API', 'claude: wire TUI'))
        self.rec({'codex': e(1, c2, T0 + 6 * H)}, T0 + 6 * H)
        r = w.report(now=T0 + 6 * H)
        new, old = r['sessions']
        self.assertEqual(old['handoff'], 'claude: wire TUI')
        self.assertEqual(new['focus'], 'claude: wire TUI')              # carried forward
        self.assertEqual(r['focus'], 'claude: wire TUI')
        self.assertIn('ship windows', old['goals'])
        w.annotate(focus='x' * 500, now=T0 + 6 * H)
        self.assertEqual(len(w.report(now=T0 + 6 * H)['focus']), w.TEXT_MAX)

    def test_focus_before_any_window_is_pending(self):
        w.annotate(focus='plan the day', now=T0)
        self.assertEqual(w.report(now=T0)['focus'], 'plan the day')


class Evidence(Base):
    def test_summary_uses_step_counts_not_text_and_carries_next_action(self):
        c1, c2 = T0 + 5 * H, T0 + 10 * H
        self.write_run('a', [('done', 'codex'), ('pending', None)], updated=T0 + 10)
        self.rec({'codex': e(5, c1, T0 + 20)}, T0 + 20, evidence=True)    # baseline sample
        self.write_run('a', [('done', 'codex'), ('done', 'claude'), ('blocked', 'claude')],
                       status='paused', updated=T0 + H, owner=None)
        self.write_run('b', [('done', 'codex')], status='done', updated=T0 + 2 * H)
        self.rec({'codex': e(20, c1, T0 + 2 * H)}, T0 + 2 * H, evidence=True)
        self.rec({'codex': e(0, c2, T0 + 6 * H)}, T0 + 6 * H, evidence=True)
        r = w.report(now=T0 + 6 * H)
        old = r['sessions'][1]
        self.assertIn('claude finished 1 step', old['summary'])
        self.assertIn('codex finished 1 step', old['summary'])           # run b; run a's first step was baseline
        self.assertIn('BLOCKED', old['summary'])
        self.assertIn('crosstalk resume', old['handoff'])
        self.assertEqual(old['agents'], ['claude', 'codex'])
        blob = json.dumps(r) + w.render(r)
        state = (self.root / 'windows.json').read_text()
        for text in (blob, state):
            self.assertNotIn('SECRET', text)
            self.assertNotIn('/Users/', text)

    def test_scout_labels_counted_answers_not_stored(self):
        cache = Path(os.environ['XDG_CACHE_HOME']) / 'crosstalk'
        cache.mkdir(parents=True)
        now = T0 + H
        ev = [{'at': now - 100, 'id': 'ab12', 'type': 'req', 'who': 'codex', 'text': 'Summarize issue'},
              {'at': now - 50, 'id': 'ab12', 'type': 'ok', 'who': 'codex', 'text': f'answer {SECRET}'}]
        (cache / 'scout-history.json').write_text(json.dumps({'v': 2, 'events': ev}))
        with mock.patch('time.time', return_value=now):
            self.rec({'codex': e(5, T0 + 5 * H, T0 + 60)}, T0 + 60, evidence=True)
            self.rec({'codex': e(6, T0 + 5 * H, now)}, now, evidence=True)
            self.rec({'codex': e(6, T0 + 5 * H, now + 1)}, now + 1, evidence=True)  # no duplicate count
        s = w.report(now=now + 2)['sessions'][0]
        self.assertIn('agy scout: 1 answered, 0 failed (Summarize issue)', s['summary'])
        self.assertIn('agy', s['agents'])
        self.assertNotIn('SECRET', (self.root / 'windows.json').read_text())


def _check_timeline(tc, sessions, windows):
    """Sessions never overlap and cover exactly the union of the windows."""
    spans = sorted((s['start'], s['end']) for s in sessions)
    tc.assertTrue(all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), spans)
    tc.assertTrue(all(a < b for a, b in spans), spans)

    def union(iv):
        out = []
        for a, b in sorted(iv):
            if out and a <= out[-1][1]:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        return out
    tc.assertEqual(union(spans), union((v['start'], v['reset']) for v in windows))


class Coverage(Base):
    def test_claude_tail_after_codex_without_next_codex(self):
        self.rec({'codex': e(10, T0 + 5 * H, T0 + H)}, T0 + H)                # codex +0..+5
        self.rec({'claude': e(10, T0 + 7 * H, T0 + 3 * H)}, T0 + 3 * H)       # claude +2..+7
        self.rec({'claude': e(40, T0 + 7 * H, T0 + 6 * H)}, T0 + 6 * H)
        r = w.report(now=T0 + 6 * H)
        ss = sorted(r['sessions'], key=lambda s: s['start'])
        self.assertEqual([(s['start'], s['end'], s['anchor'], s['partial']) for s in ss],
                         [(T0, T0 + 5 * H, 'codex', False), (T0 + 5 * H, T0 + 7 * H, 'claude', True)])
        self.assertEqual(ss[1]['status'], 'current')
        self.assertIn('claude used 30%', ss[1]['summary'])                   # counted in the tail
        self.assertNotIn('claude used', ss[0]['summary'])
        _check_timeline(self, r['sessions'], r['windows'])
        self.assertIn('uncovered part', w.render(r))
        # the next codex window shows up later: still full coverage, no overlap
        self.rec({'codex': e(5, T0 + 10 * H, T0 + 6 * H + 60)}, T0 + 6 * H + 60)
        r = w.report(now=T0 + 6 * H + 60)
        self.assertEqual(sorted((s['start'], s['end'], s['anchor']) for s in r['sessions']),
                         [(T0, T0 + 5 * H, 'codex'), (T0 + 5 * H, T0 + 10 * H, 'codex')])
        _check_timeline(self, r['sessions'], r['windows'])

    def test_claude_head_before_codex_kept(self):
        self.rec({'claude': e(10, T0 + 5 * H, T0 + 30)}, T0 + 30)             # claude +0..+5
        self.rec({'codex': e(10, T0 + 7 * H, T0 + 3 * H)}, T0 + 3 * H)        # codex +2..+7
        r = w.report(now=T0 + 3 * H)
        self.assertEqual(sorted((s['start'], s['end'], s['anchor']) for s in r['sessions']),
                         [(T0, T0 + 2 * H, 'claude'), (T0 + 2 * H, T0 + 7 * H, 'codex')])
        _check_timeline(self, r['sessions'], r['windows'])

    def test_random_layouts_never_overlap_and_cover_all(self):
        import random
        rnd = random.Random(7)
        for _ in range(60):
            wins = [{'agent': rnd.choice(w.AGENTS), 'start': T0 + h * H, 'reset': T0 + (h + 5) * H,
                     'readings': []} for h in rnd.sample(range(30), rnd.randint(1, 7))]
            _check_timeline(self, w._sessions(wins), wins)

    def test_reset_jitter_sliver_absorbed(self):
        wins = [{'agent': 'codex', 'start': T0, 'reset': T0 + 5 * H},
                {'agent': 'codex', 'start': T0 + 5 * H + 30, 'reset': T0 + 10 * H + 30},
                {'agent': 'claude', 'start': T0 + 3 * H, 'reset': T0 + 8 * H}]
        ss = w._sessions(wins)
        self.assertEqual([(s['start'], s['end']) for s in ss],
                         [(T0, T0 + 5 * H + 30), (T0 + 5 * H + 30, T0 + 10 * H + 30)])


class Annotations(Base):
    def test_notes_follow_timestamp_when_timeline_changes(self):
        self.rec({'codex': e(10, T0 + 5 * H, T0 + H)}, T0 + H)
        self.rec({'claude': e(10, T0 + 7 * H, T0 + 5 * H + 60)}, T0 + 5 * H + 60)
        t = T0 + 6 * H
        w.annotate(focus='tail work', handoff='codex: review tail', done=['fixed sessions'], now=t)
        r = w.report(now=t)
        cur = next(s for s in r['sessions'] if s['status'] == 'current')
        self.assertEqual((cur['anchor'], cur['focus'], cur['handoff']), ('claude', 'tail work', 'codex: review tail'))
        # a codex window covering the same time appears; the note moves with its timestamp
        self.rec({'codex': e(5, T0 + 10 * H, t + 30)}, t + 30)
        r = w.report(now=t + 60)
        cur = next(s for s in r['sessions'] if s['status'] == 'current')
        self.assertEqual((cur['anchor'], cur['start']), ('codex', T0 + 5 * H))
        self.assertEqual((cur['focus'], cur['handoff'], cur['done']), ('tail work', 'codex: review tail', ['fixed sessions']))
        self.assertIn('done: fixed sessions', cur['summary'])
        self.assertEqual(r['handoff'], 'codex: review tail')
        # after it ends the handoff is still there and carries into the next session
        self.rec({'codex': e(1, T0 + 15 * H, T0 + 10 * H + 60)}, T0 + 10 * H + 60)
        r = w.report(now=T0 + 11 * H)
        new, old = sorted(r['sessions'], key=lambda s: -s['start'])[:2]
        self.assertEqual(old['handoff'], 'codex: review tail')
        self.assertEqual(new['focus'], 'codex: review tail')

    def test_latest_field_wins_and_note_outside_windows_carries(self):
        w.annotate(focus='plan', handoff='start with tests', done=['drafted plan'], now=T0 - 2 * H)
        self.assertEqual(w.report(now=T0 - 2 * H)['done'], ['drafted plan'])
        self.rec({'codex': e(1, T0 + 6 * H, T0 + H + 60)}, T0 + H + 60)       # window +1..+6
        w.annotate(focus='impl', now=T0 + 2 * H)
        w.annotate(handoff='claude next', now=T0 + 3 * H)
        r = w.report(now=T0 + 3 * H)
        s = r['sessions'][0]
        self.assertEqual((s['focus'], s['handoff']), ('impl', 'claude next'))
        self.assertIn('drafted plan', s['done'])                             # loose note not dropped
        w.annotate(focus='', now=T0 + 4 * H)                                # cleared -> carried value
        self.assertEqual(w.report(now=T0 + 4 * H)['sessions'][0]['focus'], 'start with tests')

    def test_legacy_session_keyed_notes_migrate(self):
        self.rec({'codex': e(10, T0 + 5 * H, T0 + H)}, T0 + H)
        path = self.root / 'windows.json'
        data = json.loads(path.read_text())
        data['notes'] = {f'codex:{int(T0 + 5 * H)}': {'focus': 'old focus', 'handoff': 'old handoff'},
                         'next': {'focus': 'pending', 't': T0 + 20 * H}, 'bad': 'x'}
        path.write_text(json.dumps(data))
        r = w.report(now=T0 + 2 * H)
        self.assertEqual((r['sessions'][0]['focus'], r['sessions'][0]['handoff']), ('old focus', 'old handoff'))
        self.rec({'codex': e(10, T0 + 5 * H, T0 + 2 * H)}, T0 + 2 * H)        # rewrite in new format
        self.assertIsInstance(json.loads(path.read_text())['notes'], list)
        self.assertEqual(w.report(now=T0 + 21 * H)['focus'], 'pending')

    def test_done_and_summary_join_without_punctuation_artifacts(self):
        self.assertEqual(w._done_text(['fixed tests.', 'shipped UI;', ' .. ', 'docs:']),
                         'done: fixed tests; shipped UI; docs')
        self.rec({'codex': e(10, T0 + 5 * H, T0 + H)}, T0 + H)
        w.annotate(done=['fixed tests.', 'wrote docs;'], now=T0 + H)
        self.rec({'codex': e(30, T0 + 5 * H, T0 + 2 * H)}, T0 + 2 * H)
        s = w.report(now=T0 + 3 * H)['sessions'][0]
        self.assertIn('done: fixed tests; wrote docs; codex used 20%', s['summary'])
        for bad in ('.;', ';;', '..', ',;', ';.'):
            self.assertNotIn(bad, s['summary'])
        self.assertEqual(s['done'], ['fixed tests.', 'wrote docs;'])          # the notes themselves are kept

    def test_done_notes_bounded_and_sanitized(self):
        self.rec({'codex': e(10, T0 + 5 * H, T0 + H)}, T0 + H)
        w.annotate(done=[f'item {i} ' + 'y' * 150 for i in range(10)] + ['\x1b[31mred\x1b[0m'], now=T0 + H)
        w.annotate(done=['short one', 'short one'], now=T0 + H + 1)
        s = w.report(now=T0 + 2 * H)['sessions'][0]
        self.assertEqual(len(s['done']), w.MAX_DONE)
        self.assertTrue(all(len(d) <= w.TEXT_MAX for d in s['done']))
        self.assertIn('more)', s['summary'])
        self.assertLess(len(s['summary']), w.DONE_CHARS + 200)
        self.assertNotIn('\x1b', json.dumps(s))
        data = json.loads((self.root / 'windows.json').read_text())
        self.assertTrue(all(len(n.get('done', [])) <= w.MAX_DONE for n in data['notes']))
        for i in range(w.MAX_NOTES + 20):
            w.annotate(done=[f'n{i}'], now=T0 + H + 10 + i)
        self.assertLessEqual(len(json.loads((self.root / 'windows.json').read_text())['notes']), w.MAX_NOTES)


class GoalsAndEvidence(Base):
    def test_goals_carry_forward_until_new_day_goals(self):
        from datetime import datetime
        day1, day2, day3 = (datetime(2027, 1, d, 12).timestamp() for d in (20, 21, 22))   # local noons
        w.annotate(goals=['ship windows'], now=day1)
        r = w.report(now=day1)
        self.assertEqual((r['goals'], r['goals_from']), (['ship windows'], None))
        r = w.report(now=day2)
        self.assertEqual((r['goals'], r['goals_from']), (['ship windows'], w._day(day1)))
        self.assertIn('carried from', w.render(r))
        self.rec({'codex': e(1, day2 + 4 * H, day2)}, day2)
        s = w.report(now=day2)['sessions'][0]
        self.assertEqual((s['goals'], s['goals_from']), (['ship windows'], w._day(day1)))
        w.annotate(goals=['polish UI'], now=day3)
        r = w.report(now=day3)
        self.assertEqual((r['goals'], r['goals_from']), (['polish UI'], None))
        self.assertEqual(w.report(now=day2)['goals'], ['ship windows'])     # day2 still sees day1

    def test_idle_vs_missing_history(self):
        # session 1: evidence read twice inside it, nothing changed -> idle
        self.rec({'codex': e(5, T0 + 5 * H, T0 + 60)}, T0 + 60, evidence=True)
        self.rec({'codex': e(5, T0 + 5 * H, T0 + 2 * H)}, T0 + 2 * H, evidence=True)
        # session 2: one quota reading only, evidence never read -> missing, not idle
        self.rec({'codex': e(5, T0 + 10 * H, T0 + 9 * H)}, T0 + 9 * H)
        r = w.report(now=T0 + 9 * H)
        new, old = r['sessions']
        self.assertTrue(old['summary'].startswith('idle:'), old['summary'])
        self.assertEqual(old['evidence'], {'activity': True, 'quota': True})
        self.assertIn('history missing, not idle', new['summary'])
        self.assertNotIn('idle:', new['summary'])
        self.assertEqual(new['evidence'], {'activity': False, 'quota': False})

    def test_unchanged_evidence_extends_check_into_next_session(self):
        self.rec({'codex': e(5, T0 + 5 * H, T0 + 60)}, T0 + 60, evidence=True)
        self.rec({'codex': e(5, T0 + 10 * H, T0 + 6 * H)}, T0 + 6 * H, evidence=True)   # unchanged sample
        r = w.report(now=T0 + 6 * H)
        self.assertTrue(r['sessions'][0]['evidence']['activity'])
        self.assertIn('idle', r['sessions'][0]['summary'])


class Storage(Base):
    def test_private_atomic_bounded_and_corrupt_tolerant(self):
        for i in range(w.MAX_WINDOWS + 30):
            seen = T0 + i * 5 * H
            self.rec({'codex': e(i % 100, seen + 5 * H - 10, seen)}, seen)
        reset = T0 + 1000 * H
        for i in range(w.MAX_READINGS * 3):
            self.rec({'claude': e(i % 100, reset, reset - 4 * H + i)}, reset - 4 * H + i)
        path = self.root / 'windows.json'
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode) & 0o077, 0)
        data = json.loads(path.read_text())
        self.assertLessEqual(len(data['windows']), w.MAX_WINDOWS)
        self.assertTrue(all(len(x['readings']) <= w.MAX_READINGS for x in data['windows']))
        self.assertEqual(list(self.root.glob('.windows-*')), [])
        path.write_text('{not json')
        self.assertEqual(w.report(now=T0)['windows'], [])
        self.rec({'codex': e(1, T0 + 5 * H, T0)}, T0)                     # recovers by rewriting
        self.assertEqual(len(w.report(now=T0)['windows']), 1)

    def test_state_outside_project(self):
        self.assertFalse(str(w.state_dir().resolve()).startswith(str(ROOT)))


class Cli(Base):
    def run_cli(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch('crosstalk.usage.snapshot', return_value={}), \
                self.assertRaises(SystemExit) as cm:
            cli.main(['windows', *args])
        self.assertEqual(cm.exception.code, 0)
        return buf.getvalue()

    def test_cli_goal_focus_handoff_json_and_text(self):
        out = self.run_cli('--goal', 'one', '--goal', 'two', '--focus', 'f1', '--handoff', 'h1', '--json')
        r = json.loads(out)
        self.assertEqual((r['goals'], r['focus'], r['handoff']), (['one', 'two'], 'f1', 'h1'))
        for k in ('windows', 'sessions', 'goals', 'focus'):
            self.assertIn(k, r)
        text = self.run_cli()
        self.assertIn('Goals today: one; two', text)
        self.assertIn('Focus: f1', text)

    def test_cli_done_repeatable(self):
        r = json.loads(self.run_cli('--done', 'wrote tests', '--done', 'fixed bug', '--json'))
        self.assertEqual(r['done'], ['wrote tests', 'fixed bug'])
        self.assertIn('Done: wrote tests; fixed bug', self.run_cli())


if __name__ == '__main__':
    unittest.main()
