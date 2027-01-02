"""5-hour and weekly quota bars for Codex and Claude, from local CLI metadata only.

Read-only, offline. Never opens auth or credential files, never calls an API or a model.
Bars and numbers show what is LEFT in each window (100 - used).

Codex:  the newest `token_count` event in ~/.codex/sessions rollouts carries
        payload.rate_limits.{primary,secondary} = {used_percent, window_minutes, resets_at}.
        window_minutes == 300 is the 5-hour window, 10080 the weekly one (normally secondary).
Claude: Claude Code does not write its quota to disk, but it hands it to a status line
        command on stdin: rate_limits.five_hour and rate_limits.seven_day,
        each {used_percentage, resets_at}; either may be absent.
        `python -I -m crosstalk.usage statusline` saves just those two blocks to a small cache:
            $CROSSTALK_CLAUDE_USAGE, else ${XDG_CACHE_HOME:-~/.cache}/crosstalk/claude-usage.json
        Point Claude Code at it in ~/.claude/settings.json:
            "statusLine": {"type": "command", "command": "<crosstalk python> -I -m crosstalk.usage statusline"}
        (-I: never import code from the project folder the hook runs in)
        It also accepts a headless `rate_limit_event` (rateLimitType five_hour / seven_day) piped in.
        A window missing from one payload keeps its last cached value until that value resets.
        Older caches holding only five_hour still load; weekly then shows as unavailable.

Missing, malformed or expired data (resets_at already passed) shows as unavailable. No estimates.
Data not refreshed for STALE seconds (10 min) is labelled stale; the last percentage is kept.

Confirmed 5-hour limit override (never weekly): an explicit limit error beats any cached percentage.
  mark_exhausted(agent, reset_epoch) writes ${CROSSTALK_USAGE_DIR:-<claude cache dir>}/exhausted-<agent>.json
  (atomic, 0600). Without a reliable reset_epoch it reuses a known future 5h reset, else the reset
  is shown as unknown and the override lapses at the latest 5h after the error (no window is longer).
  For Claude, `claude -p` and interactive sessions write the same terminal error to their transcript;
  the last LOG_TAIL bytes of the newest LOG_FILES transcripts touched in the last 5h are checked for
  that one synthetic event (type assistant, isApiErrorMessage, error rate_limit, "hit your 5-hour
  limit"). Only its timestamp and reset time are kept; nothing is stored.
  An override ends at its reset, or earlier when newer data shows a later 5h window.
"""
import glob
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from .timefmt import bounded, iso_epoch

try:
    from zoneinfo import ZoneInfo
except ImportError:                       # pragma: no cover - Python < 3.9
    ZoneInfo = None

HOME = Path.home()
CODEX_HOME = Path(os.environ.get('CODEX_HOME', HOME / '.codex'))
WINDOWS = {300: 'five_hour', 10080: 'seven_day'}   # Codex window_minutes -> window name
WINDOW_MIN = 300
TAIL = 1_000_000      # bytes read from the end of a rollout
FILES = 3             # newest rollouts searched
TTL = 15              # seconds a snapshot is reused
STALE = 600           # seconds without fresh data before a window is labelled stale
CLOCK_SKEW = 60       # seconds a capture time may lie in the future before it is not trusted
# Capacity policy, shared by orchestrate, wake, scout and the viewer (% LEFT, min of 5h and weekly).
DELEGATE_BELOW = 40.0  # below this the lead conserves: it delegates execution instead of doing it
SUCCESSOR_HEADROOM = 40.0  # known % left a CLI needs to take over from a low lead
WARN_LEFT = 15.0      # warn, checkpoint and hand the lead over proactively (to known headroom only, with ACK)
PROTECT_LEFT = 10.0   # the lead's last capacity is protected (no planning, review or execution calls)
DEPLETED_LEFT = 0.0   # no capacity at all; a secondary stays usable down to this
AGENTS = ('codex', 'claude')
CLAUDE_PROJECTS = Path(os.environ.get('CLAUDE_CONFIG_DIR') or HOME / '.claude') / 'projects'
LOG_FILES = 3         # newest Claude transcripts checked for a limit error
LOG_TAIL = 256_000    # bytes read from the end of each
CSI = '\x1b['
RESET, DIM = f'{CSI}0m', f'{CSI}2m'
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')

_file_cache = {}
_snap = {'at': 0.0, 'val': None}


