import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import tui  # noqa: E402

NOW = 1_800_000_000.0
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def vis(s):
    return ANSI.sub('', s) if s else s


def w(pct, at, reset=3600, seen=None):
    return {'pct': pct, 'resets_at': NOW + reset, 'seen_at': at - 5 if seen is None else seen}


def snap(codex=None, codex_wk=None, claude=None, claude_wk=None):
    return {'codex': codex, 'codex_wk': codex_wk, 'claude': claude, 'claude_wk': claude_wk}


def data():
    st = {a: dict(last=NOW - 600, active=False, limited=False, since=None, doing=None)
          for a in ('you', 'codex', 'claude')}
    ev = [dict(at=NOW - 100 * i, frm='codex', to='claude', kind='say', text=f'msg {i}') for i in range(20, 0, -1)]
    return dict(now=NOW, events=ev, status=st, codex_context_tokens=None)


class Viewer:
    """One viewer: its own view_state, fed a sequence of snapshots."""

    def __init__(self):
        self.vs = dict(show_work=True, only_hand=False, scroll=0)

    def feed(self, s, t, cols=120):
        return vis(tui.return_line(self.vs, s, t, cols))


def healthy(t, who='codex', p5=20, pwk=40):
    return snap(**{who: w(p5, t), f'{who}_wk': w(pwk, t, reset=4 * 86400)})


class Restored(unittest.TestCase):
    def run_recovery(self, who, low):
        v = Viewer()
        self.assertIsNone(v.feed(low, NOW))
        self.assertIsNone(v.feed(healthy(NOW + 10, who), NOW + 10))       # debounce: not yet
        line = v.feed(healthy(NOW + 16, who), NOW + 16)
        self.assertIn(f'{tui.NAME[who]} capacity restored', line)
        self.assertIn('5h 80%', line)
        self.assertIn('wk 60%', line)
        self.assertIsNotNone(v.feed(healthy(NOW + 100, who), NOW + 100))
        self.assertIsNone(v.feed(healthy(NOW + 107, who), NOW + 107))      # 90s later it is gone
        return v

    def test_codex_from_warn(self):
        self.run_recovery('codex', snap(w(96, NOW), w(40, NOW)))

    def test_claude_from_protected_weekly(self):
        self.run_recovery('claude', snap(claude=w(20, NOW), claude_wk=w(99, NOW, reset=86400)))

    def test_from_confirmed_exhausted_unknown_reset(self):
        low = snap({'pct': 100, 'resets_at': None, 'seen_at': NOW, 'exhausted': True}, w(30, NOW))
        self.run_recovery('codex', low)

    def test_flapping_is_debounced_and_rate_limited(self):
        v = self.run_recovery('codex', snap(w(96, NOW), w(40, NOW)))
        t = NOW + 200
        for k in range(6):                                                   # 4%/6% flapping
            v.feed(snap(w(96, t), w(40, t)), t)
            self.assertIsNone(v.feed(healthy(t + 1), t + 1))
            t += 2
        v.feed(snap(w(96, t), w(40, t)), t)
        self.assertIsNone(v.feed(healthy(t + 10), t + 10))                    # cooldown after the last one

    def test_viewers_are_independent(self):
        a, b = Viewer(), Viewer()
        a.feed(snap(w(97, NOW), w(40, NOW)), NOW)
        a.feed(healthy(NOW + 10), NOW + 10)
        self.assertIn('restored', a.feed(healthy(NOW + 16), NOW + 16))
        self.assertIsNone(b.feed(healthy(NOW + 16), NOW + 16))


