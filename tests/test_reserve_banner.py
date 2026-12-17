import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import tui  # noqa: E402

NOW = 1_800_000_000.0
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def vis(s):
    return ANSI.sub('', s)


def w(pct, reset=3600, seen=NOW - 30):
    return {'pct': pct, 'resets_at': NOW + reset, 'seen_at': seen}


def snap(codex=None, codex_wk=None, claude=None, claude_wk=None):
    return {'codex': codex, 'codex_wk': codex_wk, 'claude': claude, 'claude_wk': claude_wk}


def data():
    st = {a: dict(last=NOW - 600, active=False, limited=False, since=None, doing=None)
          for a in ('you', 'codex', 'claude')}
    ev = [dict(at=NOW - 100 * i, frm='codex', to='claude', kind='say', text=f'msg {i}') for i in range(30, 0, -1)]
    return dict(now=NOW, events=ev, status=st, codex_context_tokens=None)


def text(s, lead='codex'):
    b = tui.lead_banner(s, lead, NOW)
    return b and (b[0], b[1])


class BannerLevels(unittest.TestCase):
    def test_healthy_lead_has_no_banner(self):
        self.assertIsNone(text(snap(w(50), w(50), w(99), w(99))))

    def test_warning_boundaries(self):
        self.assertIsNone(text(snap(w(84.5), w(40))))                     # 15.5% left: quiet
        self.assertEqual(text(snap(w(85), w(40)))[0], 'warn')             # 15% left: warn
        self.assertEqual(text(snap(w(89.5), w(40)))[0], 'warn')           # 10.5% left: still warn
        self.assertEqual(text(snap(w(90), w(40)))[0], 'save')             # 10% left: protected

    def test_twelve_percent_asks_for_checkpoint(self):
        level, msg = text(snap(w(88), w(40)))
        self.assertEqual(level, 'warn')
        self.assertIn('checkpoint', msg)
        self.assertIn('Codex (lead)', msg)

    def test_two_percent_says_save_until_actual_reset(self):
        level, msg = text(snap(w(98.4, reset=5400), w(10)))
        self.assertEqual(level, 'save')
        self.assertIn('Save remaining usage until ' + tui._when(NOW + 5400, NOW), msg)
        self.assertIn('5h', msg)

    def test_weekly_low_only(self):
        level, msg = text(snap(w(10), w(88, reset=3 * 86400)))
        self.assertEqual(level, 'warn')
        self.assertIn('weekly', msg)
        self.assertIn(tui._when(NOW + 3 * 86400, NOW), msg)

    def test_low_secondary_agent_only_is_quiet(self):
        self.assertIsNone(text(snap(w(10), w(10), w(99.5), w(100))))

    def test_lead_exhausted_suggests_handing_lead(self):
        level, msg = text(snap(w(100), w(30), w(20), w(20)))
        self.assertEqual(level, 'out')
        self.assertIn('exhausted', msg)
        self.assertIn('Claude', msg)

    def test_both_exhausted_including_weekly_waits_for_reset(self):
        level, msg = text(snap(w(20), w(100, reset=2 * 86400), w(100, reset=7200), w(40)), lead='codex')
        self.assertEqual(level, 'both')
        self.assertIn('wait for reset', msg)
        self.assertIn(tui._when(NOW + 2 * 86400, NOW), msg)
        self.assertIn(tui._when(NOW + 7200, NOW), msg)

    def test_claude_lead(self):
        level, msg = text(snap(w(10), w(10), w(88), w(10)), lead='claude')
        self.assertEqual(level, 'warn')
        self.assertIn('Claude (lead)', msg)

    def test_stale_reading_ignored(self):
        self.assertIsNone(text(snap(w(99, seen=NOW - 601))))

    def test_stale_confirmed_zero_kept_until_reset(self):
        self.assertEqual(text(snap(w(100, seen=NOW - 3000)))[0], 'out')
        self.assertIsNone(text(snap({'pct': 100, 'resets_at': NOW - 1, 'seen_at': NOW - 3000})))

    def test_unknown_stays_quiet(self):
        self.assertIsNone(text(snap()))
        self.assertIsNone(text({}))


