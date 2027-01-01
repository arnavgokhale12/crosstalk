"""Quota windows UX: TUI overlay (u), read-only GET /windows, passive throttled recording. Offline only."""
import http.client
import json
import re
import sys
import threading
import types
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import crosstalk  # noqa: E402
from crosstalk import tui, web  # noqa: E402

NOW = 1_800_000_000.0
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
PAGE = (Path(__file__).resolve().parents[1] / 'src' / 'crosstalk' / 'index.html').read_text() + (Path(__file__).resolve().parents[1] / 'src/crosstalk/app.js').read_text()   # the page and its script

REPORT = {
    'windows': [
        {'agent': 'claude', 'start': NOW - 3600, 'reset': NOW + 4 * 3600, 'observed': NOW - 60, 'left': 62.0, 'status': 'ok'},
        {'agent': 'codex', 'start': NOW - 7200, 'reset': NOW + 3 * 3600, 'observed': NOW - 300, 'left': 8.5, 'status': 'low',
         'token': 'sk-secret'},
        {'agent': 'agy', 'start': None, 'reset': None, 'observed': None, 'left': None, 'status': 'unavailable'},
        {'agent': 'codex', 'start': NOW - 9 * 3600, 'reset': NOW - 4 * 3600, 'observed': NOW - 5 * 3600,
         'left': float('nan'), 'status': 'closed'},
    ],
    'sessions': [{'start': NOW - 3600, 'end': None, 'focus': 'Ship windows UX', 'summary': 'TUI done',
                  'handoff': 'Claude -> Codex: review web', 'goals': ['windows view', 7], 'agents': ['claude', 'codex'],
                  'goals_from': '2026-12-16', 'partial': True, 'cwd': '/private/path'},
                 {'start': NOW - 9000, 'end': NOW - 3600, 'summary': 'x', 'goals_from': '../etc/passwd', 'partial': 'yes'}],
    'goals': ['windows view', 'tests'], 'goals_from': '2026-12-16<script>', 'focus': 'Quota windows', 'secret': 'nope',
}


def fake_windows(report=REPORT, text=None, fail=False):
    m = types.ModuleType('crosstalk.windows')
    m.calls = []

    def rep():
        if fail:
            raise OSError('boom')
        return report

    m.report = rep
    m.render = lambda r: text if text is not None else '\n'.join(
        ['Quota windows', 'Focus: ' + r['focus']] + [f'  {w["agent"]} {w["status"]}' for w in r['windows']]
        + [f'line {i}' for i in range(60)])
    m.record = lambda snap, now=None: m.calls.append((snap, now))
    return m


def use(mod):
    """Patch crosstalk.windows (module attribute and sys.modules), or hide it when mod is None."""
    stack = [mock.patch.dict(sys.modules, {'crosstalk.windows': mod})]
    stack.append(mock.patch.object(crosstalk, 'windows', mod, create=True))
    return stack


class Patched:
    def __init__(self, mod):
        self.ps = use(mod)

    def __enter__(self):
        for p in self.ps:
            p.start()

    def __exit__(self, *a):
        for p in reversed(self.ps):
            p.stop()


def vis(s):
    return ANSI.sub('', s)


def data():
    st = {w: {'active': False} for w in ('you', 'codex', 'claude')}
    return {'events': [dict(at=NOW - 10, frm='codex', to='claude', kind='say', text='hello')], 'status': st, 'now': NOW}