def claude_cache_path():
    p = os.environ.get('CROSSTALK_CLAUDE_USAGE')
    if p:
        return Path(p).expanduser()
    base = Path(os.environ.get('XDG_CACHE_HOME') or HOME / '.cache')
    return base / 'crosstalk' / 'claude-usage.json'


def _epoch(v):
    """Unix seconds from seconds, milliseconds or an ISO string; None if unusable."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        try:
            t = float(v)                                     # a 400-digit integer overflows: no time at all
        except (OverflowError, ValueError):
            return None
        return bounded(t / 1000 if t > 1e12 else t)         # NaN, infinity, year 10000: None
    try:
        return bounded(iso_epoch(str(v)))
    except Exception:
        return None


def _pct(v):
    """A used percentage; None for anything that is not one (NaN, negative), never read as free capacity."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 0:
        return None
    return 100.0 if v >= 100 else float(v)       # compared first: a 400-digit integer never reaches float()


def _valid(entry, now):
    """Keep an entry only if it has a percent and its window has not reset yet."""
    if not isinstance(entry, dict) or entry.get('pct') is None or not entry.get('resets_at'):
        return None
    return entry if entry['resets_at'] > now else None


# ---------- Codex ----------

def _int(s):
    """JSON integers: past 100 digits it is junk, not a reading (and Python 3.11 refuses past 4300, losing the
    whole line). NaN makes every consumer here treat that one field as missing."""
    return int(s) if len(s) <= 100 else float('nan')


def _codex_windows_from_line(raw):
    """{'five_hour': entry, 'seven_day': entry} (either may be missing) from one rollout line."""
    try:
        d = json.loads(raw, parse_int=_int)
    except Exception:
        return {}
    if not isinstance(d, dict):
        return {}
    p = d.get('payload') or {}
    if d.get('type') != 'event_msg' or not isinstance(p, dict) or p.get('type') != 'token_count':
        return {}
    rl = p.get('rate_limits') or {}
    if not isinstance(rl, dict) or rl.get('limit_id') not in (None, 'codex'):
        return {}
    seen = _epoch(d.get('timestamp')) or 0.0
    out = {}
    for key in ('primary', 'secondary'):         # each window on its own: one malformed field costs only itself
        w = rl.get(key)
        wm = w.get('window_minutes') if isinstance(w, dict) else None
        name = WINDOWS.get(wm) if isinstance(wm, int) and not isinstance(wm, bool) else None
        if name and name not in out:
            try:
                out[name] = dict(pct=_pct(w.get('used_percent')), resets_at=_epoch(w.get('resets_at')),
                                 seen_at=seen, source=f'codex rollout token_count {key}')
            except Exception:
                continue
    return out


def _codex_from_line(raw):
    """The 5-hour entry from one rollout line (kept for compatibility)."""
    return _codex_windows_from_line(raw).get('five_hour')


def _trusted(e, ahead):
    return bool(e.get('seen_at')) and e['seen_at'] <= ahead


def _codex_file_state(path, now=None):
    """({window: latest trusted entry}, {windows whose newest event is undated or ahead of now + CLOCK_SKEW}).
    The caller decides with both: a trusted reading is kept even when a later event cannot be placed in time,
    so it can still outrank older readings elsewhere before the veto applies."""
    now = now or time.time()
    ahead = now + CLOCK_SKEW
    good, bad = {}, {}
    for k, es in _codex_events(path).items():
        last = next((i for i in range(len(es) - 1, -1, -1) if _trusted(es[i], ahead)), None)
        if last is not None:
            good[k] = es[last]
        after = es[last + 1:] if last is not None else es           # events that cannot be placed in time,
        after = [e for e in after if not e.get('resets_at') or e['resets_at'] > now]   # of a window not yet reset
        if after:                                # the highest usage and the latest reset they report, each on its own
            bad[k] = _worst(after)
    return good, bad


def _worst(events):
    """One entry with the highest usage and the latest reset any of `events` report (either may be None)."""
    pcts = [e['pct'] for e in events if e.get('pct') is not None]
    resets = [e['resets_at'] for e in events if e.get('resets_at')]
    return dict(events[-1], pct=max(pcts) if pcts else None, resets_at=max(resets) if resets else None)


