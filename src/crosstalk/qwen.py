"""Activity of the local Qwen model for the viewers: who called it, when, and how it ended.

`track()` wraps the one place every local call goes through (local.run). Only times, a fixed caller name,
the requester and a short reason code are stored: never a task, a file name, a prompt or an answer.
Recording never raises, so it cannot break or change a call.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import time

from . import scout

NAME = 'Qwen (local)'
FILE = 'local-activity.json'
KEEP = 60                       # calls remembered
READ_CAP = 64 * 1024
GRACE = 30                      # seconds past its own time limit before a running call counts as dead
RECENT = 120                    # seconds a finished call stays next to the live timers
WHO = {'codex': 'Codex', 'claude': 'Claude', 'you': 'you', 'script': 'the job queue'}
# caller -> (what it is, what happened after a failure)
CALLERS = {'scout': ('local scout', 'no fallback'),
           'cascade': ('automatic scout', 'continued with the normal cascade'),
           'queue': ('queue summary', 'job result unchanged')}
_ID = re.compile(r'[0-9a-f]{16}')
_REASON = re.compile(r'[a-z][a-z-]{0,23}')


def _num(v):
    return float(v) if type(v) in (int, float) and math.isfinite(v) and v > 0 else None


def _clean(r):
    """One stored record with only the documented fields, or None."""
    if not isinstance(r, dict) or r.get('caller') not in CALLERS or r.get('who') not in WHO:
        return None
    start, limit, end, state = _num(r.get('started')), _num(r.get('limit')), _num(r.get('finished')), r.get('state')
    pid, jid, why = r.get('pid'), r.get('id'), r.get('reason')
    if (start is None or limit is None or type(pid) is not int or not 0 < pid < 2**31
            or not isinstance(jid, str) or not _ID.fullmatch(jid)
            or state not in ('running', 'done', 'failed') or (state != 'running' and (end is None or end < start))):
        return None
    return dict(id=jid, pid=pid, caller=r['caller'], who=r['who'], started=start, limit=limit, state=state,
                finished=None if state == 'running' else end,
                reason=why if isinstance(why, str) and _REASON.fullmatch(why) else None)


def _load():
    try:
        fd = os.open(scout._cache() / FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            raw = f.read(READ_CAP + 1)
        data = json.loads(raw) if len(raw) <= READ_CAP else None
        calls = data.get('calls') if isinstance(data, dict) else None
        return [c for c in map(_clean, calls[-KEEP:]) if c] if isinstance(calls, list) else []
    except (OSError, ValueError, RecursionError):
        return []


def _save(record):
    """Insert or replace one record by id. Best effort."""
    try:
        d = scout._cache()
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(d / 'local-activity.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            calls = [c for c in _load() if c['id'] != record['id']] + [record]
            calls.sort(key=lambda c: c['started'])
            scout._atomic_write(d / FILE, dict(v=1, calls=calls[-KEEP:]))
        finally:
            os.close(fd)
    except Exception:
        pass


def track(caller, who, limit, fn):
    """Run fn() and record its start and end. fn's result and exceptions pass through unchanged."""
    record = dict(id=os.urandom(8).hex(), pid=os.getpid(), caller=caller, who=who, started=time.time(),
                  limit=limit, state='running', finished=None, reason=None)
    _save(record)
    state, reason = 'failed', 'interrupted'
    try:
        result = fn()
        state, reason = 'done', 'cut-off' if isinstance(result, dict) and result.get('truncated') else None
        return result
    except Exception as e:
        reason = getattr(e, 'reason', None) or 'error'
        raise
    finally:
        _save(dict(record, state=state, reason=reason, finished=max(time.time(), record['started'])))


def calls(now=None):
    """Recorded calls, oldest first. A running call whose process is gone, or that is well past its own
    limit (a reused process id), becomes `lost`: its real end is unknown, so `finished` stays None."""
    now = time.time() if now is None else now
    out = []
    for c in _load():
        if c['started'] > now + 5:
            continue
        if c['state'] == 'running' and (now > c['started'] + c['limit'] + GRACE or not scout._alive(c['pid'])):
            c = dict(c, state='lost')
        out.append(c)
    return out


def took(c):
    s = c['finished'] - c['started']
    return f'{s:.1f}s' if s < 10 else f'{s:.0f}s' if s < 60 else f'{int(s) // 60}m {int(s) % 60:02d}s'


def purpose(c):
    what = CALLERS[c['caller']][0]
    return what if c['caller'] == 'queue' else f'{what} for {WHO[c["who"]]}'


def result(c):
    """'answered in 2.1s', 'failed after 30s (timeout)' or 'interrupted, end time unknown'."""
    if c['state'] == 'lost':
        return 'interrupted, end time unknown'
    if c['state'] == 'done':
        return f'answered in {took(c)}' + (' (cut off)' if c['reason'] == 'cut-off' else '')
    return f'failed after {took(c)} ({c["reason"] or "error"})'


def line(c):
    """The compact log line."""
    if c['state'] == 'running':
        return f'{NAME} started · {purpose(c)}'
    return f'{NAME} {result(c)} · {purpose(c)}' + ('' if c['state'] == 'done' else f' · {CALLERS[c["caller"]][1]}')


def status(found, now):
    """Same shape as the feed's other agents, plus `recent`: the last call that finished just now."""
    live = [dict(since=c['started'], doing=purpose(c), kind='local') for c in reversed(found) if c['state'] == 'running']
    ended = [c for c in found if c['finished'] and 0 <= now - c['finished'] <= RECENT]
    last = max(ended, key=lambda c: c['finished']) if ended else None
    top = live[0] if live else {}
    return dict(last=max((c['finished'] or c['started'] for c in found), default=0), active=bool(live), limited=False,
                since=top.get('since'), doing=top.get('doing'), tasks=live,
                recent=last and dict(ok=last['state'] == 'done', finished=last['finished'], text=result(last),
                                     doing=purpose(last)))


def refresh(d, now):
    """Update only the local model's status in an existing timeline (the demo has none and is left alone)."""
    if d and 'qwen' in d.get('status', {}):
        d['status']['qwen'] = status(calls(now), now)


def events(found):
    """One feed event per call, placed at its end once that is known."""
    return [dict(at=c['finished'] or c['started'], frm='qwen', to=c['who'], kind='say', text=line(c),
                 state={'running': 'running', 'done': 'ok'}.get(c['state'], 'fail')) for c in found]
