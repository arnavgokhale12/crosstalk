"""A confirmed limit whose reset is unknown (resets_at None) must not crash or vanish:
the TUI banner and the usage bars show it as exhausted with an unknown reset. Offline."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import tui, usage  # noqa: E402

NOW = 1_800_000_000.0
GONE = {'pct': 100.0, 'resets_at': None, 'seen_at': NOW, 'marked_at': NOW - 60, 'exhausted': True,
        'source': 'override'}


def w(pct, reset=3600):
    return {'pct': pct, 'resets_at': NOW + reset, 'seen_at': NOW - 30}


class UnknownReset(unittest.TestCase):
    def test_lead_confirmed_out_with_unknown_reset(self):
        level, msg = tui.lead_banner({'codex': GONE, 'codex_wk': w(40), 'claude': w(30), 'claude_wk': w(30)},
                                     'codex', NOW)
        self.assertEqual(level, 'out')
        self.assertIn('reset unknown', msg)

    def test_both_out_one_reset_unknown(self):
        level, msg = tui.lead_banner({'codex': GONE, 'codex_wk': w(40), 'claude': w(100, 7200),
                                      'claude_wk': w(30)}, 'codex', NOW)
        self.assertEqual(level, 'both')
        self.assertIn('Codex back (reset unknown)', msg)
        self.assertIn(tui._when(NOW + 7200, NOW), msg)

    def test_unconfirmed_entry_without_reset_is_still_ignored(self):
        self.assertIsNone(tui._usable({'pct': 100.0, 'resets_at': None, 'seen_at': NOW}, NOW))

    def test_banner_line_and_bars_render(self):
        self.assertIn('reset unknown', tui.banner_line({'codex': GONE}, NOW, lead='codex'))
        opts = usage.variants('Codex', GONE, (1, 2, 3), now=NOW)
        self.assertTrue(any('unknown' in o for _, o in opts))


if __name__ == '__main__':
    unittest.main()
