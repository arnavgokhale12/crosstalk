"""Next workflow retry, from saved scheduler state only, for the terminal and browser headers.

`status()` is passive: it reads a few local files and returns a small JSON-safe dict. It never raises, writes,
takes or probes a lock, starts a process, asks launchd, uses the network or looks at provider usage.

Three kinds of entry, never mixed up:
  scheduled  a verified wake: a live timer process that will resume an unchanged paused run at that time
  eligible   a time after which the ready queue MAY retry an approved job (None = not known)
  recheck    the reset is unknown; the time is only when the queue looks at the paused job again
The queue's check interval is none of these. It is reported apart, under `checks`, with no guessed next check.

Result: {now, state, next, agents: {codex, claude, agy, qwen}, checks: {state, interval, last_check}, problems}
  state     pending | none | absent (no queue, no wake records) | unavailable (the queue file can't be read; a
            verified wake is still given in `next`, as wakes don't depend on the queue)
  entry     {kind, at, due, owner, task, reason}, plus held=True when queue checks are off or stale
  checks    on (the last check is recent; launchd itself is not asked) | off | stale | busy | absent (no queue)
  problems  [{code, task}] with fixed codes
Goals, notes, reports, paths and dispatch details are never returned.

Wakes are verified with the same code that fires them, which looks under orchestrate.state_root(). Wakes below
any other `state_root` argument therefore stay `wake-unverified`.
"""
import hashlib
import json
import math
import os
import plistlib
import re
import stat
import time
from datetime import datetime
from itertools import islice
from pathlib import Path

from . import orchestrate, wake

AGENTS = ('codex', 'claude', 'agy', 'qwen')
KINDS = ('scheduled', 'eligible', 'recheck')        # also the order for equal times
PLIST = 'Library/LaunchAgents/local.crosstalk.ready-queue.plist'

# Mirrors of scripts/ready_queue.py, which is not part of the installed package.
QUEUE_VERSION = 1
ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
STATUSES = ('pending', 'running', 'watching', 'paused', 'quota_wait', 'done', 'failed', 'uncertain')
TYPES = ('research', 'edit', 'direct')
WAITS_RE = re.compile(r'(' + ID_RE.pattern + r') waits: ')      # drain(): '<id> waits: <why>'

ENDED = ('finished', 'fired', 'cancelled', 'refused', 'skipped', 'expired')     # wakes that are over
RUNS_MAX = 500
JOBS_MAX = 500
JSON_CAP = 8 * 1024 * 1024
SMALL_CAP = 64 * 1024           # wake.json, wake.lock, the plist
TIME_MAX = 1e11                 # later "times" are milliseconds or damage
SKEW = 60                       # a past event may be this far ahead of our clock
RUN_MAX = 5400                  # seconds a running job may hold off the next check
STALE_MIN = 600

REASONS = dict(wake='resumes the paused run',
               quota_wait='one research retry after the Claude reset',
               paused='may resume after the reset',
               quota='waits for Claude capacity',
               quota_unknown='waits for Claude capacity, reset unknown',
               recheck='reset unknown, the queue looks again')


# ---------- safe reads ----------

def _read(path, cap):
    """(bytes, None) | (None, 'missing' | 'unreadable'). Regular files only, links are not followed."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError):
        return None, 'missing'
    except (OSError, ValueError):
        return None, 'unreadable'
    try:
        with os.fdopen(fd, 'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None, 'unreadable'
            raw = f.read(cap + 1)
    except OSError:
        return None, 'unreadable'
    return (raw, None) if len(raw) <= cap else (None, 'unreadable')


def _object(raw):
    try:
        v = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return v if isinstance(v, dict) else None


def _num(v):
    """A usable positive number as float, else None (bool, NaN, inf, text and absurd sizes are rejected)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if 0 < v <= TIME_MAX else None      # false for NaN


def _past(v, now):
    v = _num(v)
    return v if v is not None and v <= now + SKEW else None


def _id(v):
    return v if isinstance(v, str) and ID_RE.fullmatch(v) else None


def _entry(kind, at, now, owner, task, why):
    return dict(kind=kind, at=at, due=at is not None and at <= now, owner=owner, task=task, reason=REASONS[why])


def _order(e):
    at = e['at']
    return not e['due'], at is None, at or 0.0, KINDS.index(e['kind']), e['task']


# ---------- wakes ----------

