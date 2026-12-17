import json
import re
import subprocess
import sys
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import agy_usage, tui  # noqa: E402

NOW = 1_800_000_000.0
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
RESET_ISO = '2026-12-23T23:54:53Z'
RESET = datetime.fromisoformat(RESET_ISO.replace('Z', '+00:00')).timestamp()
SAMPLE = {"status": "SUCCESS", "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.8631, "reset_time": RESET_ISO}]}]}}}
AGENTS = 'crosstalk  ○ You  ○ Codex  ○ Claude  ○ Antigravity'


def vis(s):
    return ANSI.sub('', s)


def w(pct, reset=3600, seen=NOW - 30):
    return {'pct': pct, 'resets_at': NOW + reset, 'seen_at': seen}


def data(tok=None):
    st = {a: dict(last=NOW - 600, active=False, limited=False, since=None, doing=None)
          for a in ('you', 'codex', 'claude')}
    ev = [dict(at=NOW - 100 * i, frm='codex', to='claude', kind='say', text=f'msg {i}') for i in range(20, 0, -1)]
    return dict(now=NOW, events=ev, status=st, codex_context_tokens=tok)


def no_agy(*a, **k):
    raise AssertionError('agy must not be called here')


class NoAgy(unittest.TestCase):
    """Every test: agy is never located or run for real."""

    def setUp(self):
        for target in ('crosstalk.agy_usage.subprocess.run', 'crosstalk.agy_usage.shutil.which',
                       'crosstalk.scout.subprocess.run'):
            p = mock.patch(target, side_effect=no_agy)
            p.start()
            self.addCleanup(p.stop)


class ReadQuota(NoAgy):
    def run_with(self, stdout='', code=0, exc=None, which='/bin/agy'):
        with mock.patch('crosstalk.agy_usage.shutil.which', return_value=which), \
                mock.patch('crosstalk.agy_usage.subprocess.run') as run:
            if exc:
                run.side_effect = exc
            else:
                run.return_value = subprocess.CompletedProcess([], code, stdout, '')
            return agy_usage.read_quota(now=NOW), run

    def test_installed_sample_gives_86_left(self):
        e, run = self.run_with(json.dumps(SAMPLE))
        self.assertEqual(set(e), {'pct', 'seen_at', 'resets_at'})
        self.assertAlmostEqual(e['pct'], 13.69)
        self.assertEqual(round(100 - e['pct']), 86)
        self.assertEqual(e['seen_at'], NOW)
        self.assertEqual(e['resets_at'], RESET)
        cmd, kw = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(cmd, ['/bin/agy', 'usage', '--json'])   # quota query only, no prompt
        self.assertEqual(kw['timeout'], agy_usage.TIMEOUT)
        self.assertIs(kw['stdin'], subprocess.DEVNULL)

    def test_absent_cli_returns_none_without_running(self):
        with mock.patch('crosstalk.agy_usage.shutil.which', return_value=None):
            self.assertIsNone(agy_usage.read_quota())

    def test_timeout_error_and_bad_output_return_none(self):
        self.assertIsNone(self.run_with(exc=subprocess.TimeoutExpired('agy', 10))[0])
        self.assertIsNone(self.run_with(exc=OSError('boom'))[0])
        self.assertIsNone(self.run_with(json.dumps(SAMPLE), code=1)[0])
        self.assertIsNone(self.run_with('not json')[0])
        self.assertIsNone(self.run_with(json.dumps(dict(SAMPLE, status='ERROR')))[0])

    def test_only_the_gemini_weekly_bucket(self):
        other = json.loads(json.dumps(SAMPLE))
        b = other['command']['data']['groups'][0]['buckets']
        b[0]['id'] = 'gemini-daily'
        self.assertIsNone(agy_usage.parse(other, NOW))
        b.insert(0, {'id': 'other', 'window': 'weekly', 'remaining_fraction': 0.1, 'reset_time': RESET_ISO})
        b.append(dict(SAMPLE['command']['data']['groups'][0]['buckets'][0]))
        self.assertAlmostEqual(agy_usage.parse(other, NOW)['pct'], 13.69)
        bad = json.loads(json.dumps(SAMPLE))
        bad['command']['data']['groups'][0]['buckets'][0]['remaining_fraction'] = 1.5
        self.assertIsNone(agy_usage.parse(bad, NOW))


class PollerTest(NoAgy):
    def test_keeps_last_reading_on_failure_and_drops_after_reset(self):
        seq = [w(10, reset=100), None, RuntimeError('x')]

        def reader():
            v = seq.pop(0)
            if isinstance(v, Exception):
                raise v
            return v
        p = agy_usage.Poller(reader=reader)
        self.assertIsNone(p.cached(NOW))
        for _ in range(3):
            p.refresh()
        self.assertEqual(p.cached(NOW)['pct'], 10)
        self.assertIsNone(p.cached(NOW + 101))

    def test_single_daemon_thread_and_nonblocking_read(self):
        gate, calls = threading.Event(), []

        def slow():
            calls.append(1)
            gate.wait(5)
            return w(20)
        p = agy_usage.Poller(interval=300, reader=slow)
        try:
            p.start()
            t = p._thread
            p.start()
            self.assertIs(p._thread, t)
            self.assertTrue(t.daemon)
            self.assertIsNone(p.cached(NOW))      # reading while the query hangs returns at once
            gate.set()
            for _ in range(100):
                if p.cached(NOW):
                    break
                threading.Event().wait(0.01)
            self.assertEqual(p.cached(NOW)['pct'], 20)
            self.assertEqual(len(calls), 1)       # next refresh only after the interval
            self.assertEqual(agy_usage.INTERVAL, 300)
        finally:
            p.stop()


class Layout(NoAgy):
    def compose(self, cols, rows=30, agy='absent', state=None, tok=None, scroll=0):
        s = {'codex': w(10), 'codex_wk': w(20), 'claude': w(30), 'claude_wk': w(40)}
        if agy != 'absent':
            s['agy_wk'] = agy
        vs = dict(show_work=True, only_hand=False, scroll=scroll)
        with mock.patch('crosstalk.scout.status', return_value={'state': state} if state else {}):
            return [vis(l) for l in tui.compose(data(tok), cols, rows, vs, tui.Body(), NOW, s, lead='codex')]

    def test_widths_show_full_names_meter_and_rows(self):
        e = {'pct': 13.69, 'seen_at': NOW - 30, 'resets_at': NOW + 5 * 86400}
        for cols in (80, 100, 136):
            for tok in (None, 123456):
                scr = self.compose(cols, agy=e, state='running', tok=tok)
                self.assertTrue(scr[0].startswith(AGENTS.replace('○ Antigravity', '● Antigravity')), (cols, scr[0]))
                if tok and cols >= 100:
                    self.assertIn('Codex last input 123k', scr[0])
                if cols >= 100:
                    self.assertIn('[q] quit · all + work ·', scr[1])
                self.assertTrue(scr[2].startswith('Codex') and '5h' in scr[2] and 'wk' in scr[2], scr[2])
                self.assertTrue(scr[3].startswith('Claude') and '5h' in scr[3] and 'wk' in scr[3], scr[3])
                self.assertTrue(scr[4].startswith('Antigravity') and '5h unavailable' in scr[4], scr[4])
                self.assertIn('wk', scr[4])
                self.assertIn('86%', scr[4])
                if cols >= 100:
                    self.assertIn('86% left', scr[4])
                    self.assertIn('↻', scr[4])
                self.assertFalse(any('scout' in ln or 'secondary' in ln for ln in scr[:6]))
                self.assertTrue(set(scr[5]) <= {'─'}, scr[5])
                for ln in scr:
                    self.assertLessEqual(len(ln), cols)

    def test_idle_and_absent_still_listed(self):
        with mock.patch('crosstalk.agy_usage.cached', return_value=None) as cached:
            for cols in (80, 100, 136):
                scr = self.compose(cols)
                self.assertTrue(scr[0].startswith(AGENTS), scr[0])
                self.assertIn('Antigravity', scr[4])
                self.assertIn('5h unavailable', scr[4])
                self.assertIn('wk unavailable', scr[4])
                self.assertFalse(any('scout' in ln for ln in scr[:6]))
            cached.assert_called()

    def test_scout_status_states(self):
        for st in ('running', 'done', 'failed'):
            scr = self.compose(100, agy=None, state=st)
            self.assertFalse(any('scout' in ln or 'secondary' in ln for ln in scr[:6]))
            self.assertEqual('●' if st == 'running' else '○', scr[0][len(AGENTS) - len('Antigravity') - 2])

    def test_stale_reading_is_labelled(self):
        scr = self.compose(136, agy={'pct': 13.69, 'seen_at': NOW - 3600, 'resets_at': NOW + 86400})
        self.assertIn('stale', scr[4])

    def test_header_also_lists_antigravity(self):
        self.assertTrue(vis(tui.header(data(), 80, True, False, NOW)[0]).startswith(AGENTS))

    def test_compose_never_runs_agy_and_reads_cache(self):
        with mock.patch('crosstalk.agy_usage.read_quota', side_effect=no_agy):
            agy_usage._poller._entry = {'pct': 13.69, 'seen_at': NOW - 30, 'resets_at': NOW + 86400}
            try:
                scr = self.compose(100)
            finally:
                agy_usage._poller._entry = None
        self.assertIn('86% left', scr[4])

    def test_tiny_panes_fit(self):
        for cols in (1, 30, 80, 100, 136):
            for rows in (1, 4, 8, 30):
                scr = self.compose(cols, rows, agy=None, state='done', scroll=3)
                self.assertEqual(len(scr), rows)
                for ln in scr:
                    self.assertLessEqual(len(ln), cols)


if __name__ == '__main__':
    unittest.main()
