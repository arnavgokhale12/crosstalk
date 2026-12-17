import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import tui


class ScoutTimelineTests(unittest.TestCase):
    def test_interleaved_terminal_only(self):
        original = dict(events=[dict(at=3, frm='claude', to='you', kind='say', text='later')])
        scout = dict(at=2, frm='agy', to='you', kind='say', text='Scout findings')
        with patch.object(tui.feed, 'timeline', return_value=original), \
                patch.object(tui.scout, 'result_events', return_value=[scout]):
            for _ in range(2):
                data = tui.fetch()
                self.assertEqual([e['at'] for e in data['events']], [2, 3])
                for show_work in (False, True):
                    lines = tui.build_lines(data, 90, show_work, False)
                    text = tui.ANSI.sub('', '\n'.join(lines))
                    self.assertIn('Antigravity → You', text)
                    self.assertEqual(text.count('Scout findings'), 1)
                self.assertEqual(tui.build_lines(data, 90, False, True), [])
        self.assertEqual(len(original['events']), 1)

    def test_cache_error_keeps_normal_feed(self):
        with patch.object(tui.feed, 'timeline', return_value={'events': []}), \
                patch.object(tui.scout, 'result_events', side_effect=OSError):
            self.assertEqual(tui.fetch(), {'events': []})

    def test_agent_pairs_in_handoff_filter(self):
        for owner in ('codex', 'claude'):
            events = [
                dict(at=1, frm=owner, to='agy', kind='say', text='Check layout'),
                dict(at=2, frm='agy', to=owner, kind='say', text='Review complete'),
            ]
            rows = tui.build_lines(dict(events=events), 90, False, True)
            text = tui.ANSI.sub('', '\n'.join(rows))
            self.assertIn(tui.NAME[owner] + ' → Antigravity', text)
            self.assertIn('Antigravity → ' + tui.NAME[owner], text)
            self.assertEqual(text.count('handoff'), 2)

    def test_secondary_only_on_confirmed_limit(self):
        quota = dict(pct=25, resets_at=200)
        for lead, peer in [('codex', 'claude'), ('claude', 'codex')]:
            snap = {peer: dict(pct=100, resets_at=150)}
            self.assertTrue(tui.promoted(snap, lead, 100, quota))
            self.assertFalse(tui.promoted(snap, lead, 150, quota))
            self.assertFalse(tui.promoted(snap, lead, 100, None))
            self.assertFalse(tui.promoted({}, lead, 100, quota))
