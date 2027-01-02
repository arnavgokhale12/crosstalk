#!/usr/bin/env python3
"""ready_queue: an opt-in, private queue of explicit local jobs, one per `tick`.

Three explicit job types (chosen with `add --type`; a job without a type is `research`):

research  Read-only research through
              claude -p <prompt> --permission-mode plan --tools Read,Grep,Glob
                     --allowedTools Read Grep Glob --strict-mcp-config --mcp-config <empty.json>
          with no dangerous flags.
edit      A local edit job in a trusted project. Always runs through the coordinated runner
              crosstalk run <goal> --project <cwd> --lead claude --direct --no-parallel --no-wake
                                   --check <your argv>
          (or `crosstalk resume --project <cwd> --check <argv>` for its own safe capacity pause).
          Requirements, checked at `add` and again before every dispatch:
          - the cwd is listed exactly (no parent/child match) in the owner-only trust file
            ~/.config/crosstalk/trusted-executors; environment overrides never count;
          - an explicit independent check argv (`--check "python3 -m pytest -q"`), run by the
            coordinator without a shell after each write step; the job is `done` only when the
            checkpoint shows every write step passed that exact check;
          - no live coordinated run (project lock), no armed wake, and no unfinished checkpoint that
            is not this job's own safe capacity pause. Interrupted, unverified or BLOCKED checkpoints
            make the job `uncertain`; they are never resumed or replayed by the queue.
          The queue never passes --dangerously-skip-permissions and strips
          CROSSTALK_CLAUDE_SKIP_PERMISSIONS from the runner's environment: permission bypass happens only
          inside the coordinator, for Claude write steps of a project in the trust file.
direct    A worker that is ALREADY running outside the queue (--pid, --result FILE). The queue only watches
          it: it never starts, signals, resumes or replays it. When the process ends, the first word of
          the result file decides: DONE -> `done`, BLOCKED or FAILED -> `failed`, anything else (missing,
          unchanged, symlinked, over 1 MiB) -> `uncertain`. Nothing else in that file is used: no text is
          run, parsed for jobs or copied into a notification.

The only files written by the queue are the private queue state, lock, empty MCP config and reports,
all under a 0700 directory outside every job's cwd and outside this repo. Edit jobs change their own
project, through the coordinator, and nothing else.

Rules:
- Jobs are added explicitly (`add`); nothing is ever ingested from Markdown.
- A job runs only when ready, pending (or paused for capacity, edit only), and all deps are `done`.
  Blocked jobs (deps, untrusted project, locked project, unsafe checkpoint) are reported and skipped;
  the tick advances to the next ready job, so other projects keep moving.
- A job is marked `running` (atomically, under an exclusive lock) before the worker starts. A job
  found `running` at the next tick crashed mid-flight and becomes `uncertain`; it is never replayed
  automatically (`requeue ID` is the explicit user action). Timeouts and launch errors are `uncertain`.
- Quota: crosstalk.usage.snapshot(). No dispatch when the Claude 5-hour window is unknown, expired,
  stale or at/below --min-left, or the weekly window is unknown, expired or at 0% left.
- Never silently idle: every tick saves `last_tick` (reason, blocked jobs, next eligible time when it
  is known) in the queue state; `status` prints it with one action per job. An unknown time is shown
  as unknown, never guessed.
- Direct workers are checked at the start of every tick and drain turn, before jobs are selected and
  before the quota gate. The new status is saved first, with an undelivered notice; the notice is then
  sent by the next drain that has a `notify` callback (at most NOTICE_TRIES attempts, normally once).
- A job that depends on a direct worker is a handoff. It is `offered` before launch and `acknowledged`
  only by the exact line `ACK: <job id>` in a research reply, or, for an edit job (told through `run --note`),
  by the coordinator's checkpoint for that run once it holds a plan. A research reply without the ACK is
  `uncertain`. `accept ID` lets the follow-ups of a failed or uncertain worker run, told how it ended.
- `adopt ID`: a failed or uncertain edit job takes over its own run after the user finished it with
  `crosstalk resume`, verified like any edit job; nothing is started or rerun.
- `tick --dry-run` never changes the queue state.
- No recursion: refuses inside a worker or a coordinated run; the worker env marks both.
- `drain` runs ready jobs one after another, so a finished job starts the next one at once. It ends in a
  named state: `empty`, `waiting` (a direct worker still runs), `blocked`,
  `quota` (known limit), `quota_unknown` or `busy`.
- Alerts say what happened, what to do and what is next, from job ids, saved notes and fixed wording only:
  a finished worker with no eligible follow-up, `failed` (blocked), `uncertain` (stalled, result not
  confirmed) and capacity waits read differently. They end with the next approved job, an explicit empty
  queue, or the state that stops it. This text never starts, retries or approves anything.
- A research job stopped by a confirmed Claude limit becomes `quota_wait` and is retried once after the
  reset. Edit jobs never take that path.
- No timers: run `tick` or `drain` yourself, or from your own scheduler.

State dir: $READY_QUEUE_DIR, else $CROSSTALK_STATE_DIR/ready-queue,
else ${XDG_STATE_HOME:-~/.local/state}/crosstalk/ready-queue.
"""
import argparse
import contextlib
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'src'))
try:
    from crosstalk import usage  # noqa: E402
except Exception:  # pragma: no cover - the quota gate then treats every window as unknown
    usage = None
try:
    from crosstalk import orchestrate, permissions, wake  # noqa: E402
except Exception:  # pragma: no cover - edit jobs then refuse to run
    orchestrate = permissions = wake = None
try:
    from crosstalk import autolocal  # noqa: E402
except Exception:  # pragma: no cover - jobs then finish without a local summary
    autolocal = None

VERSION = 1
ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')
GOAL_MAX = 4000
TIMEOUT = 1800.0
MIN_LEFT = 10.0                         # 5h % left needed to dispatch (crosstalk PROTECT_LEFT)
STALE = float(getattr(usage, 'STALE', 600))
WORKER_ENV = 'READY_QUEUE_WORKER'
DEPTH_ENV = 'CROSSTALK_RUN_DEPTH'
TOOLS = ('Read', 'Grep', 'Glob')
FORBIDDEN = ('--dangerously-skip-permissions', '--allow-dangerously-skip-permissions', 'bypassPermissions',
             'acceptEdits', '--add-dir', 'Bash', 'Edit', 'Write')
STATUSES = ('pending', 'running', 'watching', 'paused', 'quota_wait', 'done', 'failed', 'uncertain')
TYPES = ('research', 'edit', 'direct')
SKIP_ENV = 'CROSSTALK_CLAUDE_SKIP_PERMISSIONS'
RETRY_BUFFER = 120                      # seconds after a known reset before the one research retry
RECHECK = 900                           # seconds before a capacity pause with no known reset is looked at again
DRAIN_MAX = 12                          # jobs per drain
LIMIT_TEXT = "You've hit your 5-hour limit"
CHECK_MAX = 1000                        # characters in an edit job's check command
RESULT_MAX = 1024 * 1024                # bytes in a direct worker's result file
RESULT_WORD = re.compile(r'(DONE|BLOCKED|FAILED)(?![\w-])')
NOTICE_TRIES = 3                        # delivery attempts for one completion notice
NOTE_MAX = 200                          # characters of a saved note shown in an alert
RUN_GOAL = re.compile(r'(unfinished coordinated run \([^:()]*): .*?(\); finish it with `crosstalk resume` first)', re.S)
# Edit-job notes whose tail can quote an agent, a step title or coordinator output. Alerts keep only the head.
QUOTING_NOTE = re.compile(r'(paused, needs you|paused for capacity|coordinator started no run|'
                          r'write steps without a passing independent check|'
                          r'write steps passed another check, or did not record which): ')
UNSAFE_RUN = 'checkpoint is not safe to resume unattended'


class Refused(Exception):
    pass


# ---------- private storage ----------

def state_dir():
    p = os.environ.get('READY_QUEUE_DIR')
    if p:
        return Path(p).expanduser().resolve()
    p = os.environ.get('CROSSTALK_STATE_DIR')
    if p:
        return (Path(p).expanduser() / 'ready-queue').resolve()
    base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
    return (Path(base) / 'crosstalk' / 'ready-queue').resolve()


def _inside(child, parent):
    child, parent = Path(child).resolve(), Path(parent).resolve()
    return child == parent or parent in child.parents


def check_outside(d, *roots):
    for r in roots:
        if _inside(d, r):
            raise Refused(f'state dir {d} is inside {r}; set READY_QUEUE_DIR outside it')