def _codex_file(path, now=None):
    """Latest entry per window in one rollout file; a window whose newest event is undated or in the future
    is left out (fail closed)."""
    good, bad = _codex_file_state(path, now)
    return {k: e for k, e in good.items() if k not in bad}     # a window ending in junk is not known here


def _codex_events(path):
    """{window: [entries in file order]} from the tail of one rollout file (cached by file state)."""
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (st.st_mtime, st.st_size)
    hit = _file_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    best = {}
    try:
        with open(path, 'rb') as fh:
            fh.seek(max(0, st.st_size - TAIL))
            for ln in fh:
                if b'"rate_limits"' in ln and b'token_count' in ln:
                    for k, e in _codex_windows_from_line(ln).items():
                        # every event in the bounded tail is kept (undated ones make the window unknown), so no
                        # run of junk can push the last trusted reading out
                        best.setdefault(k, []).append(e)
    except OSError:
        return {}
    _file_cache[path] = (key, best)
    return best


def codex_windows(now=None):
    """{'five_hour': entry|None, 'seven_day': entry|None}, newest event per window."""
    now = now or time.time()
    files = glob.glob(str(CODEX_HOME / 'sessions/*/*/*/rollout-*.jsonl'))
    files = sorted(files, key=lambda f: os.path.getmtime(f) if os.path.exists(f) else 0)[-FILES:]
    merged = codex_merge(files, now)
    return {name: _valid(merged.get(name), now) for name in ('five_hour', 'seven_day')}


def codex_merge(files, now=None):
    """{window: newest trusted entry across rollout `files` (oldest mtime first)}, expired ones included.
    When any of the files has events after its last trusted one that cannot be placed in time, the reading
    stands but as
    stale (seen_at None) and with the highest usage any of them report: used up stays used up, nothing reads
    it as fresh. With no trusted reading at all, the worst such event stands, stale. Shared by doctor."""
    now = now or time.time()
    per_file = [_codex_file_state(f, now) for f in files]
    out = {}
    for name in ('five_hour', 'seven_day'):
        found = [(i, good[name]) for i, (good, _bad) in enumerate(per_file) if good.get(name)]
        best = max(found, key=lambda ie: ie[1]['seen_at'])[1] if found else None
        later = [bad[name] for _good, bad in per_file if name in bad]   # any file: modification times cannot
                                                                           # order an event that has no time
        if best and later and (best.get('resets_at') or 0) <= now:
            best = None                          # its window is over: only the current events count below
        if best and later:                       # highest usage and latest reset: used up never ends early
            w = _worst([best] + later)
            out[name] = dict(best, seen_at=None, pct=w['pct'], resets_at=w['resets_at'] or best.get('resets_at'))
        elif best:
            out[name] = best
        elif later and _worst(later)['pct'] is not None:
            out[name] = dict(_worst(later), seen_at=None)
    return out


def codex_5h(now=None):
    return codex_windows(now)['five_hour']


def codex_week(now=None):
    return codex_windows(now)['seven_day']


# ---------- Claude ----------

def _claude_block(b):
    return dict(pct=_pct(b.get('used_percentage')), resets_at=_epoch(b.get('resets_at'))) if isinstance(b, dict) else None


def extract_claude_windows(obj):
    """{'five_hour': entry, 'seven_day': entry} from a status line payload or a rate_limit_event.
    Only windows actually present are returned."""
    if not isinstance(obj, dict):
        return {}
    out = {}
    rl = obj.get('rate_limits')
    if isinstance(rl, dict):
        for name in ('five_hour', 'seven_day'):
            e = _claude_block(rl.get(name))
            if e:
                out[name] = e
        return out
    info = obj.get('rate_limit_info')
    if obj.get('type') == 'rate_limit_event' and isinstance(info, dict) \
            and info.get('rateLimitType') in ('five_hour', 'seven_day'):
        u = info.get('utilization')
        pct = _pct(u * 100 if isinstance(u, (int, float)) and not isinstance(u, bool) and u <= 1 else u)
        out[info['rateLimitType']] = dict(pct=pct, resets_at=_epoch(info.get('resetsAt')))
    return out


def extract_claude(obj):
    """The 5h window only (kept for compatibility). None if absent."""
    return extract_claude_windows(obj).get('five_hour')


