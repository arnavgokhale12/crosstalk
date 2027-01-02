"""Opt-in local wake timer: `crosstalk wake` resumes one paused coordinated run ONCE, later.

For when both CLIs are out of quota. A plain local timer (no AI): it waits on the OS clock,
then calls the public `crosstalk resume` entry point once for one project. While waiting it makes
no model calls, polls no tokens, reads nothing remote and changes no system service.

  crosstalk wake [--at TIME | --in DURATION] [--background] [--dry-run] [--project DIR]
  crosstalk wake status | cancel [--project DIR]

Safety rules:
- Only a checkpoint paused for capacity (quota / no usable CLI), or a not-yet-planned goal
  scheduled with `crosstalk run --wake-at`, is eligible. Done, running, BLOCKED (a question),
  interrupted / partial-edit and other pauses are refused; wake never passes
  --continue-interrupted and never answers anything.
- The checkpoint is hashed when armed; if it changed by fire time (other goal, edits), wake refuses.
- Reset times come from --at/--in or from local quota windows (5h AND weekly; a window at
  <= 10% left (the protect line), or a confirmed limit, is out until its reset). Unknown or stale data is never
  treated as a reset; a confirmed limit with no known reset counts as out, reset unknown.
- `crosstalk run` arms this by default after a pause for capacity with a known reset (`--no-wake`
  turns that off; see docs/wake.md). Only such run-armed jobs (`auto`) may re-arm themselves, at most
  MAX_REARMS times, when the resumed run pauses again for capacity with a strictly later known reset;
  the same eligibility checks apply each time. Manual `crosstalk wake` jobs never re-arm.
- Each target fires at most once: the job is marked `fired` before resume starts and is never retried.
- One wake per project (lock file); refused inside a coordinated run or another wake.
- Metadata lives next to the run checkpoint (private, 0600, outside the repo): wake.json,
  wake.lock, wake.cancel, wake.log. The background process argv holds no goal, path or
  secret; it finds its job through an environment variable.
"""
import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import locks, procs, usage

AGENTS = ('codex', 'claude')
WAKE_ENV = 'CROSSTALK_WAKE'           # set inside a wake job: no nested wake
JOB_ENV = 'CROSSTALK_WAKE_JOB'        # background child finds its job file here (not argv)
LOCK_FD_ENV = 'CROSSTALK_WAKE_LOCK_FD'  # the inherited wake-lock file descriptor of the background child
DEPTH_ENV = 'CROSSTALK_RUN_DEPTH'     # set by `crosstalk run` for its agents
TICK = float(os.environ.get('CROSSTALK_WAKE_TICK', 10))   # seconds between clock checks
BLOCK_BELOW = usage.PROTECT_LEFT      # % left in a window that counts as "out" until its reset
                                      # (= orchestrate.PROTECT: the lead's protected floor)
GRACE = 120                           # seconds added after an inferred reset
EXPIRE_HOURS = 12.0                   # a wake that oversleeps past target+this does not fire
MAX_AHEAD = 8 * 86400                 # weekly windows are 7 days
JUMP = 60                             # seconds of unexplained clock change worth reporting
UNSAFE_RE = re.compile(r'blocked|interrupt|files changed|changing files|acknowledge|verdict|failed again|'
                       r'no usable plan|transfer limit|clarify|pick a lead|inspect|verification|'
                       r'required check|not verified', re.I)
CAPACITY_RE = re.compile(r'quota|usage limit|rate limit|no usable CLI|no CLI can execute|cannot execute|'
                         r'cannot rework|capacity', re.I)
ACTIVE = ('starting', 'waiting')
LOG_MAX = 1 << 20                     # bytes of wake.log before it is rotated
MAX_REARMS = 2                        # automatic re-arms of one run-armed job after a safe capacity re-pause


class Refused(Exception):
    pass


def say(s):
    print(s, flush=True)


def when(ts):
    return datetime.fromtimestamp(ts).strftime('%a %Y-%m-%d %H:%M') if ts else '?'


def clip(s, n=160):
    s = ' '.join(str(s or '').split())
    return s if len(s) <= n else s[:n - 1] + '…'


# ---------- paths, private files, lock ----------

def paths(project):
    from . import orchestrate as o          # read-only use of the run checkpoint location
    try:
        d = o.run_dir(project)
    except o.Refused as e:
        raise Refused(str(e))
    return dict(dir=d, state=d / 'state.json', job=d / 'wake.json', lock=d / 'wake.lock',
                cancel=d / 'wake.cancel', log=d / 'wake.log')


def fresh_secs():
    from . import orchestrate as o
    return float(getattr(o, 'FRESH', 3 * 3600))


