import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import usage  # noqa: E402

RGB = {'codex': (96, 165, 250), 'claude': (232, 128, 88)}
NOW = 1_800_000_000.0
_ISO = tempfile.TemporaryDirectory()      # nothing below touches real ~/.claude, ~/.codex or caches


def setUpModule():
    usage.CLAUDE_PROJECTS = Path(_ISO.name, 'projects')
    usage.CODEX_HOME = Path(_ISO.name, 'codex')
    os.environ['CROSSTALK_USAGE_DIR'] = str(Path(_ISO.name, 'state'))
    os.environ['CROSSTALK_CLAUDE_USAGE'] = str(Path(_ISO.name, 'state', 'claude-usage.json'))


def tearDownModule():
    os.environ.pop('CROSSTALK_USAGE_DIR', None)
    os.environ.pop('CROSSTALK_CLAUDE_USAGE', None)
    _ISO.cleanup()


def token_line(primary, secondary=None, limit_id='codex', ts='2027-01-15T08:00:00Z'):
    rl = {'limit_id': limit_id, 'primary': primary, 'secondary': secondary}
    return json.dumps({'timestamp': ts, 'type': 'event_msg',
                       'payload': {'type': 'token_count', 'info': None, 'rate_limits': rl}})


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        usage._file_cache.clear()
        usage.CODEX_HOME = Path(self.tmp.name)
        self.dir = Path(self.tmp.name, 'sessions/2027/01/15')
        self.dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, lines):
        p = self.dir / name
        p.write_text('\n'.join(lines) + '\n')
        return p

    def test_latest_5h_window(self):
        self.write('rollout-a.jsonl', [
            '{"type":"response_item","payload":{"type":"message"}}',
            token_line({'used_percent': 10.0, 'window_minutes': 300, 'resets_at': NOW + 100}),
            token_line({'used_percent': 30.0, 'window_minutes': 300, 'resets_at': NOW + 3600},
                       {'used_percent': 73.0, 'window_minutes': 10080, 'resets_at': NOW + 99999}),
        ])
        e = usage.codex_5h(NOW)
        self.assertEqual(e['pct'], 30.0)
        self.assertEqual(e['resets_at'], NOW + 3600)

    def test_window_in_secondary_slot(self):
        self.write('rollout-a.jsonl', [token_line({'used_percent': 5, 'window_minutes': 10080, 'resets_at': NOW + 9},
                                                  {'used_percent': 44, 'window_minutes': 300, 'resets_at': NOW + 9})])
        self.assertEqual(usage.codex_5h(NOW)['pct'], 44)

    def test_expired_missing_and_other_limits_are_unavailable(self):
        self.assertIsNone(usage.codex_5h(NOW))
        self.write('rollout-a.jsonl', [token_line({'used_percent': 30, 'window_minutes': 300, 'resets_at': NOW - 1})])
        self.assertIsNone(usage.codex_5h(NOW))
        usage._file_cache.clear()
        self.write('rollout-a.jsonl', [token_line({'used_percent': 30, 'window_minutes': 10080, 'resets_at': NOW + 9}),
                                       token_line({'used_percent': 9, 'window_minutes': 300, 'resets_at': NOW + 9},
                                                  limit_id='other-model'),
                                       '{"broken'])
        self.assertIsNone(usage.codex_5h(NOW))

    def test_newest_event_wins_across_files(self):
        old = self.write('rollout-a.jsonl', [token_line({'used_percent': 80, 'window_minutes': 300, 'resets_at': NOW + 9},
                                                        ts='2027-01-15T07:30:00Z')])
        self.write('rollout-b.jsonl', [token_line({'used_percent': 20, 'window_minutes': 300, 'resets_at': NOW + 9},
                                                  ts='2027-01-15T07:00:00Z')])
        os.utime(old, (NOW, NOW))
        self.assertEqual(usage.codex_5h(NOW)['pct'], 80)

    def test_weekly_window_from_secondary_10080(self):
        self.write('rollout-a.jsonl', [
            token_line({'used_percent': 30.0, 'window_minutes': 300, 'resets_at': NOW + 3600},
                       {'used_percent': 73.0, 'window_minutes': 10080, 'resets_at': NOW + 99999}),
        ])
        w = usage.codex_windows(NOW)
        self.assertEqual((w['five_hour']['pct'], w['seven_day']['pct']), (30.0, 73.0))
        self.assertEqual(usage.codex_week(NOW)['resets_at'], NOW + 99999)
        self.assertIsNone(usage.codex_week(NOW + 100000))           # expired weekly is unavailable
        self.assertEqual(usage.codex_5h(NOW)['pct'], 30.0)

    def test_weekly_missing_is_unavailable(self):
        self.write('rollout-a.jsonl', [token_line({'used_percent': 30, 'window_minutes': 300, 'resets_at': NOW + 9},
                                                  {'used_percent': 5, 'window_minutes': 1440, 'resets_at': NOW + 9})])
        self.assertIsNone(usage.codex_week(NOW))
        self.assertEqual(usage.codex_5h(NOW)['pct'], 30)


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        usage._file_cache.clear()
        self.path = Path(self.tmp.name, 'c', 'claude-usage.json')
        os.environ['CROSSTALK_CLAUDE_USAGE'] = str(self.path)

    def tearDown(self):
        os.environ['CROSSTALK_CLAUDE_USAGE'] = str(Path(_ISO.name, 'state', 'claude-usage.json'))
        self.tmp.cleanup()

    def test_missing_cache_is_unavailable(self):
        self.assertIsNone(usage.claude_5h(NOW))

    def test_statusline_hook_round_trip(self):
        payload = {'model': {'display_name': 'Opus'}, 'session_id': 'x', 'transcript_path': '/secret',
                   'rate_limits': {'five_hour': {'used_percentage': 42.5, 'resets_at': int(time.time()) + 3600},
                                   'seven_day': {'used_percentage': 10, 'resets_at': int(time.time()) + 86400}}}
        out = io.StringIO()
        usage.statusline(io.StringIO(json.dumps(payload)), out)
        self.assertIn('5h 58% left', out.getvalue())             # remaining, not used
        self.assertIn('wk 90% left · resets ', out.getvalue())
        saved = json.loads(self.path.read_text())
        self.assertEqual(set(saved), {'five_hour', 'seven_day', 'captured_at', 'source', 'version'})
        self.assertNotIn('secret', self.path.read_text())
        self.assertNotIn('Opus', self.path.read_text())
        self.assertEqual(usage.claude_5h()['pct'], 42.5)
        self.assertEqual(usage.claude_week()['pct'], 10)

    def test_old_five_hour_only_cache_still_loads(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({'five_hour': {'used_percentage': 20, 'resets_at': NOW + 60},
                                         'captured_at': NOW - 5, 'source': 'claude-code statusline'}))
        self.assertEqual(usage.claude_5h(NOW)['pct'], 20)
        self.assertIsNone(usage.claude_week(NOW))
        # a weekly-only payload merges in, keeping the still-valid 5h value
        usage.save_claude({'seven_day': {'pct': 64.0, 'resets_at': NOW + 86400}}, now=NOW)
        w = usage.claude_windows(NOW)
        self.assertEqual((w['five_hour']['pct'], w['seven_day']['pct']), (20, 64.0))
        # expired values are dropped on the next write, not carried forward
        usage.save_claude({'seven_day': {'pct': 70.0, 'resets_at': NOW + 86400}}, now=NOW + 61)
        self.assertNotIn('five_hour', json.loads(self.path.read_text()))
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    def test_malformed_cache_is_unavailable(self):
        self.path.parent.mkdir(parents=True)
        for bad in ('{"broken', '[1,2]', '{"five_hour": 5, "seven_day": {"used_percentage": "x", "resets_at": 1}}'):
            usage._file_cache.clear()
            self.path.write_text(bad)
            self.assertEqual(usage.claude_windows(NOW), {'five_hour': None, 'seven_day': None})

    def test_statusline_weekly_only(self):
        payload = {'rate_limits': {'seven_day': {'used_percentage': 25, 'resets_at': int(time.time()) + 86400}}}
        out = io.StringIO()
        usage.statusline(io.StringIO(json.dumps(payload)), out)
        self.assertTrue(out.getvalue().startswith('wk 75% left · resets '), out.getvalue())
        self.assertIsNone(usage.claude_5h())
        self.assertEqual(usage.claude_week()['pct'], 25)

    def test_statusline_without_rate_limits_writes_nothing(self):
        out = io.StringIO()
        usage.statusline(io.StringIO('{"model":{"display_name":"Opus"}}'), out)
        self.assertEqual(out.getvalue(), 'Opus')
        self.assertFalse(self.path.exists())
        usage.statusline(io.StringIO('not json'), io.StringIO())
        self.assertFalse(self.path.exists())

    def test_rate_limit_event_and_expiry(self):
        e = usage.extract_claude({'type': 'rate_limit_event', 'rate_limit_info': {
            'status': 'allowed', 'rateLimitType': 'five_hour', 'utilization': 0.25, 'resetsAt': NOW + 60}})
        self.assertEqual(e['pct'], 25.0)
        usage.save_claude(e, now=NOW)
        self.assertEqual(usage.claude_5h(NOW)['pct'], 25.0)
        self.assertIsNone(usage.claude_5h(NOW + 61))
        self.assertIsNone(usage.extract_claude({'type': 'rate_limit_event',
                                                'rate_limit_info': {'rateLimitType': 'seven_day'}}))
        wk = usage.extract_claude_windows({'type': 'rate_limit_event', 'rate_limit_info': {
            'rateLimitType': 'seven_day', 'utilization': 0.5, 'resetsAt': NOW + 86400}})
        self.assertEqual(wk['seven_day']['pct'], 50.0)
        self.assertEqual(usage.extract_claude_windows({'type': 'rate_limit_event', 'rate_limit_info': {
            'rateLimitType': 'seven_day_opus', 'utilization': 0.5, 'resetsAt': NOW + 86400}}), {})