def private_dir(d):
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def write_private(path, text):
    private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class Queue:
    def __init__(self, d=None):
        self.dir = Path(d).resolve() if d else state_dir()
        check_outside(self.dir, REPO)
        self.path = self.dir / 'queue.json'
        self.reports = self.dir / 'reports'
        self.mcp = self.dir / 'empty-mcp.json'

    def exists(self):
        return self.path.exists()

    def load(self):
        if not self.exists():
            raise Refused(f'no queue at {self.path}; run `init` first (opt-in)')
        try:
            data = json.loads(self.path.read_text())
        except ValueError as e:
            raise Refused(f'{self.path} is not valid JSON ({e}); restore it before dispatching')
        if data.get('version') != VERSION or not isinstance(data.get('jobs'), list):
            raise Refused(f'unrecognised queue format in {self.path}')
        return data

    def save(self, data):
        write_private(self.path, json.dumps(data, indent=2) + '\n')

    @contextlib.contextmanager
    def lock(self, dry=False):
        """`dry`: for `tick --dry-run`, the folder is used as it is (no mkdir or chmod)."""
        if not dry:
            private_dir(self.dir)
        fd = os.open(str(self.dir / 'queue.lock'), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused('queue is locked by another tick or edit; try again later')
            yield
        finally:
            os.close(fd)


def find(data, jid):
    for j in data['jobs']:
        if j['id'] == jid:
            return j
    raise Refused(f'no job {jid!r}')


# ---------- quota gate ----------

def reserve(text):
    """--min-left: a finite percentage from 0 to 100."""
    v = float(text)
    if not math.isfinite(v) or not 0 <= v <= 100:
        raise argparse.ArgumentTypeError('must be a percentage from 0 to 100')
    return v


def quota_ok(snap, now=None, min_left=MIN_LEFT, stale=STALE):
    """(ok, reason) for Claude from a usage.snapshot() dict. Unknown never counts as capacity."""
    now = now or time.time()
    if not isinstance(min_left, (int, float)) or not math.isfinite(min_left) or min_left < 0:
        return False, f'invalid reserve {min_left!r}'
    if not isinstance(snap, dict):
        return False, 'usage unknown'
    h5, wk = snap.get('claude'), snap.get('claude_wk')
    if not isinstance(h5, dict) or h5.get('pct') is None:
        return False, '5h window unknown'
    if h5.get('exhausted'):
        return False, '5h window exhausted'
    if not h5.get('resets_at') or h5['resets_at'] <= now:
        return False, '5h window expired or reset unknown'
    if not h5.get('seen_at') or now - h5['seen_at'] > stale or h5['seen_at'] > now + 60:
        return False, '5h data stale'
    left5 = 100.0 - float(h5['pct'])
    if left5 <= min_left:
        return False, f'5h {left5:.0f}% left (needs > {min_left:.0f}%)'
    if not isinstance(wk, dict) or wk.get('pct') is None:
        return False, 'weekly window unknown'
    if not wk.get('resets_at') or wk['resets_at'] <= now:
        return False, 'weekly window expired or reset unknown'
    if not wk.get('seen_at') or now - wk['seen_at'] > stale or wk['seen_at'] > now + 60:
        return False, 'weekly data stale'
    leftw = 100.0 - float(wk['pct'])
    if leftw <= 0 or leftw <= min_left:
        return False, f'weekly {leftw:.0f}% left (needs > {min_left:.0f}%)'
    return True, f'5h {left5:.0f}% left, weekly {100.0 - float(wk["pct"]):.0f}% left'


def read_snapshot():
    if usage is None:
        return None
    try:
        return usage.snapshot(time.time())      # an explicit time skips the 15 s reuse, so a refresh is seen
    except Exception:
        return None


# ---------- direct workers: watched, never started or signalled ----------

def probe(pid):
    """('alive', start time) | ('gone', None) | ('unknown', None). The start time tells a reused pid apart.
    Read in UTC, so a time zone change never looks like a new process."""
    try:
        r = subprocess.run(['ps', '-o', 'stat=', '-o', 'lstart=', '-p', str(int(pid))], capture_output=True,
                           text=True, timeout=10, env=dict(os.environ, LC_ALL='C', TZ='UTC'))
    except (OSError, subprocess.SubprocessError, ValueError):
        return 'unknown', None
    flags, _, start = r.stdout.strip().partition(' ')
    if r.returncode == 0 and start.strip():
        return ('gone', None) if flags.startswith('Z') else ('alive', ' '.join(start.split()))
    try:
        os.kill(int(pid), 0)                    # signal 0 only asks whether the process exists
    except ProcessLookupError:
        return 'gone', None
    except (OSError, OverflowError):
        pass
    return 'unknown', None


def file_mark(st):
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def check_result_path(path):
    """(absolute path, mark of a file already there or None) for `add --result`."""
    p = Path(path or '').expanduser()
    if not path or not p.is_absolute():
        raise Refused('direct jobs need --result with an absolute path')
    try:
        folder = p.parent.stat()
    except OSError:
        raise Refused(f'the result folder {p.parent} does not exist')
    if not p.parent.is_dir() or folder.st_uid != os.getuid():
        raise Refused(f'the result folder {p.parent} must be a folder you own')
    p = p.parent.resolve() / p.name             # one spelling, so two workers can't share a file unnoticed
    try:
        st = p.lstat()
    except FileNotFoundError:
        return p, None
    if not stat.S_ISREG(st.st_mode):
        raise Refused(f'{p} must be a regular file, not a link, folder or device')
    return p, file_mark(st)


def read_result(job):
    """(status, note) from a finished direct worker's result file. Only the first word is used."""
    try:
        fd = os.open(job['result'], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return 'uncertain', 'worker ended without a result file'
    except OSError:
        return 'uncertain', 'worker ended; its result file is a link or unreadable'
    with os.fdopen(fd, 'rb') as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return 'uncertain', 'worker ended; its result is not a regular file you own'
        if file_mark(st) == job.get('result_before'):
            return 'uncertain', 'worker ended; the result file is older than the job and unchanged'
        if st.st_size > RESULT_MAX:
            return 'uncertain', f'worker ended; its result is over {RESULT_MAX} bytes'
        try:
            text = fh.read(RESULT_MAX).decode('utf-8', 'replace')
        except OSError:
            return 'uncertain', 'worker ended; its result file is unreadable'
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), '')
    word = RESULT_WORD.match(first)
    if not word:
        return 'uncertain', 'worker ended; its result does not start with DONE, BLOCKED or FAILED'
    if word.group(1) == 'DONE':
        return 'done', 'worker ended and reported DONE'
    return 'failed', f'worker ended and reported {word.group(1)}'


def check_direct(data):
    """Settle direct workers that ended. Changes `data` only; the caller saves before anything is said.
    Returns the settled ids. A process that can't be inspected stays `watching`."""
    settled = []
    for j in data['jobs']:
        if j['status'] != 'watching':
            continue
        state, start = probe(j['pid'])
        if state == 'unknown' or (state == 'alive' and start == j['pid_start']):
            continue
        status, note = read_result(j)
        j.update(status=status, note=note, finished_at=time.time(), notice='pending', notice_tries=0,
                 ready=True)                    # a pause while it ran doesn't count as a review of its outcome
        settled.append(j['id'])
    return settled


def watchers(data, cwd=None):
    return [j for j in data['jobs'] if j['status'] == 'watching' and (cwd is None or j['cwd'] == cwd)]


def direct_deps(job, data):
    """Finished direct workers this job takes over from."""
    return [d for d in data['jobs'] if d['id'] in job.get('deps', []) and job_type(d) == 'direct']


def dep_met(dep):
    """A dependency is met when it is `done`, or when it is a direct worker that failed or is uncertain and
    whose outcome the user accepted explicitly (`accept ID`)."""
    return bool(dep) and (dep['status'] == 'done' or (job_type(dep) == 'direct' and bool(dep.get('accepted_at'))
                                                       and dep['status'] in ('failed', 'uncertain')))


def handoff_text(d):
    """How a follow-up is told about a direct worker it takes over from. The result is the worker's own claim."""
    if d['status'] == 'done':
        said = 'ended and reported DONE. That is its own claim, not a verified fact'
    else:
        word = re.search(r'reported (BLOCKED|FAILED)', str(d.get('note') or ''))
        said = (f'ended and reported {word.group(1)}' if word else 'ended without a confirmed result') + \
            '. The user inspected it and accepted that outcome; its changes may be partial or missing'
    return f'Handoff: direct worker {d["id"]} {said}. Its goal was: {d["goal"]}\n'


def route(data, jid, snap, now, min_left):
    """Where each job that depends on `jid` goes now: one line each, naming the agent or the action needed.
    Claude is the only agent the queue can start."""
    ready, blocked = candidates(data)
    ready, why_not, out = {j['id'] for j in ready}, dict(blocked), []
    for j in data['jobs']:
        if jid not in j.get('deps', []) or j['status'] != 'pending':
            continue
        why = why_not.get(j['id'])
        folder = Path(j['cwd'])
        if not j.get('ready'):
            why = f'not approved; `ready {j["id"]}` to allow it'
        elif j['id'] in ready and (not folder.is_absolute() or not folder.is_dir()):
            why = 'its folder is missing'
        elif j['id'] in ready:
            if job_type(j) == 'edit':
                why = preflight_edit(j, now, data)[1]
            if not why:
                floor = max(min_left, MIN_LEFT) if job_type(j) == 'edit' else min_left
                state, reason, _at = quota_state(snap, now, floor)
                if state == 'quota_unknown':
                    out.append(f'{j["id"]} goes to claude once its usage is known ({reason})')
                    continue
                why = None if state == 'ok' else f'Claude has no capacity, {reason}'
        out.append(f'{j["id"]} blocked: {why}' if why else f'{j["id"]} goes to claude')
    return out


def brief(note):
    """A saved note on one line, capped for an alert."""
    note = ' '.join(str(note or '').split())
    return note if len(note) <= NOTE_MAX else note[:NOTE_MAX - 3] + '...'


def alert_note(job):
    """A saved note as an alert may show it: an edit job's note without the text it quotes, and capped."""
    note = str(job.get('note') or '')
    m = QUOTING_NOTE.match(note) if job_type(job) == 'edit' else None
    return m.group(1) if m else brief(note)


def alert_text(text, data):
    """`text` as it may be shown: saved notes as in alert_note, and no goal or step text of a coordinated
    run. The saved detail and dispatch key keep the full text."""
    for j in sorted(data['jobs'], key=lambda j: -len(str(j.get('note') or ''))):
        note = j.get('note')
        if isinstance(note, str) and note and (len(note) > NOTE_MAX or job_type(j) == 'edit'):
            text = text.replace(note, alert_note(j))
    ids = '|'.join(re.escape(j['id']) for j in data['jobs'])
    text = re.sub(rf'({UNSAFE_RUN}): .*?(?=; (?:{ids})(?::| )|\. (?:Next approved job|No approved job can start|'
                  rf'Queue empty)|$)', r'\1', text, flags=re.S)
    return RUN_GOAL.sub(r'\1\2', text)