def _read_claude_cache(path):
    """Raw window entries from the cache file (old five_hour-only files included). {} if unreadable."""
    try:
        d = json.loads(Path(path).read_text())
    except Exception:
        return {}
    if not isinstance(d, dict):
        return {}
    per_window = 'version' in d          # only the old, unversioned format shares one top-level time
    top = None if per_window else (_epoch(d.get('captured_at')) or None)
    out = {}
    for name in ('five_hour', 'seven_day'):
        b = d.get(name)
        e = _claude_block(b)
        if e:
            e.update(seen_at=_epoch(b.get('captured_at')) or top, source=str(path))   # readers check it against now
            out[name] = e
    return out


def save_claude(entries, path=None, now=None):
    """Merge windows into the cache atomically. `entries` is {'five_hour'|'seven_day': entry},
    or a single entry (treated as five_hour, the old signature). Windows not given keep their
    cached value while it is still valid. Returns the windows written."""
    if isinstance(entries, dict) and 'pct' in entries:
        entries = {'five_hour': entries}
    now = now or time.time()
    path = Path(path or claude_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    import fcntl
    lk = os.open(str(path.parent / f'.{path.name}.lock'),          # one lock per cache file (and user)
                 os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0), 0o600)
    try:
        fcntl.flock(lk, fcntl.LOCK_EX)          # concurrent sessions merge one at a time
        return _save_claude_locked(entries, path, now)
    finally:
        os.close(lk)


def _save_claude_locked(entries, path, now):
    merged = {k: v for k, v in _read_claude_cache(path).items() if _valid(v, now)}
    for name, e in (entries or {}).items():
        if name in ('five_hour', 'seven_day') and e and e.get('pct') is not None and e.get('resets_at'):
            old = merged.get(name)
            if old and _trusted(old, now + CLOCK_SKEW) and float(old['pct']) > float(e['pct']):
                continue                        # `old` is unexpired (filtered above) and trusted: its window is still
                                                # running, a new one cannot start before it resets, and usage only
                                                # grows within a window, so a lower reading is older news
            if old and _trusted(old, now + CLOCK_SKEW) and float(old['pct']) == float(e['pct']):
                if float(old['resets_at']) != float(e['resets_at']):
                    continue                    # same percentage, another reset: which is right is not known, so
                                                # neither reset nor capture time moves (a fresher time paired with
                                                # a reset it did not report could end a confirmed limit early)
                                                # else: the very same reading again, only fresher
            merged[name] = dict(e, seen_at=now)
    if not merged:
        return {}
    data = {name: dict(used_percentage=e['pct'], resets_at=e['resets_at'], captured_at=e.get('seen_at'))
            for name, e in merged.items()}                  # an undated window stays undated
    data.update(captured_at=now, source='claude-code statusline', version=2)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.claude-usage.', suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w') as fh:
            fh.write(json.dumps(data))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return merged


def claude_windows(now=None, path=None):
    """{'five_hour': entry|None, 'seven_day': entry|None} from the cache."""
    now = now or time.time()
    path = Path(path or claude_cache_path())
    try:
        st = path.stat()
    except OSError:
        return {'five_hour': None, 'seven_day': None}
    key = (st.st_ino, st.st_mtime_ns, st.st_size)
    hit = _file_cache.get(str(path))
    # A file changed in the last moments may have been rewritten within one timestamp tick (same size):
    # it is tiny, so read it again rather than risk a stale reading.
    if hit and hit[0] == key and time.time() - st.st_mtime > 2:
        raw = hit[1]
    else:
        raw = _read_claude_cache(path)
        _file_cache[str(path)] = (key, raw)
    out = {}
    for name in ('five_hour', 'seven_day'):
        e = _valid(raw.get(name), now)
        if e and e.get('seen_at') and e['seen_at'] > now + CLOCK_SKEW:
            e = dict(e, seen_at=None)            # ahead of the caller's clock (cached or not): time unknown
        out[name] = e
    return out


def claude_5h(now=None, path=None):
    return claude_windows(now, path)['five_hour']


def claude_week(now=None, path=None):
    return claude_windows(now, path)['seven_day']


# ---------- confirmed 5-hour limit override ----------

def usage_dir():
    p = os.environ.get('CROSSTALK_USAGE_DIR')
    return Path(p).expanduser() if p else claude_cache_path().parent


def override_path(agent):
    if agent not in AGENTS:
        raise ValueError(f'unknown agent {agent!r}')
    return usage_dir() / f'exhausted-{agent}.json'