class RenderTests(unittest.TestCase):
    SNAP = {'codex': {'pct': 30.0, 'resets_at': NOW + 3600}, 'claude': None,
            'codex_wk': {'pct': 73.0, 'resets_at': NOW + 4 * 86400}, 'claude_wk': None}
    _SEEN = __import__('time').time()          # overlay() reads the real clock: a fresh capture time
    FULL = {'codex': {'pct': 30.0, 'resets_at': NOW + 3600, 'seen_at': _SEEN},
            'claude': {'pct': 42.0, 'resets_at': NOW + 7200, 'seen_at': _SEEN},
            'codex_wk': {'pct': 73.0, 'resets_at': NOW + 4 * 86400, 'seen_at': _SEEN},
            'claude_wk': {'pct': 10.0, 'resets_at': NOW + 2 * 86400, 'seen_at': _SEEN}}

    def head(self):
        title = '\x1b[1mcrosstalk\x1b[0m  \x1b[2m○\x1b[0m You  ● Codex  ● Claude   \x1b[2mCodex last input 12k\x1b[0m'
        keys = '\x1b[2m[w] work  [h] handoffs  [j/k] scroll  [g] latest  [q] quit · all + work · 10:07:15 PM\x1b[0m'
        return [title, keys]

    def test_widths(self):
        for w in (80, 120, 160):
            out = usage.overlay(self.head(), w, RGB, self.SNAP)
            for ln in out:
                self.assertLessEqual(usage.vlen(ln), w - 1, (w, ln))
            self.assertIn('70%', usage.ANSI.sub('', out[0]))      # 100 - 30 used
            plain1 = usage.ANSI.sub('', out[1])
            self.assertTrue('Claude' in plain1 and ('unavailable' in plain1 or 'n/a' in plain1), (w, plain1))
            self.assertTrue(out[0].endswith('\x1b[0m'))
        wide = usage.ANSI.sub('', usage.overlay(self.head(), 160, RGB, self.SNAP)[0])
        self.assertIn('↻', wide)
        self.assertIn('5h', wide)
        self.assertIn('70% left', wide)

    def head4(self, note=''):
        return self.head() + [note, '']

    def test_weekly_rows_below_5h(self):
        from datetime import datetime
        day = datetime.fromtimestamp(NOW + 4 * 86400).strftime('%a %-m/%-d')
        for w in (80, 120, 136, 160):
            for note in ('', '\x1b[7m scrolled back 123 lines · g for latest \x1b[0m'):
                out = usage.overlay(self.head4(note), w, RGB, self.FULL)
                plain = [usage.ANSI.sub('', ln) for ln in out]
                for ln in out:
                    self.assertLessEqual(usage.vlen(ln), w - 1, (w, ln))
                self.assertTrue(plain[2].rstrip().endswith(f'↻{day}'), (w, plain[2]))
                self.assertIn('Codex', plain[2])
                self.assertIn('wk', plain[2])
                self.assertIn('27% left', plain[2])
                self.assertIn('Claude', plain[3])
                self.assertIn('90% left', plain[3])
                self.assertIn('█', plain[2] + plain[3])
                self.assertIn('58% left', plain[1])
                self.assertIn('70% left', plain[0])
                if note:
                    self.assertIn('scrolled back 123 lines · g for latest', plain[2])
        out = usage.overlay(self.head4(), 160, RGB, self.FULL)
        cols = {usage.ANSI.sub('', ln).index('% left') for ln in out}
        self.assertEqual(len(cols), 1, cols)                      # columns line up at full width
        # matching colors: Codex rows use Codex blue, Claude rows Claude orange
        self.assertIn('38;2;96;165;250', out[2])
        self.assertIn('38;2;232;128;88', out[3])

    def test_weekly_unavailable(self):
        out = usage.overlay(self.head4(), 120, RGB, {'codex': None, 'claude': None})
        plain = [usage.ANSI.sub('', ln) for ln in out]
        self.assertIn('Codex  wk unavailable', plain[2])
        self.assertIn('Claude wk unavailable', plain[3])

    def test_too_narrow_leaves_line_alone(self):
        h = self.head()
        self.assertEqual(usage.overlay(h, 40, RGB, self.SNAP), h)

    def test_right_aligned(self):
        out = usage.overlay(['abc', 'def'], 120, RGB, {'codex': self.SNAP['codex'], 'claude': self.SNAP['codex']})
        for ln in out:
            self.assertEqual(usage.vlen(ln), 119)

    def test_snapshot_is_cached(self):
        calls = []
        orig = usage.codex_windows
        usage.codex_windows = lambda now=None: calls.append(1) or {}
        try:
            usage._snap.update(at=0.0, val=None)
            usage.snapshot()
            usage.snapshot()
            self.assertEqual(len(calls), 1)
        finally:
            usage.codex_windows = orig
            usage._snap.update(at=0.0, val=None)