def outcome(data, job, snap, now, min_left, with_note=True):
    """What a job's saved status means and what to do about it. Read-only. `watching` is never a stall."""
    jid, status, kind = job['id'], job['status'], job_type(job)
    if status in ('paused', 'quota_wait'):
        return 'waiting for capacity'
    if status in ('watching', 'running'):
        return 'still running'
    if status == 'pending':
        return 'not started'
    deps = [j for j in data['jobs'] if jid in j.get('deps', [])]
    if status == 'done':
        lines = route(data, jid, snap, now, min_left)
        if any(ln.endswith(' goes to claude') for ln in lines):
            return 'finished: ' + '; '.join(lines)
        if any(' goes to claude once ' in ln or ' blocked: Claude has no capacity, ' in ln for ln in lines):
            return 'finished, follow-up waiting for capacity: ' + '; '.join(lines)
        why = '; '.join(lines) or ('no dependent job is pending' if deps else 'no job depends on it')
        return f'finished, no eligible follow-up: {why}'
    text = 'blocked' if status == 'failed' else 'stalled, result not confirmed'
    if with_note and job.get('note'):
        text += f', {alert_note(job)}'
    if kind == 'edit':
        return (f'{text}. Inspect the project and `crosstalk status` first. If you finish it with `crosstalk '
                f'resume` (add `--answer "..."` when it asked a question), `adopt {jid}` to verify that run and '
                f'release its follow-ups, or `pause {jid}` instead of requeuing: `requeue {jid}` starts a new run '
                'and can repeat completed edits')
    if kind != 'direct':
        return f'{text}. Inspect the report, then `requeue {jid}`'
    held = ', '.join(j['id'] for j in deps if j['status'] == 'pending')
    if job.get('accepted_at'):
        return text + ('. You accepted this outcome' + (f'; {held} may run, told how it ended' if held else ''))
    if held:
        return (f'{text}. Inspect its result and the project. {held} blocked: {jid} {status}. `accept {jid}` '
                f'records that you accept this outcome and lets {held} run, told how it ended; `pause {jid}` only '
                'releases the project')
    return text + f'. Inspect its result and the project, then `pause {jid}`'


def next_step(data, snap, now, min_left):
    """(next approved job id or None, one line about it). Read-only: the same choice and quota floor as
    `drain`. The queue is called empty only when idle_state says so."""
    job, blocked = peek(data, now)
    if job is None:
        state, detail, _at = idle_state(data, blocked, now)
        return None, (f'Queue empty: {detail}' if state == 'empty' else
                      f'No approved job can start: queue {state}; see `status`')
    cwd = Path(job['cwd'])
    if not cwd.is_absolute() or not cwd.is_dir():
        return job['id'], f'Next approved job: {job["id"]} fails: its folder is missing ({cwd})'
    if job_type(job) == 'edit' and preflight_edit(job, now, data)[0] == 'adopt':
        return job['id'], (f'Next approved job: {job["id"]} is checked against a run finished outside the queue; '
                           'nothing is rerun')
    floor = max(min_left, MIN_LEFT) if job_type(job) == 'edit' else min_left
    state, why, _at = quota_state(snap, now, floor)
    return job['id'], f'Next approved job: {job["id"]}' + ('' if state == 'ok' else f', waits: {why}')


def deliver(q, data, say, snap, now, min_left, tried):
    """Send saved completion notices. Called with the lock held, so two drains can't send the same one. Each
    attempt is saved first: a crash or a failed alert is retried, at most NOTICE_TRIES times in all and once
    per drain (`tried` holds the ids this drain already tried)."""
    for j in data['jobs']:
        if j.get('notice') != 'pending' or j['id'] in tried:
            continue
        tried.add(j['id'])
        if j.get('notice_tries', 0) >= NOTICE_TRIES:
            j['notice'] = 'undelivered'
            q.save(data)
            continue
        j['notice_tries'] = j.get('notice_tries', 0) + 1
        q.save(data)
        text = (f'{j["id"]} {j["status"]}: {outcome(data, j, snap, now, min_left)}. '
                f'{next_step(data, snap, now, min_left)[1]}')
        try:
            sent = say(alert_text(text, data)) is not False
        except Exception:
            sent = False
        if sent:
            j['notice'] = 'sent'
            q.save(data)
        elif j['notice_tries'] >= NOTICE_TRIES:   # the last attempt failed: say so now, not at a later drain
            j['notice'] = 'undelivered'
            q.save(data)


# ---------- selection ----------

def job_type(job):
    return job.get('type') or 'research'


def candidates(data):
    """(ready jobs in queue order, blocked [(id, reason)]). Ready: `ready`, pending (or an edit job
    paused for capacity), and every dep `done`."""
    by_id = {j['id']: j for j in data['jobs']}
    out, blocked = [], []
    for j in data['jobs']:
        if not j.get('ready'):
            continue
        if not (j['status'] == 'pending' or (j['status'] == 'paused' and job_type(j) == 'edit')):
            continue
        why = []
        for d in j.get('deps', []):
            dep = by_id.get(d)
            if dep is None:
                why.append(f'{d} missing')
            elif not dep_met(dep):
                why.append(f'{d} {dep["status"]}')
        if why:
            blocked.append((j['id'], ', '.join(why)))
            continue
        out.append(j)
    return out, blocked


def select(data):
    """(first ready job or None, dep-blocked) — kept for callers that only need the head of the queue."""
    ready, blocked = candidates(data)
    return (ready[0] if ready else None), blocked


# ---------- research worker ----------

def ack_line(job):
    return f'ACK: {job["id"]}'


def acknowledged(job, text):
    """The exact ACK line, and no line that also refuses."""
    lines = [ln.strip() for ln in (text or '').splitlines()]
    return ack_line(job) in lines and not any(ln.startswith('BLOCKED:') for ln in lines)


def prompt_for(job, handoff=()):
    took = ''.join(handoff_text(d) for d in handoff)
    if took:
        took += (f'If you take over this job, start your final reply with the exact line `{ack_line(job)}` on its '
                 'own line. Without it the handoff does not count. If you cannot, reply `BLOCKED: <reason>`.\n')
    return ('You are a read-only local research worker started by ready_queue.\n'
            'Rules: use only Read, Grep and Glob inside the current directory. Do not modify, create or '
            'delete files, run commands, use the network, or start or delegate to other agents. '
            'Reply with a concise findings report citing file paths.\n\n'
            f'Job id: {job["id"]}\nGoal: {job["goal"]}\n{took}')


def claude_bin():
    b = os.environ.get('CROSSTALK_CLAUDE_BIN') or 'claude'
    found = shutil.which(b)
    if not found:
        raise Refused(f'claude executable not found ({b})')
    return found


def build_argv(binary, job, mcp_path, handoff=()):
    argv = [binary, '-p', prompt_for(job, handoff),
            '--permission-mode', 'plan',
            '--tools', ','.join(TOOLS),
            '--allowedTools', *TOOLS,
            '--strict-mcp-config',
            '--mcp-config', str(mcp_path)]
    bad = set(argv[3:]) & set(FORBIDDEN)       # argv[2] is the prompt text
    if bad:
        raise Refused(f'forbidden worker flags: {sorted(bad)}')
    return argv


def worker_env():
    env = dict(os.environ)
    env[WORKER_ENV] = '1'
    env[DEPTH_ENV] = env.get(DEPTH_ENV) or '1'
    env.pop(SKIP_ENV, None)
    return env