def private_dir(d):
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass


def write_json(path, obj):
    private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix='.wake.', suffix='.tmp', dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as fh:
            json.dump(obj, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path):
    try:
        v = json.loads(Path(path).read_text())
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lock_pid(path):
    try:
        return int((read_json(path) or {}).get('pid', 0))
    except (TypeError, ValueError):
        return 0


class WakeLock:
    """One wake per project: a kernel lock (locks.FileLock) that can be handed to the background child,
    which inherits the open file (pass_fds). A dead holder never blocks; a reused pid never looks alive."""

    def __init__(self, path):
        self.path, self.lock = Path(path), locks.FileLock(path)

    @property
    def owned(self):
        return self.lock.owned

    @property
    def fd(self):
        return self.lock.fd

    def acquire(self):
        private_dir(self.path.parent)
        try:
            self.lock.acquire()
        except locks.Busy as e:
            raise Refused(f'a wake is already armed for this project (pid {e.pid or "unknown"}); '
                          'see `crosstalk wake status` or `crosstalk wake cancel`')
        return self

    def handoff(self, pid):
        self.lock.handoff(pid)

    def release(self):
        self.lock.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


def adopt(path, fd=None):
    """Child side of a handoff: the lock file descriptor it inherited (LOCK_FD_ENV) must hold that lock."""
    fd = fd if fd is not None else os.environ.get(LOCK_FD_ENV)
    try:
        return locks.adopt(path, int(fd))
    except (TypeError, ValueError, locks.Busy):
        raise Refused('wake lock was not handed to this process')


def guard():
    if os.environ.get(DEPTH_ENV):
        raise Refused('refusing to arm a wake from inside a coordinated run (no recursive delegation)')
    if os.environ.get(WAKE_ENV):
        raise Refused('refusing to arm a wake from inside a wake job')


# ---------- checkpoint eligibility ----------

def check_checkpoint(project):
    """(state, sha256) for a checkpoint that is safe to resume unattended; else Refused."""
    p = paths(project)
    try:
        raw = p['state'].read_bytes()
    except OSError:
        raise Refused('no run checkpoint for this project; nothing to resume')
    try:
        st = json.loads(raw)
    except ValueError:
        raise Refused('the checkpoint is unreadable; inspect it with `crosstalk status`')
    status = st.get('status')
    if status == 'done':
        raise Refused('the run already finished')
    if status != 'paused':
        raise Refused(f'the run is {status!r}, not paused; wake only resumes a paused run')
    for s in st.get('steps') or []:
        if s.get('state') in ('running', 'interrupted'):
            raise Refused(f'step "{clip(s.get("title"), 60)}" is {s["state"]}: partial edits need your inspection '
                          'and `crosstalk resume --continue-interrupted`; wake never does that')
        if s.get('state') in ('unverified', 'checking'):
            raise Refused(f'step "{clip(s.get("title"), 60)}" is not verified: inspect it and resume yourself; '
                          'wake never re-runs a failed check')
    chk = st.get('check')
    if chk is not None and not (isinstance(chk, dict) and chk.get('source') == 'user --check'
                                and isinstance(chk.get('argv'), list) and chk['argv']):
        raise Refused('the checkpoint holds a check that was not set with --check; wake never runs it')
    reason = f'{st.get("pause_reason") or ""} | {st.get("next") or ""}'
    if UNSAFE_RE.search(reason):
        raise Refused(f'the run paused for a reason that needs you: {clip(reason)}')
    scheduled = st.get('scheduled') is True and not st.get('steps')   # `crosstalk run --wake-at`: not planned yet
    kind = st.get('pause_kind')
    if kind is not None:                     # structured (this version): the pause says what it waits for
        if not scheduled and kind != 'capacity':
            raise Refused(f'the run did not pause for capacity ({kind}): {clip(reason)}')
    elif not scheduled and not CAPACITY_RE.search(reason):     # an older checkpoint: read its text as before
        raise Refused(f'the run did not pause for capacity: {clip(reason)}')
    return st, hashlib.sha256(raw).hexdigest()


# ---------- reset times ----------