def limit_line(ts, text="You've hit your 5-hour limit · resets 10:50pm (America/Chicago)", **over):
    d = {'type': 'assistant', 'timestamp': ts, 'isApiErrorMessage': True, 'error': 'rate_limit',
         'apiErrorStatus': 429, 'message': {'model': '<synthetic>', 'role': 'assistant',
                                            'content': [{'type': 'text', 'text': text}]}}
    d.update(over)
    return json.dumps(d)


class OverrideTests(unittest.TestCase):
    """mark_exhausted / transcript errors force 5h to 0% until reset; weekly untouched."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        usage._file_cache.clear()
        self.saved = (usage.CLAUDE_PROJECTS, usage.CODEX_HOME)
        root = Path(self.tmp.name)
        usage.CLAUDE_PROJECTS = root / 'projects'
        usage.CODEX_HOME = root / 'codex'
        self.state = root / 'state'
        os.environ['CROSSTALK_USAGE_DIR'] = str(self.state)
        os.environ['CROSSTALK_CLAUDE_USAGE'] = str(self.state / 'claude-usage.json')

    def tearDown(self):
        usage.CLAUDE_PROJECTS, usage.CODEX_HOME = self.saved
        os.environ['CROSSTALK_USAGE_DIR'] = str(Path(_ISO.name, 'state'))
        os.environ['CROSSTALK_CLAUDE_USAGE'] = str(Path(_ISO.name, 'state', 'claude-usage.json'))
        self.tmp.cleanup()

    def cache_claude(self, pct, reset, captured):
        usage.save_claude({'five_hour': {'pct': pct, 'resets_at': reset},
                           'seven_day': {'pct': 20.0, 'resets_at': NOW + 86400}}, now=captured)
        usage._file_cache.clear()

    def test_stale_53_cannot_mask_error_and_expires_at_reset(self):
        self.cache_claude(47.0, NOW + 3000, NOW - 1800)            # 53% left, captured 30 min ago
        rec = usage.mark_exhausted('claude', NOW + 1200, now=NOW)
        self.assertEqual(rec['resets_at'], NOW + 1200)
        path = usage.override_path('claude')
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(list(self.state.glob('*.tmp')), [])
        snap = usage.snapshot(NOW + 10)
        self.assertTrue(snap['claude']['exhausted'])
        self.assertEqual(usage.left(snap['claude']), 0.0)
        self.assertEqual(snap['claude_wk']['pct'], 20.0)          # weekly never overridden
        self.assertIsNone(snap['codex'])                           # other agent untouched
        self.assertFalse(usage.is_stale(snap['claude'], NOW + 10))
        after = usage.snapshot(NOW + 1201)                         # reset passed: back to data
        self.assertFalse(after['claude'].get('exhausted'))
        self.assertEqual(after['claude']['pct'], 47.0)

    def test_none_reset_reuses_known_future_reset(self):
        self.cache_claude(47.0, NOW + 3000, NOW - 1800)
        self.assertEqual(usage.mark_exhausted('claude', None, now=NOW)['resets_at'], NOW + 3000)
        self.assertEqual(usage.mark_exhausted('claude', NOW - 5, now=NOW)['resets_at'], NOW + 3000)

    def test_none_reset_without_data_is_unknown_and_bounded(self):
        rec = usage.mark_exhausted('codex', None, now=NOW)
        self.assertIsNone(rec['resets_at'])
        e = usage.snapshot(NOW + 60)['codex']
        self.assertTrue(e['exhausted'])
        self.assertIsNone(e['resets_at'])
        plain = usage.ANSI.sub('', usage.variants('Codex', e, RGB['codex'], now=NOW + 60)[0][1])
        self.assertIn('0% left', plain)
        self.assertIn('↻unknown', plain)
        self.assertIsNone(usage.snapshot(NOW + 5 * 3600)['codex'])   # never longer than a 5h window

    def test_later_window_in_data_ends_override(self):
        usage.mark_exhausted('claude', NOW + 600, now=NOW)
        self.cache_claude(5.0, NOW + 600 + 5 * 3600, NOW + 700)
        self.assertEqual(usage.snapshot(NOW + 700)['claude']['pct'], 5.0)
        usage.clear_exhausted('claude')
        usage.clear_exhausted('claude')                            # idempotent
        self.assertFalse(usage.override_path('claude').exists())

    def test_bad_agent_and_malformed_override(self):
        with self.assertRaises(ValueError):
            usage.mark_exhausted('../x', None, now=NOW)
        self.state.mkdir(parents=True)
        for bad in ('{"broken', '[]', '{"agent":"codex","window":"seven_day","marked_at":1800000000}'):
            usage.override_path('codex').write_text(bad)
            self.assertIsNone(usage.exhausted('codex', NOW))

    def write_log(self, lines, name='s.jsonl', mtime=NOW):
        d = usage.CLAUDE_PROJECTS / '-tmp-proj'
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_text('\n'.join(lines) + '\n')
        os.utime(p, (mtime, mtime))
        return p

    def test_claude_transcript_limit_error(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        tz = ZoneInfo('America/Chicago')
        at = datetime.fromtimestamp(NOW, tz).replace(hour=20, minute=0, second=0, microsecond=0).timestamp()
        reset = datetime.fromtimestamp(at, tz).replace(hour=22, minute=50).timestamp()
        ts = datetime.fromtimestamp(at, ZoneInfo('UTC')).isoformat().replace('+00:00', 'Z')
        self.cache_claude(47.0, reset, at - 3600)                 # stale 53% left
        self.write_log(['{"type":"user","message":{"content":"private prompt"}}', limit_line(ts)], mtime=at)
        e = usage.snapshot(at + 60)['claude']
        self.assertTrue(e['exhausted'])
        self.assertEqual(e['resets_at'], reset)
        self.assertNotIn('private', json.dumps(e))
        self.assertIsNone(usage.snapshot(reset + 1)['claude'])     # error and old window both expired

    def test_transcript_ignores_non_terminal_or_other_events(self):
        ts = '2027-01-15T08:00:00Z'
        at = usage._epoch(ts)
        self.write_log([
            limit_line(ts, text="You've hit your weekly limit · resets Mon 9am"),      # weekly: never
            limit_line(ts, error='server_error'),
            limit_line(ts, isApiErrorMessage=False),
            limit_line(ts, message={'model': 'claude-opus', 'content': [{'type': 'text', 'text':
                       "You've hit your 5-hour limit · resets 10:50pm"}]}),          # a quote, not the error
            '{"broken',
        ], mtime=at)
        self.assertIsNone(usage.claude_log_override(at + 60))
        # unparseable reset -> unknown, bounded to 5h after the error
        usage._file_cache.clear()
        self.write_log([limit_line(ts, text="You've hit your 5-hour limit")], mtime=at)
        o = usage.claude_log_override(at + 60)
        self.assertIsNone(o['resets_at'])
        self.assertIsNone(usage.exhausted('claude', at + 5 * 3600 + 1))
        # transcripts older than 5h are not even opened
        self.assertIsNone(usage.claude_log_override(at + 6 * 3600))

    def test_transcript_tail_is_bounded(self):
        ts = '2027-01-15T08:00:00Z'
        at = usage._epoch(ts)
        self.write_log([limit_line(ts, text="You've hit your 5-hour limit"), 'x' * (usage.LOG_TAIL + 10)], mtime=at)
        self.assertIsNone(usage.claude_log_override(at + 60))


class StaleTests(unittest.TestCase):
    def entry(self, age):
        return {'pct': 47.0, 'resets_at': NOW + 3600, 'seen_at': NOW - age, 'source': 't'}

    def test_label_after_ten_minutes(self):
        self.assertFalse(usage.is_stale(self.entry(599), NOW))
        self.assertTrue(usage.is_stale(self.entry(601), NOW))
        self.assertTrue(usage.is_stale({'pct': 1, 'resets_at': NOW + 9}, NOW))    # no capture time: not fresh
        self.assertTrue(usage.is_stale(self.entry(-3600), NOW))                     # stamped an hour ahead
        self.assertFalse(usage.is_stale(self.entry(-30), NOW))                      # small clock skew is fine
        self.assertFalse(usage.is_stale({'pct': 100, 'resets_at': NOW + 9, 'exhausted': True}, NOW))

    def test_header_keeps_percentage_and_narrow_keeps_label(self):
        snap = {'codex': self.entry(30), 'claude': self.entry(1200)}
        head = ['\x1b[1mcrosstalk\x1b[0m  You  Codex  Claude', 'keys']
        for w in (60, 80, 120, 160):
            out = usage.overlay(head, w, RGB, snap, now=NOW)
            plain = [usage.ANSI.sub('', ln) for ln in out]
            for ln in out:
                self.assertLessEqual(usage.vlen(ln), w - 1, (w, ln))
            self.assertNotIn('stale', plain[0])
            self.assertIn('stale', plain[1], (w, plain[1]))
            self.assertIn('53%', plain[1], (w, plain[1]))
        opts = usage.variants('Claude', self.entry(1200), RGB['claude'], now=NOW)
        self.assertEqual(usage.ANSI.sub('', opts[-1][1]), 'Claude 5h stale')
        self.assertEqual(usage.ANSI.sub('', opts[-2][1]), 'Claude 5h 53% stale')

    def test_report_marks_stale_and_limit(self):
        saved = usage.snapshot
        snap = {'codex': self.entry(1200), 'claude': dict(pct=100.0, resets_at=None, seen_at=NOW,
                                                          marked_at=NOW - 5, source='x', exhausted=True)}
        usage.snapshot = lambda now=None: snap
        out = io.StringIO()
        try:
            orig, sys.stdout = sys.stdout, out
            usage._report(NOW)
        finally:
            sys.stdout = orig
            usage.snapshot = saved
        text = out.getvalue()
        self.assertRegex(text, r'codex 5h: 53% left \(47% used\) STALE')
        self.assertRegex(text, r'claude 5h: LIMIT HIT .*resets unknown')
        self.assertIn('codex weekly: unavailable', text)


if __name__ == '__main__':
    unittest.main()
