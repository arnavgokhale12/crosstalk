"""`crosstalk web`: the same timeline in a browser tab, served on 127.0.0.1 only.

GET /feed (timeline), GET /windows (quota windows report, read-only), GET /retry (next workflow retry from
saved local state, read-only) and GET / (the page).
Quota readings are recorded by a throttled background thread (QuotaRecorder), never by a request.
"""
import json
import math
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

from . import compact, feed, retry

RECORD_EVERY = 120       # seconds between passive quota recordings (local file reads only)
LOCAL_HOSTS = ('127.0.0.1', 'localhost', '[::1]')


def _windows_module():
    try:
        from . import windows
    except Exception:
        return None
    return windows


def _agy_now(now):
    """Antigravity weekly reading already held in memory, or None. Never runs agy."""
    try:
        from . import agy_usage
        return agy_usage.cached(now)
    except Exception:
        return None


class QuotaRecorder:
    """Records usage.snapshot() through windows.record() at most every `every` seconds, on a daemon
    thread so a viewer frame or request never waits on file IO. Failures are silent and retried
    only at the next slot; a missing windows module disables recording."""

    def __init__(self, every=RECORD_EVERY, snapshot=None, record=None, clock=time.time):
        self.every, self.clock = every, clock
        self._snapshot, self._record = snapshot, record
        self._next, self._busy = 0.0, threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def _fns(self):
        snap, rec = self._snapshot, self._record
        if snap is None:
            from . import usage
            snap = usage.snapshot
        if rec is None:
            mod = _windows_module()
            rec = getattr(mod, 'record', None)
        return snap, rec

    def record_once(self, now=None):
        """One recording, in the calling thread. Returns True when windows.record() was called."""
        now = self.clock() if now is None else now
        try:
            snap_fn, rec = self._fns()
            if rec is None:
                return False
            snap = dict(snap_fn() or {})
            if 'agy_wk' not in snap:
                agy = _agy_now(now)
                if agy:
                    snap['agy_wk'] = agy
            rec(snap, now=now)
            return True
        except Exception:
            return False

    def maybe(self, now=None):
        """Start one background recording if due and none is running. Never blocks."""
        now = self.clock() if now is None else now
        if now < self._next or not self._busy.acquire(blocking=False):
            return False
        self._next = now + self.every

        def run():
            try:
                self.record_once(now)
            finally:
                self._busy.release()
        threading.Thread(target=run, name='crosstalk-quota-record', daemon=True).start()
        return True

    def start(self):
        """Daemon loop calling maybe() every `every` seconds (for the web server, with no viewer)."""
        if self._thread is None or not self._thread.is_alive():
            def loop():
                while not self._stop.is_set():
                    self.maybe()
                    self._stop.wait(self.every)
            self._thread = threading.Thread(target=loop, name='crosstalk-quota-loop', daemon=True)
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()


# ---------- /windows: a strict, JSON-safe projection of windows.report() ----------

def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _str(v, n=4000):
    return v[:n] if isinstance(v, str) else ''


def _strs(v, n=40):
    return [_str(x, 400) for x in v[:n] if isinstance(x, str)] if isinstance(v, list) else []


_DAY = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')


def _day(v):
    """A YYYY-MM-DD string, else None."""
    return v if isinstance(v, str) and _DAY.fullmatch(v) else None


def safe_report(rep):
    """Only the documented keys and types survive, so nothing else in storage reaches the page."""
    rep = rep if isinstance(rep, dict) else {}
    wins = []
    for w in rep.get('windows') or []:
        if isinstance(w, dict):
            wins.append({'agent': _str(w.get('agent'), 40), 'start': _num(w.get('start')),
                         'reset': _num(w.get('reset')), 'observed': _num(w.get('observed')),
                         'left': _num(w.get('left')), 'status': _str(w.get('status'), 80)})
    sess = []
    for s in rep.get('sessions') or []:
        if isinstance(s, dict):
            sess.append({'start': _num(s.get('start')), 'end': _num(s.get('end')),
                         'focus': _str(s.get('focus'), 400), 'summary': _str(s.get('summary')),
                         'handoff': _str(s.get('handoff')), 'goals': _strs(s.get('goals')),
                         'goals_from': _day(s.get('goals_from')), 'partial': s.get('partial') is True,
                         'agents': [a for a in _strs(s.get('agents'), 10)]})
    return {'windows': wins[:500], 'sessions': sess[:200], 'goals': _strs(rep.get('goals')),
            'goals_from': _day(rep.get('goals_from')),
            'focus': _str(rep.get('focus'), 400), 'handoff': _str(rep.get('handoff'))}