def agent_ready(agent, snap, blocks, now, fresh):
    """(ready_at|None, note, out). ready_at None = unknown; ready_at == now = capacity now.
    out = known to be without capacity now (a future ready_at, or a confirmed limit whose reset is
    unknown). Weekly and 5h both count; the later reset wins. Unknown or stale data is never a reset."""
    contrib, out_unknown = [], None
    b = (blocks or {}).get(agent)
    if isinstance(b, (int, float)) and not isinstance(b, bool) and b > now:   # 0 = this run only; resume clears it
        contrib.append((b, 'quota failure in this run'))
    unknown = None
    for key, label in ((agent, '5h'), (f'{agent}_wk', 'weekly')):
        e = (snap or {}).get(key)
        if e and e.get('exhausted') and e.get('pct') is not None and not e.get('resets_at'):
            out_unknown = f'confirmed {label} limit, reset unknown'
            continue
        if not e or e.get('pct') is None or not e.get('resets_at') or e['resets_at'] <= now:
            unknown = unknown or f'{label} window unknown'
            continue
        left = 100.0 - e['pct']
        if left <= BLOCK_BELOW or e.get('exhausted'):   # used up: stays out until its reset, even if old
            contrib.append((e['resets_at'], f'{label} {left:.0f}% left' + (' (confirmed)' if e.get('exhausted') else '')))
        elif now - (e.get('seen_at') or 0) > fresh:
            unknown = unknown or f'{label} data is stale ({left:.0f}% left when seen)'
    if contrib:
        t, why = max(contrib)
        if out_unknown or unknown:      # out now, but when it returns is not known: no guess
            return None, f'{agent}: out until at least {when(t)} ({why}); {out_unknown or unknown}', True
        return t, f'{agent}: out until {when(t)} ({why})', True
    if out_unknown:
        return None, f'{agent}: out, reset unknown ({out_unknown})', True
    if unknown:
        return None, f'{agent}: {unknown}', False
    return now, f'{agent}: has capacity now', False


def readiness(snap, blocks, now, fresh):
    return {a: agent_ready(a, snap, blocks, now, fresh) for a in AGENTS}


def all_out(R):
    return all(out for _, _, out in R.values())


def parse_at(text, now):
    """Local wall-clock time: 'HH:MM' (next occurrence) or 'YYYY-MM-DD HH:MM'."""
    s = text.strip().replace('T', ' ')
    base = datetime.fromtimestamp(now)
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except ValueError:
            pass
    try:
        hm = datetime.strptime(s, '%H:%M')
    except ValueError:
        raise Refused(f'--at {text!r}: use HH:MM or "YYYY-MM-DD HH:MM" (local time)')
    t = base.replace(hour=hm.hour, minute=hm.minute, second=0, microsecond=0)
    if t.timestamp() <= now:
        t += timedelta(days=1)
    return t.timestamp()


DURATION_RE = re.compile(r'(?:\s*\d+(?:\.\d+)?\s*[smhd])+\s*')


def parse_in(text):
    s = str(text or '').strip().lower()
    if not DURATION_RE.fullmatch(s):         # every number needs its unit: "1h30" is refused, not read as 1h
        raise Refused(f'--in {text!r}: use a duration like 45m, 2h or 1h30m')
    secs = sum(float(n) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[u]
               for n, u in re.findall(r'(\d+(?:\.\d+)?)\s*([smhd])', s))
    if not 0 < secs <= MAX_AHEAD:
        raise Refused(f'--in {text!r}: must be more than 0 and at most {MAX_AHEAD // 86400} days')
    return secs


# ---------- waiting and firing ----------

def wait_until(job, p, clock, sleep, out, tick):
    """'due' | 'expired' | 'cancelled'. Re-reads the wall clock every tick (survives laptop sleep)."""
    while True:
        now = clock()
        if cancel_requested(p, job):
            return 'cancelled'
        if now >= job['target']:
            return 'expired' if now > job['expires'] else 'due'
        step = max(0.0, min(tick, job['target'] - now))
        sleep(step)
        after = clock()
        if after - now > step + JUMP:
            out(f'clock advanced {int(after - now)}s during a {step:.0f}s wait (sleep or clock change); rechecking')
        elif after < now - JUMP:
            out(f'clock moved back {int(now - after)}s; rechecking')


