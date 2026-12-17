"""Antigravity 5h row and the footer sheen. Offline and deterministic: fixed clocks, no agents."""
import io
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import tui  # noqa: E402

NOW = 1_800_000_000.0
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
RGBESC = re.compile(r'\x1b\[1;38;2;(\d+);(\d+);(\d+)m')


def vis(s):
    return ANSI.sub('', s)


def width(s):
    return sum(tui._cw(c) for c in vis(s))


def w(pct, reset=3600):
    return {'pct': pct, 'resets_at': NOW + reset, 'seen_at': NOW - 30}


def stamp(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def scout(state='running', provider='agy'):
    r = dict(state=state, provider=provider, started=stamp(NOW - 42))
    if state != 'running':
        r['finished'] = stamp(NOW - 10)
    return r


def status(codex=False, claude=False):
    st = {a: dict(last=NOW - 600, active=False, limited=False, since=None, doing=None)
          for a in ('you', 'codex', 'claude')}
    if codex:
        st['codex'] = dict(last=NOW - 1, active=True, since=NOW - 300, doing='pytest 漢字 -q',
                           tasks=[dict(since=NOW - 300, doing='pytest 漢字 -q', kind='turn')])
    if claude:
        st['claude'] = dict(last=NOW - 1, active=True, since=NOW - 60, doing='Edit: a.py',
                            tasks=[dict(since=NOW - 60, doing='Edit: a.py', kind='turn')])
    return st


def data(**kw):
    ev = [dict(at=NOW - 100 * i, frm='codex', to='claude', kind='say', text=f'msg {i}') for i in range(20, 0, -1)]
    return dict(now=NOW, events=ev, status=status(**kw), codex_context_tokens=None)


class Motion(unittest.TestCase):
    """Every test starts with motion on unless it says otherwise."""

    def setUp(self):
        p = mock.patch.dict('os.environ', {'CROSSTALK_REDUCED_MOTION': ''})
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch('crosstalk.scout.status', return_value={})
        q.start()
        self.addCleanup(q.stop)

    def compose(self, d, cols=100, rows=30, snap=None, vs=None, now=NOW, record=None):
        vs = vs if vs is not None else dict(show_work=True, only_hand=False, scroll=0)
        snap = snap if snap is not None else {'codex': w(10), 'claude': w(30), 'codex_wk': w(20),
                                              'claude_wk': w(40), 'agy_wk': w(14)}
        with mock.patch('crosstalk.scout.status', return_value=record or {}):
            return tui.compose(d, cols, rows, vs, tui.Body(), now, snap, lead='codex'), vs


class AntigravityFiveHour(Motion):
    def test_row_order_and_aligned_columns(self):
        for cols in (80, 100, 136, 200):
            raw, _ = self.compose(data(), cols, record=scout())
            scr = [vis(l) for l in raw]
            self.assertTrue(scr[0].startswith('crosstalk  ○ You  ○ Codex  ○ Claude  ● Antigravity'))
            self.assertIn('[q] quit', scr[1])
            self.assertTrue(scr[2].startswith('Codex') and '5h' in scr[2] and 'wk' in scr[2])
            self.assertTrue(scr[3].startswith('Claude') and '5h' in scr[3] and 'wk' in scr[3])
            self.assertTrue(scr[4].startswith('Antigravity') and '5h unavailable' in scr[4])
            self.assertIn('wk', scr[4])
            self.assertTrue(set(scr[5]) <= {'─'})
            self.assertFalse(any('scout' in ln or 'secondary' in ln for ln in scr[:6]))
            self.assertIn('Antigravity scout', scr[-1])                # bottom activity kept
            # Aligned separator and weekly column across all three agent rows, with agent colors.
            self.assertEqual(len({ln.index('│') for ln in scr[2:5]}), 1, (cols, scr[2:5]))
            self.assertEqual(len({ln.index('wk') for ln in scr[2:5]}), 1, (cols, scr[2:5]))
            for row, who in zip(raw[2:5], ('codex', 'claude', 'agy')):
                self.assertIn(tui.fg(who, True), row)
            if cols >= 100:
                for ln in scr[2:4]:
                    self.assertIn('█', ln)
                    self.assertEqual(ln.count('↻'), 2, ln)
                self.assertIn('█', scr[4])
                self.assertEqual(scr[4].count('↻'), 1, scr[4])

    def test_never_guesses_from_weekly_or_activity(self):
        for agy_wk in (w(0), w(14), w(99.9), None):
            snap = {'codex': w(10), 'claude': w(30), 'agy_wk': agy_wk}
            row = vis(self.compose(data(), 120, snap=snap, record=scout())[0][4])
            self.assertIn('5h unavailable', row)
            self.assertNotIn('%', row.split('│')[0])
        for bad in ('80', 80, [], 0):
            row = vis(self.compose(data(), 120, snap={'agy': bad})[0][4])
            self.assertIn('5h unavailable', row)

    def test_narrow_prioritizes_percentages_and_small_screens_fit(self):
        scr22 = [vis(l) for l in self.compose(data(), 22)[0]]
        self.assertIn('90%', scr22[2])
        self.assertIn('80%', scr22[2])
        self.assertIn('5h n/a', scr22[4])
        self.assertIn('86%', scr22[4])
        stale = {'codex': dict(w(10), seen_at=NOW - 1200), 'claude': w(30), 'codex_wk': w(20),
                 'claude_wk': w(40), 'agy_wk': w(14)}
        scr36 = [vis(l) for l in self.compose(data(), 36, snap=stale)[0]]
        self.assertIn('90%', scr36[2])
        self.assertIn('stale', scr36[2])
        self.assertIn('80%', scr36[2])
        for cols in (1, 5, 20, 30, 60, 80):
            for rows in (1, 2, 3, 4, 6, 8, 9, 12, 30):
                for d in (data(), data(codex=True, claude=True), None):
                    scr, _ = self.compose(d, cols, rows, record=scout())
                    self.assertEqual(len(scr), rows)
                    for ln in scr:
                        self.assertLessEqual(width(ln), cols, (cols, rows, vis(ln)))
        tiny = [vis(l) for l in self.compose(data(codex=True), 30, 4)[0]]
        self.assertTrue(tiny[0].startswith('crosstalk'))
        self.assertIn('Codex turn', tiny[-1])


class Sheen(Motion):
    def row(self, now=NOW, **kw):
        return tui._row('codex', '', 'Codex turn', NOW - 300, 'pytest 漢字 -q', now, kw.get('width', 80), '◐')

    def test_active_row_moves_but_text_and_width_hold(self):
        plain = vis(self.row())
        r = self.row()
        frames = {r.at(NOW + k * tui.FRAME) for k in range(27)}
        self.assertGreater(len(frames), 5)                 # the light moves
        for f in frames:
            self.assertEqual(vis(f), plain)
            self.assertEqual(width(f), width(plain))
            self.assertTrue(f.startswith(tui.fg('codex', True)))

    def test_widths_hold_at_every_size_and_phase(self):
        for cols in (1, 4, 12, 20, 33, 80, 140):
            r = self.row(width=cols)
            base = tui.fit(vis(r), cols)
            for k in range(30):
                f = r.at(NOW + k * 0.1)
                self.assertEqual(vis(f), base, cols)
                self.assertLessEqual(width(f), cols)

    def test_gentle_lift_and_rest(self):
        base = tui.RGB['codex']
        cap = [round(c + (255 - c) * tui.SHEEN_LIFT) for c in base]
        for k in range(60):
            for m in RGBESC.finditer(tui.sheen('codex', 'Codex turn 5m 00s', NOW + k * 0.05)):
                rgb = [int(x) for x in m.groups()]
                for c, b, top in zip(rgb, base, cap):
                    self.assertTrue(b <= c <= top, rgb)
        rest = tui.sheen('codex', 'Codex turn 5m 00s', NOW + tui.SHEEN_SWEEP + 0.1)
        self.assertEqual(rest, tui.fg('codex', True) + 'Codex turn 5m 00s')   # nothing lit while resting

    def test_steps_between_frames_are_small(self):
        text = 'Codex turn 5m 00s'
        lv = lambda t: [round(max(0.0, 1 - abs(i - p) / tui.SHEEN_RADIUS) ** 2 * tui.SHEEN_STEPS)  # noqa: E731
                        for i in range(len(text))
                        for p in [((t % tui.SHEEN_PERIOD) / tui.SHEEN_SWEEP * (len(text) + 2 * tui.SHEEN_RADIUS)
                                   - tui.SHEEN_RADIUS)]]
        for k in range(16):
            a, b = lv(NOW + k * tui.FRAME), lv(NOW + (k + 1) * tui.FRAME)
            self.assertLessEqual(max(abs(x - y) for x, y in zip(a, b)), 3)   # no jump from dark to peak

    def test_only_running_rows_shimmer(self):
        self.assertIsInstance(self.row(), tui.Live)
        running = tui.scout_row(scout(), NOW, 80, '◐')
        self.assertIsInstance(running, tui.Live)
        for st in ('done', 'failed'):
            r = scout(st)
            done = tui.scout_row(r, NOW, 80, '✓')
            self.assertNotIsInstance(done, tui.Live)
            self.assertEqual(done, tui.scout_row(r, NOW + 0.5, 80, '✓'))     # frozen, unlit
            self.assertIsNone(RGBESC.search(done.replace(tui.fg('agy', True), '')))
        self.assertEqual(tui.footer(data(), 100, 30, NOW), [])                # idle: nothing

    def test_reduced_motion_turns_it_off(self):
        with mock.patch.dict('os.environ', {'CROSSTALK_REDUCED_MOTION': '1'}):
            r = self.row()
            self.assertNotIsInstance(r, tui.Live)
            self.assertEqual(r, self.row(NOW + 0.7))
            self.assertNotIsInstance(tui.scout_row(scout(), NOW, 80, '◐'), tui.Live)
            _, vs = self.compose(data(codex=True, claude=True), record=scout())
            self.assertEqual(vs['live'], [])
        verb = f' {tui.activity_verb("codex", NOW)}…'
        self.assertEqual(vis(r), vis(self.row()).replace(verb, '', 1))      # same text, minus the verb


class ActivityVerbs(Motion):
    def row(self, now, who='codex', label='Codex turn', live=True, width=100):
        return vis(tui._row(who, '', label, NOW - 300, 'pytest -q', now, width, '◐', live=live))

    def test_after_timer_with_literal_label_and_fixed_timer_position(self):
        base = NOW - NOW % tui.VERB_EVERY
        for k in range(6):
            t = base + k * tui.VERB_EVERY
            r = self.row(t)
            timer = tui.dur(NOW - 300, t)
            self.assertEqual(r, f'◐ Codex turn {timer} {tui.activity_verb("codex", t)}… · pytest -q')
            self.assertEqual(r.index(timer), len('◐ Codex turn '))

    def test_rotates_every_15s_and_stable_within_window(self):
        base = NOW - NOW % 15
        for who in ('codex', 'claude', 'agy', 'script'):
            words = [tui.activity_verb(who, base + 15 * k) for k in range(8)]
            self.assertTrue(all(a != b for a, b in zip(words, words[1:])), (who, words))
            self.assertGreater(len(set(words)), 6)
            for t in (0, 0.5, 7, 14.99):
                self.assertEqual(tui.activity_verb(who, base + t), words[0])
        self.assertEqual(len({tui.activity_verb(a, base) for a in ('codex', 'claude', 'agy', 'script')}), 4)

    def test_running_scout_gets_verb_completed_and_reduced_motion_do_not(self):
        verb = tui.activity_verb('agy', NOW)
        running = vis(tui.scout_row(scout(), NOW, 100, '◐'))
        self.assertTrue(running.startswith('◐ Antigravity scout 42s ' + verb + '…'), running)
        for st in ('done', 'failed'):
            done = vis(tui.scout_row(scout(st), NOW, 100, '✓'))
            self.assertFalse(any(v in done for v in tui.VERBS), done)
        self.assertFalse(any(v in self.row(NOW, live=False) for v in tui.VERBS))
        with mock.patch.dict('os.environ', {'CROSSTALK_REDUCED_MOTION': '1'}):
            self.assertFalse(any(v in self.row(NOW) for v in tui.VERBS))
            self.assertFalse(any(v in vis(tui.scout_row(scout(), NOW, 100, '◐')) for v in tui.VERBS))

    def test_narrow_rows_fit_and_drop_verb_before_timer(self):
        for cols in (1, 10, 20, 24, 30, 40):
            r = self.row(NOW, width=cols)
            self.assertLessEqual(width(r), cols)
        self.assertEqual(self.row(NOW, width=20), '◐ Codex turn 5m 00s')


class CachedFrames(Motion):
    def test_live_rows_are_the_active_footer_only(self):
        scr, vs = self.compose(data(codex=True, claude=True), record=scout('done'))
        rows = [i for i, _, _ in vs['live']]
        self.assertEqual(len(rows), 2)
        self.assertEqual([vis(scr[i]).split(' ')[1] for i in rows], ['Codex', 'Claude'])
        self.assertIn('done in', vis(scr[-1]))
        self.assertNotIn(len(scr) - 1, rows)                                   # completed scout unlit
        _, vs = self.compose(data())
        self.assertEqual(vs['live'], [])

    def test_shimmer_repaints_only_active_rows(self):
        out = io.StringIO()
        s = tui.Screen(out)
        scr, vs = self.compose(data(codex=True), record=scout())
        s.draw(scr, (100, 30))
        live = {i for i, _, _ in vs['live']}
        self.assertEqual(len(live), 2)                                         # Codex turn + running scout
        changed = 0
        for k in range(1, 9):
            frame = tui.shimmer(scr, vs, NOW + k * tui.FRAME)
            self.assertEqual([i for i in range(len(scr)) if frame[i] != scr[i] and i not in live], [])
            self.assertEqual([vis(l) for l in frame], [vis(l) for l in scr])
            for ln in frame:
                self.assertLessEqual(width(ln), 100)
            changed = max(changed, s.draw(frame, (100, 30)))
        self.assertLessEqual(changed, 2)
        self.assertGreater(changed, 0)

    def test_shimmer_reads_nothing(self):
        scr, vs = self.compose(data(codex=True), record=scout())
        with mock.patch('crosstalk.scout.status', side_effect=AssertionError('read')), \
                mock.patch('crosstalk.usage.snapshot', side_effect=AssertionError('read')), \
                mock.patch.object(tui, 'fetch', side_effect=AssertionError('read')):
            tui.shimmer(scr, vs, NOW + 0.3)

    def test_overflow_line_keeps_sheen_and_counter(self):
        foot = tui.footer(data(codex=True, claude=True), 40, 8, NOW, scout())
        self.assertEqual(len(foot), 1)
        self.assertIsInstance(foot[0], tui.Live)
        for k in range(10):
            f = foot[0].at(NOW + k * 0.2)
            self.assertIn('+2 more', vis(f))
            self.assertLessEqual(width(f), 40)
            self.assertEqual(vis(f), vis(foot[0]))

    def test_frame_rate_is_about_nine(self):
        self.assertAlmostEqual(1 / tui.FRAME, 9)


if __name__ == '__main__':
    unittest.main()