def windows_payload(now=None):
    """(available, report) for GET /windows. Read-only: calls windows.report() only."""
    mod = _windows_module()
    now = time.time() if now is None else now
    if mod is None or not hasattr(mod, 'report'):
        return {'available': False, 'now': now, **safe_report({})}
    try:
        rep = mod.report()
    except Exception:
        return {'available': False, 'now': now, **safe_report({})}
    return {'available': True, 'now': now, **safe_report(rep)}


# ---------- /retry: a strict, JSON-safe projection of retry.status() ----------

RETRY_STATES = ('pending', 'none', 'absent', 'unavailable')
RETRY_CHECKS = ('on', 'off', 'stale', 'busy', 'absent')
_CODE = re.compile(r'[a-z][a-z-]{0,39}')


def _one_of(v, allowed):
    return v if isinstance(v, str) and v in allowed else None


def _retry_entry(e):
    """One entry with the documented keys, or None when its kind is not one we can name."""
    if not isinstance(e, dict) or not _one_of(e.get('kind'), retry.KINDS):
        return None
    out = {'kind': e['kind'], 'at': retry._num(e.get('at')), 'due': e.get('due') is True,
           'owner': _one_of(e.get('owner'), retry.AGENTS), 'task': _str(e.get('task'), 100),
           'reason': _str(e.get('reason'), 200)}
    return dict(out, held=True) if e.get('held') is True else out


def safe_retry(r):
    """Only the documented keys and types survive, so nothing else in saved state reaches the page."""
    agents, checks, problems = r['agents'], r['checks'], r['problems']
    return {'now': retry._num(r['now']) or time.time(),
            'state': _one_of(r['state'], RETRY_STATES) or 'unavailable', 'next': _retry_entry(r['next']),
            'agents': {a: _retry_entry(agents.get(a)) for a in retry.AGENTS},
            'checks': {'state': _one_of(checks.get('state'), RETRY_CHECKS) or 'off',
                       'interval': retry._num(checks.get('interval')),
                       'last_check': retry._num(checks.get('last_check'))},
            'problems': [{'code': p['code'], 'task': _str(p.get('task'), 100) or None} for p in problems[:50]
                         if isinstance(p, dict) and isinstance(p.get('code'), str) and _CODE.fullmatch(p['code'])]}


def retry_payload():
    """The body for GET /retry. Read-only; any failure is `unavailable` with no entries."""
    try:
        return safe_retry(retry.status())
    except Exception:
        return {'now': time.time(), 'state': 'unavailable', 'next': None, 'agents': dict.fromkeys(retry.AGENTS),
                'checks': {'state': 'off', 'interval': None, 'last_check': None}, 'problems': []}


_HOST = re.compile(r'(\[[^\]]*\]|[^:\[\]]*)(?::([0-9]{1,5}))?')


def _local_host(host):
    """True only for a loopback name with an optional port (1-65535, ASCII digits): nothing may follow
    it (no '[::1].evil'). Only spaces and tabs around it are ignored."""
    m = _HOST.fullmatch((host or '').strip(' \t').lower())
    return bool(m) and m.group(1) in LOCAL_HOSTS and (m.group(2) is None or 0 < int(m.group(2)) <= 65535)


CSP = ("default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def make_handler(page, hours, script=None):
    """`script`: the page's JavaScript (app.js), served at /app.js. No inline script runs under the CSP."""
    if script is None:
        script = files('crosstalk').joinpath('app.js').read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if not _local_host(self.headers.get('Host')):
                self.send_response(403)
                self.end_headers()
                return
            path = self.path.split('#')[0]
            if path.startswith('/feed'):
                m = re.search(r'limit=(\d+)', path)
                d = feed.timeline(hours=hours, limit=int(m.group(1)) if m else 1500)
                d = dict(d, events=compact.annotate(d['events']))   # adds `c`; original text unchanged
                body, ctype = json.dumps(d).encode(), 'application/json'
            elif path.split('?')[0] == '/windows':
                body, ctype = json.dumps(windows_payload(), allow_nan=False).encode(), 'application/json'
            elif path.split('?')[0] == '/retry':
                body, ctype = json.dumps(retry_payload(), allow_nan=False).encode(), 'application/json'
            elif path.split('?')[0] == '/app.js':
                body, ctype = script, 'text/javascript; charset=utf-8'
            elif path.split('?')[0] in ('/', '/index.html'):
                body, ctype = page, 'text/html; charset=utf-8'
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', CSP)
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(body)

    return Handler


def serve(port=8765, hours=36, open_browser=True):
    page = files('crosstalk').joinpath('index.html').read_bytes()
    server = ThreadingHTTPServer(('127.0.0.1', port), make_handler(page, hours))
    recorder = QuotaRecorder().start()     # passive: local usage files -> windows history, every 2 min
    url = f'http://127.0.0.1:{port}/'
    print(f'crosstalk web: {url}  (this computer only · Ctrl-C to stop · windows: {url}#windows)')
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        recorder.stop()