class NoFalsePositives(unittest.TestCase):
    def test_always_healthy_never_shows(self):
        v = Viewer()
        for k in range(50):
            self.assertIsNone(v.feed(healthy(NOW + k), NOW + k))

    def test_only_low_never_shows(self):
        v = Viewer()
        for k in range(20):
            self.assertIsNone(v.feed(snap(w(97, NOW + k), w(40, NOW + k)), NOW + k))

    def test_weekly_missing_is_not_restored(self):
        v = Viewer()
        v.feed(snap(w(97, NOW), w(40, NOW)), NOW)
        for t in (NOW + 10, NOW + 30):
            self.assertIsNone(v.feed(snap(w(20, t)), t))

    def test_stale_healthy_reading_is_not_restored(self):
        v = Viewer()
        v.feed(snap(w(97, NOW), w(40, NOW)), NOW)
        old = NOW - 700
        for t in (NOW + 10, NOW + 30):
            self.assertIsNone(v.feed(snap(w(20, t, seen=old), w(40, t, seen=old)), t))

    def test_weekly_still_low_is_not_restored(self):
        v = Viewer()
        v.feed(snap(w(20, NOW), w(97, NOW, reset=86400)), NOW)
        for t in (NOW + 10, NOW + 30):
            self.assertIsNone(v.feed(snap(w(20, t), w(97, t, reset=86400)), t))

    def test_reset_passed_without_fresh_usage_says_awaiting(self):
        v = Viewer()
        low_seen = NOW
        v.feed(snap(w(99, NOW, reset=60, seen=low_seen), w(40, NOW, reset=86400, seen=low_seen)), NOW)
        t = NOW + 61                                     # reset elapsed; the files were not refreshed
        stale = snap(w(99, t, reset=60, seen=low_seen), w(40, t, reset=86400, seen=low_seen))
        line = v.feed(stale, t)
        self.assertIn('Codex reset time passed · awaiting usage', line)
        self.assertNotIn('restored', line)
        self.assertIsNone(v.feed(stale, t + tui.PASSED_FOR + 1))
        self.assertIsNone(v.feed(stale, t + 200))        # only once
        fresh = healthy(t + 300)
        v.feed(fresh, t + 300)
        self.assertIn('restored', v.feed(healthy(t + 306), t + 306))

    def test_unknown_reset_never_claims_passed(self):
        v = Viewer()
        v.feed(snap({'pct': 100, 'resets_at': None, 'seen_at': NOW, 'exhausted': True}), NOW)
        for k in range(1, 5):
            self.assertIsNone(v.feed(snap(), NOW + k * 1000))


class Layout(unittest.TestCase):
    def screen(self, vs, s, t, cols=100, rows=30):
        return [vis(l) for l in tui.compose(data(), cols, rows, vs, tui.Body(), t, s, lead='codex')]

    def recover(self, vs, who='claude'):
        self.screen(vs, snap(w(50, NOW), w(50, NOW), w(97, NOW), w(40, NOW)), NOW)
        self.screen(vs, snap(w(50, NOW), w(50, NOW), w(20, NOW + 10), w(40, NOW + 10)), NOW + 10)

    def test_lead_warning_stays_above_return_line(self):
        vs = dict(show_work=True, only_hand=False, scroll=0)
        self.recover(vs)
        t = NOW + 16
        scr = self.screen(vs, snap(w(96, t), w(50, t), w(20, t), w(40, t)), t)
        warn = next(i for i, l in enumerate(scr) if 'Codex (lead)' in l)
        back = next(i for i, l in enumerate(scr) if 'Claude capacity restored' in l)
        self.assertLess(warn, back)

    def test_tiny_pane_keeps_warning_drops_return(self):
        vs = dict(show_work=True, only_hand=False, scroll=0)
        self.recover(vs)
        t = NOW + 16
        scr = self.screen(vs, snap(w(96, t), w(50, t), w(20, t), w(40, t)), t, cols=40, rows=5)
        self.assertEqual(len(scr), 5)
        self.assertTrue(any('Codex (lead)' in l for l in scr))
        self.assertFalse(any('Claude' in l and 'back' in l for l in scr))

    def test_narrow_widths_fit(self):
        for cols in (20, 30, 45, 60, 80, 120):
            vs = dict(show_work=True, only_hand=False, scroll=0)
            self.recover(vs)
            t = NOW + 16
            scr = self.screen(vs, snap(w(50, t), w(50, t), w(20, t), w(40, t)), t, cols=cols)
            self.assertTrue(all(tui.usage.vlen(l) <= cols for l in scr))
            self.assertTrue(any('Claude' in l and ('restored' in l or 'back' in l) for l in scr), cols)


if __name__ == '__main__':
    unittest.main()