class SafeReportTests(unittest.TestCase):
    def test_projection_drops_unknown_keys_and_bad_values(self):
        r = web.safe_report(REPORT)
        self.assertEqual(set(r), {'windows', 'sessions', 'goals', 'goals_from', 'focus', 'handoff'})
        self.assertEqual(set(r['windows'][1]), {'agent', 'start', 'reset', 'observed', 'left', 'status'})
        self.assertIsNone(r['windows'][3]['left'])                 # NaN never reaches JSON
        self.assertEqual(r['sessions'][0]['goals'], ['windows view'])
        self.assertNotIn('cwd', r['sessions'][0])
        self.assertEqual((r['sessions'][0]['goals_from'], r['sessions'][0]['partial']), ('2026-12-16', True))
        self.assertEqual((r['sessions'][1]['goals_from'], r['sessions'][1]['partial']), (None, False))
        self.assertIsNone(r['goals_from'])                          # only a bare YYYY-MM-DD survives
        self.assertEqual(web.safe_report({'goals_from': '2026-12-16'})['goals_from'], '2026-12-16')
        for bad in ('2026-1-16', '２０２６-12-16', 20261216, ['2026-12-16']):
            self.assertIsNone(web.safe_report({'goals_from': bad})['goals_from'])
        blob = json.dumps(r, allow_nan=False)
        self.assertNotIn('sk-secret', blob)
        self.assertNotIn('/private/path', blob)
        self.assertNotIn('nope', blob)

    def test_garbage(self):
        self.assertEqual(web.safe_report(None), {'windows': [], 'sessions': [], 'goals': [], 'goals_from': None,
                                                 'focus': '', 'handoff': ''})
        self.assertEqual(web.safe_report({'windows': 'x', 'sessions': [1], 'goals': 'g'})['windows'], [])

    def test_payload_available_missing_and_failing(self):
        with Patched(fake_windows()):
            p = web.windows_payload(NOW)
        self.assertTrue(p['available'])
        self.assertEqual(p['focus'], 'Quota windows')
        with Patched(None):
            self.assertFalse(web.windows_payload(NOW)['available'])
        with Patched(fake_windows(fail=True)):
            self.assertFalse(web.windows_payload(NOW)['available'])


