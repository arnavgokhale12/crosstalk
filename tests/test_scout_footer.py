import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import tui  # noqa: E402

NOW = 1_800_000_000.0
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def vis(s):
    return ANSI.sub('', s)


def ts(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def verb(who):
    """The playful word a running row shows after its timer at NOW ('' with reduced motion)."""
    return '' if tui.reduced_motion() else f' {tui.activity_verb(who, NOW)}…'


def rec(state='running', provider=None, started=NOW - 42, finished=None):
    r = {'state': state, 'started': ts(started) if isinstance(started, float) else started}
    if provider is not None:
        r['provider'] = provider
    if finished is not None:
        r['finished'] = ts(finished) if isinstance(finished, float) else finished
    return r


def data(codex=False, claude=False, codex2=False):
    st = {a: dict(last=NOW - 600, active=False, limited=False, since=None, doing=None)
          for a in ('you', 'codex', 'claude')}
    if codex:
        st['codex'].update(last=NOW - 1, active=True,
                           tasks=[dict(since=NOW - 300, doing='planning', kind='turn')])
    if codex2:
        st['codex']['tasks'].append(dict(since=NOW - 30, doing='second', kind='turn'))
    if claude:
        st['claude'].update(last=NOW - 1, active=True,
                            tasks=[dict(since=NOW - 120, doing='editing', kind='delegated')])
    return {'status': st, 'now': NOW}


class ScoutRow(unittest.TestCase):
    def row(self, r, width=100):
        out = tui.scout_row(r, NOW, width, '◐')
        return vis(out) if out else out

    def test_running_default_provider_is_antigravity(self):
        self.assertEqual(self.row(rec()), '◐ Antigravity scout 42s' + verb('agy'))

    def test_running_routed_providers(self):
        self.assertEqual(self.row(rec(provider='codex')), '◐ Codex scout 42s' + verb('codex'))
        self.assertEqual(self.row(rec(provider='claude')), '◐ Claude scout 42s' + verb('claude'))
        self.assertEqual(self.row(rec(provider='routing')), '◐ Scout routing 42s' + verb('script'))

    def test_routing_uses_script_color(self):
        raw = tui.scout_row(rec(provider='routing'), NOW, 100, '◐')
        self.assertTrue(raw.startswith(tui.fg('script', True)))

    def test_done_freezes_duration(self):
        r = rec('done', started=NOW - 100, finished=NOW - 30)
        self.assertEqual(self.row(r), '✓ Antigravity scout done in 1m 10s')

    def test_failed_marker(self):
        r = rec('failed', provider='codex', started=NOW - 20, finished=NOW - 5)
        self.assertEqual(self.row(r), '× Codex scout failed in 15s')

    def test_expires_after_two_minutes(self):
        self.assertIsNotNone(self.row(rec('done', started=NOW - 200, finished=NOW - 120)))
        self.assertIsNone(self.row(rec('done', started=NOW - 200, finished=NOW - 121)))
        self.assertIsNone(self.row(rec('failed', started=NOW - 900, finished=NOW - 600)))

    def test_malformed_stamps(self):
        for bad in ('', 'yesterday', '2027-01-15 08:00:00', '2027-13-40T99:00:00Z', None, 12345):
            with self.subTest(started=bad):
                self.assertIsNone(self.row(rec(started=bad)))
        self.assertIsNone(self.row({'state': 'running'}))                 # missing started
        self.assertIsNone(self.row(rec('done')))                          # missing finished
        self.assertIsNone(self.row(rec('done', finished='garbage')))

    def test_impossible_ordering(self):
        self.assertIsNone(self.row(rec(started=NOW + 60)))                 # starts in the future
        self.assertIsNone(self.row(rec('done', started=NOW - 10, finished=NOW - 20)))
        self.assertIsNone(self.row(rec('done', started=NOW - 10, finished=NOW + 5)))

    def test_unknown_state_or_provider(self):
        self.assertIsNone(self.row(rec('idle')))
        self.assertIsNone(self.row({}))
        self.assertIsNone(self.row(rec(provider='gemini')))

    def test_small_width_fits(self):
        for width in (1, 5, 12, 20):
            with self.subTest(width=width):
                out = self.row(rec(provider='claude'), width)
                self.assertLessEqual(len(out), width)


class FooterScout(unittest.TestCase):
    def foot(self, d, r, width=100, rows=30):
        return [vis(l) for l in tui.footer(d, width, rows, NOW, r) if l]

    def test_idle_without_scout_is_empty(self):
        self.assertEqual(tui.footer(data(), 100, 30, NOW, None), [])
        self.assertEqual(tui.footer(data(), 100, 30, NOW, {}), [])

    def test_scout_alone(self):
        lines = self.foot(data(), rec())
        self.assertEqual([l for l in lines if l], ['◐ Antigravity scout 42s' + verb('agy')])

    def test_concurrent_codex_claude_and_scout(self):
        lines = [l for l in self.foot(data(codex=True, claude=True), rec(provider='codex')) if l]
        self.assertEqual(len(lines), 3)
        self.assertIn('Codex turn 5m 00s', lines[0])
        self.assertIn('Claude task for Codex 2m 00s', lines[1])
        self.assertIn('Codex scout 42s', lines[2])

    def test_done_scout_alongside_agents(self):
        r = rec('done', provider='claude', started=NOW - 60, finished=NOW - 10)
        lines = [l for l in self.foot(data(codex=True, claude=True), r) if l]
        self.assertEqual(lines[-1], '✓ Claude scout done in 50s')

    def test_expired_scout_not_shown(self):
        r = rec('failed', started=NOW - 400, finished=NOW - 300)
        lines = [l for l in self.foot(data(codex=True), r) if l]
        self.assertEqual(len(lines), 1)
        self.assertNotIn('scout', ' '.join(lines))

    def test_malformed_scout_does_not_break_footer(self):
        lines = [l for l in self.foot(data(codex=True), rec(started='nope')) if l]
        self.assertEqual(len(lines), 1)
        self.assertIn('Codex turn', lines[0])

    def test_running_scout_survives_small_window(self):
        # Two Codex turns + delegated Claude task + running scout; rows=15 -> cap 3 (2 kept + overflow).
        lines = self.foot(data(codex=True, claude=True, codex2=True), rec(), rows=15)
        self.assertEqual(len(lines), 3)
        self.assertIn('Codex turn 5m 00s', lines[0])
        self.assertIn('Antigravity scout 42s', lines[1])
        self.assertNotIn('Claude task', ' '.join(lines))
        self.assertIn('+2 more running', lines[2])

    def test_finished_scout_dropped_first_in_small_window(self):
        r = rec('done', started=NOW - 60, finished=NOW - 10)
        lines = self.foot(data(codex=True, claude=True, codex2=True), r, rows=15)   # cap 3, 4 items
        joined = ' '.join(lines)
        self.assertIn('Claude task for Codex', joined)
        self.assertNotIn('scout', joined)
        self.assertIn('+2 more running', lines[-1])

    def test_single_line_cap(self):
        lines = self.foot(data(codex=True), rec(), width=40, rows=6)        # cap 1
        self.assertEqual(len(lines), 1)
        self.assertIn('+1 more', lines[0])
        self.assertLessEqual(len(lines[0]), 40)

    def test_small_width_lines_fit(self):
        for line in self.foot(data(codex=True, claude=True), rec(provider='routing'), width=18):
            self.assertLessEqual(len(line), 18)


if __name__ == '__main__':
    unittest.main()