class LeadChoice(unittest.TestCase):
    def setUp(self):
        tui._lead_cache.update(at=None, cwd=None, val=None)
        self.addCleanup(tui._lead_cache.update, at=None, cwd=None, val=None)

    def test_default_env_and_state(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'CROSSTALK_STATE_DIR': td}):
            os.environ.pop('CROSSTALK_LEAD', None)
            self.assertEqual(tui.lead_agent(NOW, '/tmp/x-proj'), 'codex')
            self.assertEqual(os.listdir(td), [])          # lookup creates nothing
            os.environ['CROSSTALK_LEAD'] = 'claude'
            tui._lead_cache.update(at=None)
            self.assertEqual(tui.lead_agent(NOW, '/tmp/x-proj'), 'claude')
        with mock.patch.object(tui, '_state_lead', return_value='codex'), \
                mock.patch.dict(os.environ, {'CROSSTALK_LEAD': 'claude'}):
            tui._lead_cache.update(at=None)
            self.assertEqual(tui.lead_agent(NOW, '/tmp/x-proj'), 'codex')   # active run wins

    def test_cached_for_ttl(self):
        with mock.patch.object(tui, '_state_lead', return_value=None) as m:
            for k in range(20):
                tui.lead_agent(NOW + k * 0.5, '/tmp/x-proj')
            self.assertEqual(m.call_count, 1)
            tui.lead_agent(NOW + tui.LEAD_TTL + 1, '/tmp/x-proj')
            self.assertEqual(m.call_count, 2)

    def test_finished_run_ignored(self):
        with mock.patch('crosstalk.orchestrate.load_state', return_value={'lead': 'claude', 'status': 'done'}):
            self.assertIsNone(tui._state_lead(Path('/tmp/x-proj')))
        with mock.patch('crosstalk.orchestrate.load_state', return_value={'lead': 'claude', 'status': 'running'}):
            self.assertEqual(tui._state_lead(Path('/tmp/x-proj')), 'claude')


class ComposeBanner(unittest.TestCase):
    def compose(self, s, cols=100, rows=30, scroll=0):
        vs = dict(show_work=True, only_hand=False, scroll=scroll)
        return [vis(l) for l in tui.compose(data(), cols, rows, vs, tui.Body(), NOW, s, lead='codex')]

    def test_banner_below_rule(self):
        scr = self.compose(dict(snap(w(98.5), w(10)), agy_wk=w(30)))
        self.assertTrue(scr[4].startswith('Antigravity'))
        self.assertIn('5h unavailable', scr[4])  # never estimated
        self.assertIn('%', scr[4])
        self.assertTrue(set(scr[5]) <= {'─'})
        self.assertIn('Save remaining usage until', scr[6])

    def test_no_banner_keeps_layout(self):
        scr = self.compose(snap(w(10), w(10)))
        self.assertFalse(any('lead)' in l for l in scr))

    def test_sizes_fit_and_tiny_pane_keeps_banner(self):
        s = snap(w(100), w(100), w(100), w(100))
        for cols in (1, 10, 30, 80, 200):
            for rows in (1, 2, 3, 4, 6, 12, 30):
                for scroll in (0, 5):
                    scr = tui.compose(data(), cols, rows, dict(show_work=True, only_hand=False, scroll=scroll),
                                      tui.Body(), NOW, s, lead='codex')
                    self.assertEqual(len(scr), rows)
                    for ln in scr:
                        self.assertLessEqual(sum(tui._cw(c) for c in vis(ln)), cols)
        scr = self.compose(s, 60, 4)
        self.assertTrue(scr[0].startswith('crosstalk'))
        self.assertIn('Both agents exhausted', scr[1])

    def test_scroll_still_works_with_banner(self):
        scr = self.compose(snap(w(88), w(10)), 100, 20, scroll=5)
        self.assertTrue(any('checkpoint' in l for l in scr[:8]))
        self.assertTrue(any('scrolled back' in l for l in scr[:9]))


if __name__ == '__main__':
    unittest.main()