class RecorderTests(unittest.TestCase):
    def test_record_once_passes_snapshot_and_now(self):
        calls = []
        r = web.QuotaRecorder(snapshot=lambda: {'codex': {'pct': 10}}, record=lambda s, now=None: calls.append((s, now)))
        with mock.patch.object(web, '_agy_now', return_value=None):
            self.assertTrue(r.record_once(NOW))
        self.assertEqual(calls, [({'codex': {'pct': 10}}, NOW)])

    def test_adds_cached_agy_weekly_without_running_agy(self):
        calls = []
        r = web.QuotaRecorder(snapshot=lambda: {}, record=lambda s, now=None: calls.append(s))
        with mock.patch.object(web, '_agy_now', return_value={'pct': 40.0}):
            r.record_once(NOW)
        self.assertEqual(calls[0]['agy_wk'], {'pct': 40.0})

    def test_throttled_and_nonblocking(self):
        done = threading.Event()
        calls = []

        def rec(s, now=None):
            calls.append(now)
            done.set()
        r = web.QuotaRecorder(every=120, snapshot=dict, record=rec)
        with mock.patch.object(web, '_agy_now', return_value=None):
            self.assertTrue(r.maybe(NOW))
            self.assertTrue(done.wait(2))
            self.assertFalse(r.maybe(NOW + 60))          # within the throttle window
            done.clear()
            self.assertTrue(r.maybe(NOW + 121))
            self.assertTrue(done.wait(2))
        self.assertEqual(calls, [NOW, NOW + 121])

    def test_failures_are_silent(self):
        def boom(*a, **k):
            raise RuntimeError('disk')
        self.assertFalse(web.QuotaRecorder(snapshot=dict, record=boom).record_once(NOW))
        self.assertFalse(web.QuotaRecorder(snapshot=boom, record=boom).record_once(NOW))
        with Patched(None):
            self.assertFalse(web.QuotaRecorder(snapshot=dict).record_once(NOW))

    def test_uses_windows_record_by_default(self):
        mod = fake_windows()
        with Patched(mod), mock.patch.object(web, '_agy_now', return_value=None):
            self.assertTrue(web.QuotaRecorder(snapshot=lambda: {'claude': None}).record_once(NOW))
        self.assertEqual(mod.calls, [({'claude': None}, NOW)])


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), web.make_handler(PAGE.encode(), 12))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def req(self, method, path, host=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        c.putrequest(method, path, skip_host=True)
        c.putheader('Host', host or f'127.0.0.1:{self.port}')
        c.endheaders()
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def test_windows_endpoint_is_read_only_json(self):
        mod = fake_windows()
        with Patched(mod):
            st, body = self.req('GET', '/windows')
            self.assertEqual(st, 200)
            d = json.loads(body)
            self.assertTrue(d['available'])
            self.assertEqual(d['windows'][0]['agent'], 'claude')
            self.assertNotIn(b'sk-secret', body)
            self.assertEqual(mod.calls, [])                     # a request never records
            self.assertEqual(self.req('POST', '/windows')[0], 501)
            self.assertEqual(self.req('GET', '/windows', host='evil.example:80')[0], 403)
            self.assertEqual(self.req('GET', '/feed', host='evil.example:80')[0], 403)
            self.assertEqual(self.req('GET', '/windows', host=f'localhost:{self.port}')[0], 200)

    def test_page_and_feed_still_served(self):
        st, body = self.req('GET', '/')
        self.assertEqual(st, 200)
        self.assertIn(b'id=windows', body)
        with mock.patch.object(web.feed, 'timeline', return_value={'events': [], 'status': {}, 'now': NOW}):
            st, body = self.req('GET', '/feed?limit=5')
        self.assertEqual((st, json.loads(body)['now']), (200, NOW))
        self.assertEqual(self.req('GET', '/nope')[0], 404)


class PageTests(unittest.TestCase):
    def test_windows_view_builds_dom_without_html_strings(self):
        js = PAGE.split('// ---------- Windows view')[1]
        for bad in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'eval('):
            self.assertNotIn(bad, js)
        self.assertIn('textContent', js)
        self.assertNotIn("method:'POST'", PAGE)

    def test_discoverable_and_responsive(self):
        self.assertIn('href="#windows"', PAGE)
        self.assertIn('name=viewport', PAGE)
        self.assertIn('@media(max-width:640px){.agents', PAGE)
        for label in ("Today's focus", 'Last observed', '5-hour windows', 'Handoff', 'Unavailable'):
            self.assertIn(label, PAGE)
        # prior controls are still there
        for ctl in ('id=show-work', 'id=only-handoffs', 'id=hours', 'id=jump', '<summary'):
            self.assertIn(ctl, PAGE)

    def test_carried_goals_partial_and_stable_refresh(self):
        js = PAGE.split('// ---------- Windows view')[1]
        for s in ('Carried from', 'r.goals_from', 's.goals_from', 's.partial', 'Partial span'):
            self.assertIn(s, js)
        # the 60s refresh keeps the expanded history, lane scroll and page scroll
        for s in ('det.open=wasOpen', 'lanesX??box.scrollWidth', 'scrollTo(0,y)'):
            self.assertIn(s, js)