def stop_group(p, grace=30):
    """Stop a child and everything in its process group. SIGTERM first (never ignored by an inherited
    disposition, unlike SIGINT), so the coordinator can stop the user's check and its agents (each in its
    own process group) and release its lock; then SIGKILL."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
        with contextlib.suppress(OSError):
            os.killpg(p.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=wait)


def _run(argv, cwd, timeout, env):
    with tempfile.TemporaryFile('w+', errors='replace') as out, tempfile.TemporaryFile('w+', errors='replace') as err:
        def result(code, why=None):
            for fh in (out, err):
                fh.seek(0)
            return {'code': code, 'out': out.read(), 'err': err.read(), 'timeout': why == 'timeout', 'error': why}
        try:
            p = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                 start_new_session=True)
        except OSError as e:
            return result(None, str(e))
        try:
            return result(p.wait(timeout=timeout))
        except subprocess.TimeoutExpired:
            stop_group(p)
            return result(None, 'timeout')
        except BaseException:
            stop_group(p)
            raise


def run_worker(argv, cwd, timeout):
    """{'code', 'out', 'err', 'timeout', 'error'}; never raises."""
    return _run(argv, cwd, timeout, worker_env())


# ---------- edit jobs: trusted project, coordinated runner ----------

COORD_CODE = ("import sys; sys.path[:] = [p for p in sys.path if p not in ('', '.')]; "   # never the project's code
              "from crosstalk import orchestrate; sys.exit(orchestrate.main(sys.argv[1:]))")
COORD_FORBIDDEN = ('--dangerously-skip-permissions', '--allow-dangerously-skip-permissions', 'bypassPermissions',
                   '--fresh', '--continue-interrupted', '--wake', '--wake-at', '--answer')


def parse_check_argv(cmd):
    """An explicit check command -> argv list (shlex, no shell). Refused when empty or malformed."""
    if isinstance(cmd, (list, tuple)):
        argv = list(cmd)
    else:
        cmd = (cmd or '').strip()
        if not cmd or len(cmd) > CHECK_MAX:
            raise Refused(f'edit jobs need --check "<argv>" (1..{CHECK_MAX} characters)')
        try:
            argv = shlex.split(cmd)
        except ValueError as e:
            raise Refused(f'--check: {e}')
    if not argv or not all(isinstance(a, str) and a and '\0' not in a for a in argv):
        raise Refused('--check must be a non-empty argv of non-empty strings')
    return argv


def is_trusted(cwd):
    """Exact entry in the owner-only trust file; CROSSTALK_CLAUDE_SKIP_PERMISSIONS never counts."""
    return bool(permissions and permissions.trusted_project(cwd))


def coord_env():
    """Environment for the coordinator: queue-worker marker set (no ticks from inside), no nesting marker
    (the coordinator sets its own for its agents) and never the per-invocation bypass override."""
    env = dict(os.environ)
    env[WORKER_ENV] = '1'
    env.pop(DEPTH_ENV, None)
    env.pop(SKIP_ENV, None)
    src = str(REPO / 'src')
    env['PYTHONPATH'] = src + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    return env


def run_coordinator(argv, cwd, timeout):
    return _run(argv, cwd, timeout, coord_env())


def build_coord_argv(job, resume=False, note=None):
    """`note`: handoff context for a new run (`--note`), kept apart from the goal so the goal stays exact."""
    check = shlex.join(parse_check_argv(job.get('check')))
    if resume:
        tail = ['resume', '--project', job['cwd'], '--check', check] + run_identity(job)
    else:
        tail = ['run', job['goal'], '--project', job['cwd'], '--lead', 'claude', '--direct',
                '--no-parallel', '--no-wake', '--check', check] + (['--note', note] if note else []) + \
               (['--run-token', job['run_token']] if job.get('run_token') else [])
    argv = [sys.executable, '-c', COORD_CODE] + tail
    verify_coord_argv(argv, job, resume, note)
    return argv


def run_identity(job):
    """`--expect-run`: the run a resume must continue, checked by the coordinator under its project lock."""
    return ['--expect-run', repr(float(job['run_created_at']))] if job.get('run_created_at') else []


def verify_coord_argv(argv, job, resume, note=None):
    """Independent check of the argv actually handed to the runner (not of how it was built)."""
    if argv[:3] != [sys.executable, '-c', COORD_CODE]:
        raise Refused('edit job argv must start the coordinated runner')
    rest = argv[3:]
    want = 'resume' if resume else 'run'
    if not rest or rest[0] != want:
        raise Refused(f'edit job argv must be `crosstalk {want}`')
    opts = rest[1:] if resume else rest[2:]           # the goal is free text, never a flag
    if not resume and rest[1] != job['goal']:
        raise Refused('edit job argv goal does not match the job')
    bad = sorted(set(opts) & set(COORD_FORBIDDEN))
    if bad:
        raise Refused(f'forbidden coordinator flags: {bad}')

    def val(flag):
        if opts.count(flag) != 1:
            raise Refused(f'edit job argv needs exactly one {flag}')
        i = opts.index(flag)
        if i + 1 >= len(opts):
            raise Refused(f'{flag} has no value')
        return opts[i + 1]
    if Path(val('--project')) != Path(job['cwd']):
        raise Refused('edit job argv project does not match the job cwd')
    if parse_check_argv(val('--check')) != list(job.get('check') or []):
        raise Refused('edit job argv check does not match the job check')
    if not resume:
        if val('--lead') != 'claude' or '--direct' not in opts or '--no-wake' not in opts:
            raise Refused('edit job runs need --lead claude --direct --no-wake')
    if note and (resume or val('--note') != note):
        raise Refused('edit job argv note does not match the handoff')
    if not note and '--note' in opts:
        raise Refused('edit job argv carries a note the job does not have')
    check = shlex.join(parse_check_argv(job.get('check')))
    want = (['resume', '--project', job['cwd'], '--check', check] + run_identity(job) if resume else
            ['run', job['goal'], '--project', job['cwd'], '--lead', 'claude', '--direct', '--no-parallel',
             '--no-wake', '--check', check] + (['--note', note] if note else []) +
            (['--run-token', job['run_token']] if job.get('run_token') else []))
    if rest != want:                             # whole sequence: no `--flag=value` form can override a checked one
        raise Refused('edit job argv has arguments the queue did not build')
    return True


def project_lock(cwd):
    """pid of a live coordinated run or armed wake for this project, else None."""
    if orchestrate is None:
        return None
    try:
        d = orchestrate.run_dir(cwd)
    except orchestrate.Refused:
        return None
    from crosstalk import locks
    for name in ('lock', 'wake.lock'):
        pid = locks.holder(d / name)                 # held per the kernel; the pid is for the message
        if pid is not None:
            return (name, pid or 'unknown')
    return None


def unsafe_steps(st):
    return [s for s in st.get('steps') or []
            if s.get('state') in orchestrate.UNSAFE_STATES + ('blocked',)]


def preflight_edit(job, now, data=None):
    """('start'|'resume', None) when the job may be dispatched now; (None, reason) when blocked."""
    if orchestrate is None or permissions is None:
        return None, 'coordinator not importable'
    if not job.get('check'):
        return None, 'no independent check argv; edit jobs need one'
    if not is_trusted(job['cwd']):
        return None, ('project is not listed exactly in ~/.config/crosstalk/trusted-executors '
                      '(owner-only); edit jobs run only in trusted projects')
    for other in (data or {}).get('jobs', []):
        if other['status'] == 'watching' and other['cwd'] == job['cwd']:
            return None, f'direct worker {other["id"]} (pid {other["pid"]}) is still working in this project'
        if (other['status'] in ('uncertain', 'failed') and job_type(other) == 'direct' and other.get('ready')
                and other['cwd'] == job['cwd']):
            return None, (f'direct worker {other["id"]} may have left partial edits in this project; inspect them, '
                          f'then `pause {other["id"]}`')
        if (other['id'] != job['id'] and other['status'] == 'uncertain' and other.get('ready')
                and job_type(other) == 'edit' and other['cwd'] == job['cwd']):
            return None, (f'{other["id"]} left uncertain edits in this project; inspect them, then '
                          f'`requeue {other["id"]}` or `pause {other["id"]}`')
    held = project_lock(job['cwd'])
    if held:
        what = 'a coordinated run' if held[0] == 'lock' else 'an armed wake'
        return None, f'{what} holds this project (pid {held[1]}); waiting for it'
    st = orchestrate.load_state(job['cwd'])
    if st is None and (orchestrate.run_dir(job['cwd']) / 'state.json').exists():
        return None, 'the project checkpoint is unreadable; inspect it with `crosstalk status`'
    mine = bool(st and job.get('run_created_at') and st.get('created_at') == job['run_created_at'])
    if job['status'] == 'paused':
        if not mine:
            return None, 'checkpoint changed since this job paused; review with `crosstalk status`'
        if st.get('status') == 'done':
            return 'adopt', None
        nb = job.get('not_before')
        if nb and nb > now:
            return None, f'paused for capacity until {hhmm(nb)}'
        if not nb and (job.get('recheck_at') or 0) > now:
            return None, f'paused for capacity, reset unknown; looks again at {hhmm(job["recheck_at"])}'
        try:
            wake.check_checkpoint(job['cwd'])
        except Exception as e:
            return None, f'{UNSAFE_RUN}: {e}'
        return 'resume', None
    if st and st.get('status') != 'done':
        return None, (f'project has an unfinished coordinated run ({st.get("status")}: '
                      f'{str(st.get("goal"))[:60]}); finish it with `crosstalk resume` first')
    return 'start', None


def classify_edit(job, r, started, st=None, strict=False):
    """(status, note, extra fields) from the runner result and the checkpoint the coordinator left.
    `st`: a checkpoint already loaded (and identity-checked) by the caller. `strict`: a run finished outside
    the queue, where --check may have changed between resumes, so every write step must record that it passed
    the job's check; `strict` also demands the exact run identity (no timestamp fallback). Every `done` needs
    each write step to record that it passed exactly the job's check."""
    st = st if st is not None else orchestrate.load_state(job['cwd'])
    exact = bool(st and job.get('run_created_at') and st.get('created_at') == job['run_created_at'])
    if strict and not exact:
        return 'uncertain', ('the checkpoint is no longer the run this job started; inspect it with `crosstalk '
                             'status`'), {}
    if job.get('run_token'):                     # a fresh launch: only the checkpoint carrying its token is its own
        ours = exact or bool(st and st.get('run_token') == job['run_token'])
    else:                                        # jobs launched before tokens existed
        ours = exact or bool(st and (st.get('created_at') or 0) >= started - 1 and st.get('goal') == job['goal'])
    extra = {'run_created_at': st.get('created_at')} if ours else {}
    if r['timeout'] or r['error']:
        return 'uncertain', f'coordinator {r["error"]}; edits may be partial: inspect, then `requeue`', extra
    if not ours:
        tail = (r['err'] or r['out'] or '').strip().splitlines()[-1:] or [f'exit {r["code"]}']
        return 'failed', f'coordinator started no run: {tail[0][:200]}', extra
    writes = [s for s in st.get('steps') or [] if s.get('kind', 'write') == 'write']
    chk = st.get('check') or {}
    same_check = chk.get('source') == 'user --check' and chk.get('argv') == list(job['check'])
    if st.get('status') == 'done':
        if not same_check:
            return 'uncertain', 'run finished but its saved check differs from the job check', extra
        if not writes:
            return 'uncertain', 'run finished without a write step; the check never ran', extra
        unverified = [s.get('title', '?') for s in writes
                      if ((s.get('verification') or {}).get('check') or {}).get('status') != 'pass']
        if unverified:
            return 'uncertain', f'write steps without a passing independent check: {unverified[:3]}', extra
        other = [s.get('title', '?') for s in writes      # --check can change between resumes: each step says
                 if ((s.get('verification') or {}).get('check') or {}).get('argv') != list(job['check'])]
        if other:
                return 'uncertain', (f'write steps passed another check, or did not record which: '
                                     f'{other[:3]}'), extra
        return 'done', f'{len(writes)} write step(s) passed the independent check', extra
    if st.get('status') == 'paused':
        try:
            wake.check_checkpoint(job['cwd'])
        except Exception as e:
            return 'uncertain', f'paused, needs you: {str(e)[:240]}', extra
        blocks = [b for b in (st.get('blocks') or {}).values() if isinstance(b, (int, float)) and b > time.time()]
        extra['not_before'] = max(blocks) if blocks else None
        extra['recheck_at'] = None if blocks else time.time() + RECHECK
        return 'paused', f'paused for capacity: {str(st.get("pause_reason"))[:200]}', extra
    return 'uncertain', f'checkpoint left {st.get("status")!r}; inspect with `crosstalk status`', extra


def hhmm(ts):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(ts)) if ts else 'unknown'


# ---------- tick ----------

def guard():
    if os.environ.get(WORKER_ENV) or os.environ.get(DEPTH_ENV):
        raise Refused('refusing to tick from inside a worker or coordinated run (no recursive delegation)')


def dated(w, now):
    """A reading whose own capture time can be trusted (finite, not ahead of this clock by more than 60 s)."""
    t = w.get('seen_at')
    return isinstance(t, (int, float)) and not isinstance(t, bool) and t == t and 0 < t <= now + 60


