import io
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import tui  # noqa: E402

NOW = 1_800_000_000.0
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
SNAP = {'codex': None, 'claude': None, 'codex_wk': None, 'claude_wk': None}


def vis(s):
    return ANSI.sub('', s)


def width(s):
    return sum(tui._cw(c) for c in vis(s))


def events(n=40):
    out = []
    for i in range(n):
        frm = ('codex', 'claude')[i % 2]
        kind = 'work' if i % 3 == 0 else 'say'
        out.append(dict(at=NOW - 3000 + i * 60, frm=frm, to=None if kind == 'work' else ('claude', 'codex')[i % 2],
                        kind=kind, text=f'message {i} ' + 'lorem ipsum 漢字 ' * (i % 7)))
    return out


def idle():
    return {w: dict(last=NOW - 600, active=False, limited=False, since=None, doing=None) for w in ('you', 'codex', 'claude')}


def data(status=None, n=40):
    return dict(now=NOW, events=events(n), status=status or idle(), codex_context_tokens=None)


def busy_status():
    st = idle()
    st['codex'] = dict(last=NOW - 2, active=True, limited=False, since=NOW - 214, doing='pytest -q',
                       tasks=[dict(since=NOW - 214, doing='pytest -q', kind='turn')])
    st['claude'] = dict(last=NOW - 1, active=True, limited=False, since=NOW - 300, doing='Edit: a.py',
                        tasks=[dict(since=NOW - 62, doing='Edit: a.py', kind='delegated'),
                               dict(since=NOW - 30, doing='Bash: tests', kind='delegated'),
                               dict(since=None, doing='Read: README', kind='turn')])
    return st


class FooterTests(unittest.TestCase):
    def test_idle_has_no_footer(self):
        self.assertEqual(tui.footer(data(), 100, 30, NOW), [])

    def test_stale_active_flag_goes_idle(self):
        st = busy_status()
        st['codex']['last'] = st['claude']['last'] = NOW - 500   # fetches stopped long ago
        self.assertEqual(tui.footer(dict(data(st), now=NOW - 500), 100, 30, NOW), [])
        self.assertEqual(tui.footer(dict(data(st), now=None), 100, 30, NOW), [])   # no snapshot time

    def test_fresh_snapshot_keeps_timers_after_silence(self):
        st = busy_status()
        st['codex']['last'] = st['claude']['last'] = NOW - 200   # silent >90s, turns still open
        foot = [vis(l) for l in tui.footer(dict(data(st), now=NOW - 1), 120, 40, NOW) if l]
        self.assertEqual(len(foot), 4)
        self.assertIn('Codex turn 3m 34s', foot[0])
        self.assertIn('Claude turn time unknown', foot[3])
        self.assertIn('●', vis(tui.header(dict(data(st), now=NOW - 1), 120, True, False, NOW)[0]))

    def test_multiple_codex_turns_do_not_claim_delegated(self):
        st = busy_status()
        st['codex']['tasks'] = [dict(since=NOW - 50, doing='new', kind='turn'),
                                dict(since=NOW - 214, doing='old', kind='turn')]
        foot = [vis(l) for l in tui.footer(data(st), 120, 40, NOW) if l]
        self.assertEqual(len(foot), 5)
        self.assertFalse(any('└' in l for l in foot))
        self.assertEqual(sum('Claude task for Codex' in l for l in foot), 2)

    def test_nested_concurrent_and_unknown_time(self):
        foot = [vis(l) for l in tui.footer(data(busy_status()), 120, 40, NOW) if l]
        self.assertEqual(len(foot), 4)
        self.assertIn('Codex turn 3m 34s', foot[0])
        self.assertIn('└', foot[1]); self.assertIn('Claude task for Codex 1m 02s', foot[1])
        self.assertIn('└', foot[2]); self.assertIn('30s', foot[2])
        self.assertIn('Claude turn time unknown', foot[3])
        self.assertNotIn('└', foot[3])     # Claude's own session is not nested under Codex
        self.assertFalse(any('working' in l for l in foot))

    def test_delegated_without_codex_turn_is_not_nested(self):
        st = busy_status()
        st['codex'] = idle()['codex']
        foot = [vis(l) for l in tui.footer(data(st), 120, 40, NOW) if l]
        self.assertFalse(any('Codex turn' in l or '└' in l for l in foot))
        self.assertTrue(any('Claude task for Codex' in l for l in foot))

    def test_fallback_without_tasks(self):
        st = idle()
        st['claude'] = dict(last=NOW - 1, active=True, limited=False, since=NOW - 5, doing='Edit: x')
        foot = [vis(l) for l in tui.footer(data(st), 80, 30, NOW) if l]
        self.assertEqual(len(foot), 1)
        self.assertIn('· Edit: x', foot[0])
        self.assertIn('Claude turn 5s', foot[0])

    def test_cap_in_small_window(self):
        foot = tui.footer(data(busy_status()), 40, 8, NOW)
        self.assertEqual(len(foot), 1)
        self.assertIn('+3 more', vis(foot[0]))
        self.assertLessEqual(width(foot[0]), 40)
        mid = [vis(l) for l in tui.footer(data(busy_status()), 60, 14, NOW) if l]
        self.assertEqual(len(mid), 2)
        self.assertIn('Codex turn', mid[0]); self.assertIn('+3 more running', mid[1])