class TuiTests(unittest.TestCase):
    def vs(self, **k):
        return dict(dict(show_work=True, only_hand=False, scroll=0, scout_next=NOW + 99, scout_record={}), **k)

    def test_keys(self):
        self.assertEqual(list(tui.keys('u')), ['windows'])
        self.assertEqual(list(tui.keys('\x1b')), ['close'])
        self.assertEqual(list(tui.keys('\x1b[A\x1b[Cj')), ['up', 'down'])   # arrows still parse; right-arrow ignored

    def test_header_advertises_shortcut(self):
        self.assertIn('[u] windows', vis(tui.header(data(), 160, True, False, NOW)[1]))

    def test_apply_key_toggles_and_scrolls_report(self):
        vs = self.vs()
        tui.apply_key('windows', vs, 20)
        self.assertTrue(vs['windows'])
        tui.apply_key('down', vs, 20)
        tui.apply_key('pgdn', vs, 20)
        self.assertEqual((vs['wscroll'], vs['scroll']), (23, 0))      # log scroll untouched
        tui.apply_key('up', vs, 20)
        self.assertEqual(vs['wscroll'], 20)
        tui.apply_key('latest', vs, 20)
        self.assertEqual(vs['wscroll'], 0)
        tui.apply_key('work', vs, 20)
        self.assertTrue(vs['show_work'])                               # log toggles ignored while open
        tui.apply_key('close', vs, 20)
        self.assertFalse(vs['windows'])
        tui.apply_key('windows', vs, 20)
        tui.apply_key('windows', vs, 20)
        self.assertFalse(vs['windows'])

    def compose(self, vs, cols=80, rows=24):
        return tui.compose(data(), cols, rows, vs, tui.Body(), NOW, snap={})

    def test_overlay_renders_report_text_and_fits(self):
        with Patched(fake_windows()):
            vs = self.vs(windows=True)
            for cols, rows in ((80, 24), (40, 12), (160, 50)):
                vs['wreport'] = None
                screen = self.compose(vs, cols, rows)
                self.assertEqual(len(screen), rows)
                for ln in screen:
                    self.assertLessEqual(len(vis(ln)), cols)
            vs['wreport'] = None
            plain = [vis(l) for l in self.compose(vs)]
        self.assertIn('Quota windows', plain[1])
        self.assertIn('[u/Esc] close', plain[1])
        self.assertIn('Focus: Quota windows', plain)
        self.assertIn('  agy unavailable', plain)
        self.assertTrue(any('more lines' in l for l in plain))
        self.assertNotIn('hello', ' '.join(plain))                    # log hidden while the report is open

    def test_overlay_scroll_clamps(self):
        with Patched(fake_windows()):
            vs = self.vs(windows=True, wscroll=10_000)
            plain = [vis(l) for l in self.compose(vs)]
        self.assertIn('line 59', plain)
        self.assertLess(vs['wscroll'], 10_000)

    def test_overlay_strips_control_sequences(self):
        with Patched(fake_windows(text='ok \x1b[31mred\x1b[0m\x07 bell\x1b]0;title')):
            plain = self.compose(self.vs(windows=True))
        body = ''.join(plain[3:])
        self.assertIn('ok red bell', vis(body))
        self.assertNotIn('\x07', body)
        self.assertNotIn('\x1b]', body)

    def test_overlay_when_windows_missing_or_failing(self):
        with Patched(None):
            plain = ' '.join(vis(l) for l in self.compose(self.vs(windows=True)))
        self.assertIn('Windows report unavailable', plain)
        with Patched(fake_windows(fail=True)):
            plain = ' '.join(vis(l) for l in self.compose(self.vs(windows=True)))
        self.assertIn('Windows report unavailable', plain)
        with Patched(fake_windows(text='')):
            plain = ' '.join(vis(l) for l in self.compose(self.vs(windows=True)))
        self.assertIn('No quota windows recorded yet', plain)

    def test_report_cached_between_frames(self):
        mod = fake_windows()
        n = []
        orig = mod.report
        mod.report = lambda: n.append(1) or orig()
        with Patched(mod):
            vs = self.vs(windows=True)
            tui.compose(data(), 80, 24, vs, tui.Body(), NOW, snap={})
            tui.compose(data(), 80, 24, vs, tui.Body(), NOW + 1, snap={})
            tui.compose(data(), 80, 24, vs, tui.Body(), NOW + tui.REPORT_TTL + 1, snap={})
        self.assertEqual(len(n), 2)

    def test_log_view_unchanged_when_closed(self):
        plain = ' '.join(vis(l) for l in self.compose(self.vs()))
        self.assertIn('hello', plain)


if __name__ == '__main__':
    unittest.main()