def _write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f'.{path.stem}.', suffix='.tmp', dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as fh:
            fh.write(json.dumps(data))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _in_window(r, now):
    return bool(r) and now < r <= now + WINDOW_MIN * 60 + 60


def _known_5h_reset(agent, now):
    """A still-future 5h reset from the regular data (fresh or not), else None."""
    try:
        e = (codex_windows if agent == 'codex' else claude_windows)(now).get('five_hour')
    except Exception:
        return None
    r = e.get('resets_at') if e else None
    return r if _in_window(r, now) else None


def mark_exhausted(agent, reset_epoch=None, now=None, source='crosstalk run'):
    """Record a confirmed 5-hour limit error for `agent` (5h only, never weekly).
    reset_epoch None or unusable -> a known future 5h reset, else unknown (None). Returns the record."""
    now = now or time.time()
    path = override_path(agent)
    r = _epoch(reset_epoch)
    if not _in_window(r, now):
        r = _known_5h_reset(agent, now)
    data = dict(agent=agent, window='five_hour', resets_at=r, marked_at=now,
                source=str(source)[:80], version=1)
    _write_private(path, data)
    return data


def clear_exhausted(agent):
    try:
        override_path(agent).unlink()
    except FileNotFoundError:
        pass


def _read_override(agent):
    try:
        d = json.loads(override_path(agent).read_text())
    except Exception:
        return None
    if not isinstance(d, dict) or d.get('agent') != agent or d.get('window') != 'five_hour':
        return None
    m = _epoch(d.get('marked_at'))
    if not m:
        return None
    return dict(resets_at=_epoch(d.get('resets_at')), marked_at=m, source=str(d.get('source') or 'override')[:80])


LIMIT_TEXT = re.compile(r"\bhit your 5-hour limit\b(?:[^\n]*?\bresets\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)"
                        r"(?:\s*\(([A-Za-z0-9_+\-/]{1,40})\))?)?", re.I)


def _reset_from_text(at, hour, minute, ampm, tz):
    """Epoch of the first hh:mm after the error in the stated zone; None unless within 5h."""
    if not hour:
        return None
    try:
        zone = ZoneInfo(tz) if tz else None
        base = datetime.fromtimestamp(at, zone)
        h = int(hour) % 12 + (12 if ampm.lower() == 'pm' else 0)
        c = base.replace(hour=h, minute=int(minute or 0), second=0, microsecond=0)
        if c.timestamp() <= at:
            c += timedelta(days=1)
        ts = c.timestamp()
    except Exception:
        return None
    return ts if _in_window(ts, at) else None


def _limit_event(raw):
    """Override from one transcript line if it is Claude's explicit 5-hour limit error, else None."""
    if b'"isApiErrorMessage"' not in raw or b'"rate_limit"' not in raw:
        return None
    try:
        d = json.loads(raw)
    except Exception:
        return None
    if not isinstance(d, dict) or d.get('type') != 'assistant' or d.get('isApiErrorMessage') is not True \
            or d.get('error') != 'rate_limit':
        return None
    msg = d.get('message')
    if not isinstance(msg, dict) or msg.get('model') != '<synthetic>' or not isinstance(msg.get('content'), list):
        return None
    at = _epoch(d.get('timestamp'))
    if not at:
        return None
    for c in msg['content']:
        t = c.get('text') if isinstance(c, dict) and c.get('type') == 'text' else None
        m = LIMIT_TEXT.search(t[:300]) if isinstance(t, str) else None
        if m:
            return dict(resets_at=_reset_from_text(at, *m.groups()), marked_at=at,
                        source='claude transcript 5-hour limit error')
    return None