def quota_reset(snap, now, min_left=MIN_LEFT):
    """Known time the Claude gate can lift: the latest reset among the windows at or below the reserve (used up
    or exhausted included), else the 5h reset. None when unknown (never guessed)."""
    if not isinstance(snap, dict):
        return None
    h5 = snap.get('claude') if isinstance(snap.get('claude'), dict) else {}
    wk = snap.get('claude_wk') if isinstance(snap.get('claude_wk'), dict) else {}
    holding = [w['resets_at'] for w in (h5, wk)
               if w.get('pct') is not None and (w.get('resets_at') or 0) > now
               and (w.get('exhausted') or (dated(w, now) and 100.0 - float(w['pct']) <= min_left))]
    if holding:
        return max(holding)                      # every blocking window must have reset
    if h5.get('pct') is not None and (h5.get('resets_at') or 0) > now and (h5.get('exhausted') or dated(h5, now)):
        return h5['resets_at']
    return None


def tick(q, snapshot=read_snapshot, runner=run_worker, binary=None, timeout=TIMEOUT,
         min_left=MIN_LEFT, now=None, dry_run=False, coord_runner=run_coordinator):
    """Run at most one ready job. Returns a result dict; raises Refused on unsafe setup."""
    guard()
    with q.lock(dry=dry_run):
        data = q.load()
        res = _tick(DryQueue(q) if dry_run else q, data, snapshot, runner, binary, timeout, min_left, now, dry_run,
                    coord_runner)
        if not dry_run:
            data = q.load()
            data['last_tick'] = {'at': time.time(), 'ran': res.get('ran'), 'status': res.get('status'),
                                 'reason': res.get('reason', ''), 'blocked': [list(b) for b in res['blocked']],
                                 'next_eligible_at': res.get('next_eligible_at'),
                                 'next_eligible': res.get('next_eligible', '')}
            q.save(data)
        return res


class DryQueue:
    """A queue whose saves are dropped: `tick --dry-run` shows what would happen and changes nothing."""

    def __init__(self, q):
        self._q = q

    def __getattr__(self, name):
        return getattr(self._q, name)

    def save(self, data):
        pass


def _tick(q, data, snapshot, runner, binary, timeout, min_left, now, dry_run, coord_runner):
    now_ = now or time.time()
    recovered = []
    for j in data['jobs']:
        if j['status'] == 'running':          # crash or kill mid-flight: never replay blindly
            j.update(status='uncertain', note='found running at next tick; result unknown')
            recovered.append(j['id'])
    settled = check_direct(data)
    if recovered or (settled and not dry_run):
        q.save(data)
    ready, blocked = candidates(data)
    res = {'ran': None, 'recovered': recovered, 'settled': settled, 'blocked': blocked, 'failed': []}
    chosen, action, waits = None, None, []
    for job in ready:
        cwd = Path(job['cwd'])
        if not cwd.is_absolute() or not cwd.is_dir():
            job.update(status='failed', note=f'cwd not a directory: {cwd}')
            finished(data, job)
            q.save(data)
            res['failed'].append(job['id'])
            continue
        check_outside(q.dir, cwd)
        if job_type(job) == 'edit':
            action, why = preflight_edit(job, now_, data)
            if why:
                blocked.append((job['id'], why))
                if job.get('not_before') and job['not_before'] > now_:
                    waits.append(job['not_before'])
                continue
            if action == 'adopt':                     # finished by someone else's resume: verify, never rerun
                st_, note, extra = classify_edit(job, {'timeout': False, 'error': None, 'code': 0,
                                                      'out': '', 'err': ''}, job.get('started_at') or 0,
                                                 st=orchestrate.load_state(job['cwd']), strict=True)
                job.update(status=st_, note=note, **extra)
                if st_ == 'done' and (job.get('handoff') or {}).get('state') == 'offered' and planned(job):
                    job['handoff'].update(state='acknowledged', at=time.time())
                finished(data, job)
                q.save(data)
                res.setdefault('adopted' if st_ == 'done' else 'not_adopted', []).append(job['id'])
                continue
        chosen = job
        break
    if chosen is None:
        if res['failed']:
            res['reason'] = f'{res["failed"][0]}: cwd invalid'
        elif not ready:
            res['reason'] = 'no ready job'
        else:
            res['reason'] = 'every ready job is blocked'
        if waits:
            res['next_eligible_at'] = min(waits)
            res['next_eligible'] = f'earliest paused job may resume at {hhmm(min(waits))}'
        elif blocked:
            res['next_eligible'] = 'unknown: resolve a blocked job (see `status`)'
        return res
    job = chosen
    snap = snapshot()
    if job_type(job) == 'edit':
        min_left = max(min_left, MIN_LEFT)      # the coordinator protects this reserve: it would only pause
    ok, why = quota_ok(snap, now=now, min_left=min_left)
    res['quota'] = why
    if not ok:
        res['reason'] = f'quota gate: {why}'
        at = quota_reset(snap, now_, min_left)
        res['next_eligible_at'] = at
        res['next_eligible'] = (f'Claude window resets at {hhmm(at)} (then tick again)' if at else
                                'unknown: Claude usage unknown or stale; refresh usage, then tick')
        return res
    if job_type(job) == 'edit':
        return _run_edit(q, data, job, action, res, timeout, dry_run, coord_runner)
    binary = binary or claude_bin()
    handoff = direct_deps(job, data)
    argv = build_argv(binary, job, q.mcp, handoff)
    if dry_run:
        res.update(reason='dry run', would_run=job['id'], argv=argv)
        return res
    if not q.mcp.exists():
        write_private(q.mcp, '{"mcpServers": {}}\n')
    started = time.time()
    job.update(status='running', started_at=started, attempts=job.get('attempts', 0) + 1)
    offer(job, handoff)
    q.save(data)                                # committed before launch: no replay after a crash
    r = runner(argv, Path(job['cwd']), timeout)
    if r['timeout'] or r['error']:
        status = 'uncertain'
    elif r['code'] == 0 and r['out'].strip():
        status = 'done'
    else:
        status = 'failed'
    note = r['error'] or (f'exit {r["code"]}' if status == 'failed' else '')
    if handoff and acknowledged(job, r['out']):
        job['handoff'].update(state='acknowledged', at=time.time())
    elif handoff and status == 'done':
        status, note = 'uncertain', f'the reply has no clear `{ack_line(job)}` line, so the handoff was not accepted'
    report = q.reports / f'{job["id"]}-{int(started)}.md'
    write_private(report, render_report(job, r, status, started))
    job.update(status=status, finished_at=time.time(), report=str(report), note=note)
    finished(data, job)
    q.save(data)
    add_digest(q, data, job, r['out'])
    res.update(ran=job['id'], status=status, report=str(report))
    return res


def offer(job, handoff):
    job.pop('handoff', None)
    if handoff:
        job['handoff'] = {'from': [d['id'] for d in handoff], 'to': 'claude', 'state': 'offered', 'at': time.time()}


def planned(job):
    """The coordinator's checkpoint holds a plan: the run took the job, not only saved a start."""
    st = orchestrate.load_state(job['cwd']) if orchestrate else None
    return bool(st and st.get('created_at') == job.get('run_created_at') and st.get('steps'))


def _run_edit(q, data, job, action, res, timeout, dry_run, coord_runner):
    resume = action == 'resume'
    handoff = [] if resume else direct_deps(job, data)
    note = ''.join(handoff_text(d) for d in handoff).strip() or None
    limit = getattr(orchestrate, 'NOTE_MAX', 0)
    if note and len(note) > limit:
        job.update(status='failed', note=f'handoff note is {len(note)} characters, over the coordinator limit '
                                         f'of {limit}; add the follow-up again depending on fewer direct workers',
                   finished_at=time.time())
        finished(data, job)
        if not dry_run:
            q.save(data)
        res.update(ran=job['id'], status='failed', report='', action=action, note=job['note'])
        return res
    if not resume:
        job['run_token'] = os.urandom(8).hex()   # saved with `running` below, before the launch
        job.pop('run_created_at', None)
    argv = build_coord_argv(job, resume=resume, note=note)
    if dry_run:
        res.update(reason='dry run', would_run=job['id'], argv=argv, action=action)
        return res
    started = time.time()
    job.update(status='running', started_at=started if not resume else job.get('started_at', started),
               attempts=job.get('attempts', 0) + 1, not_before=None)
    if not resume:
        offer(job, handoff)
    q.save(data)                                # committed before launch: no replay after a crash
    verify_coord_argv(argv, job, resume, note)  # last check of the exact argv about to run
    r = coord_runner(argv, q.dir, timeout)      # cwd: the private dir; the project comes from --project
    status, note, extra = classify_edit(job, r, started if not resume else (job.get('started_at') or started),
                                        strict=resume)      # a resume continues one known run, nothing else
    if job.get('handoff') and extra.get('run_created_at') and planned(dict(job, **extra)):
        job['handoff'].update(state='acknowledged', at=time.time())     # a planned checkpoint is the evidence
    report = q.reports / f'{job["id"]}-{int(started)}.md'
    write_private(report, render_report(job, r, status, started, argv=argv, note=note))
    job.update(status=status, finished_at=time.time(), report=str(report), note=note, **extra)
    finished(data, job)
    q.save(data)
    add_digest(q, data, job, r['out'])
    res.update(ran=job['id'], status=status, report=str(report), action=action, note=note)
    if status == 'paused':
        res['next_eligible_at'] = extra.get('not_before')
        res['next_eligible'] = (f'{job["id"]} may resume at {hhmm(extra["not_before"])}'
                                if extra.get('not_before') else f'{job["id"]} resumes when Claude quota is known and above the gate')
    return res


def add_digest(q, data, job, output):
    """After the result is saved: an optional local summary for `status`. It can't change the result."""
    job.pop('digest', None)
    if job['status'] != 'done' or autolocal is None:
        return
    try:
        text = autolocal.digest(output)
    except Exception:
        return
    if text:
        job['digest'] = text
        q.save(data)