def _wake(d, job, now):
    """(entry, None) for a verified wake, (None, code) for one that can't be trusted."""
    target, expires, pid = _num(job.get('target')), _num(job.get('expires')), job.get('pid')
    project, sha = job.get('project'), job.get('checkpoint_sha')
    if (job.get('status') != 'waiting' or not _id(job.get('id')) or target is None or expires is None
            or not isinstance(project, str) or not os.path.isabs(project) or not isinstance(sha, str)):
        return None, 'wake-unverified'
    if now > expires:
        return None, 'wake-expired'
    lock = _object(_read(d / 'wake.lock', SMALL_CAP)[0]) or {}
    if type(pid) is not int or pid <= 1 or type(lock.get('pid')) is not int or lock['pid'] != pid:
        return None, 'wake-not-running'
    try:
        if not wake.alive(pid):
            return None, 'wake-not-running'
        if wake.paths(project)['dir'].resolve() != d.resolve():
            return None, 'wake-unverified'
    except Exception:
        return None, 'wake-unverified'
    raw, _why = _read(d / 'state.json', JSON_CAP)       # bounded, before the shared check reads it again
    st = _object(raw)
    if st is None:
        return None, 'wake-unverified'
    if hashlib.sha256(raw).hexdigest() != sha:
        return None, 'wake-checkpoint-changed'
    try:
        if wake.check_checkpoint(project)[1] != sha:
            return None, 'wake-checkpoint-changed'
    except Exception:
        return None, 'wake-unverified'
    # The coordinator clears `owner` when it pauses; the lead is then the agent that resumes.
    owner = next((a for a in (st.get('owner'), st.get('lead')) if a in ('codex', 'claude')), None)
    return _entry('scheduled', target, now, owner, f'wake {job["id"]}', 'wake'), None


def _wakes(root, now, problems):
    """(entries, whether any wake record exists)."""
    try:
        with os.scandir(str(root / 'runs')) as it:
            found = list(islice(it, RUNS_MAX + 1))
    except (FileNotFoundError, NotADirectoryError):
        return [], False
    except OSError:
        problems.append(dict(code='runs-unreadable', task=None))
        return [], False
    if len(found) > RUNS_MAX:
        problems.append(dict(code='runs-truncated', task=None))
    out, seen = [], False
    for f in sorted(found[:RUNS_MAX], key=lambda f: f.name):
        try:
            if not f.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        d = Path(f.path)
        raw, why = _read(d / 'wake.json', SMALL_CAP)
        if why == 'missing':
            continue
        seen = True
        job = _object(raw)
        if job is None:
            problems.append(dict(code='wake-unverified', task=None))
            continue
        if job.get('status') in ENDED:
            continue
        if os.path.lexists(str(d / 'wake.cancel')):     # cancel requested: the timer stops at its next tick
            continue
        entry, code = _wake(d, job, now)
        if entry:
            out.append(entry)
        else:
            problems.append(dict(code=code, task=f'wake {job["id"]}' if _id(job.get('id')) else None))
    return out, seen


# ---------- queue ----------

def _queue_dir():
    p = os.environ.get('READY_QUEUE_DIR')
    if p:
        return Path(p).expanduser()
    p = os.environ.get('CROSSTALK_STATE_DIR')
    if p:
        return Path(p).expanduser() / 'ready-queue'
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'crosstalk' / 'ready-queue'


def _jobs(data, problems):
    """Valid jobs by id. A damaged one is left out and reported."""
    jobs = {}
    if len(data['jobs']) > JOBS_MAX:
        problems.append(dict(code='queue-truncated', task=None))
    for j in data['jobs'][:JOBS_MAX]:
        jid = _id(j.get('id')) if isinstance(j, dict) else None
        ok = (jid and jid not in jobs and j.get('status') in STATUSES and (j.get('type') or 'research') in TYPES
              and isinstance(j.get('deps', []), list))
        if ok:
            jobs[jid] = j
        else:
            problems.append(dict(code='queue-job-invalid', task=jid))
    return jobs


def _queue(data, jobs, now, problems):
    out = []

    def add(kind, at, jid, why):
        t = _num(at)
        if at is not None and t is None:
            problems.append(dict(code='queue-time-invalid', task=jid))
        else:
            out.append(_entry(kind, t, now, 'claude', jid, why))      # the queue starts Claude only

    def met(d):
        """Like the queue's dep_met: done, or a failed or uncertain direct worker whose outcome was accepted."""
        dep = jobs.get(d) if isinstance(d, str) else None
        return bool(dep) and (dep.get('status') == 'done' or (
            dep.get('type') == 'direct' and bool(dep.get('accepted_at')) and dep.get('status') in ('failed', 'uncertain')))

    def may_run(j):
        return j.get('ready') is True and all(met(d) for d in j.get('deps', []))

    for jid, j in jobs.items():
        if not may_run(j):
            continue
        kind = j.get('type') or 'research'
        if j['status'] == 'quota_wait' and kind == 'research' and j.get('retry_after') is not None:
            add('eligible', j['retry_after'], jid, 'quota_wait')
        elif j['status'] == 'paused' and kind == 'edit':
            if j.get('not_before') is not None:
                add('eligible', j['not_before'], jid, 'paused')
            elif j.get('recheck_at') is not None:
                add('recheck', j['recheck_at'], jid, 'recheck')

    dispatch = data.get('dispatch')
    if isinstance(dispatch, dict) and dispatch.get('state') in ('quota', 'quota_unknown'):
        detail = dispatch.get('detail')
        m = WAITS_RE.match(detail) if isinstance(detail, str) else None
        j = jobs.get(m.group(1)) if m else None
        if j and j['status'] == 'pending' and (j.get('type') or 'research') != 'direct' and may_run(j):
            at = dispatch.get('next_at') if dispatch['state'] == 'quota' else None
            add('eligible', at, j['id'], 'quota_unknown' if at is None else 'quota')
    return out


