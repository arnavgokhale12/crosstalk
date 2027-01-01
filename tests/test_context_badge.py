"""Offline tests for the heavy-context badge (Codex last input >= 135k, >= 170k rotate)."""
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import tui  # noqa: E402

NOW = 1_800_000_000.0
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
HTML = (Path(__file__).resolve().parents[1] / 'src/crosstalk/index.html').read_text() + (Path(__file__).resolve().parents[1] / 'src/crosstalk/app.js').read_text()   # the page and its script
BANNED = re.compile(r'cost|\$|price|cheap|expens|reset|cleared|wiped|new session', re.I)


def vis(s):
    return ANSI.sub('', s)


def feed(tok):
    idle = dict(active=False, limited=False)
    return dict(now=NOW, events=[], status=dict(you=idle, codex=idle, claude=idle), codex_context_tokens=tok)


class Badge(unittest.TestCase):
    def test_levels_and_boundaries(self):
        for tok, level in [(None, None), (0, None), (38_000, None), (134_999, None), (135_000, 'heavy'),
                           (169_999, 'heavy'), (170_000, 'rotate'), (400_000, 'rotate')]:
            self.assertEqual(tui.context_badge(tok)[0], level, tok)

    def test_non_numbers_are_ignored(self):
        for tok in ('200000', True, [], {}):
            self.assertEqual(tui.context_badge(tok), (None, ''))

    def test_labels_make_no_cost_or_reset_claim(self):
        for tok in (135_000, 170_000):
            label = tui.context_badge(tok)[1]
            self.assertTrue(label)
            self.assertIsNone(BANNED.search(label), label)
        self.assertIn('checkpoint and rotate', tui.context_badge(170_000)[1])
        self.assertNotIn('rotate', tui.context_badge(150_000)[1])


class Header(unittest.TestCase):
    def title(self, tok):
        return vis(tui.header(feed(tok), 120, False, False, now=NOW)[0])

    def test_below_threshold_unchanged(self):
        t = self.title(100_000)
        self.assertTrue(t.endswith('Codex last input 100k'), t)
        self.assertNotIn('▲', t)
        self.assertNotIn('Codex last input', self.title(None))

    def test_heavy_and_rotate_badges(self):
        self.assertTrue(self.title(142_000).endswith('Codex last input 142k ▲ large context'))
        self.assertTrue(self.title(182_400).endswith('Codex last input 182k ▲ very large context: '
                                                     'checkpoint and rotate'))

    def test_distinct_colors(self):
        heavy = tui.context_note(140_000)
        rotate = tui.context_note(180_000)
        self.assertIn('251;191;36', heavy)
        self.assertIn('248;113;113', rotate)

    def test_compact(self):
        # badge adds one short segment to the single title line; header stays three lines
        lines = tui.header(feed(180_000), 120, False, False, now=NOW)
        self.assertEqual(len(lines), 3)
        self.assertLessEqual(len(vis(lines[0])) - len(self.title(100_000)), 50)


class Web(unittest.TestCase):
    def test_thresholds_mirror_tui(self):
        m = re.search(r'CONTEXT_HEAVY=(\d+),CONTEXT_ROTATE=(\d+)', HTML)
        self.assertEqual((int(m[1]), int(m[2])), (tui.CONTEXT_HEAVY, tui.CONTEXT_ROTATE))

    def test_labels_mirror_tui_and_dom_is_text_only(self):
        for tok in (140_000, 180_000):
            self.assertIn(f"label:'{tui.context_badge(tok)[1]}'", HTML)
        self.assertIn('<small id=codex-ctx></small>', HTML)
        self.assertIn("ce.textContent=", HTML)
        self.assertNotIn('codex-ctx").innerHTML', HTML)
        self.assertIn('#codex-ctx.heavy{', HTML)
        self.assertIn('#codex-ctx.rotate{', HTML)

    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_js_badge_behavior(self):
        fn = re.search(r'const CONTEXT_HEAVY=.*?\n(function ctxBadge\(tok\)\{.*?\n.*?\})\n', HTML, re.S)
        js = (re.search(r'const CONTEXT_HEAVY=[^;]+;', HTML)[0] + fn[1] +
              ';for(const t of [null,"200000",134999,135000,169999,170000])console.log(ctxBadge(t).level);')
        out = subprocess.run(['node', '-e', js], capture_output=True, text=True, timeout=20).stdout.split()
        self.assertEqual(out, ['null', 'null', 'null', 'heavy', 'heavy', 'rotate'])


if __name__ == '__main__':
    unittest.main()