# ---------- drain ----------

def recover(q, snap, now, min_left=MIN_LEFT):
    """Called with the queue lock held, so no tick is alive. Returns (data, notes).
    Direct workers that ended are settled. running -> uncertain (never replayed).
    Read-only research stopped by a confirmed Claude limit ->
    quota_wait, retried once after the reset. Edit jobs are never retried here."""
    data, notes = q.load(), []
    dirty = bool(check_direct(data))
    for j in data['jobs']:
        if j['status'] == 'running':
            j.update(status='uncertain', note='found running with no live tick; result unknown')
            notes.append(f'{j["id"]} was interrupted. Review it; it will not be replayed')
            dirty = True
            continue
        if job_type(j) != 'research' or not j.get('ready'):
            continue
        if j['status'] == 'quota_wait':
            if now >= (j.get('retry_after') or 0):
                j.update(status='pending', note='Awaiting fresh capacity')
                dirty = True
            continue
        if j['status'] != 'failed' or j.get('note') != 'exit 1' or j.get('quota_retry'):
            continue
        h5 = (snap or {}).get('claude') or {}
        reset = h5.get('resets_at')
        if not h5.get('exhausted') or not reset or reset <= now:
            continue
        rep = Path(j.get('report') or '')
        if rep.resolve().parent != q.reports or not rep.is_file():
            continue
        text = rep.read_text().partition('## Output')[2].strip()
        if len(text.splitlines()) != 1 or not text.startswith(LIMIT_TEXT):
            continue
        reset = max(reset, quota_reset(snap, now, min_left) or 0)   # a weekly window at the reserve holds it too
        j.update(status='quota_wait', quota_retry=True, quota_report=str(rep), retry_after=reset + RETRY_BUFFER,
                 note='Read-only quota retry after reset and fresh capacity')
        notes.append(f'{j["id"]} waits for the Claude reset. Retry eligible {hhmm(reset + RETRY_BUFFER)}')
        dirty = True
    for n in notes:                              # saved with the change it reports, then sent by the drain
        post(data, n)
    if dirty:
        q.save(data)
    return data, notes


def finished(data, job):
    """Record a job's end for the drain's alert, in the same write as the end itself (the caller saves)."""
    ev = data.setdefault('events', [])
    ev[:] = [e for e in ev if e['job'] != job['id']]     # a later end supersedes an earlier one not yet announced
    ev.append({'job': job['id'], 'status': job['status']})
    del ev[:-UNSENT_MAX]


def post(data, text):
    """Add an alert to the queue's outbox; the caller saves it together with the change it reports."""
    box = data.setdefault('outbox', [])
    box.append({'id': os.urandom(6).hex(), 'text': text, 'tries': 0, 'at': time.time()})
    del box[:-UNSENT_MAX]


def flush(q, data, say, attempted, since=None):
    """Send outbox alerts. Called with the lock held, so two drains can't send the same one. Each attempt is
    saved first and each alert is tried once per drain (`attempted` holds ids); after NOTICE_TRIES it moves to
    `undelivered`, which `status` reports. A crash after sending and before saving can repeat one alert."""
    if data.get('unsent'):                       # queues saved before the outbox existed
        for text in data.pop('unsent'):
            post(data, text)
        q.save(data)
    for e in list(data.get('outbox') or []):
        if e['id'] in attempted:
            continue
        attempted.add(e['id'])
        if e.get('tries', 0) >= NOTICE_TRIES:
            data['outbox'].remove(e)
            data['undelivered'] = ((data.get('undelivered') or []) + [e['text']])[-UNSENT_MAX:]
            q.save(data)
            continue
        late = e.get('tries', 0) > 0 or (since is not None and e.get('at', 0) < since)
        e['tries'] = e.get('tries', 0) + 1
        q.save(data)
        text = (f'Delayed alert from {time.strftime("%H:%M", time.localtime(e.get("at") or time.time()))} '
                f'(it may be out of date; see `status`): ' + e['text']) if late else e['text']
        if say(text):
            data['outbox'] = [x for x in data['outbox'] if x['id'] != e['id']]
            q.save(data)
        elif e['tries'] >= NOTICE_TRIES:         # the last attempt failed: report it now, not at a later drain
            data['outbox'] = [x for x in data['outbox'] if x['id'] != e['id']]
            data['undelivered'] = ((data.get('undelivered') or []) + [e['text']])[-UNSENT_MAX:]
            q.save(data)


def peek(data, now):
    """(first job the next tick could act on or None, blocked), without changing anything."""
    ready, blocked = candidates(data)
    for j in ready:
        folder = Path(j['cwd'])
        if not folder.is_absolute() or not folder.is_dir():
            return j, blocked                    # the tick fails it first, as it does (no preflight needed)
        if job_type(j) == 'edit':
            _action, why = preflight_edit(j, now, data)
            if why:
                blocked.append((j['id'], why))
                continue
        return j, blocked
    return None, blocked


def quota_state(snap, now, min_left):
    """('ok'|'quota'|'quota_unknown', reason, known reset or None). A used-up window whose reset is still
    ahead is a real limit even when the reading is old; other old or missing data is unknown."""
    ok, why = quota_ok(snap, now=now, min_left=min_left)
    if ok:
        return 'ok', why, None
    used = [w for w in ((snap or {}).get(k) for k in ('claude_wk', 'claude')) if isinstance(w, dict)
            and (w.get('exhausted') or (dated(w, now) and (w.get('pct') or 0) >= 100))
            and (w.get('resets_at') or 0) > now]
    if used:
        at = max([w['resets_at'] for w in used] + [quota_reset(snap, now, min_left) or 0])   # every blocking window
        return 'quota', f'Claude limit reached, resets {hhmm(at)}', at
    if '% left' in why:
        return 'quota', why, quota_reset(snap, now, min_left)
    return 'quota_unknown', why, None


def idle_state(data, blocked, now):
    """(state, detail, next time) when no job can be dispatched: quota only when every unfinished job is
    waiting for a reset; waiting while a direct worker runs; blocked when something needs a person;
    otherwise empty."""
    waits = {j['id']: j.get('retry_after') or j.get('not_before') or j.get('recheck_at') for j in data['jobs']
             if j.get('ready') and (j['status'] == 'quota_wait' or (
                 j['status'] == 'paused' and (j.get('not_before') or j.get('recheck_at') or 0) > now))}
    by_id = {j['id']: j for j in data['jobs']}
    live = watchers(data)
    held, grew = set(waits) | {w['id'] for w in live}, True
    held |= {jid for jid, _why in blocked if job_type(by_id[jid]) == 'edit' and watchers(data, by_id[jid]['cwd'])}
    while grew:                                  # jobs whose unmet deps all wait are waiting too
        grew = False
        for jid, _why in blocked:
            unmet = [d for d in by_id[jid].get('deps', []) if not dep_met(by_id.get(d))]
            if jid not in held and unmet and all(d in held for d in unmet):
                held.add(jid)
                grew = True
    stuck = [f'{j["id"]} {j["status"]}: {j.get("note") or "inspect it"}' for j in data['jobs']
             if j.get('ready') and j['status'] in ('failed', 'uncertain')]
    stuck += [f'{jid}: {why}' for jid, why in blocked if jid not in held]
    at = min(waits.values()) if waits else None
    watching = ', '.join(f'{w["id"]} (pid {w["pid"]})' for w in live)
    if stuck:
        return 'blocked', '; '.join(stuck) + (f'; still running: {watching}' if live else ''), at
    if live:
        return 'waiting', f'direct worker still running: {watching}', at
    if waits:
        return 'quota', f'{", ".join(sorted(waits))} waiting for capacity until {hhmm(at)}', at
    off = [j['id'] for j in data['jobs'] if not j.get('ready') and (
        j['status'] == 'pending' or (j['status'] == 'paused' and job_type(j) == 'edit'))]
    return 'empty', 'no approved jobs left' + (f'; not approved yet: {", ".join(off)}' if off else ''), None


UNSENT_MAX = 50                         # undelivered alerts kept for a later drain (oldest dropped first)
RECHECK_SPINS = 3                       # times one drain goes on because a job became startable while settling