# ---------- queue checks ----------

def _interval(path, problems):
    """StartInterval in seconds when the plist configures checks, else None."""
    raw, why = _read(path, SMALL_CAP)
    if why == 'missing':
        return None
    try:
        conf = plistlib.loads(raw)
        disabled, every = conf.get('Disabled', False), _num(conf.get('StartInterval'))
    except Exception:                       # plistlib raises several unrelated types
        disabled, every = False, None
    if disabled is not False:
        return None
    if every is None:
        problems.append(dict(code='checks-unreadable', task=None))
    return every


def _checks(data, jobs, every, now):
    def at(name):
        v = data.get(name)
        return _past(v.get('at'), now) if isinstance(v, dict) else None
    last = max((t for t in (at('dispatch'), at('last_tick')) if t is not None), default=None)
    if every is None:
        state = 'off'
    else:
        margin = max(3 * every, STALE_MIN)
        running = [j for j in jobs.values() if j['status'] == 'running']
        # A resumed edit job keeps its first started_at, so the check just before the resume counts too.
        starts = [t for t in [_past(j.get('started_at'), now) for j in running] + [last] if t is not None]
        if running:
            state = 'busy' if starts and now <= max(starts) + RUN_MAX + margin else 'stale'
        else:
            state = 'on' if last is not None and now - last <= margin else 'stale'
    return dict(state=state, interval=every, last_check=last)


# ---------- public ----------

def _status(now, state_root, queue_dir, plist):
    problems = []
    root = Path(state_root) if state_root is not None else orchestrate.state_root()
    entries, woke = _wakes(root, now, problems)

    every = _interval(Path(plist) if plist is not None else Path.home() / PLIST, problems)
    raw, why = _read((Path(queue_dir) if queue_dir is not None else _queue_dir()) / 'queue.json', JSON_CAP)
    data, state = _object(raw), None
    if why == 'missing':
        checks = dict(state='absent', interval=every, last_check=None)
        state = None if woke else 'absent'
    elif (data is None or type(data.get('version')) is not int or data['version'] != QUEUE_VERSION
          or not isinstance(data.get('jobs'), list)):
        problems.append(dict(code='queue-unreadable', task=None))
        checks = _checks({}, {}, every, now)
        state = 'unavailable'
    else:
        jobs = _jobs(data, problems)
        checks = _checks(data, jobs, every, now)
        queued = _queue(data, jobs, now, problems)
        if checks['state'] in ('off', 'stale'):
            for e in queued:
                e['held'] = True            # nothing will act on it until checks run again
        entries += queued

    entries.sort(key=_order)
    return dict(now=now, state=state or ('pending' if entries else 'none'), next=entries[0] if entries else None,
                agents={a: next((e for e in entries if e['owner'] == a), None) for a in AGENTS},
                checks=checks, problems=problems)


def status(now=None, state_root=None, queue_dir=None, plist=None):
    """The next saved retry, per the module docstring. Never raises."""
    now = _num(now) or time.time()
    try:
        return _status(now, state_root, queue_dir, plist)
    except Exception:
        return dict(now=now, state='unavailable', next=None, agents=dict.fromkeys(AGENTS),
                    checks=dict(state='off', interval=None, last_check=None),
                    problems=[dict(code='internal-error', task=None)])


def clock(ts, now=None):
    """Local '2:05 PM'; 'Tue 2:05 PM' on another day; with the date too when the weekday alone is ambiguous."""
    ts, now = _num(ts), _num(now) or time.time()
    if ts is None:
        return 'unknown'
    try:
        t = datetime.fromtimestamp(ts)
        days = abs((t.date() - datetime.fromtimestamp(now).date()).days)
    except (OSError, OverflowError, ValueError):
        return 'unknown'
    return t.strftime('%-I:%M %p' if not days else '%a %-I:%M %p' if days < 7 else '%a %d %b %-I:%M %p')


def countdown(seconds):
    """'45s', '4m 05s', '1h 05m' or '2d 03h'; never negative; 'unknown' without a usable number."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
        return 'unknown'
    s = max(0, int(seconds))
    if s < 60:
        return f'{s}s'
    if s < 3600:
        return f'{s // 60}m {s % 60:02d}s'
    if s < 86400:
        return f'{s // 3600}h {s % 3600 // 60:02d}m'
    return f'{s // 86400}d {s % 86400 // 3600:02d}h'