def _log_file(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = ('log', st.st_mtime, st.st_size)
    hit = _file_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    best = None
    try:
        with open(path, 'rb') as fh:
            fh.seek(max(0, st.st_size - LOG_TAIL))
            for ln in fh:
                ev = _limit_event(ln)
                if ev and (best is None or ev['marked_at'] >= best['marked_at']):
                    best = ev
    except OSError:
        return None
    _file_cache[path] = (key, best)
    return best


def claude_log_override(now=None):
    """Newest explicit 5-hour limit error in recently touched Claude transcripts, or None."""
    now = now or time.time()
    since = now - WINDOW_MIN * 60
    files = []
    for f in glob.glob(str(CLAUDE_PROJECTS / '*' / '*.jsonl')):
        try:
            mt = os.path.getmtime(f)
        except OSError:
            continue
        if mt >= since:
            files.append((mt, f))
    found = [e for e in (_log_file(f) for _, f in sorted(files)[-LOG_FILES:]) if e and e['marked_at'] >= since]
    return max(found, key=lambda e: e['marked_at']) if found else None


def _active(o, now, data):
    """Holds until its reset (unknown: 5h after the error), or until data captured after the error
    shows a later 5h window. Older data, whatever its percentage, never ends it."""
    if not o or o['marked_at'] > now + 60:
        return False
    bound = o['resets_at'] or o['marked_at'] + WINDOW_MIN * 60
    if now >= bound:
        return False
    newer = data and (data.get('seen_at') or 0) > o['marked_at']
    return not (newer and data.get('resets_at') and data['resets_at'] > bound + 60)


def exhausted(agent, now=None, data=None):
    """The 5h entry forced to 0% left while a confirmed limit error is active, else None.
    `data` is the regular 5h entry: its percentage, stale or not, never masks the error."""
    now = now or time.time()
    cands = [_read_override(agent)]
    if agent == 'claude':
        try:
            cands.append(claude_log_override(now))
        except Exception:
            pass
    live = [o for o in cands if _active(o, now, data)]
    if not live:
        return None
    o = max(live, key=lambda o: o['marked_at'])
    return dict(pct=100.0, resets_at=o['resets_at'], seen_at=now, marked_at=o['marked_at'],
                source=o['source'], exhausted=True)


def snapshot(now=None):
    """{'codex', 'claude': 5h entry|None, 'codex_wk', 'claude_wk': weekly entry|None}, reused for TTL seconds."""
    t = time.time()
    if now is None and _snap['val'] is not None and t - _snap['at'] < TTL:
        return _snap['val']
    val = {}
    for who, fn in (('codex', codex_windows), ('claude', claude_windows)):
        try:
            w = fn(now)
        except Exception:
            w = {}
        try:
            ov = exhausted(who, now, w.get('five_hour'))
        except Exception:
            ov = None
        val[who], val[f'{who}_wk'] = ov or w.get('five_hour'), w.get('seven_day')
    if now is None:
        _snap.update(at=t, val=val)
    return val


# ---------- rendering ----------

def vlen(s):
    return len(ANSI.sub('', s))


def _cut(s, n):
    """First n visible characters of s, escapes kept, then a reset."""
    out, seen, i = [], 0, 0
    while i < len(s) and seen < n:
        m = ANSI.match(s, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        out.append(s[i])
        seen += 1
        i += 1
    return ''.join(out) + RESET


def left(entry):
    return 100.0 - entry['pct']


def is_stale(entry, now=None):
    """True when the entry was captured more than STALE seconds ago. Overrides are never stale."""
    if not entry or entry.get('exhausted'):
        return False
    now = now or time.time()
    seen = entry.get('seen_at')
    if not seen or seen > now + CLOCK_SKEW:     # unknown or future capture time: not fresh
        return True
    return now - seen > STALE


def reset_text(entry, weekly=False):
    if not entry.get('resets_at'):
        return 'unknown'
    try:
        t = datetime.fromtimestamp(entry['resets_at'])
    except (OverflowError, OSError, ValueError, TypeError):     # out of range for this platform's clock
        return 'unknown'
    return t.strftime('%a %-m/%-d') if weekly else t.strftime('%-I:%M%p').lower()


def variants(label, entry, color, weekly=False, now=None):
    """Renderings from richest to smallest, as (visible_text_len, ansi_text).
    Fields are fixed width so stacked rows line up when right-aligned."""
    c = f'{CSI}38;2;{color[0]};{color[1]};{color[2]}m'
    win = 'wk' if weekly else '5h'
    name = f'{c}{CSI}1m{label:<6}{RESET}'
    short = f'{c}{CSI}1m{label}{RESET}'
    if not entry:
        opts = [f'{name} {DIM}{win} unavailable{RESET}', f'{short} {DIM}{win} n/a{RESET}']
    else:
        rem = left(entry)
        reset = f'{DIM}{("↻" + reset_text(entry, weekly)):>10}{RESET}'

        def bar(n):
            k = int(round(rem / 100 * n))
            return f'{c}{"█" * k}{RESET}{DIM}{"░" * (n - k)}{RESET}'
        p = f'{c}{f"{round(rem)}%":>4}{RESET}'
        w = f'{DIM}{win}{RESET}'
        tag = f' {DIM}stale{RESET}' if is_stale(entry, now) else ''
        opts = [f'{name} {w} {bar(10)} {p} left{tag} {reset}',
                f'{name} {w} {bar(5)} {p} left{tag} {reset}',
                f'{name} {w} {p} left{tag} {reset}',
                f'{name} {w} {p} left{tag}{RESET}',
                f'{short} {w} {c}{round(rem)}%{RESET} left{tag}{RESET}']
        if tag:   # narrow: keep the percentage while it fits, never drop the label
            opts += [f'{short} {w} {c}{round(rem)}%{RESET}{tag}', f'{short} {w}{tag}']
    return [(vlen(o), o) for o in opts]


def place(line, opts, width, keep=36):
    """Right-align the richest option that fits. If none fits, trim the line's tail
    (never below `keep` visible chars) for the smallest option, else leave the line alone."""
    used = vlen(line)
    for n, o in opts:
        if used + 2 + n <= width:
            return line + ' ' * (width - used - n) + o
    n, o = opts[-1]
    room = width - n - 2
    if room >= keep:
        return _cut(line, room) + ' ' * (width - min(used, room) - n) + o
    return line


ROWS = (('codex', 'Codex', False), ('claude', 'Claude', False),
        ('codex_wk', 'Codex', True), ('claude_wk', 'Claude', True))


def overlay(head, width, colors, snap=None, now=None):
    """Right side of the header: Codex 5h on row 1, Claude 5h on row 2, then the
    Codex and Claude weekly bars on rows 3 and 4 (only for rows the caller provides)."""
    try:
        snap = snapshot() if snap is None else snap
        out = list(head)
        for i, (key, label, weekly) in enumerate(ROWS):
            if i < len(out):
                who = key.split('_')[0]
                out[i] = place(out[i], variants(label, snap.get(key), colors[who], weekly, now), width - 1)
        return out
    except Exception:
        return list(head)


# ---------- status line hook ----------

def status_text(windows):
    parts = []
    for name, tag, weekly in (('five_hour', '5h', False), ('seven_day', 'wk', True)):
        e = windows.get(name)
        if e and e.get('pct') is not None and e.get('resets_at'):
            parts.append(f'{tag} {round(left(e))}% left · resets {reset_text(e, weekly)}')
    return ' · '.join(parts)


def statusline(stdin=sys.stdin, stdout=sys.stdout):
    """Claude Code status line command: cache the 5h and weekly blocks, print a short line.
    Never fails loudly."""
    try:
        obj = json.loads(stdin.read() or '{}')
    except Exception:
        obj = {}
    got = {k: e for k, e in extract_claude_windows(obj).items() if e['pct'] is not None and e['resets_at']}
    if got:
        try:
            save_claude(got)
        except OSError:
            pass
        stdout.write(status_text(got))
    else:
        model = (obj.get('model') or {}).get('display_name', '') if isinstance(obj, dict) and isinstance(obj.get('model'), dict) else ''
        stdout.write(model or 'Claude')
    stdout.flush()


def _report(now=None):
    now = now or time.time()
    snap = snapshot(now)
    for key, _, weekly in ROWS:
        e = snap.get(key)
        who = f'{key.split("_")[0]} {"weekly" if weekly else "5h"}'
        if e and e.get('exhausted'):
            when = datetime.fromtimestamp(e['resets_at']).strftime('%-I:%M %p') if e.get('resets_at') else 'unknown'
            print(f'{who}: LIMIT HIT (confirmed error {int(now - e["marked_at"])}s ago), 0% left, '
                  f'resets {when} ({e["source"]})')
        elif e:
            when = datetime.fromtimestamp(e['resets_at']).strftime('%a %-m/%-d %-I:%M %p' if weekly else '%-I:%M %p')
            stale = ' STALE' if is_stale(e, now) else ''
            print(f'{who}: {left(e):.0f}% left ({e["pct"]:.0f}% used){stale}, resets {when}, '
                  f'seen {int(now - e["seen_at"])}s ago ({e["source"]})')
        else:
            print(f'{who}: unavailable')
    print(f'claude cache: {claude_cache_path()}')


if __name__ == '__main__':
    if sys.argv[1:2] == ['statusline']:
        statusline()
    else:
        _report()