def drain(q, snapshot=read_snapshot, refresh=None, notify=None, min_left=MIN_LEFT, timeout=TIMEOUT,
          max_jobs=DRAIN_MAX, now=None, **tick_kw):
    """Run ready jobs one at a time until none can start. Returns {'state', 'detail', 'ran', 'next_at'}.
    `refresh()` is called only when a startable job is waiting on stale or unknown usage. Another holder of the
    queue lock makes the drain end `busy`. Every alert is saved in the queue's outbox together with the change it
    reports, and sent under the lock by a drain that has a `notify` callback (see flush)."""
    guard()
    clock = (lambda: now) if now else time.time
    ran, tried, attempted, rejected = [], set(), set(), []
    began = time.time()
    env = {'t': clock(), 'snap': None, 'spins': 0}

    def say(msg):
        """True when the alert went out; a callback error never stops the drain."""
        try:
            return notify(msg) is not False
        except Exception:
            return False

    def settle(state, detail, at=None, idle=False):
        """Save and announce the state the drain ends in. `idle`: recomputed under the lock, and None when a
        job became startable meanwhile (approved or added), so the drain goes on instead of calling it empty."""
        t, snap = env['t'], env['snap']
        with q.lock():
            data = q.load()
            if idle:
                job_, blocked_ = peek(data, t)
                if job_ is not None and env['spins'] < RECHECK_SPINS:
                    env['spins'] += 1
                    return None
                if job_ is None:
                    state, detail, at = idle_state(data, blocked_, t)
                else:                            # still changing after the rechecks: say so, never `empty`
                    state, detail, at = 'ready', f'{job_["id"]} is next; drain again (it became startable ' \
                                                 'while the drain was ending)', None
            key = f'{state}: {detail}'
            repeat = (data.get('dispatch') or {}).get('key') == key
            data['dispatch'] = dict(at=time.time(), state=state, detail=detail, next_at=at, key=key)
            events = data.pop('events', None) or []      # job ends saved with the ends, also by a drain that died
            if events or not repeat:             # one alert per change, not one per timer firing
                head = ', '.join(f'{e["job"]} {e["status"]}' for e in events)
                parts = ([head] if head else []) + [f'Queue {state}: {detail}']
                by_id = {j['id']: j for j in data['jobs']}
                for jid in dict.fromkeys(e['job'] for e in events):
                    j = by_id.get(jid)
                    if j and j['status'] in ('failed', 'uncertain'):
                        told = bool(j.get('note')) and j['note'] in detail      # don't print the same note twice
                        parts.append(f'{jid} {outcome(data, j, snap, t, min_left, with_note=not told)}')
                nxt, line = next_step(data, snap, t, min_left)
                if nxt and not detail.startswith((f'{nxt} ', f'{nxt}: ')):
                    parts.append(line)
                post(data, alert_text('. '.join(parts), data))      # saved with the state it reports
            q.save(data)
            if notify:
                flush(q, data, say, attempted, began)
        return {'state': state, 'detail': detail, 'ran': ran, 'next_at': at, 'not_adopted': rejected}

    def needs_claude(job, data, t):
        """False for what the next tick does without a provider call: fail a job whose folder is missing, or
        check an edit job's run that was finished outside the queue."""
        folder = Path(job['cwd'])
        if not folder.is_absolute() or not folder.is_dir():
            return False
        return not (job_type(job) == 'edit' and preflight_edit(job, t, data)[0] == 'adopt')

    def loop():
        while True:
            t = env['t'] = clock()
            snap = env['snap'] = snapshot()
            with q.lock():
                data, _notes = recover(q, snap, t, min_left)   # its notes are in the outbox, saved with the change
                if notify:                       # without a callback alerts stay saved for a drain that has one
                    deliver(q, data, notify, snap, t, min_left, tried)
                    flush(q, data, say, attempted, began)
            job, blocked = peek(data, t)
            if job is None:
                res = settle(*idle_state(data, blocked, t), idle=True)
                if res is not None:
                    return res
                continue
            if len(ran) >= max_jobs:
                return settle('ready', f'{job["id"]} is next; drain again (job limit reached)')
            if needs_claude(job, data, t):
                floor = max(min_left, MIN_LEFT) if job_type(job) == 'edit' else min_left
                state, why, at = quota_state(snap, t, floor)
                if state == 'quota_unknown' and refresh:
                    refresh()
                    snap = env['snap'] = snapshot()
                    t = env['t'] = clock()
                    state, why, at = quota_state(snap, t, floor)
                if state != 'ok':
                    return settle(state, f'{job["id"]} waits: {why}', at)
            r = tick(q, snapshot=snapshot, timeout=timeout, min_left=min_left, now=now, **tick_kw)
            rejected.extend(r.get('not_adopted', []))
            if r['ran']:
                ran.append((r['ran'], r['status']))
            elif not (r.get('adopted') or r.get('not_adopted') or r['failed']):
                return settle('blocked', f'{job["id"]}: {r.get("reason")}', r.get('next_eligible_at'))

    try:
        return loop()
    except Refused as e:
        if 'locked' not in str(e):
            raise
        return {'state': 'busy', 'detail': str(e), 'ran': ran, 'next_at': None, 'not_adopted': rejected}


def render_report(job, r, status, started, argv=None, note=''):
    lines = [f'# {job["id"]}: {status}', '',
             f'- type: {job_type(job)}', f'- goal: {job["goal"]}', f'- cwd: {job["cwd"]}',
             f'- started: {time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started))}',
             f'- exit: {r["code"]}' + (f' ({r["error"]})' if r['error'] else '')]
    if job.get('check'):
        lines.append(f'- check: {shlex.join(job["check"])}')
    if argv and job_type(job) == 'edit':
        lines.append('- runner: crosstalk ' + ' '.join(shlex.quote(a) for a in argv[3:]))
    if note:
        lines.append(f'- result: {note}')
    lines += ['', '## Output', '', (r['out'] or '').strip() or '(empty)']
    if r['err'].strip():
        lines += ['', '## Stderr (tail)', '', r['err'].strip()[-2000:]]
    return '\n'.join(lines) + '\n'


# ---------- edits ----------