@mock.patch.object(tui.scout, "status", new=lambda: {})
class ComposeTests(unittest.TestCase):
    def setUp(self):
        self.vs = dict(show_work=True, only_hand=False, scroll=0)

    def compose(self, d, cols, rows, body=None):
        return tui.compose(d, cols, rows, self.vs, body or tui.Body(), NOW, SNAP)

    def test_every_size_fits_exactly(self):
        for d in (data(), data(busy_status()), None):
            for cols in (1, 5, 12, 20, 40, 80, 200):
                for rows in (1, 2, 3, 5, 8, 12, 30):
                    scr = self.compose(d, cols, rows)
                    self.assertEqual(len(scr), rows, (cols, rows))
                    for ln in scr:
                        self.assertLessEqual(width(ln), cols, (cols, rows, vis(ln)))

    def test_tiny_pane_keeps_title_and_timer(self):
        scr = [vis(l) for l in self.compose(data(busy_status()), 30, 4)]
        self.assertTrue(scr[0].startswith('crosstalk'))
        self.assertIn('Codex turn', scr[-1])

    def test_scroll_stays_put_when_new_lines_arrive(self):
        body = tui.Body()
        d = data(n=40)
        self.vs['scroll'] = 10
        before = self.compose(d, 80, 20, body)[7:14]
        d2 = dict(d, events=d['events'] + [dict(at=NOW, frm='codex', to='claude', kind='say', text='new')])
        after = self.compose(d2, 80, 20, body)[7:14]
        self.assertEqual(before, after)
        self.assertGreater(self.vs['scroll'], 10)

    def test_quota_rows_and_timers_together(self):
        w = {'pct': 40.0, 'resets_at': NOW + 3600}
        snap = {'codex': w, 'claude': w, 'codex_wk': w, 'claude_wk': w, 'agy_wk': w}
        st = busy_status()
        st['codex']['last'] = st['claude']['last'] = NOW - 200
        scr = [vis(l) for l in tui.compose(dict(data(st), now=NOW - 1), 160, 30, self.vs, tui.Body(), NOW, snap)]
        self.assertTrue(scr[0].startswith('crosstalk'))
        self.assertIn('[q] quit', scr[1])
        self.assertEqual(sum('%' in l for l in scr[2:5]), 3)
        self.assertTrue(scr[2].startswith('Codex'))
        self.assertTrue(scr[3].startswith('Claude'))
        self.assertTrue(scr[4].startswith('Antigravity'))
        self.assertIn('5h unavailable', scr[4])
        self.assertTrue(set(scr[5]) <= {'─'})
        self.assertIn('Codex turn 3m 34s', scr[-4])
        self.assertIn('Claude turn time unknown', scr[-1])

    def test_scroll_is_clamped(self):
        self.vs['scroll'] = 10 ** 6
        self.compose(data(n=5), 80, 20)
        self.assertLess(self.vs['scroll'], 100)