def default_fire(project):
    from . import orchestrate as o
    os.environ[WAKE_ENV] = '1'               # agents started by the resumed run inherit it: no nested wake
    sha = (read_json(paths(project)['job']) or {}).get('checkpoint_sha')
    if not (isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{64}', sha)):
        say('crosstalk wake: not resuming: the wake job no longer names its checkpoint')
        return 1
    # resume checks the checkpoint is still exactly the one this wake was armed (and just checked) for
    return o.main(['resume', '--project', str(project), '--expect-sha', sha])


def resumed_sha(p, job):
    """sha256 of the checkpoint the resumed run itself saved last (under its project lock), or None."""
    o = sys.modules.get('crosstalk.orchestrate')
    sha, at = (getattr(o, 'LAST_SAVED', {}) or {}).get(str(p['state']), (None, 0))
    return sha if sha and at >= (job.get('fired_at') or 0) else None


def finish(p, job, status, note='', keep_cancel=False, **kw):
    """keep_cancel: a re-arm decision follows, and a cancel that arrived meanwhile must still stop it (and the
    next wait, if one was armed first); the marker is cleared only once nothing more can be armed."""
    job.update(status=status, note=clip(note, 300), finished_at=time.time(), **kw)
    write_json(p['job'], job)
    if not keep_cancel:
        clear_cancel(p)


def _cancel_ids(p):
    """The job ids the marker names; [''] for an empty marker (older versions or a bare touch); [] if none."""
    try:
        text = p['cancel'].read_text(errors='replace')
    except OSError:
        return []
    ids = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return ids or ['']


def mark_cancel(p, job):
    """Ask the wake for `job` (and only it, or the re-arm it would make) to stop. Ids already named are kept,
    so a late cancel for one job never drops another's. Written whole under a lock: never an empty wildcard."""
    import fcntl
    lk = os.open(str(p['cancel']) + '.lock', os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(lk, fcntl.LOCK_EX)
        have = _cancel_ids(p)
        if '' in have:                       # an empty marker already stops every wake: keep it as it is
            return
        ids = have + [str(job.get('id') or '?')]
        _write_cancel(p, '\n'.join(dict.fromkeys(ids)) + '\n')
    finally:
        os.close(lk)


def _write_cancel(p, text):
    fd, tmp = tempfile.mkstemp(prefix='.cancel.', dir=str(p['cancel'].parent))   # whole or not at all
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
        os.close(fd)
        os.replace(tmp, str(p['cancel']))
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cancel_requested(p, job):
    """A cancel marker for this job or for the job it was re-armed from. An empty marker (older versions,
    or a bare touch) applies to whatever wake reads it."""
    ids = _cancel_ids(p)
    return '' in ids or any(i in ids for i in (job.get('id'), job.get('previous')) if i)


def clear_cancel(p):
    try:
        p['cancel'].unlink()
    except FileNotFoundError:
        pass


def execute_job(project, out=say, clock=time.time, sleep=time.sleep, fire=default_fire,
                snap_fn=None, tick=None):
    """Wait for the job's target, re-check everything, then fire resume once. Caller holds the lock."""
    p = paths(project)
    job = read_json(p['job'])
    if not job or job.get('status') not in ACTIVE:
        raise Refused(f'no armed wake job (status {job and job.get("status")}); it fires only once')
    job.update(status='waiting', pid=os.getpid())
    try:                                     # an interrupt from here to the wait's end is a cancel
        write_json(p['job'], job)
        out(f'waiting until {when(job["target"])} ({job["source"]}); Ctrl-C or `crosstalk wake cancel` stops it')
        res = wait_until(job, p, clock, sleep, out, TICK if tick is None else tick)
    except KeyboardInterrupt:
        res = 'cancelled'
    if res == 'cancelled':
        finish(p, job, 'cancelled', 'cancelled before firing')
        out('wake cancelled; nothing was run')
        return 0
    if res == 'expired':
        finish(p, job, 'expired', f'woke at {when(clock())}, after the expiry {when(job["expires"])}')
        out('wake expired (the machine slept past the window); nothing was run')
        return 1
    try:
        return _check_and_fire(project, p, job, out, clock, sleep, fire, snap_fn, tick)
    except KeyboardInterrupt:
        j = read_json(p['job']) or job
        if j.get('status') in ACTIVE:            # stopped while checking, before anything fired
            finish(p, j, 'cancelled', 'interrupted before firing')
            out('wake cancelled; nothing was run')
            return 0
        raise


def _check_and_fire(project, p, job, out, clock, sleep, fire, snap_fn, tick):
    try:
        _, sha = check_checkpoint(project)
    except Refused as e:
        finish(p, job, 'refused', str(e))
        out(f'not resuming: {e}')
        return 1
    if sha != job['checkpoint_sha']:
        finish(p, job, 'refused', 'the checkpoint changed since the wake was armed')
        out('not resuming: the checkpoint changed since the wake was armed; check `crosstalk status`')
        return 1
    now = clock()
    try:
        snap = (snap_fn or (lambda: usage.snapshot(now)))() or {}
    except Exception:
        snap = {}
    st = read_json(p['state']) or {}
    R = readiness(snap, st.get('blocks'), now, fresh_secs())
    if all_out(R):                           # includes confirmed limits whose reset is unknown
        known = [t for t, _, _ in R.values() if t is not None]
        later = f'earliest {when(min(known))}' if known else 'reset unknown'
        finish(p, job, 'skipped', f'local quota data still shows both CLIs out ({later})', keep_cancel=True)
        out(f'not resuming: both CLIs still out by local data ({later}).')
        # a run-armed wake waits for the next reset, for exactly the checkpoint it was armed for
        nxt = rearm(project, job, p, out, clock, snap_fn, expect_sha=job['checkpoint_sha'])
        if nxt:
            return execute_job(project, out=out, clock=clock, sleep=sleep, fire=fire, snap_fn=snap_fn, tick=tick)
        clear_cancel(p)
        out('Arm again if you want.')
        return 1
    if cancel_requested(p, job):
        finish(p, job, 'cancelled', 'cancelled before firing')
        out('wake cancelled; nothing was run')
        return 0
    job.update(status='fired', fired_at=time.time())
    began = False
    try:
        write_json(p['job'], job)             # marked before resume starts: never fires twice
        out(f'firing once: crosstalk resume --project {project}')
        began = True
        code = fire(project)
    except BaseException as e:               # includes SystemExit / KeyboardInterrupt from the run
        if not began:                        # interrupted after marking, before resume started
            finish(p, job, 'cancelled', 'interrupted before resume started')
            out('wake cancelled; nothing was run')
            if isinstance(e, KeyboardInterrupt):
                return 0
            raise
        code = getattr(e, 'code', None)
        code = code if isinstance(code, int) else 1
        with procs.deferring():              # the record of a run that happened is never cut short
            finish(p, job, 'finished', f'resume raised {type(e).__name__}', result_code=code)
        raise
    with procs.deferring():                  # an interrupt now lands after the job says 'finished'
        finish(p, job, 'finished', 'resume completed' if code == 0 else
               'resume paused again' if code == 2 else f'resume exited {code}', result_code=code, keep_cancel=True)
    out(f'wake done: resume exited {code}; see `crosstalk status`')
    # a cancel during the resumed run (or arriving now) stops any re-arm: the marker stays until decided,
    # and a wait armed in the meantime sees it first
    expect = resumed_sha(p, job) if fire is default_fire else None
    refuse = 'the resumed run saved no checkpoint of its own' if fire is default_fire and expect is None else None
    nxt = rearm(project, job, p, out, clock, snap_fn, expect_sha=expect, refuse=refuse) if code == 2 else None
    if nxt:
        return execute_job(project, out=out, clock=clock, sleep=sleep, fire=fire, snap_fn=snap_fn, tick=tick)
    clear_cancel(p)
    return code


def rearm(project, job, p, out=say, clock=time.time, snap_fn=None, cancelled=False, expect_sha=None, refuse=None):
    """After a resumed run paused again: arm the next wake in this same process (it still holds the lock,
    so no second timer or run can start) only when ALL hold: the job was armed by a coordinated run
    (auto), the run keeps wake on, fewer than MAX_REARMS re-arms so far, the checkpoint is eligible
    again (capacity pause; no BLOCKED, partial, unverified or error pause), no CLI has capacity now,
    and a known reset lies strictly after this job's target. Else None (nothing armed, reason logged)."""
    def no(why):
        out(f'wake: not re-armed: {why}')
        j = read_json(p['job']) or job
        j['rearm'] = clip(f'not re-armed: {why}', 200)
        write_json(p['job'], j)
        return None
    if not job.get('auto'):
        return no('armed by hand (`crosstalk wake`); only run-armed wakes re-arm')
    n = int(job.get('rearms') or 0)
    if n >= MAX_REARMS:
        return no(f're-arm limit reached ({MAX_REARMS})')
    if cancelled or cancel_requested(p, job):
        return no('cancelled')
    if refuse:
        return no(refuse)
    try:
        st, sha = check_checkpoint(project)
    except Refused as e:
        return no(str(e))
    if expect_sha is not None and sha != expect_sha:
        return no('the checkpoint changed since this wake checked it')
    if not st.get('wake'):
        return no('wake is off for this run (--no-wake)')
    now = clock()
    try:
        snap = (snap_fn or (lambda: usage.snapshot(now)))() or {}
    except Exception:
        snap = {}
    try:
        target, src = plan_target(st, None, None, now, snap, lambda s: None)
    except Refused as e:
        return no(str(e))
    if target <= job['target']:
        return no(f'next reset {when(target)} is not after the last target {when(job["target"])}')
    new = dict(job, id=os.urandom(6).hex(), target=target, source=src, expires=target + (job['expires'] - job['target']),
               checkpoint_sha=sha, armed_at=now, status='waiting', note='', rearms=n + 1, previous=job.get('id'),
               fired_at=None, finished_at=None, result_code=None, rearm='')
    write_json(p['job'], new)
    out(f'wake: re-armed {n + 1}/{MAX_REARMS} for {when(target)} ({src}); `crosstalk wake cancel` stops it')
    return new


# ---------- arm / status / cancel ----------

def plan_target(st, at, in_, now, snap, out):
    R = readiness(snap, st.get('blocks'), now, fresh_secs())
    for _, note, _ in R.values():
        out(f'  {note}')
    if at or in_:
        t = parse_at(at, now) if at else now + parse_in(in_)
        src = f'--at {at}' if at else f'--in {in_}'
    else:
        ready_now = [a for a, (t, _, _) in R.items() if t is not None and t <= now]
        if ready_now:
            raise Refused(f'{ready_now[0]} appears to have capacity now; run `crosstalk resume` yourself '
                          '(or pass --at / --in to schedule anyway)')
        known = [(t, a) for a, (t, _, _) in R.items() if t is not None]
        if not known:
            raise Refused('reset time is unknown for both CLIs (unknown is not a reset); pass --at or --in')
        t, a = min(known)
        t += GRACE
        src = f'inferred: {a} capacity returns {when(t - GRACE)} (+{GRACE}s)'
    if t <= now:
        raise Refused(f'target {when(t)} is not in the future')
    if t - now > MAX_AHEAD:
        raise Refused(f'target {when(t)} is more than 8 days away')
    return t, src


def arm(project='.', at=None, in_=None, background=False, dry=False, expire_hours=EXPIRE_HOURS,
        out=say, clock=time.time, snap_fn=None, spawn=None, auto=False, expect_sha=None, **run_kw):
    """auto: armed by a coordinated run (may re-arm itself after a safe capacity re-pause; see rearm).
    expect_sha: the checkpoint the caller saved under its project lock; any other checkpoint (replaced after
    that lock was released) is refused, so a timer never targets a run it was not armed for."""
    guard()
    if at and in_:
        raise Refused('use either --at or --in, not both')
    project = Path(project).resolve()
    st, sha = check_checkpoint(project)
    if expect_sha is not None and sha != expect_sha:
        raise Refused('the checkpoint changed after this run saved it (another run or resume wrote it); '
                      'no wake armed: check `crosstalk status`')
    now = clock()
    try:
        snap = (snap_fn or (lambda: usage.snapshot(now)))() or {}
    except Exception:
        snap = {}
    out(f'crosstalk wake · project {project}')
    out(f'  paused: {clip(st.get("pause_reason"), 120)}')
    target, src = plan_target(st, at, in_, now, snap, out)
    p = paths(project)
    job = dict(version=1, id=os.urandom(6).hex(), project=str(project), action='resume', target=target,
               source=src, expires=target + expire_hours * 3600, checkpoint_sha=sha, armed_at=now,
               background=bool(background), status='starting', pid=None, note='', auto=bool(auto), rearms=0)
    out(f'  target: {when(target)} ({src}); expires {when(job["expires"])}')
    out(f'  then, once: crosstalk resume --project {project}  (never --continue-interrupted)')
    if dry:
        out(f'dry run: nothing armed, no file written (metadata would go to {p["job"]})')
        return 0
    lock = WakeLock(p['lock']).acquire()
    try:
        try:
            p['cancel'].unlink()
        except FileNotFoundError:
            pass
        write_json(p['job'], job)
        if not background:
            return execute_job(project, out=out, clock=clock, snap_fn=snap_fn, **run_kw)
        lock.lock.share()                    # from here on this process only closes its copy, never unlocks
        pid = (spawn or spawn_child)(project, dict(p, lock_fd=lock.fd))   # the child inherits the lock
        lock.handoff(pid)
    finally:
        if lock.owned:
            lock.release()
    for _ in range(100):
        j = read_json(p['job']) or {}
        if j.get('status') != 'starting':
            break
        time.sleep(0.05)
    if j.get('status') == 'waiting':
        out(f'armed in the background (pid {pid}). `crosstalk wake status` · `crosstalk wake cancel` · log {p["log"]}')
        return 0
    if j.get('status') == 'starting' and locks.holder(p['lock']) == pid:    # slow to start, but it holds the lock
        out(f'background wake is still starting (pid {pid}); check `crosstalk wake status` · log {p["log"]}')
        return 0
    out(f'background wake did not start ({j.get("status")}: {j.get("note") or "see " + str(p["log"])})')
    return 1


def spawn_child(project, p):
    env = dict(os.environ, **{JOB_ENV: str(p['job']), WAKE_ENV: '1'})
    fds = (p['lock_fd'],) if p.get('lock_fd') is not None else ()
    if fds:
        env[LOCK_FD_ENV] = str(p['lock_fd'])
    env.pop('CROSSTALK_CLAUDE_SKIP_PERMISSIONS', None)    # an opt-in never outlives its invocation
    # The child runs in another folder: hand it the state paths as the parent resolves them (symlinks, `..`).
    if env.get('CROSSTALK_STATE_DIR'):
        env['CROSSTALK_STATE_DIR'] = str(Path(env['CROSSTALK_STATE_DIR']).expanduser().resolve())
    if env.get('XDG_STATE_HOME'):
        env['XDG_STATE_HOME'] = str(Path(env['XDG_STATE_HOME']).resolve())
    src = str(Path(__file__).resolve().parents[1])
    env['PYTHONPATH'] = src + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    try:
        if os.lstat(str(p['log'])).st_size > LOG_MAX:     # bounded: the previous log is kept once as .1
            os.replace(str(p['log']), str(p['log']) + '.1')
    except OSError:
        pass
    fd = os.open(str(p['log']), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        proc = subprocess.Popen([sys.executable, '-m', 'crosstalk.wake', '--child'], stdin=subprocess.DEVNULL,
                                stdout=fd, stderr=subprocess.STDOUT, cwd=str(Path(p['job']).parent), env=env,
                                start_new_session=True, close_fds=True, pass_fds=fds)
    finally:
        os.close(fd)
    _detached.append(proc)                   # detached on purpose; keep the handle so it is not reaped noisily
    return proc.pid


_detached = []


def child_main():
    """Detached background process. Its argv carries nothing but --child."""
    jp = os.environ.get(JOB_ENV)
    if not jp or os.environ.get(DEPTH_ENV):
        say('crosstalk wake: refusing (no job, or inside a coordinated run)')
        return 1
    job = read_json(jp) or {}
    project = job.get('project')
    if not project:
        say('crosstalk wake: job file unreadable')
        return 1
    p = paths(project)
    if p['job'].resolve() != Path(jp).resolve():
        say('crosstalk wake: job file is not where this project keeps it; refusing')
        return 1

    def term(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, term)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    say(f'[{when(time.time())}] wake job {job.get("id")} started (pid {os.getpid()})')
    try:
        lock = adopt(p['lock'])
    except Refused as e:                     # without the lock this process may not touch the job at all
        say(f'crosstalk wake: {e}')
        return 1
    try:
        return execute_job(project)
    except Refused as e:
        j = read_json(p['job']) or job
        if j.get('status') in ACTIVE:
            finish(p, j, 'refused', str(e))
        say(f'crosstalk wake: {e}')
        return 1
    except KeyboardInterrupt:                # SIGTERM / Ctrl-C outside the wait loop: the job says so
        j = read_json(p['job']) or job
        if j.get('status') in ACTIVE:
            finish(p, j, 'cancelled', 'stopped by a signal before firing')
        say('crosstalk wake: stopped by a signal')
        return 1
    finally:
        lock.release()


def status(project='.', out=say, clock=time.time):
    project = Path(project).resolve()
    p = paths(project)
    job = read_json(p['job'])
    if not job:
        out(f'no wake job for {project}')
        return 1
    pid = locks.holder(p['lock'])
    live = job.get('status') in ACTIVE + ('fired',) and pid is not None
    out(f'wake:     {job.get("status")}' + (f' ({job["note"]})' if job.get('note') else ''))
    out(f'target:   {when(job.get("target"))} ({job.get("source")}); expires {when(job.get("expires"))}')
    if job.get('status') in ACTIVE:
        left = job['target'] - clock()
        out(f'remaining: {max(0, int(left // 3600))}h{max(0, int(left % 3600 // 60)):02d}m · process '
            + (f'{pid} alive' if live else 'not running (stale; arm again)'))
        try:
            _, sha = check_checkpoint(project)
            out('checkpoint: unchanged since armed' if sha == job.get('checkpoint_sha') else
                'checkpoint: CHANGED since armed (the wake will refuse)')
        except Refused as e:
            out(f'checkpoint: no longer eligible ({e})')
    if job.get('result_code') is not None:
        out(f'resume exit: {job["result_code"]}')
    out(f'mode:     {"background" if job.get("background") else "foreground"} · metadata {p["job"]}')
    return 0


def cancel(project='.', out=say, wait=None):
    project = Path(project).resolve()
    p = paths(project)
    job = read_json(p['job'])
    if job and job.get('status') == 'fired':
        pid = locks.holder(p['lock'])
        if pid is None:
            out('nothing to cancel (the resumed run has ended)')
            return 1
        now_job = read_json(p['job']) or {}
        if now_job.get('id') != job.get('id') or now_job.get('status') != 'fired' or pid != job.get('pid'):
            out('the wake changed while cancelling (it finished or another one started); '
                'check `crosstalk wake status` and cancel again')
            return 1
        mark_cancel(p, job)                  # read when the resumed run returns: no re-arm follows
        after = read_json(p['job']) or {}    # marking can wait on its lock: check the run is still the same
        if after.get('id') != job.get('id') or after.get('status') != 'fired' or locks.holder(p['lock']) != pid:
            out('cancel noted: no further wake will be armed from this job (its resumed run has just ended)')
            return 0
        how = (f'stop it with `kill {pid}` (the background wake process; the run saves its checkpoint and stops)'
               if job.get('background') and pid else 'stop it with Ctrl-C in its terminal')
        out('cancel noted: no further wake will be armed after this one. The resumed run itself keeps going '
            f'(this does not stop it); {how}')
        return 0
    if job and job.get('status') in ('skipped', 'finished') and locks.holder(p['lock']) is not None:
        if locks.holder(p['lock']) != job.get('pid'):       # the lock is another wake's now: not this job's
            out(f'nothing to cancel (status {job.get("status")}); another wake holds the lock: '
                'check `crosstalk wake status`')
            return 1
        mark_cancel(p, job)                  # the process may still be deciding a re-arm: this stops it
        out('cancel noted: no further wake will be armed')
        return 0
    if not job or job.get('status') not in ACTIVE:
        out(f'nothing to cancel (status {job and job.get("status")})')
        return 1
    pid = locks.holder(p['lock'])
    if pid is None:                          # nobody holds the wake lock: nothing would read the cancel file
        try:
            held = WakeLock(p['lock']).acquire()     # hold it while recording, and read the job again under it
        except Refused:
            held = None                      # a process just took it: ask it through the marker below
        if held is not None:
            try:
                j = read_json(p['job']) or {}
                if j.get('id') != job.get('id') or j.get('status') not in ACTIVE:
                    out(f'nothing to cancel (status {j.get("status")}' +
                        ('; another wake was armed meanwhile' if j.get('id') != job.get('id') else '') + ')')
                    return 1
                finish(p, j, 'cancelled', 'cancelled; its process was already gone')
                out('wake cancelled (its process was not running)')
                return 0
            finally:
                held.release()
    mark_cancel(p, job)                      # this job only: a replacement armed meanwhile is not touched
    end = time.time() + (wait if wait is not None else max(5.0, 3 * TICK))
    while time.time() < end:
        j = read_json(p['job']) or {}
        if j.get('id') not in (job.get('id'), None) and j.get('previous') != job.get('id'):
            out('the wake changed while cancelling (another one was armed); check `crosstalk wake status`')
            return 1
        if j.get('status') not in ACTIVE:
            out(f'wake {j.get("status")}' + (f': {j["note"]}' if j.get('note') else ''))
            return 0 if j.get('status') == 'cancelled' else 1
        time.sleep(0.1)
    out('cancel requested; the wake process will stop at its next clock check (`crosstalk wake status`)')
    return 0


def main(argv):
    ap = argparse.ArgumentParser(prog='crosstalk wake',
                                 description='Opt-in local timer: resume one paused coordinated run once, '
                                             'after quota resets. No model calls while waiting.')
    ap.add_argument('action', nargs='?', default='arm', choices=['arm', 'status', 'cancel'])
    ap.add_argument('--project', default='.', help='project directory (default: current)')
    ap.add_argument('--at', help='local time: HH:MM (next occurrence) or "YYYY-MM-DD HH:MM"')
    ap.add_argument('--in', dest='in_', metavar='DURATION', help='delay such as 45m, 2h, 1h30m')
    ap.add_argument('--background', action='store_true', help='detach a local process (status/cancel later)')
    ap.add_argument('--expire', type=float, default=EXPIRE_HOURS,
                    help=f'hours after the target when a late (slept-through) wake gives up (default {EXPIRE_HOURS:g})')
    ap.add_argument('--dry-run', action='store_true', help='show the target and checks; arm nothing')
    a = ap.parse_args(argv)
    try:
        if a.action == 'status':
            return status(a.project)
        if a.action == 'cancel':
            guard()
            return cancel(a.project)
        if not (a.expire == a.expire and 0 < a.expire <= MAX_AHEAD / 3600):
            raise Refused(f'--expire {a.expire!r}: hours after the target, more than 0 and at most {MAX_AHEAD // 3600}')
        return arm(a.project, a.at, a.in_, a.background, a.dry_run, a.expire)
    except Refused as e:
        print(f'crosstalk wake: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    if sys.argv[1:] == ['--child']:
        sys.exit(child_main())
    sys.exit(main(sys.argv[1:]))