def add_job(q, jid, goal, cwd, deps=(), ready=False, type='research', check=None, pid=None, result=None):
    if not ID_RE.match(jid or ''):
        raise Refused('id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
    if type not in TYPES:
        raise Refused(f'--type must be one of {", ".join(TYPES)}')
    goal = (goal or '').strip()
    if not goal or len(goal) > GOAL_MAX:
        raise Refused(f'goal must be 1..{GOAL_MAX} characters')
    cwd = Path(cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise Refused(f'cwd {cwd} is not a directory')
    check_outside(q.dir, cwd)
    if type == 'edit':
        check = parse_check_argv(check)
        if not is_trusted(cwd):
            raise Refused(f'{cwd} is not listed exactly in ~/.config/crosstalk/trusted-executors (owner-only); '
                          'edit jobs run only in trusted projects')
    elif check:
        raise Refused('--check applies only to --type edit')
    if type == 'direct':
        if pid is None or int(pid) <= 1:
            raise Refused('direct jobs need --pid of a worker that is already running')
        result, before = check_result_path(result)
        state, start = probe(pid)
        if state != 'alive':
            raise Refused(f'pid {pid} is {"not running" if state == "gone" else "not inspectable"}; '
                          'a direct job records a worker that is already running')
    elif pid is not None or result is not None:
        raise Refused('--pid and --result apply only to --type direct')
    with q.lock():
        data = q.load()
        if any(j['id'] == jid for j in data['jobs']):
            raise Refused(f'duplicate id {jid!r}')
        if type == 'direct':
            same = [w['id'] for w in watchers(data) if w['result'] == str(result)]
            if same:
                raise Refused(f'{same[0]} already reports to {result}; give each worker its own result file')
        deps = list(dict.fromkeys(deps))
        if jid in deps:
            raise Refused('a job cannot depend on itself')
        if type == 'edit':
            workers = [d for d in data['jobs'] if d['id'] in deps and job_type(d) == 'direct']
            longest = sum(len(handoff_text(dict(w, status='failed', note=''))) for w in workers)
            limit = getattr(orchestrate, 'NOTE_MAX', 0)
            if workers and longest > limit:
                raise Refused(f'the handoff from {", ".join(w["id"] for w in workers)} can reach {longest} '
                              f'characters, over the coordinator limit of {limit}; depend on fewer direct workers, '
                              'or add workers with shorter goals')
        job = {'id': jid, 'type': type, 'goal': goal, 'cwd': str(cwd), 'ready': bool(ready),
               'deps': deps, 'status': 'pending', 'added_at': time.time()}
        if type == 'edit':
            job['check'] = check
        if type == 'direct':                    # `ready` only means its outcome still needs attention
            job.update(status='watching', ready=True, pid=int(pid), pid_start=start, result=str(result),
                       result_before=before)
        data['jobs'].append(job)
        q.save(data)


def set_field(q, jid, **kw):
    with q.lock():
        data = q.load()
        j = find(data, jid)
        if 'status' in kw:
            if job_type(j) == 'direct':
                raise Refused(f'{jid} is a direct worker; the queue never starts or replays it. Start a new worker '
                              'yourself and add it under a new id')
            if j['status'] not in ('failed', 'uncertain'):
                raise Refused(f'{jid} is {j["status"]}; only failed or uncertain jobs can be requeued')
            j.pop('note', None)
            j.pop('run_created_at', None)       # a requeued edit job starts a new run, never adopts the old one
            j.pop('run_token', None)
            j.pop('not_before', None)
            j.pop('recheck_at', None)
            j.pop('quota_retry', None)
        j.update(kw)
        q.save(data)


def adopt(q, jid):
    """(status, note). A stopped edit job takes over the run it started, finished outside the queue with
    `crosstalk resume`: only when the checkpoint is that run (same created_at) and it is done, and only through
    the same verification as any edit job. Nothing is started, resumed or replayed."""
    if orchestrate is None:
        raise Refused('coordinator not importable')
    with q.lock():
        data = q.load()
        j = find(data, jid)
        if job_type(j) != 'edit':
            raise Refused(f'{jid} is a {job_type(j)} job; only edit jobs adopt a coordinated run')
        if j['status'] not in ('failed', 'uncertain'):
            raise Refused(f'{jid} is {j["status"]}; only a failed or uncertain edit job adopts its run')
        held = project_lock(j['cwd'])
        if held:
            raise Refused(f'{"a coordinated run" if held[0] == "lock" else "an armed wake"} holds this project '
                          f'(pid {held[1]}); adopt it after that ends')
        st = orchestrate.load_state(j['cwd'])
        if st and not j.get('run_created_at') and j.get('run_token') and st.get('run_token') == j['run_token']:
            j['run_created_at'] = st.get('created_at')   # died before recording its run: its exact token names it
        if not (st and j.get('run_created_at') and st.get('created_at') == j['run_created_at']):
            raise Refused(f'the project checkpoint is not the run this job started; nothing adopted. Check '
                          '`crosstalk status`')
        if st.get('status') != 'done':
            raise Refused(f'that run is {st.get("status")!r}, not done; finish it with `crosstalk resume` '
                          '(add `--answer "..."` when it asked a question) first')
        status, note, extra = classify_edit(j, {'timeout': False, 'error': None, 'code': 0, 'out': '', 'err': ''},
                                            j.get('started_at') or 0, st=st, strict=True)
        now = time.time()
        j.update(status=status, note=note, adopted_at=now, finished_at=now, **extra)
        if status == 'done' and (j.get('handoff') or {}).get('state') == 'offered' and st.get('steps'):
            j['handoff'].update(state='acknowledged', at=now)
        finished(data, j)                        # replaces its earlier unannounced end
        q.save(data)
        return status, note


def accept(q, jid):
    """Record that the user accepts a failed or uncertain direct worker's outcome: its follow-ups may run,
    told how it ended, and its hold on edits in the project is released. The worker is never started again."""
    with q.lock():
        data = q.load()
        j = find(data, jid)
        if job_type(j) != 'direct':
            raise Refused(f'{jid} is a {job_type(j)} job; `accept` is for direct workers')
        if j['status'] not in ('failed', 'uncertain'):
            raise Refused(f'{jid} is {j["status"]}; only a failed or uncertain worker needs its outcome accepted')
        j.update(accepted_at=time.time(), ready=False)
        q.save(data)


def init(q):
    with q.lock():
        if q.exists():
            return False
        q.save({'version': VERSION, 'jobs': []})
        return True


def job_action(job, data, now=None):
    """One actionable line per job for `status`."""
    now = now or time.time()
    st, jid = job['status'], job['id']
    if job_type(job) == 'direct':
        told = {'pending': ' · alert not sent yet', 'undelivered': ' · alert could not be delivered'}.get(
            job.get('notice'), '')
        if st == 'watching':
            return f'worker running (pid {job["pid"]}); its result goes to {job["result"]}'
        if st == 'done':
            return f'done -> {job["result"]}{told}'
        if job.get('accepted_at'):
            return f'{job.get("note")}; outcome accepted, its follow-ups may run{told}'
        return (f'{job.get("note")}; inspect {job["result"]} and the project, then `accept {jid}` to let its '
                f'follow-ups run, or `pause {jid}`{told}')
    if st == 'done':
        return 'done' + (f' -> {job["report"]}' if job.get('report') else '')
    if st == 'running':
        return 'running now (or crashed: the next tick marks it uncertain, never replays it)'
    if st in ('failed', 'uncertain'):
        other = (f'; if you finish its run with `crosstalk resume` (add `--answer "..."` when it asked a question), '
                 f'`adopt {jid}` to verify it and release its follow-ups, or `pause {jid}` instead'
                 if job_type(job) == 'edit' else '')
        return f'{job.get("note") or st}; inspect, then `requeue {jid}`{other}'
    if st == 'quota_wait':
        return f'waiting for the Claude reset; one read-only retry after {hhmm(job.get("retry_after"))}'
    if not job.get('ready'):
        return f'not ready: `ready {jid}` to allow it'
    ready, blocked = candidates(data)
    why = dict(blocked).get(jid)
    if why:
        return f'blocked by deps: {why}'
    if job_type(job) == 'edit':
        _a, why = preflight_edit(job, now, data)
        if why:
            return f'blocked: {why}'
    if st == 'paused':
        if job_type(job) == 'edit' and preflight_edit(job, now, data)[0] == 'adopt':
            return ('its run was finished outside the queue; the next tick checks that run (no Claude call) and '
                    'reruns nothing')
        return 'eligible to resume its own safe capacity pause at the next tick (quota permitting)'
    return 'eligible at the next tick (quota permitting)'


def print_status(q, out=print, now=None):
    data = q.load()
    now = now or time.time()
    for j in data['jobs']:
        out(f'{j["id"]:<20} {job_type(j):<8} {j["status"]:<9} {job_action(j, data, now)}')
        h = j.get('handoff')
        if h:
            out(f'{"":<20} handoff from {", ".join(h["from"])} to {h["to"]}: {h["state"]}')
        if j['status'] == 'done' and j.get('digest'):
            out(f'{"":<20} local summary, unverified: {j["digest"]}')
    lt = data.get('last_tick')
    if lt:
        out(f'last tick {hhmm(lt["at"])}: ' + (f'ran {lt["ran"]} -> {lt["status"]}' if lt.get('ran')
                                               else f'idle: {lt.get("reason")}'))
        out('next eligible: ' + (hhmm(lt['next_eligible_at']) if lt.get('next_eligible_at') else 'unknown')
            + (f' ({lt["next_eligible"]})' if lt.get('next_eligible') else ''))
    else:
        out('last tick: never')
    d = data.get('dispatch')
    if d:
        out(f'dispatch {hhmm(d["at"])}: {d["state"]}: {d["detail"]}')
    waiting, lost = data.get('outbox') or [], data.get('undelivered') or []
    if waiting:
        out(f'{len(waiting)} alert(s) waiting for a drain with a notify callback')
    if lost:
        out(f'{len(lost)} alert(s) could not be delivered; latest: {brief(lost[-1])}')
    return 0


# ---------- CLI ----------

def main(argv=None):
    ap = argparse.ArgumentParser(prog='ready_queue.py', description=__doc__.split('\n')[0])
    ap.add_argument('--dir', help='private state dir (default: see module docstring)')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('init', help='create an empty private queue (opt-in)')
    a = sub.add_parser('add', help='add a research job, a trusted edit job, or a direct worker to watch')
    a.add_argument('--id', required=True)
    a.add_argument('--goal', required=True)
    a.add_argument('--cwd', required=True)
    a.add_argument('--type', choices=TYPES, default='research',
                   help='research (read-only, default), edit (trusted project, coordinated runner) or direct '
                        '(a worker that is already running; only watched)')
    a.add_argument('--pid', type=int, help='direct jobs: process id of the running worker')
    a.add_argument('--result', help='direct jobs: absolute path of the file the worker writes; its first word must '
                                    'be DONE, BLOCKED or FAILED')
    a.add_argument('--check', help='edit jobs: your independent check argv, e.g. "python3 -m pytest -q"')
    a.add_argument('--dep', action='append', default=[])
    a.add_argument('--ready', action='store_true')
    for name in ('ready', 'pause', 'requeue'):
        sub.add_parser(name).add_argument('id')
    sub.add_parser('adopt', help='a stopped edit job takes over its run after you finished it with `crosstalk '
                                 'resume`; verified from the checkpoint, never rerun').add_argument('id')
    sub.add_parser('accept', help='accept a failed or uncertain direct worker\'s outcome, so its follow-ups may run'
                   ).add_argument('id')
    sub.add_parser('list')
    sub.add_parser('status', help='one actionable line per job, last tick and next eligible time')
    t = sub.add_parser('tick', help='run at most one ready job, then exit')
    t.add_argument('--dry-run', action='store_true')
    t.add_argument('--timeout', type=float, default=TIMEOUT)
    t.add_argument('--min-left', type=reserve, default=MIN_LEFT)
    d = sub.add_parser('drain', help='run ready jobs one after another until none can start')
    d.add_argument('--timeout', type=float, default=TIMEOUT)
    d.add_argument('--min-left', type=reserve, default=MIN_LEFT)
    args = ap.parse_args(argv)
    try:
        q = Queue(args.dir)
        if args.cmd == 'init':
            print(('created ' if init(q) else 'exists ') + str(q.path))
        elif args.cmd == 'add':
            add_job(q, args.id, args.goal, args.cwd, args.dep, args.ready, type=args.type, check=args.check,
                    pid=args.pid, result=args.result)
            print(f'added {args.id} ({args.type})')
        elif args.cmd in ('ready', 'pause'):
            set_field(q, args.id, ready=args.cmd == 'ready')
            print(f'{args.id}: ready={args.cmd == "ready"}')
        elif args.cmd == 'requeue':
            set_field(q, args.id, status='pending')
            print(f'{args.id}: pending')
        elif args.cmd == 'adopt':
            status, note = adopt(q, args.id)
            print(f'{args.id}: {status} ({note})')
            return 0 if status == 'done' else 1
        elif args.cmd == 'accept':
            accept(q, args.id)
            print(f'{args.id}: outcome accepted; its follow-ups may run')
        elif args.cmd == 'list':
            for j in q.load()['jobs']:
                deps = f' deps={",".join(j["deps"])}' if j.get('deps') else ''
                print(f'{j["id"]:<20} {job_type(j):<8} {j["status"]:<9} ready={j["ready"]!s:<5}{deps}  '
                      f'{j["goal"][:60]}')
        elif args.cmd == 'status':
            return print_status(q)
        elif args.cmd == 'drain':
            r = drain(q, timeout=args.timeout, min_left=args.min_left)
            for jid, st in r['ran']:
                print(f'ran {jid}: {st}')
            for jid in r.get('not_adopted', []):
                print(f'not adopted: {jid} (its run was finished outside the queue but failed verification; see '
                      '`status`)')
            print(f'{r["state"]}: {r["detail"]}')
            return 0 if all(st in ('done', 'paused') for _j, st in r['ran']) and not r.get('not_adopted') else 1
        elif args.cmd == 'tick':
            r = tick(q, timeout=args.timeout, min_left=args.min_left, dry_run=args.dry_run)
            for jid in r['recovered']:
                print(f'{"would mark uncertain" if args.dry_run else "uncertain"}: {jid} (was running; not replayed'
                      f' — `requeue {jid}` after review)')
            for jid in r.get('settled', []):
                print(f'direct worker ended: {jid} (see `status`)')
            for jid in r.get('failed', []):
                print(f'{"would fail" if args.dry_run else "failed"}: {jid} (cwd is not a directory)')
            for jid in r.get('adopted', []):
                print(f'{"would adopt" if args.dry_run else "adopted"}: {jid} (its run was finished outside the '
                      f'queue; {"passes verification" if args.dry_run else "verified from the checkpoint"})')
            for jid in r.get('not_adopted', []):
                print(f'{"would not adopt" if args.dry_run else "not adopted"}: {jid} (its run was finished outside the queue but failed verification; see '
                      '`status`)')
            for jid, why in r['blocked']:
                print(f'blocked: {jid} ({why})')
            if r.get('ran'):
                print(f'ran {r["ran"]}: {r["status"]} -> {r["report"]}' + (f' ({r["note"]})' if r.get('note') else ''))
            else:
                print(f'idle: {r.get("reason")}')
                if r.get('argv'):
                    print('would run: ' + ' '.join(shlex.quote(x) for x in r['argv']))
            if r.get('next_eligible') or r.get('next_eligible_at'):
                print('next eligible: ' + (hhmm(r['next_eligible_at']) if r.get('next_eligible_at') else 'unknown')
                      + (f' ({r["next_eligible"]})' if r.get('next_eligible') else ''))
            return 0 if r.get('status') in (None, 'done', 'paused') and not r.get('not_adopted') else 1
    except Refused as e:
        print(f'BLOCKED: {e}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
