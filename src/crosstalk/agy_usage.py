"""Antigravity weekly quota, read from `agy usage --json` (a quota query, never inference).

read_quota() runs the CLI once and returns a usage-compatible entry
{'pct': used %, 'seen_at': epoch, 'resets_at': epoch} for the `gemini-weekly` bucket, or None.
The interactive viewer starts one background daemon (start()) that refreshes it every
INTERVAL seconds; rendering only reads the cached value (cached()), so it never blocks.
Nothing here writes files.
"""
import json
import shutil
import subprocess
import threading
import time
from .timefmt import bounded, iso_epoch

BUCKET = 'gemini-weekly'
INTERVAL = 300        # seconds between background refreshes
TIMEOUT = 10          # seconds before one `agy usage` call is abandoned
# diagnose() reasons (a nonzero exit is `exit code N`)
OK = 'ok'
ABSENT = 'absent'
TIMED_OUT = 'timeout'
NO_START = 'could not start'
UNPARSEABLE = 'unparseable output'
NOT_SUCCESS = 'status not SUCCESS'
NO_BUCKET = 'weekly bucket missing'
BAD_BUCKET = 'malformed bucket'


def _epoch(v):
    try:
        return bounded(iso_epoch(str(v)))          # year 10000 or before 1970: not a reset time
    except (TypeError, ValueError, OverflowError):
        return None


def _inspect(raw, now=None):
    """(entry or None, reason) for the gemini-weekly bucket. The reason never quotes the output."""
    try:
        doc = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        if not isinstance(doc, dict):
            return None, UNPARSEABLE
        if doc.get('status') != 'SUCCESS':
            return None, NOT_SUCCESS
        groups = ((doc.get('command') or {}).get('data') or {}).get('groups') or []
        for g in groups:
            for b in (g or {}).get('buckets') or []:
                if not isinstance(b, dict) or b.get('id') != BUCKET or b.get('window', 'weekly') != 'weekly':
                    continue
                frac = b.get('remaining_fraction')
                if isinstance(frac, bool) or not isinstance(frac, (int, float)) or not 0 <= frac <= 1:
                    return None, BAD_BUCKET
                return {'pct': round((1 - frac) * 100, 2),
                        'seen_at': time.time() if now is None else now,
                        'resets_at': _epoch(b.get('reset_time'))}, OK
    except (ValueError, TypeError, AttributeError):
        return None, UNPARSEABLE
    return None, NO_BUCKET


def parse(raw, now=None):
    """Entry for the gemini-weekly bucket from `agy usage --json` output, or None."""
    return _inspect(raw, now)[0]


def diagnose(timeout=TIMEOUT, now=None):
    """(entry or None, reason). Runs `agy usage --json` at most once; the reason is one of the
    constants above or `exit code N`, never anything agy printed."""
    agy = shutil.which('agy')
    if not agy:
        return None, ABSENT
    try:
        r = subprocess.run([agy, 'usage', '--json'], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, TIMED_OUT
    except (OSError, subprocess.SubprocessError):
        return None, NO_START
    except UnicodeDecodeError:
        return None, UNPARSEABLE
    if r.returncode != 0:
        return None, f'exit code {r.returncode}'
    return _inspect(r.stdout, now)


def read_quota(timeout=TIMEOUT, now=None):
    """Query `agy usage --json` once. None when agy is absent, slow, failing or the bucket is missing."""
    return diagnose(timeout, now)[0]


class Poller:
    """One daemon thread refreshing the quota in memory. A failed refresh keeps the last reading,
    which then ages into 'stale' through its seen_at, and is dropped once its reset passes."""

    def __init__(self, interval=INTERVAL, reader=None):
        self.interval, self.reader = interval, reader or read_quota
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._entry, self._thread = None, None

    def start(self):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._loop, name='agy-usage', daemon=True)
                self._thread.start()
        return self

    def stop(self):
        self._stop.set()

    def refresh(self):
        try:
            e = self.reader()
        except Exception:
            e = None
        if e:
            with self._lock:
                self._entry = e

    def _loop(self):
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(self.interval)

    def cached(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            e = self._entry
        if e and e.get('resets_at') and e['resets_at'] <= now:
            return None
        return dict(e) if e else None


_poller = Poller()


def start():
    """Start the single background refresher (idempotent). Interactive viewer only."""
    return _poller.start()


def cached(now=None):
    """Last reading from the background refresher, or None. Never runs agy."""
    return _poller.cached(now)