class BodyCacheTests(unittest.TestCase):
    def test_rewrap_only_on_change(self):
        body, d = tui.Body(), data()
        with mock.patch.object(tui, 'build_lines', wraps=tui.build_lines) as bl:
            for _ in range(5):
                body.get(dict(d, status=busy_status()), 80, True, False)   # fresh dict, same events
            self.assertEqual(bl.call_count, 1)
            body.get(d, 60, True, False)
            body.get(d, 60, False, False)
            body.get(dict(d, events=d['events'][1:]), 60, False, False)
            self.assertEqual(bl.call_count, 4)


@mock.patch.object(tui.scout, "status", new=lambda: {})
class ScreenTests(unittest.TestCase):
    def test_incremental_rows_no_clear(self):
        out = io.StringIO()
        s = tui.Screen(out)
        s.draw(['a', 'b', 'c'], (10, 3))
        self.assertIn('\x1b[2J', out.getvalue())
        out.seek(0); out.truncate()
        self.assertEqual(s.draw(['a', 'B', 'c'], (10, 3)), 1)
        self.assertNotIn('\x1b[2J', out.getvalue())
        self.assertIn('\x1b[2;1HB', out.getvalue())
        out.seek(0); out.truncate()
        self.assertEqual(s.draw(['a', 'B', 'c'], (10, 3)), 0)
        self.assertEqual(out.getvalue(), '')
        s.draw(['a', 'B'], (10, 2))          # resize: full repaint
        self.assertIn('\x1b[2J', out.getvalue())

    def test_idle_frames_touch_only_clock_row(self):
        out, vs, body = io.StringIO(), dict(show_work=True, only_hand=False, scroll=0), tui.Body()
        s, d = tui.Screen(out), data()
        s.draw(tui.compose(d, 80, 24, vs, body, NOW, SNAP), (80, 24))
        self.assertLessEqual(s.draw(tui.compose(d, 80, 24, vs, body, NOW + 1, SNAP), (80, 24)), 1)

    def test_timer_frames_touch_only_footer_and_clock(self):
        out, vs, body = io.StringIO(), dict(show_work=True, only_hand=False, scroll=0), tui.Body()
        s, d = tui.Screen(out), data(busy_status())
        s.draw(tui.compose(d, 100, 30, vs, body, NOW, SNAP), (100, 30))
        self.assertLessEqual(s.draw(tui.compose(d, 100, 30, vs, body, NOW + 1, SNAP), (100, 30)), 5)

    def test_frame_cost_is_small(self):
        d, vs, body = data(busy_status(), n=400), dict(show_work=True, only_hand=False, scroll=0), tui.Body()
        s = tui.Screen(io.StringIO())
        tui.compose(d, 120, 50, vs, body, NOW, SNAP)
        t = time.perf_counter()
        for k in range(50):
            s.draw(tui.compose(d, 120, 50, vs, body, NOW + k, SNAP), (120, 50))
        self.assertLess((time.perf_counter() - t) / 50, 0.02)


class FitAndKeysTests(unittest.TestCase):
    def test_fit_keeps_ansi_and_wide_chars(self):
        s = '\x1b[1mhello\x1b[0m 漢字漢字'
        self.assertEqual(vis(tui.fit(s, 7)), 'hello ')    # a wide char never straddles the edge
        self.assertTrue(tui.fit(s, 7).startswith('\x1b[1m'))
        self.assertEqual(tui.fit('abc', 0), '')
        self.assertEqual(tui.fit('abc', 10), 'abc')

    def test_keys_split_chunks(self):
        self.assertEqual(list(tui.keys('k\x1b[Aj\x1b[B\x1b[5~gq\x1b[C')),
                         ['up', 'up', 'down', 'down', 'pgup', 'latest', 'quit'])
        vs = dict(show_work=True, only_hand=False, scroll=0)
        for a in ('up', 'up', 'down', 'work', 'hand', 'pgup'):
            tui.apply_key(a, vs, 10)
        self.assertEqual(vs, dict(show_work=False, only_hand=True, scroll=13))


if __name__ == '__main__':
    unittest.main()
