"""Opt-in coordination: `crosstalk run "goal"`, `crosstalk status`, `crosstalk resume`.

Separate from the viewer, which stays passive.

  plan (lead, read-only; steps are read|write with explicit earlier-step deps) -> schedule the DAG:
  every ready step starts as soon as its deps are done and a CLI is free (one call per CLI, one
  writer at a time) -> delegated writes are reviewed by the lead (read-only). --direct or
  --no-parallel: one call at a time.

Capacity (shared constants in usage.py): the lead conserves below 40% left (delegates execution);
a healthy secondary with more KNOWN capacity also takes small steps; at <= 15% the lead warns and hands
over (exact ACK) only to a CLI with 40% known headroom; at <= 10% it is protected (no planning, review
or execution). A lead that handed over for capacity is kept in reserve until known healthy or reset.
The secondary works until depleted. Readings older than 10 minutes are unknown, never healthy.
`crosstalk run` arms a bounded local wake after a pause for capacity with a known reset (--no-wake:
off); --wake-at HH:MM schedules the goal without starting any agent now (see docs/wake.md).

Completion (see docs/verification.md): a write step completes only with `VERIFIED: pass ...` from its
executor (lead, delegated or rework) and, with --check "argv", only after that user-selected command
exits 0 in the project. Fail, missing, timeout or a missing command pause the run and keep the
changes; resume re-runs only the check. A clean `VERIFIED: unclear` reply (e.g. the agent's own test or git
commands were denied), or a pass that says something was not run, with a configured --check runs that
check once on the current files instead of pausing: pass completes the step (the write is never
replayed), anything else pauses as above.

Agents are the real local CLIs, started with argv + stdin and normal permissions:
  claude -p --permission-mode plan|acceptEdits --output-format text      (prompt on stdin)
  codex exec --sandbox read-only|workspace-write -C <project> ... -       (prompt on stdin)
No bypass flags by default, no trust/config changes, no network setup, no credential access.
Explicit opt-in, per project: a project listed in the owner-only trust file
(~/.config/crosstalk/trusted-executors) makes only Claude *executor* jobs (write steps) of its runs use
`claude -p --dangerously-skip-permissions` (instead of --permission-mode). Planner, research, review and
transfer calls never get it. CROSSTALK_CLAUDE_SKIP_PERMISSIONS=0 turns it off for one invocation; the
variable can never turn it on, is never saved in the checkpoint and is never passed to agents or wakes.

State is a small private checkpoint outside the repo (atomic writes, 0600):
  $CROSSTALK_STATE_DIR, else ${XDG_STATE_HOME:-~/.local/state}/crosstalk, then runs/<project-id>/
"""
import argparse
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import locks, procs, usage
from .safetext import blocker, strip_controls

try:
    from zoneinfo import ZoneInfo
except ImportError:          # pragma: no cover
    ZoneInfo = None

AGENTS = ('codex', 'claude')
DEFAULT_LEAD = 'codex'          # AGENTS.md: Codex leads unless the user picks otherwise
# Capacity policy (% left = min of the fresh 5-hour and weekly windows):
#   lead: conserves. Executes only while it keeps RESERVE (small steps may dip lower, never <= PROTECT).
#         Stays lead (explicit or current) down to WARN; at <= WARN it hands over only to a CLI with
#         known HEADROOM; at <= PROTECT its last capacity is protected: hand over to a healthy CLI or pause.
#   secondary: preferred for substantial execution and usable until depleted (> 0% left).
#   reviews and lead transfers: only on healthy capacity (> WARN, or unknown).
WARN = usage.WARN_LEFT          # % left: warn; a lead this low hands over only to a CLI with headroom
PROTECT = usage.PROTECT_LEFT    # % left: the lead's remaining capacity is protected (no calls)
RESERVE = usage.DELEGATE_BELOW  # % left the lead keeps instead of taking substantial execution
HEADROOM = usage.SUCCESSOR_HEADROOM  # known % left a CLI needs to take over from a low (<= WARN) lead
LOW = WARN                      # compatibility alias
EXHAUSTED = usage.DEPLETED_LEFT  # % left treated as no capacity at all
FRESH = float(os.environ.get('CROSSTALK_USAGE_FRESH_SECS', getattr(usage, 'STALE', 600)))  # older = unknown
TIMEOUT = float(os.environ.get('CROSSTALK_STEP_TIMEOUT', 3600))
MAX_STEPS = 8
MAX_TRANSFERS = 2               # lead changes per run (no ping-pong)
MAX_FALLBACKS = 1               # quota fallbacks per step
MAX_REWORKS = 1                 # executor retries after a failed review
SUMMARY_LEN = 400
# What the user or the plan asks for is never shortened: it fits, or it is refused before anything starts.
GOAL_MAX = 16000
ANSWER_MAX = 1000
NOTE_MAX = 8000                 # `run --note`: handoff context kept apart from the goal, never cut
INSTRUCTIONS_MAX = 6000         # per plan step
DECISIONS_KEPT = 40
CALLS_KEPT = 64                 # per-call size records kept in the checkpoint (never prompt text)
DEPTH_ENV = 'CROSSTALK_RUN_DEPTH'
# Provider limit notices as the CLIs print them (line-anchored; never a bare "429" or "rate limit"
# that a failing test or the agent's own prose may contain). Searched only in a short reply without
# report lines (exit 0) or in the last lines of stdout/stderr (nonzero exit); see provider_limit().
PROVIDER_LIMIT_RE = re.compile(
    r"^[\s■⚠!>*•-]*(?:error:?\s*|\[error\]\s*)?(?:"
    r"claude ai usage limit reached"
    r"|you(?:'|’)?ve (?:hit|reached) your (?:[\w-]+ ){0,2}limit"
    r"|you have (?:hit|reached) your (?:[\w-]+ ){0,2}limit"
    r"|(?:5[- ]?hour|weekly|session|opus|usage) limit reached"
    r"|quota exceeded|insufficient_quota|credit balance is too low"
    r"|you(?:'|’)?re out of (?:credits|extra usage)"
    r"|(?:stream error:\s*)?exceeded retry limit, last status: 429"
    r"|api error: 429\b.*rate_limit_error"
    r")", re.I | re.M)
QUOTA_RE = PROVIDER_LIMIT_RE    # compatibility alias
REPORT_RE = re.compile(r'^[\s>*_`-]*(?:SUMMARY|VERIFIED|VERDICT|ACK|BLOCKED|NEXT)[*_`]*\s*:|"steps"\s*:', re.I | re.M)
LIMIT_REPLY_MAX = 600           # exit 0: only a short reply without report lines can be a limit notice
LIMIT_TAIL = 6                  # nonzero exit: last non-empty lines of stdout and stderr searched
CLAUDE_EPOCH_RE = re.compile(r'usage limit reached\|(\d{10})\b', re.I)
CHECK_TIMEOUT = 600.0           # default seconds for `--check`
CHECK_TIMEOUT_MAX = 3600.0
FIVE_H_RE = re.compile(r'hit your 5[- ]?hour limit', re.I)
RESET_RE = re.compile(r'resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b\s*(?:\(([^)]+)\))?', re.I)
RESULT_LEN = 1500               # research answer kept for dependent steps
SKIP_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', '.mypy_cache', '.pytest_cache', '.tox'}
FP_MAX_FILES = 50_000
TOUCH_MAX = 20                  # changed paths kept per step as handoff evidence
TOUCH_PATH_LEN = 160
# Return to the preferred lead (explicit --lead codex|claude; --no-return opts out; auto is sticky).
# At a safe checkpoint (nothing in flight, more work to do) the preferred CLI gets the lead back when
# both of its windows are fresh with known HEADROOM, or, once its known reset has passed but its usage
# data is missing or stale, after one bounded read-only `ACK: lead` probe per reset. Never on an
# unknown reset, never before the reset, never by polling: only when the run reaches a checkpoint.
MAX_RETURNS = MAX_TRANSFERS     # automatic returns per run (counted apart from fallback transfers)
MAX_PROBES = 2                  # read-only ACK probes per run (and at most one per known reset)
MAX_WAKES = 3                   # wake timers a run arms itself (a wake job may re-arm, see wake.MAX_REARMS)
PROBE_TIMEOUT = float(os.environ.get('CROSSTALK_PROBE_TIMEOUT', 300))
UNSAFE_STATES = ('running', 'interrupted', 'unverified', 'reviewing', 'checking')
WORK_STATES = ('pending', 'rework', 'review', 'check')


WARN_TEXT = {'low': f'  ⚠ low (<= {WARN:g}%)', 'critical': f'  ⚠ <= {PROTECT:g}%: protected as lead',
             'exhausted': '  ■ out until reset'}


class Paused(Exception):
    pass


class Refused(Exception):
    pass


# ---------- small helpers ----------

CAPACITY_NEXT = 'wait for capacity, then `crosstalk resume`'


def pause_kind(nxt):
    """'capacity' for a pause that only waits for quota (the next action is CAPACITY_NEXT), else 'other'."""
    return 'capacity' if nxt == CAPACITY_NEXT else 'scheduled' if str(nxt).startswith('the wake timer') else 'other'


SETUP_NEXT = 'install the missing CLI (see `crosstalk doctor`), then `crosstalk resume`'


def capacity_pause_args(H, st=None):
    """(next action, pause kind) for a pause where nothing can run: waiting for capacity, or a setup problem."""
    kind = capacity_kind(H, st)
    return (CAPACITY_NEXT if kind == 'capacity' else SETUP_NEXT), kind


def capacity_kind(H, st=None):
    """'other' for a setup problem no reset fixes: no CLI installed at all, or a step that only one CLI may do
    (a rework by its owner, a review by the other CLI) waiting on one that is not installed. Else 'capacity'."""
    missing = {a for a in AGENTS if (H.get(a) or {}).get('status') == 'missing'} if H else set()
    if H and missing == set(AGENTS):
        return 'other'
    for s in (st or {}).get('steps') or []:
        if s.get('state') == 'rework' and s.get('owner') in missing:
            return 'other'
        if s.get('state') == 'pending' and s.get('force') in missing:     # a fallback pinned to it
            return 'other'
        if s.get('state') == 'review':
            lead = st.get('lead')
            if (lead if s.get('owner') != lead else other(s.get('owner'))) in missing:
                return 'other'
    return 'capacity'


def other(agent):
    return 'claude' if agent == 'codex' else 'codex'


def clip(text, n=SUMMARY_LEN):
    s = ' '.join(strip_controls(text or '').split())
    return s if len(s) <= n else s[:n - 1] + '…'


def whole(text, limit, what):
    """The text unchanged, or Refused when it is over the limit. For input that must never be cut."""
    n = len(str(text or ''))
    if n > limit:
        raise Refused(f'the {what} is {n} characters; the limit is {limit}. Nothing was started or cut. Shorten it, '
                      'or put the full text in a file inside the project and name that file')
    return text


def tag(text, name):
    """Last `NAME: value` line in an agent reply (markdown bold tolerated)."""
    found = re.findall(rf'^[\s>*_`-]*{name}[*_`]*\s*:\s*(.+)$', text or '', re.I | re.M)
    return found[-1].strip().strip('*_` ') if found else ''


def blocked_tag(text):
    """The last `BLOCKED:` value as the agent wrote it (markdown kept, so `BLOCKED: **` is not read as empty),
    or '' when it says nothing is blocking."""
    found = re.findall(r'^[\s>*_`-]*BLOCKED[*_`]*\s*:\s*(.+)$', text or '', re.I | re.M)   # as tag(): the value
                                                                                            # may start below
    v = blocker(found[-1]).strip() if found else ''
    return v.strip('*_` ') or v                         # markdown trimmed for display, never to nothing


_ACK_LINE = re.compile(r'^[\s>*_`-]*ACK[*_`]*\s*:(.*)$', re.I | re.M)
_ACK_OK = re.compile(r'lead\.?(?:\s+taking over\.?)?', re.I)
_NEGATIVE = re.compile(r"\b(?:NACK|declin\w*|refus\w*|reject\w*|cannot|can't|can\s+not|unable|"
                       r"don't\s+accept|not\s+accept\w*)\b", re.I)


def ack_lead(text):
    """True only for an unambiguous lead acceptance (fail closed). Every `ACK:` line must be exactly
    `ACK: lead` (or the legacy `ACK: lead. Taking over.`); conflicting ACKs, a BLOCKED line, trailing
    words or punctuation (`lead declined`, `lead?`) or a negative anywhere in the reply reject it."""
    text = text or ''
    vals = [m.strip().strip('*_` ') for m in _ACK_LINE.findall(text)]
    if not vals or not all(_ACK_OK.fullmatch(v) for v in vals):
        return False
    if re.search(r'^[\s>*_`-]*BLOCKED\b', text, re.I | re.M):
        return False
    return not _NEGATIVE.search(text)


def hhmm(ts):
    return datetime.fromtimestamp(ts).strftime('%a %-I:%M%p').lower() if ts else '?'


def quota_reset(text, now=None):
    """Epoch of a 'resets 10:50pm (America/Chicago)' notice, or None when not reliable
    (no time zone, unknown zone, or further away than a 5-hour window allows)."""
    m = RESET_RE.search(text or '')
    if not m or not m.group(4) or ZoneInfo is None or not 1 <= int(m.group(1)) <= 12:
        return None
    try:
        tz = ZoneInfo(m.group(4).strip())
    except Exception:
        return None
    now = now or time.time()
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == 'pm' else 0)
    minute = int(m.group(2) or 0)
    if minute > 59:
        return None
    t = datetime.fromtimestamp(now, tz).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if t.timestamp() <= now:
        t += timedelta(days=1)
    ts = t.timestamp()
    return ts if ts - now <= 5.5 * 3600 else None


def _tail(text, n=LIMIT_TAIL):
    return [ln for ln in (text or '').splitlines() if ln.strip()][-n:]


def provider_limit(code, out, err):
    """The matched provider limit notice (clipped), or ''. Exit 0: only when the reply is short and has
    no report lines (an agent discussing HTTP 429 is not a limit). Nonzero: only the last lines."""
    if code == 0:
        text = (out or '').strip()
        if REPORT_RE.search(text) or len(text) > LIMIT_REPLY_MAX:
            return ''
        lines = _tail(text, 20) + _tail(err)
    else:
        lines = _tail(err) + _tail(out)
    return clip(' | '.join(ln.strip() for ln in lines if PROVIDER_LIMIT_RE.search(ln)), 300)


VERIFY_HEAD_RE = re.compile(r'\s*(pass(?:ed)?|ok|fail(?:ed|ure|s)?|unclear|unknown|not run|skipped|partial)\b\W*(.*)$',
                            re.I | re.S)
VERIFY_NEG_RE = re.compile(r"\b(?:fail\w*|errors?|not (?:run|pass\w*|verified|tested)|did ?n[o'’]t|could ?n[o'’]t|"
                           r"unable|skipp\w*|unclear|unknown|partial\w*|broken|todo|denied|not (?:permitted|allowed)|"
                           r"permission (?:denied|required)|cannot|can[o'’]?t|no tests? (?:were |was )?(?:run|ran)|"
                           r"nothing (?:was )?(?:run|tested)|untested)(?!\w)|(?<![\w/.])n/a(?![\w/]|\.\w)", re.I)
VERIFY_ZERO_RE = re.compile(r'\b(?:0|no|zero) (?:fail\w*|errors?)\b', re.I)


def checkable_unclear(value):
    """Independent validation may cover missing evidence, never a reported partial edit or failure. That
    includes a `pass` that adds that something was not run: the user's check decides."""
    m = VERIFY_HEAD_RE.match((value or '').strip())
    if not m:
        return False
    head = m.group(1).lower()
    if head.startswith('fail') or head == 'partial':      # a reported failure stays one, whatever else it says
        return False
    denied = re.search(r"\b(denied|not permitted|not allowed)\b", m.group(2), re.I)
    if not denied and m.group(1).lower() not in ('unclear', 'unknown', 'not run', 'skipped', 'pass', 'passed', 'ok'):
        return False
    return not re.search(r"\b(fail\w*|partial\w*|incomplete|interrupted|broken|errors?|unfinished|todo)\b",
                         VERIFY_ZERO_RE.sub('', m.group(2)), re.I)


def verify_outcome(value):
    """Structured `VERIFIED:` outcome -> pass | fail | unclear | missing. Only a value that starts with
    pass/passed/ok and reports no failure counts as pass (legacy free text like "tests pass" is unclear)."""
    v = (value or '').strip()
    if not v:
        return 'missing'
    m = VERIFY_HEAD_RE.match(v)
    if not m:
        return 'unclear'
    head = m.group(1).lower()
    if head.startswith('fail'):
        return 'fail'
    if head in ('pass', 'passed', 'ok'):
        return 'unclear' if VERIFY_NEG_RE.search(VERIFY_ZERO_RE.sub('', m.group(2))) else 'pass'
    return 'unclear'


SKIP_PERMISSIONS_ENV = 'CROSSTALK_CLAUDE_SKIP_PERMISSIONS'


def claude_skip_permissions(env=None, project=None):
    """Only the owner-only trust file enables bypass, for exactly that project, and never inside a run
    started by crosstalk. The environment can only narrow: CROSSTALK_CLAUDE_SKIP_PERMISSIONS=0 turns it off
    for one invocation; any other value (including "1") enables nothing by itself."""
    env = os.environ if env is None else env
    if env.get(DEPTH_ENV) or env.get(SKIP_PERMISSIONS_ENV) == '0' or project is None:
        return False
    from .permissions import trusted_project
    return trusted_project(project)


def child_env():
    """Environment for agents and the user's check: nested-run marker set, the opt-in never passed on."""
    env = dict(os.environ, **{DEPTH_ENV: '1'})
    env.pop(SKIP_PERMISSIONS_ENV, None)
    return env


def parse_check(cmd, timeout=None):
    """The user-selected check from `--check "argv string"`: shlex-split, later run without a shell."""
    try:
        argv = shlex.split(cmd or '')
    except ValueError as e:
        raise Refused(f'--check: cannot parse the command ({e})')
    if not argv:
        raise Refused('--check: empty command')
    try:
        t = CHECK_TIMEOUT if timeout is None else float(timeout)
    except (TypeError, ValueError):
        raise Refused('--check-timeout: not a number')
    if not 0 < t <= CHECK_TIMEOUT_MAX:          # also rejects nan and inf
        raise Refused(f'--check-timeout: must be more than 0 and at most {CHECK_TIMEOUT_MAX:g} seconds')
    return dict(argv=argv, timeout=t, source='user --check', set_at=time.time())


def check_text(chk):
    return f'{" ".join(shlex.quote(a) for a in chk["argv"])} (timeout {chk["timeout"]:g}s)'


def kill_group(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        p.wait(timeout=5)
    except Exception:
        pass


def run_check(chk, project, on_start=None):
    """Run the user's check in the project: argv, no shell, no stdin, output discarded (never logged),
    finite timeout (its whole process group is killed). -> dict(status=pass|fail|timeout|missing|error,
    exit, secs)."""
    t0 = time.time()
    env = child_env()
    try:
        p = procs.spawn(chk['argv'], cwd=str(project), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, env=env, shell=False)   # registered: a stop kills it too
    except procs.Stopped:
        return dict(status='error', exit=None, secs=0.0, err='stopped')
    except FileNotFoundError:
        return dict(status='missing', exit=None, secs=0.0)
    except OSError as e:
        return dict(status='error', exit=None, secs=0.0, err=type(e).__name__)
    if on_start:
        on_start(p)
    try:
        try:
            code = p.wait(timeout=chk['timeout'])
        except subprocess.TimeoutExpired:
            kill_group(p)
            return dict(status='timeout', exit=None, secs=round(time.time() - t0, 1))
        except BaseException:
            kill_group(p)
            raise
        return dict(status='pass' if code == 0 else 'fail', exit=code, secs=round(time.time() - t0, 1))
    finally:
        kill_group(p)                     # a check that exited can still have left a writer in its group
        procs.release(p)


def verification_text(v):
    """Agent-reported only vs independent (Crosstalk ran the user's check)."""
    rep = v.get('reported') or 'missing'
    c = v.get('check')
    if not c:
        return f'agent-reported only: {rep}'
    code = f', exit {c["exit"]}' if c.get('exit') is not None else ''
    moved = '; project files changed during the check (origin unknown)' if c.get('files_changed') else ''
    return f'independent check {c["status"]}{code}, {c.get("secs", 0):g}s; agent reported {rep}{moved}'


def mark_exhausted(agent, reset):
    """Tell usage about a confirmed 5-hour quota failure (implemented by usage; optional here)."""
    fn = getattr(usage, 'mark_exhausted', None)
    if fn:
        try:
            fn(agent, reset)
        except Exception:
            pass


# ---------- checkpoint ----------

def state_root():
    p = os.environ.get('CROSSTALK_STATE_DIR')
    if p:
        return Path(p).expanduser()
    base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
    return Path(base) / 'crosstalk'


def run_dir(project):
    project = Path(project).resolve()
    slug = re.sub(r'[^A-Za-z0-9_.-]', '-', project.name)[:40] or 'root'
    d = state_root().resolve() / 'runs' / f'{slug}-{hashlib.sha256(str(project).encode()).hexdigest()[:12]}'
    if d == project or project in d.parents:
        raise Refused(f'checkpoint dir {d} would be inside the project; set CROSSTALK_STATE_DIR elsewhere')
    return d


def _private_dir(d):
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    for p in (d, d.parent):          # the run dir and runs/ are ours: owner-only
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass


def load_state(project):
    try:
        return json.loads((run_dir(project) / 'state.json').read_text())
    except (OSError, ValueError):
        return None


LAST_SAVED = {}      # state.json path -> (sha256, time) of the last checkpoint this process wrote


def save_state(st):
    d = run_dir(st['project'])
    _private_dir(d)
    st['updated_at'] = time.time()
    st['decisions'] = st['decisions'][-DECISIONS_KEPT:]
    raw = json.dumps(st, indent=1).encode()
    fd, tmp = tempfile.mkstemp(prefix='.state.', suffix='.tmp', dir=str(d))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, d / 'state.json')
        LAST_SAVED[str(d / 'state.json')] = (hashlib.sha256(raw).hexdigest(), time.time())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Lock:
    """One coordinated run per project: a kernel lock (locks.FileLock) on a file that stays on disk, so a
    crashed run never blocks the project and a reused pid never looks like a holder."""

    def __init__(self, project):
        self.path = run_dir(project) / 'lock'
        self.lock = locks.FileLock(self.path)

    def __enter__(self):
        _private_dir(self.path.parent)
        try:
            self.lock.acquire()
        except locks.Busy as e:
            raise Refused(f'another crosstalk run (pid {e.pid or "unknown"}) holds this project; wait for it or '
                          'stop it')
        return self

    def __exit__(self, *exc):
        self.lock.release()


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def file_state(project):
    """{relpath: (size, mtime_ns)} for project files (one walk); None if too large to tell."""
    seen = {}
    for root, dirs, files in os.walk(project):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for f in sorted(files):
            p = os.path.join(root, f)
            try:
                s = os.lstat(p)
            except OSError:
                continue
            seen[os.path.relpath(p, project)] = (s.st_size, s.st_mtime_ns)
            if len(seen) > FP_MAX_FILES:
                return None
    return seen


def fingerprint(project, state=None):
    """Hash of (path, size, mtime) for project files; None if too large to tell."""
    state = file_state(project) if state is None else state
    if state is None:
        return None
    h = hashlib.sha256()
    for rel in sorted(state):
        h.update(f'{rel}\0{state[rel][0]}\0{state[rel][1]}\n'.encode())
    return h.hexdigest()


def files_changed(before, after):
    """True when the project changed between two file_state() results (unknown counts as changed)."""
    return before is None or after is None or before != after


def touched(before, after, old=None):
    """Bounded evidence of which paths changed (added, removed or modified), merged into `old`.
    Paths only: never content, never who changed them. {'paths': [...], 'more': n, 'unknown': bool}."""
    t = dict(paths=list((old or {}).get('paths') or []), more=int((old or {}).get('more') or 0),
             unknown=bool((old or {}).get('unknown')))
    if before is None or after is None:
        t['unknown'] = True                        # too many files to tell which changed
        return t
    diff = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
    for p in diff:
        p = clip(p, TOUCH_PATH_LEN)
        if p in t['paths']:
            continue
        if len(t['paths']) < TOUCH_MAX:
            t['paths'].append(p)
        else:
            t['more'] += 1
    return t


def touched_text(t):
    if not t:
        return ''
    shown = ', '.join(t.get('paths') or []) or '(none listed)'
    more = f' +{t["more"]} more' if t.get('more') else ''
    unk = '; some changes unlisted (project too large to compare)' if t.get('unknown') else ''
    return f'{shown}{more}{unk} (origin unknown)'


# ---------- usage health ----------

def binary(agent, which=shutil.which):
    return which(os.environ.get(f'CROSSTALK_{agent.upper()}_BIN') or agent)


def health(agent, snap, now, blocks, which=shutil.which):
    """{'agent','path','status','left','note'}; status by % left (min of 5h and weekly):
    ok (> WARN) | low (<= WARN) | critical (<= PROTECT) | exhausted (<= 0) | unknown | missing.
    Only readings younger than FRESH count; older ones are unknown, never low or healthy. A used-up
    window (0% left, or a confirmed limit error) stays out until its reset, stale or not; a confirmed
    limit with no known reset stays out as 'reset unknown'."""
    h = dict(agent=agent, path=binary(agent, which), status='unknown', left=None, note='')
    if not h['path']:
        return dict(h, status='missing', note='CLI not found on PATH')
    until = blocks.get(agent)
    if until is not None and (until == 0 or until > now):
        return dict(h, status='exhausted', left=0.0,
                    note='quota failure this run' + (f', until {hhmm(until)}' if until else ''))
    parts, lefts = [], []
    for key, label in ((agent, '5h'), (f'{agent}_wk', 'wk')):
        e = snap.get(key)
        reset = (e or {}).get('resets_at')
        if not e or e.get('pct') is None:
            parts.append(f'{label} n/a')
        elif e.get('exhausted'):
            if reset is not None and reset <= now:
                parts.append(f'{label} n/a (limit reset)')
                continue
            lefts.append(0.0)
            parts.append(f'{label} LIMIT HIT (confirmed), ' + (f'resets {hhmm(reset)}' if reset else 'reset unknown'))
        elif reset is not None and reset <= now:
            parts.append(f'{label} n/a (window reset)')
        elif now - (e.get('seen_at') or 0) > FRESH:
            if 100.0 - e['pct'] <= EXHAUSTED and reset:
                lefts.append(0.0)
                parts.append(f'{label} used up (stale reading), resets {hhmm(reset)}')
            else:
                parts.append(f'{label} stale')
        else:
            left = max(0.0, 100.0 - e['pct'])
            lefts.append(left)
            parts.append(f'{label} {left:.0f}% left, resets {hhmm(reset)}')
    h['note'] = ' · '.join(parts)
    if lefts:
        h['left'] = min(lefts)
        h['status'] = ('exhausted' if h['left'] <= EXHAUSTED else 'critical' if h['left'] <= PROTECT
                       else 'low' if h['left'] <= WARN else 'ok')
    return h


def usable(h):
    """Healthy: may lead, review and accept a transfer (> WARN, or unknown)."""
    return h['status'] in ('ok', 'unknown')


def unprotected(h):
    """Above the lead's protected floor (> PROTECT, or unknown)."""
    return h['status'] in ('ok', 'unknown', 'low')


def workable(h):
    """May execute as the secondary: anything left at all (> 0%, or unknown)."""
    return h['status'] in ('ok', 'unknown', 'low', 'critical')


def spare(h):
    """The lead may take on execution: healthy and keeping its RESERVE (or capacity unknown)."""
    return usable(h) and (h['left'] is None or h['left'] >= RESERVE)


def headroom(h):
    """Known capacity worth handing a low lead role to."""
    return h['status'] == 'ok' and h['left'] is not None and h['left'] >= HEADROOM


def lead_may_execute(h, size):
    return spare(h) or (size == 'small' and unprotected(h))


def pct(h):
    return f'{h["left"]:.0f}% left' if h['left'] is not None else 'capacity unknown'


def retire(H, st, now=None):
    """A lead that handed over for capacity is 'retired' for this run: never used as executor, reviewer,
    fallback or lead again until it is KNOWN healthy (> WARN, fresh data) or its recorded reset has
    passed. Missing or stale data keeps it retired (unknown is not recovery). The current lead is never
    retired. Returns H with status 'retired' for such agents (usable/unprotected/workable are all False)."""
    now = time.time() if now is None else now
    for a, r in ((st or {}).get('retired') or {}).items():
        if a not in H or a == (st or {}).get('lead') or not isinstance(r, dict):
            continue
        h, reset = H[a], r.get('reset')
        if h['status'] in ('ok', 'missing', 'exhausted') or (reset and now >= reset):
            continue
        H[a] = dict(h, status='retired', note=f'{h["note"]} · former lead kept in reserve until '
                                              + (f'{hhmm(reset)} reset' if reset else 'known healthy'))
    return H


def choose_lead(pref, H, current=None):
    """(agent|None, reason). The current lead, else an explicit --lead, is kept while it is
    healthy and down to WARN (no casual promotion, no ping-pong). At <= WARN it hands over only to a
    CLI with known HEADROOM; at <= PROTECT (or exhausted/missing) it is protected and hands over to any
    healthy CLI, else nobody leads (pause). Auto with no current lead ranks healthy CLIs by capacity."""
    keep = current or (pref if pref in AGENTS else None)
    if keep:
        h, o = H[keep], other(keep)
        role = f'{keep} stays lead' if current else f'{keep} leads (preferred)'
        if usable(h):
            return keep, (f'{keep} stays lead ({h["status"]})' if current
                          else f'{keep} leads (preferred, {h["status"]})')
        if h['status'] == 'low':
            if headroom(H[o]):
                return o, f'{o} leads: {keep} is low ({pct(h)}, <= {WARN:g}%) and {o} has headroom ({pct(H[o])})'
            return keep, f'{role} with low capacity ({pct(h)}); {o} has no known headroom ({H[o]["status"]})'
        if usable(H[o]):
            return o, f'{o} leads: {keep} is {h["status"]} ({h["note"]}); its remaining capacity is protected'
        return None, (f'no healthy CLI to lead: {keep} {h["status"]} ({h["note"]}), protected at <= {PROTECT:g}%; '
                      f'{o} {H[o]["status"]} ({H[o]["note"]})')
    # auto, no current lead: rank healthy CLIs by known capacity; known beats unknown; ties -> default
    cands = sorted((a for a in AGENTS if usable(H[a])), reverse=True,
                   key=lambda a: (H[a]['left'] is not None, H[a]['left'] or 0, a == DEFAULT_LEAD))
    if cands:
        a = cands[0]
        vs = ''
        if len(cands) > 1:
            b = cands[1]
            vs = f' vs {b} ' + (f'{H[b]["left"]:.0f}%' if H[b]['left'] is not None else 'unknown')
        return a, f'{a} leads (auto: most usable capacity, {pct(H[a])}{vs}; {H[a]["status"]})'
    lows = [a for a in AGENTS if H[a]['status'] == 'low']
    if lows:
        a = max(lows, key=lambda x: (H[x]['left'] or 0, x == DEFAULT_LEAD))
        return a, f'{a} leads with low capacity ({pct(H[a])}); no healthier CLI'
    return None, 'no usable CLI: ' + '; '.join(f'{a} {H[a]["status"]} ({H[a]["note"]})' for a in AGENTS)


def secondary_first(L, O):
    """The healthy secondary has more KNOWN capacity than the lead: even small work goes to it, so the
    lead is not spent first on trivial choices. Unknown on either side never counts (no guessing)."""
    return (O['status'] == 'ok' and L['left'] is not None and O['left'] is not None
            and L['left'] < O['left'])


def choose_executor(size, lead, H, direct):
    """(agent|None, reason, delegated). The lead conserves: it executes small steps only while it
    keeps its RESERVE and has at least as much known capacity as a healthy secondary; the secondary
    takes substantial work (and small work the lead declines) while it has anything left. The lead
    executes when the secondary cannot, within lead_may_execute. --direct opts out of all delegation."""
    o = other(lead)
    L, O = H[lead], H[o]
    if direct:
        if unprotected(L):
            return lead, f'direct mode: {lead} does it', False
        return None, (f'direct mode: {lead} is {L["status"]} ({L["note"]}), protected at <= {PROTECT:g}%; '
                      'no delegation in direct mode'), False
    if size == 'small' and spare(L) and secondary_first(L, O):
        return o, (f'small step: healthy {o} has more capacity ({pct(O)}) than lead {lead} ({pct(L)}); '
                   f'{o} executes, {lead} is kept for planning and reviews'), True
    if size == 'small' and spare(L):
        return lead, f'small step: {lead} does it', False
    if workable(O):
        if size == 'small':
            why = f'small step: {lead} conserves ({pct(L)}, reserve {RESERVE:g}%); {o} executes'
        else:
            why = f'substantial: delegated to {o} ({O["status"]}, {pct(O)})'
        if O['status'] in ('low', 'critical'):
            why += ' · secondary used until depleted'
        return o, why, True
    if lead_may_execute(L, size):
        return lead, f'{size}: {o} is {O["status"]}, {lead} executes directly ({pct(L)})', False
    return None, (f'no CLI can execute: {o} {O["status"]}; lead {lead} {L["status"]} ({pct(L)}) keeps its '
                  f'reserve for planning and reviews'), False


# ---------- return to the preferred lead ----------

def new_return(pref, no_return=False):
    """Return intent for a new run: on only for an explicit --lead codex|claude without --no-return."""
    on = pref in AGENTS and not no_return
    return dict(enabled=on, preferred=pref if pref in AGENTS else None,
                off=None if on else ('--no-return' if pref in AGENTS else '--lead auto keeps the current lead (sticky)'),
                pending=False, window=None, reset_at=None, noted_at=None, since=None, gate=None, stopped=None,
                probed=None, probes=0, returns=0, attempts=0, last=None, waiting='')


def limit_info(agent, h, snap, blocks, now):
    """(window, reset_at|None) for an agent that lost capacity: which window is limiting ('5h', 'weekly',
    both, a quota failure in this run, or the CLI is unavailable) and when all of them have reset.
    reset_at is None when any limiting window has no known reset (unknown is never a reset)."""
    if not h.get('path'):
        return 'CLI unavailable', None
    parts, resets = [], []
    b = (blocks or {}).get(agent)
    if b is not None and (b == 0 or b > now):
        parts.append('quota failure')
        resets.append(b or None)
    for key, label in ((agent, '5h'), (f'{agent}_wk', 'weekly')):
        e = (snap or {}).get(key)
        if not e or e.get('pct') is None:
            continue
        r = e.get('resets_at')
        if r is not None and r <= now:
            continue
        if e.get('exhausted') or 100.0 - e['pct'] <= WARN:
            parts.append(label)
            resets.append(r)
    if not parts:
        return 'unknown window', None
    return ' + '.join(parts), (None if any(r is None for r in resets) else max(resets))


def windows_left(agent, snap, now):
    """{'5h': % left | None, 'weekly': % left | None}; None = missing, stale or already reset (unknown)."""
    W = {}
    for key, label in ((agent, '5h'), (f'{agent}_wk', 'weekly')):
        e = (snap or {}).get(key)
        r = (e or {}).get('resets_at')
        if (not e or e.get('pct') is None or (r is not None and r <= now)
                or now - (e.get('seen_at') or 0) > FRESH):
            W[label] = None
        else:
            W[label] = 0.0 if e.get('exhausted') else max(0.0, 100.0 - e['pct'])
    return W


def return_decision(ret, lead, H, snap, now):
    """(action, why): 'return' (fresh headroom in both windows), 'probe' (known reset passed, usage data
    missing or stale: one read-only ACK probe), 'wait' or 'off'. Pure: no call, no state change."""
    if not ret or not ret.get('enabled'):
        return 'off', f'automatic return off ({(ret or {}).get("off") or "not set for this run"})'
    pref = ret['preferred']
    if lead == pref:
        return 'off', f'{pref} (preferred) leads'
    if ret.get('stopped'):
        return 'off', f'automatic return stopped: {ret["stopped"]}'
    if (ret.get('returns') or 0) >= MAX_RETURNS:
        return 'off', f'return limit reached ({MAX_RETURNS} per run); {lead} stays lead'
    if ret.get('gate') and now < ret['gate']:
        return 'wait', f'after a failed return, next attempt only after {hhmm(ret["gate"])}'
    h = H[pref]
    if not h['path']:
        return 'wait', f'{pref} CLI not found'
    if not usable(h):
        return 'wait', f'{pref} is {h["status"]} ({h["note"]})'
    W = windows_left(pref, snap, now)
    low = [f'{k} {v:.0f}% left' for k, v in W.items() if v is not None and v < HEADROOM]
    if low:
        return 'wait', f'{pref} is below the {HEADROOM:g}% headroom ({", ".join(low)})'
    if all(v is not None for v in W.values()):
        if (ret.get('last') or {}).get('result') == 'pending':     # crash mid-call: never resent
            return 'off', ('a previous return attempt was interrupted before its result was saved; '
                           'not retried automatically (inspect, then pick a lead)')
        return 'return', (f'{pref} has fresh capacity in both windows '
                          f'(5h {W["5h"]:.0f}%, weekly {W["weekly"]:.0f}% left)')
    unknown = ' and '.join(k for k, v in W.items() if v is None)
    reset = ret.get('reset_at')
    if not reset:
        return 'wait', f'{pref} {unknown} usage is missing or stale and its reset is unknown: no probe'
    if now < reset:
        return 'wait', f'{pref} expected back after {hhmm(reset)} ({ret.get("window") or "limit"})'
    if ret.get('probed') == reset:
        return 'wait', f'{pref} was already probed once for the {hhmm(reset)} reset'
    if (ret.get('probes') or 0) >= MAX_PROBES:
        return 'off', f'probe limit reached ({MAX_PROBES} per run)'
    return 'probe', (f'{pref} reset {hhmm(reset)} has passed and its {unknown} usage is missing or stale: '
                     'one read-only ACK probe')


def return_text(ret, lead, now=None):
    """One status line for the return intent."""
    if not ret:
        return 'off (checkpoint predates automatic return)'
    if not ret.get('enabled'):
        return f'off ({ret.get("off") or "disabled"})'
    pref = ret['preferred']
    lim = ''
    if ret.get('window'):
        lim = f' · limiting: {ret["window"]}, expected reset ' + (hhmm(ret['reset_at']) if ret.get('reset_at')
                                                                    else 'unknown')
    last = ret.get('last') or {}
    tail = f' · last attempt ({last.get("basis")}): {last.get("result")}' if last else ''
    if ret.get('stopped'):
        tail += f' · stopped: {ret["stopped"]}'
    elif ret.get('gate'):
        tail += f' · next attempt after {hhmm(ret["gate"])}'
    if lead != pref:
        wait = f' · {ret["waiting"]}' if ret.get('waiting') else ''
        return (f'pending: {pref} (preferred) gets the lead back from {lead} at a safe checkpoint{lim}{wait}'
                f'{tail} · returns {ret.get("returns", 0)}/{MAX_RETURNS}, probes {ret.get("probes", 0)}/{MAX_PROBES}')
    return f'on: {pref} (preferred) leads; returns automatically after a fallback{lim}{tail}'


# ---------- agent adapters ----------

def build_argv(agent, path, role, project, outfile=None, structured=False, skip_permissions=False):
    """skip_permissions applies only to a Claude executor; it replaces --permission-mode (never both)."""
    write = role == 'executor'
    if agent == 'claude':
        mode = (['--dangerously-skip-permissions'] if skip_permissions and write
                else ['--permission-mode', 'acceptEdits' if write else 'plan'])
        return [path, '-p'] + mode + ['--output-format', 'json' if structured else 'text']
    argv = [path, 'exec', '--sandbox', 'workspace-write' if write else 'read-only',
            '-C', str(project), '--color', 'never'] + (['--json'] if structured else [])
    return argv + (['-o', outfile] if outfile else []) + ['-']


# ---------- structured provider output (--structured, M4) ----------
# Only the provider's final answer is ever parsed for SUMMARY/VERIFIED: Claude's `result` field, Codex's
# `-o` last-message file. Intermediate events are never treated as a reply. Raw events are parsed in
# memory and dropped; only a validated session id is kept (in the private checkpoint).

SESSION_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{7,127}')


def session_id(v):
    """A provider session/thread id if it looks like one (bounded, no path or shell characters), else None."""
    return v if isinstance(v, str) and SESSION_ID_RE.fullmatch(v) else None


def parse_claude_json(out):
    """`claude -p --output-format json` stdout -> (reply, session_id|None, is_error, problem). problem is ''
    when the output is one well-formed result object; otherwise reply is None (fail safe)."""
    try:
        d = json.loads((out or '').strip())
    except ValueError:
        return None, None, False, 'malformed JSON from claude'
    if not isinstance(d, dict) or d.get('type') != 'result':
        return None, None, False, 'claude JSON is not a result object'
    res = d.get('result', '')
    if not isinstance(res, str) or not isinstance(d.get('is_error', False), bool):
        return None, None, False, 'claude result has unexpected types'
    sid = session_id(d.get('session_id'))
    return res, sid, d.get('is_error', False), '' if sid else 'claude result has no valid session_id'


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**12 else None


def measured_input(agent, raw):
    """Input tokens the provider reported for one whole call in its JSON output -> dict(tokens, source), else
    None (unknown). A call may make many model requests, so this is usage, not the size of the context.
    claude: input_tokens plus the cache creation/read counts of the result object (absent = none reported).
    codex: the sum of input_tokens over turn.completed events (cached input is already inside it).
    Any invalid count or unreadable event makes the total unknown; a partial sum is never recorded."""
    try:
        if agent == 'claude':
            d = json.loads((raw or '').strip())
            u = d.get('usage') if isinstance(d, dict) and d.get('type') == 'result' else None
            if not isinstance(u, dict):
                return None
            counts = [_count(u.get('input_tokens'))] + [
                _count(u[k]) for k in ('cache_creation_input_tokens', 'cache_read_input_tokens') if k in u]
            source = 'claude json usage'
        else:
            events = [json.loads(ln) for ln in (raw or '').splitlines() if ln.strip()]
            turns = [e.get('usage') for e in events if isinstance(e, dict) and e.get('type') == 'turn.completed']
            counts = [_count(u.get('input_tokens')) if isinstance(u, dict) else None for u in turns]
            source = 'codex json usage'
    except ValueError:
        return None
    return dict(tokens=sum(counts), source=source) if counts and None not in counts else None


def parse_codex_events(out):
    """`codex exec --json` JSONL stdout -> (thread_id|None, error messages, problem, turn_failed). Unknown
    event types are ignored; malformed lines or conflicting thread ids are reported and never yield an id.
    turn_failed: a `turn.failed` event was seen, so the turn did not succeed whatever the exit code or
    the -o file say (a plain `error` event alone may be a retried transient and is only reported)."""
    tid, errs, bad, conflict, turn_failed = None, [], 0, False, False
    for ln in (out or '').splitlines():
        if not ln.strip():
            continue
        try:
            e = json.loads(ln)
        except ValueError:
            bad += 1
            continue
        if not isinstance(e, dict):
            bad += 1
            continue
        t = e.get('type')
        if t == 'thread.started':
            sid = session_id(e.get('thread_id'))
            if sid is None:
                bad += 1
            elif tid is None:
                tid = sid
            elif sid != tid:
                conflict = True
        elif t in ('error', 'turn.failed'):
            turn_failed = turn_failed or t == 'turn.failed'
            src = e if t == 'error' else e.get('error')
            msg = src.get('message') if isinstance(src, dict) else None
            if isinstance(msg, str):
                errs.append(clip(msg, 300))
    if conflict:
        return None, errs, 'codex events name more than one thread id', turn_failed
    problem = '' if tid else 'codex events have no valid thread.started'
    if bad:
        problem = '; '.join(p for p in (problem, f'{bad} malformed codex event line(s)') if p)
    return tid, errs, problem, turn_failed


RULES = ('Rules: you were started by `crosstalk run`. Do not start other agents or delegate '
         '(no claude, codex or crosstalk commands). Stay inside the project directory. '
         'Do not change global settings, credentials or network configuration. '
         'If something is unsafe or ambiguous, stop and say so on a line `BLOCKED: <reason>`.')

ROLE_TEXT = {
    'planner': ('read-only. Do not modify files. Split the goal into at most {n} steps. Reply with one JSON '
                'object: {{"steps":[{{"title":"...","size":"small|substantial","kind":"read|write",'
                '"deps":[<ids>],"instructions":"..."}}]}}. Step ids are 1, 2, ... in list order. '
                '"small" = a quick, low-risk change; "substantial" = real implementation work. '
                '"read" = read-only research that changes no files; "write" = changes files. '
                '"deps" lists the earlier step ids whose results this step needs ([] = independent); '
                'independent steps may run at the same time. '
                'Keep each "instructions" under ' + str(INSTRUCTIONS_MAX) + ' characters.'),
    'researcher': ('read-only. Do not modify files. Research exactly the current step and answer it. '
                   'End with lines `SUMMARY: <your answer>` and `NEXT: ...`.'),
    'executor': ('you implement exactly the current step, then verify it (run the relevant tests). '
                 'End with lines `SUMMARY: ...`, `VERIFIED: pass|fail|unclear - <what you ran and the result>` '
                 'and `NEXT: ...`. Write `pass` only if every check you ran succeeded. Put caveats and '
                 'descriptions of error-handling tests above these lines, but never hide a real failure.'),
    'reviewer': ('read-only. Do not modify files. Review the current step as implemented in the working tree '
                 'against its instructions and the executor report. End with `VERDICT: pass` or '
                 '`VERDICT: fail` and a line `NOTES: ...`.'),
    'transfer': ('read-only. The lead role for this run is being transferred to you. If you accept, reply with '
                 'the exact line `ACK: lead` on its own line (nothing else on that line), then one short sentence '
                 'on a separate line. If you do not accept, do not write an ACK line; reply `BLOCKED: <reason>`. '
                 'Do not start any work yet.'),
}


# Bounded handoff (M8). Every coordinated call is a fresh CLI process and no provider session is resumed, so
# the prompt is the only context carried between steps. Its variable part (user note, answer, review notes or
# handoff evidence, dependency reports, plan) stays within HANDOFF_MAX characters, trim notice included.
HANDOFF_FLOOR = 3000            # the newest answer is fixed text and never trimmed; earlier answers and a long
                                # `--note` share this budget and are trimmed with a notice, never silently
HANDOFF_MIN_ITEM = 200          # an item that would be cut shorter than this is left out instead


def _handoff_max(default=12000):
    try:
        return max(HANDOFF_FLOOR, int(os.environ.get('CROSSTALK_HANDOFF_CHARS') or default))
    except ValueError:
        return default


HANDOFF_MAX = _handoff_max()


def _size(lines):
    return sum(len(x) + 1 for x in lines)       # + 1: the newline


def _fit(items, room):
    """Fit items into `room` characters, keeping their order: short items stay whole and the long ones share
    the rest evenly. If that share is under HANDOFF_MIN_ITEM, the last long item is left out and the rest
    is shared again. -> (lines, trimmed, omitted)"""
    keep = list(items)
    while keep:
        left, cap = room, None
        for n, size in enumerate(sorted(len(x) + 1 for x in keep)):
            share = left // (len(keep) - n)
            if size > share:
                cap = share
                break
            left -= size
        if cap is None:
            return keep, 0, len(items) - len(keep)
        if cap >= HANDOFF_MIN_ITEM:
            cut = [x if len(x) + 1 <= cap else x[:cap - 3] + ' …' for x in keep]
            return cut, sum(len(x) + 1 > cap for x in keep), len(items) - len(keep)
        del keep[max(i for i, x in enumerate(keep) if len(x) + 1 > cap)]
    return [], 0, len(items)


def _trim_notice(trimmed, omitted):
    return (f'Note: this handoff was kept within {HANDOFF_MAX} characters: {trimmed} item(s) shortened, '
            f'{omitted} left out. Inspect the project for details you need instead of guessing.')


def prompt_meta(role, st, step=None, extra=''):
    """-> (prompt text, dict(prompt_chars, handoff_chars, budget, trimmed, omitted)).
    Fixed, never trimmed and not counted: role, rules, goal, current step, instructions, check line, and the
    newest answer (the current decision, at most ANSWER_MAX characters plus its question).
    Counted against HANDOFF_MAX, claimed in this order: earlier step answers and earlier answers to the
    planner (newest first, so the oldest is the first left out), user note, extra (review notes or handoff
    evidence), dependency reports, plan. The section order in the prompt does not depend on it."""
    head = [f'[crosstalk run] ROLE: {role}', f'Project: {st["project"]}', f'Goal: {st["goal"]}',
            f'Your role: {ROLE_TEXT[role].format(n=MAX_STEPS)}', RULES]
    current, check, latest_qa, latest_answer = [], [], [], []
    qa = [f'  Q: {clip(a.get("question") or "(not recorded)", 400)}\n  A: {a["answer"]}'
          for a in st.get('answers') or [] if a.get('answer')]
    if qa:
        latest_qa, qa = qa[-1:], qa[:-1]
    part = dict(answer=[], qa=qa[::-1], note=[f'User note: {st["note"]}'] if st.get('note') else [],
                extra=extra.split('\n') if extra else [], deps=[], plan=[])
    label = dict(deps=['Results of the steps this one depends on:'], plan=['Plan so far:'])
    # A worker only needs its instructions and dependency reports. Lead handoffs retain the plan.
    if step:
        current = [f'Current step: {step["title"]} ({step["size"]})', f'Instructions: {step["instructions"]}']
        byid = {s.get('id'): s for s in st['steps']}
        part['deps'] = [f'  [step {d["id"]}: {d["title"]}] {d.get("result") or d.get("summary") or "(no report)"}'
                        for d in (byid[i] for i in step.get('deps', []) if i in byid)]
        pairs = step.get('answers') or ([dict(question='', answer=step['answer'])] if step.get('answer') else [])
        lines = [f'Answer to your earlier BLOCKED question'
                 + (f' ({clip(a["question"], 300)})' if a.get('question') else '') + f': {a["answer"]}'
                 for a in pairs if a.get('answer')]
        if lines:
            latest_answer, part['answer'] = lines[-1:], lines[:-1][::-1]
        if role == 'executor' and st.get('check'):
            check = [f'After your reply, crosstalk runs the check the user selected: {check_text(st["check"])}. '
                     'The step completes only if it passes.']
    else:
        for i, s in enumerate(st['steps'], 1):
            done = f' - {s["summary"]}' if s.get('summary') else ''
            part['plan'].append(f'  {s.get("id", i)}. [{s["state"]}] ({s.get("kind", "write")}) '
                                f'{s["title"]}{clip(done, 300)}')
    full = {k: (label.get(k, []) if v else []) + v for k, v in part.items()}
    used, trimmed, omitted, notice = sum(map(_size, full.values())), 0, 0, []
    if used > HANDOFF_MAX:
        total = sum(map(len, part.values()))
        used = len(_trim_notice(total, total)) + 1          # reserved first, at its longest
        for k, v in part.items():
            lab = label.get(k, [])
            got, t, o = _fit(v, max(0, HANDOFF_MAX - used - _size(lab)))
            full[k] = (lab if got else []) + got
            used, trimmed, omitted = used + _size(full[k]), trimmed + t, omitted + o
        notice = [_trim_notice(trimmed, omitted)]
        used = sum(map(_size, full.values())) + _size(notice)
    answers = full['answer'][::-1] + latest_answer                     # shown oldest first
    earlier = full['qa'][::-1] + latest_qa
    qa_text = (["The user's answers to earlier questions, oldest first:"] + earlier) if earlier else []
    text = '\n'.join(head + full['plan'] + full['note'] + qa_text + current + full['deps'] + answers
                     + check + full['extra'] + notice) + '\n'
    return text, dict(prompt_chars=len(text), handoff_chars=used, budget=HANDOFF_MAX, trimmed=trimmed,
                      omitted=omitted)


def prompt(role, st, step=None, extra=''):
    return prompt_meta(role, st, step, extra)[0]


def call(agent, path, role, text, project, rdir, timeout=None, structured=False, skip_permissions=False):
    """Run one agent turn. -> dict(ok, code, out, quota, timeout, session, structured).
    structured: provider JSON output; `session` is {'id': ...} only for a validated id, `structured` names
    any problem with the events ('' when clean). Malformed Claude JSON fails the call (no reply)."""
    outfile = None
    if agent == 'codex':
        fd, outfile = tempfile.mkstemp(prefix='.codex-last.', suffix='.txt', dir=str(rdir))
        os.close(fd)
    try:
        env = child_env()
        argv = build_argv(agent, path, role, project, outfile, structured,
                          skip_permissions=skip_permissions and agent == 'claude' and role == 'executor')
        try:                               # its own process group: a timeout or Ctrl-C stops all of it
            p = procs.run(argv, input=text, cwd=str(project), env=env,
                          timeout=TIMEOUT if timeout is None else timeout)
            code, out, err, timeout = p.returncode, p.stdout, p.stderr, False
            partial = getattr(p, 'output_cut', False) or getattr(p, 'output_incomplete', False)
        except subprocess.TimeoutExpired as e:
            code, out, err, timeout, partial = -1, e.stdout or '', e.stderr or '', True, True
            out = out.decode(errors='replace') if isinstance(out, bytes) else out
            err = err.decode(errors='replace') if isinstance(err, bytes) else err
        except (OSError, procs.Stopped) as e:
            code, out, err, timeout, partial = -1, '', str(e), False, False
        raw, last = out, ''
        if outfile:
            try:
                last = Path(outfile).read_text(encoding='utf-8', errors='replace')
                out = last if last.strip() else out
            except OSError:
                pass
    finally:
        if outfile:
            try:
                os.unlink(outfile)
            except OSError:
                pass
    sid, problem, failed = None, '', False
    if structured and agent == 'codex':
        sid, errs, problem, turn_failed = parse_codex_events(raw)
        out = last if last.strip() else ''     # events are never a reply: only the -o final message counts
        if errs:
            err = '\n'.join([err] + errs) if err else '\n'.join(errs)
        if turn_failed:                        # exit 0 and an -o file never make a failed turn pass
            failed = True
            if not errs:
                err = '\n'.join(x for x in (err, 'codex reported turn.failed') if x)
        elif partial:                          # events were cut or not all read: a turn.failed may be missing
            failed = True
            err = '\n'.join(x for x in (err, 'codex events incomplete (output cut or left open); not trusted') if x)
    elif structured and agent == 'claude':
        reply, sid, is_error, problem = parse_claude_json(raw)
        if reply is None:                      # fail safe: no trusted reply (a plain-text limit notice still counts)
            out, failed = '', True
            if not provider_limit(code, raw, err):
                err = '\n'.join(x for x in (err, f'structured output unusable: {problem}') if x)
            else:
                err = '\n'.join(x for x in (err, raw) if x)
        else:
            out = reply
            if is_error:
                failed = True
                err = '\n'.join(x for x in (err, reply) if x)
    if partial and not timeout and not failed and not (agent == 'codex' and last.strip()):
        failed = True                          # the reply came from output that was cut or not all read
        err = '\n'.join(x for x in (err, 'reply incomplete (output cut or left open); not trusted') if x)
    limit = '' if timeout else provider_limit(code, out, err)
    return dict(ok=code == 0 and bool(out.strip()) and not limit and not failed, code=code, out=out,
                err=clip(err, 300), quota=bool(limit), limit=limit, timeout=timeout, failed=failed,
                session=dict(id=sid) if sid else None, structured=problem if structured else '',
                measured=measured_input(agent, raw) if structured else None)


def new_step(i, title, size='substantial', instructions='', kind='write', deps=None):
    return dict(id=i, title=clip(title, 120), size='small' if size == 'small' else 'substantial',
                kind=kind, deps=list(deps if deps is not None else ([i - 1] if i > 1 else [])),
                instructions=str(instructions or title).strip(), state='pending', owner=None, summary='',
                verified='', result='', attempts=0, fallbacks=0, reworks=0, wait='', force=None,
                verification=None)


def check_deps(i, raw):
    """Validated dependency list for step i (ids of earlier steps), or raise ValueError."""
    if not isinstance(raw, list):
        raise ValueError(f'step {i}: deps must be a list of earlier step ids')
    deps = []
    for d in raw:
        if isinstance(d, bool) or not isinstance(d, int):
            raise ValueError(f'step {i}: dependency {d!r} is not a step id')
        if not 1 <= d < i:
            raise ValueError(f'step {i}: dependency {d} is not an earlier step')
        if d not in deps:
            deps.append(d)
    return deps


def parse_plan(text):
    """-> (steps, None) or (None, reason). Steps without "deps" depend on the previous step
    (serial, legacy). Dependencies may only point backwards, so the plan is always a DAG."""
    cands = re.findall(r'```(?:json)?\s*(\{.*?\})\s*```', text or '', re.S)
    i, j = (text or '').find('{'), (text or '').rfind('}')
    if i >= 0 and j > i:
        cands.append(text[i:j + 1])
    err = None
    for c in cands:
        try:
            d = json.loads(c)
        except ValueError:
            continue
        steps = d.get('steps') if isinstance(d, dict) else None
        if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
            continue
        out = []
        try:
            for n, s in enumerate(steps, 1):
                if not isinstance(s, dict) or not str(s.get('title', '')).strip():
                    raise ValueError(f'step {n} has no title')
                if len(str(s.get('instructions') or '').strip()) > INSTRUCTIONS_MAX:
                    raise ValueError(f'step {n}: instructions are too long; the limit is {INSTRUCTIONS_MAX} characters')
                kind = str(s.get('kind', 'write')).lower()
                if kind not in ('read', 'write'):
                    raise ValueError(f'step {n}: kind must be read or write')
                raw = s.get('deps', s.get('depends_on'))
                deps = check_deps(n, raw) if raw is not None else None
                out.append(new_step(n, s['title'], str(s.get('size', 'substantial')).lower(),
                                    s.get('instructions') or '', kind, deps))
        except ValueError as e:
            err = str(e)
            continue
        return out, None
    return None, err or 'no JSON plan found'


def normalize(st):
    """Fill in id/kind/deps for checkpoints written before dependencies existed (serial)."""
    for i, s in enumerate(st['steps'], 1):
        for k, v in new_step(i, s.get('title', '?')).items():
            s.setdefault(k, v)


def call_text(c):
    """One status line for a per-call size record."""
    cut = f', {c.get("trimmed")} shortened, {c.get("omitted")} left out' if c.get('trimmed') or c.get('omitted') else ''
    tok = c.get('input_tokens')
    return (f'{"step " + str(c["step"]) + " " if c.get("step") is not None else ""}{c.get("kind")} {c.get("agent")}: '
            f'prompt {c.get("prompt_chars")} chars, handoff {c.get("handoff_chars")}/{c.get("budget")}{cut}, '
            + ('input tokens unknown' if tok is None else f'{tok} input tokens for the call ({c.get("token_source")})'))


def handoff_lines(st, step=None):
    """Compact handoff evidence from the checkpoint (no new scans): completed steps, files changed
    (origin unknown), checks, unresolved questions, last pause and next action. With `step`, only that
    step's files and checks (for a resumed attempt)."""
    steps = st.get('steps') or []
    mine = [step] if step else steps
    lines = []
    done = [f'{s.get("id")}' for s in steps if s.get('state') == 'done']
    if done and not step:
        lines.append(f'completed steps (do not redo): {", ".join(done)}')
    for s in mine:
        if s.get('stopped') and s.get('state') != 'done':
            lines.append(f'step {s.get("id")} last attempt stopped: {s["stopped"]}')
        if s.get('touched'):
            lines.append(f'step {s.get("id")} files changed so far: {touched_text(s["touched"])}')
        if s.get('verification'):
            lines.append(f'step {s.get("id")} checks: {verification_text(s["verification"])}')
    if not step:
        for s in steps:
            if s.get('state') == 'blocked' and s.get('blocked'):
                lines.append(f'step {s.get("id")} unresolved question: {clip(s["blocked"], 200)}')
    lp = st.get('last_pause') or {}
    if lp.get('reason'):
        lines.append(f'previous pause: {clip(lp["reason"], 240)}' + (f'; next was: {clip(lp["next"], 160)}'
                                                                     if lp.get('next') else ''))
    return lines


# ---------- the coordinator ----------

class Coordinator:
    def __init__(self, project, out=None, snap_fn=None, which=shutil.which, wake_fn=None):
        self.project = Path(project).resolve()
        self.rdir = run_dir(self.project)
        self.out = out or (lambda s: print(strip_controls(s), flush=True))
        self.snap_fn = snap_fn or (lambda: usage.snapshot(time.time()))
        self.which = which
        self.wake_fn = wake_fn          # (project, at|None) -> exit code; default: wake.arm in the background

    # --- usage ---
    def snapshot(self):
        try:
            return self.snap_fn() or {}
        except Exception:
            return {}

    def healths(self, st=None, snap=None):
        now = time.time()
        snap = self.snapshot() if snap is None else snap
        blocks = (st or {}).get('blocks', {})
        H = {a: health(a, snap, now, blocks, self.which) for a in AGENTS}
        return retire(H, st, now)

    def show_health(self, H):
        for a in AGENTS:
            h = H[a]
            self.out(f'  {a:6} {h["status"]:9} {h["note"]}{WARN_TEXT.get(h["status"], "")}')

    def warn_capacity(self, st, H):
        """Decision-log warnings at <= WARN and <= PROTECT, once per agent and level per run."""
        seen = st.setdefault('warned', {})
        for a in AGENTS:
            lvl = H[a]['status']
            if lvl in ('low', 'critical', 'exhausted') and seen.get(a) != lvl:
                seen[a] = lvl
                role = 'lead' if a == st.get('lead') else 'secondary'
                what = {'low': f'is low (<= {WARN:g}%)',
                        'critical': f'is at <= {PROTECT:g}%' + (': protected, no further lead calls' if role == 'lead'
                                                                 else ': used until depleted'),
                        'exhausted': 'has no capacity left'}[lvl]
                self.decide(st, f'warning: {a} ({role}) {what} ({H[a]["note"]})')

    def decide(self, st, msg):
        msg = strip_controls(msg)              # agent text inside a decision never reaches a terminal raw
        st['decisions'].append(f'{datetime.now().strftime("%H:%M")} {msg}')
        self.out(f'• {msg}')

    def save(self, st):
        save_state(st)

    def record_call(self, st, kind, agent, role, meta, step=None):
        """Append the size record of the call about to start (sizes only, never prompt text) and log any trim.
        The caller saves the checkpoint before the call."""
        rec = dict(step=step['id'] if step else None, kind=kind, agent=agent, role=role, at=round(time.time()),
                   **meta, input_tokens=None, token_source=None)
        st['calls'] = ((st.get('calls') or []) + [rec])[-CALLS_KEPT:]
        if meta['trimmed'] or meta['omitted']:
            self.decide(st, f'{self.label(st, step) if step else kind}: handoff to {agent} kept within '
                            f'{meta["budget"]} characters ({meta["trimmed"]} shortened, {meta["omitted"]} left out)')
        return rec

    @staticmethod
    def record_tokens(rec, r):
        """Add the input tokens the provider reported for this call; otherwise they stay unknown (None)."""
        m = r.get('measured')
        if m:
            rec.update(input_tokens=m['tokens'], token_source=m['source'])

    def record_session(self, st, holder, kind, agent, r):
        """--structured: keep the validated provider session id of this call on its step (or the run, for
        planning) for follow-up; never raw events. A problem with the events is logged, never fatal here."""
        if not st.get('structured') or not isinstance(r, dict):
            return
        ses = r.get('session') or {}
        sid = session_id(ses.get('id'))
        if sid:
            holder.setdefault('sessions', {})[kind] = dict(agent=agent, id=sid, at=round(time.time()))
        elif (holder.get('sessions') or {}).pop(kind, None) is not None:
            # a retry without a valid id: the earlier id belongs to a superseded attempt; never offer it
            self.decide(st, f'{"step " + str(holder["id"]) if holder is not st else "planning"}: cleared the '
                            f'earlier {kind} session id (this attempt has no valid id)')
            if not holder['sessions']:
                holder.pop('sessions')
        where = f'step {holder["id"]}' if holder is not st else 'planning'
        if r.get('structured'):
            self.decide(st, f'{where}: {agent} structured output: {clip(r["structured"], 160)}'
                            + ('' if sid else '; no session id recorded'))

    def pause(self, st, reason, nxt, kind=None):
        st['status'], st['pause_reason'], st['next'] = 'paused', clip(reason, 400), nxt
        st['pause_kind'] = kind or pause_kind(nxt)   # structured: the wake decides by this, not by the text
        self.decide(st, f'paused: {clip(reason, 200)}')
        raise Paused(reason)

    def block(self, st, agent, r=None):
        """Quota failure: block the agent for this run; a confirmed 5-hour limit is reported to usage."""
        text = f'{r.get("limit", "")}\n{r.get("out", "")}\n{r.get("err", "")}' if r else ''
        m = CLAUDE_EPOCH_RE.search(text)          # "Claude AI usage limit reached|<epoch>"
        if m and time.time() < int(m.group(1)) <= time.time() + 8 * 86400:
            st['blocks'][agent] = int(m.group(1))
            return
        if FIVE_H_RE.search(text):
            reset = quota_reset(text)
            mark_exhausted(agent, reset)
            if reset:
                st['blocks'][agent] = reset
                return
        snap = {}
        try:
            snap = self.snap_fn() or {}
        except Exception:
            pass
        resets = [e['resets_at'] for e in (snap.get(agent), snap.get(f'{agent}_wk'))
                  if e and e.get('pct') is not None and (e.get('resets_at') or 0) > time.time()
                  and 100 - e['pct'] <= WARN]
        st['blocks'][agent] = min(resets) if resets else 0   # 0: blocked for the rest of this run

    def agent_call(self, st, agent, role, kind, extra='', timeout=None):
        h = self.healths(st)[agent]
        if not h['path']:
            return dict(ok=False, code=-1, out='', err=f'{agent} CLI not found', quota=False, timeout=False)
        text, meta = prompt_meta(role, st, extra=extra)
        rec = self.record_call(st, kind, agent, role, meta)
        st['owner'] = agent
        self.save(st)
        r = call(agent, h['path'], role, text, self.project, self.rdir, timeout=timeout,
                 structured=bool(st.get('structured')))
        self.record_tokens(rec, r)
        return r

    # --- return to the preferred lead ---
    def track(self, st, H=None, snap=None):
        """Persist the return intent: which window limits the preferred CLI and its expected reset
        (recorded whenever it is low/critical/out/missing, also when both CLIs are down and the run
        pauses), and whether a return is pending (someone else leads)."""
        ret = st.get('return')
        if not ret or not ret.get('enabled'):
            return
        snap = self.snapshot() if snap is None else snap
        H = H or self.healths(st, snap)
        pref, now, changed = ret['preferred'], time.time(), False
        h = H[pref]
        if h['status'] in ('low', 'critical', 'exhausted', 'missing', 'retired'):
            window, reset = limit_info(pref, h, snap, st.get('blocks', {}), now)
            if (window, reset) != (ret.get('window'), ret.get('reset_at')):
                ret.update(window=window, reset_at=reset, noted_at=now)
                changed = True
        pending = st.get('lead') != pref
        if pending and not ret.get('pending'):
            ret.update(pending=True, since=now, waiting='')
            self.decide(st, f'return: {pref} is preferred; {st["lead"]} leads meanwhile ('
                            f'{ret.get("window") or "capacity"} limiting, expected reset '
                            f'{hhmm(ret["reset_at"]) if ret.get("reset_at") else "unknown"}); '
                            f'{pref} gets the lead back at a safe checkpoint once it has capacity (--no-return: off)')
            changed = True
        elif not pending and ret.get('pending'):
            ret.update(pending=False, waiting='')
            changed = True
        if changed:
            self.save(st)

    def maybe_return(self, st, H, snap):
        """At a safe checkpoint (nothing in flight, no partial or unverified work, more work to do) give
        the lead back to the preferred CLI. Requires an exact `ACK: lead` (read-only, bounded). On any
        failure the current, healthy lead stays and the failure is saved; nothing is retried blindly."""
        ret = st.get('return')
        if not ret or not ret.get('enabled') or st['lead'] == ret.get('preferred'):
            return
        if getattr(self, 'inflight', None) or getattr(self, 'halt', None):
            return
        steps = st['steps']
        done = {s.get('id') for s in steps if s['state'] == 'done'}
        ready = [s for s in steps if s['state'] in WORK_STATES and all(d in done for d in s.get('deps') or [])]
        if steps and (any(s['state'] in UNSAFE_STATES for s in steps) or not ready):
            return                       # unsafe checkpoint or no runnable work: never a return for nothing
        now = time.time()
        action, why = return_decision(ret, st['lead'], H, snap, now)
        if action not in ('return', 'probe'):
            ret['waiting'] = clip(why, 200)
            return
        pref, cur = ret['preferred'], st['lead']
        probe = action == 'probe'
        ret['attempts'] = (ret.get('attempts') or 0) + 1
        ret.update(waiting='', last=dict(at=now, basis='probe after reset' if probe else 'fresh usage',
                                         result='pending', why=clip(why, 200)))
        if probe:
            ret['probed'] = ret.get('reset_at')
            ret['probes'] = (ret.get('probes') or 0) + 1
        self.decide(st, f'return: {why}; asking {pref} to take the lead back from {cur} (read-only, exact ACK)')
        self.save(st)            # persisted first: a crash, resume or wake never repeats this attempt
        reason = f'returning the lead to the preferred {pref} ({why})'
        extra = '\n'.join([f'Reason: {reason}.'] + [f'Handoff: {ln}' for ln in handoff_lines(st)])
        r = self.agent_call(st, pref, 'transfer', 'return', extra, timeout=PROBE_TIMEOUT)
        st['owner'] = None
        if r['ok'] and ack_lead(r['out']):
            st['lead'] = pref
            (st.get('retired') or {}).pop(pref, None)
            ret['returns'] = (ret.get('returns') or 0) + 1
            ret.update(pending=False, gate=None)
            ret['last']['result'] = 'acknowledged'
            st.setdefault('warned', {}).pop(pref, None)
            self.decide(st, f'lead returned {cur} -> {pref} (preferred; {clip(why, 120)}); acknowledged; '
                            f'{cur} keeps its remaining capacity as secondary')
            self.save(st)
            return
        what = self.failure(pref, 'return ACK', r) if not r['ok'] else f'{pref} replied without an exact `ACK: lead`'
        if r['quota']:
            self.block(st, pref, r)
            until = st['blocks'].get(pref)
            window, reset = limit_info(pref, dict(path=True), self.snapshot(), st['blocks'], time.time())
            ret.update(window=window, reset_at=reset, noted_at=time.time())
            if until and until > time.time():
                ret['gate'] = until
                after = f'next attempt only after {hhmm(until)}'
            else:
                ret['stopped'] = f'{pref} hit a provider limit with an unknown reset during the return'
                after = 'automatic return stopped for this run'
        else:
            ret['stopped'] = clip(what, 200)
            after = 'automatic return stopped for this run'
        ret['last']['result'] = clip(f'failed: {what}', 240)
        self.decide(st, f'return failed: {clip(what, 160)}; {cur} stays lead; {after}')
        self.save(st)

    # --- entry points ---
    def start(self, goal, lead='auto', dry=False, direct=False, fresh=False, parallel=True,
              wake=False, wake_at=None, check=None, check_timeout=None, no_return=False, structured=False,
              no_wake=False, note=None, run_token=None):
        """wake: arm a bounded local wake after a capacity pause (the CLI turns it on by default for
        coordinated runs; --no-wake turns it off). The Python API keeps wake=False unless asked."""
        guard()
        whole(goal, GOAL_MAX, 'goal')
        whole(note, NOTE_MAX, 'note')
        self.note = (note or '').strip() or None
        self.run_token = str(run_token)[:64] if run_token else None      # the caller's id for this exact run
        self.check = parse_check(check, check_timeout) if check is not None else None
        self.no_return = bool(no_return)
        self.no_wake = bool(no_wake)
        wake = bool(wake) and not self.no_wake
        self.structured = bool(structured)
        old = self.expected_old = load_state(self.project)    # checked again under the project lock
        if old and old.get('status') != 'done' and not fresh:
            raise Refused(f'an unfinished run exists ({old.get("status")}: {clip(old.get("goal"), 80)}). '
                          'Use `crosstalk status`, `crosstalk resume`, or start over with --fresh.')
        target = self.wake_target(wake_at) if wake_at else None
        H = self.healths()
        self.out(f'crosstalk run · project {self.project}')
        self.show_health(H)
        chosen, why = choose_lead(lead, H)
        parallel = bool(parallel and not direct)
        if dry:
            return self.dry_run(goal, lead, chosen, why, H, direct, parallel, wake, wake_at, target)
        if wake_at:      # scheduled: write a planning checkpoint, start no agent now
            st = self.checkpoint_only(goal, lead, chosen, why, H, direct, parallel, old and fresh, scheduled=True,
                                      reason=f'scheduled start at {hhmm(target)} (--wake-at {wake_at}); '
                                             'no agent started now',
                                      nxt=f'the wake timer starts it at {hhmm(target)}; or `crosstalk resume`')
            return 0 if self.arm_wake(st, at=wake_at) else 2
        if chosen is None:
            if not wake:
                raise Refused(why)
            # both without capacity: keep the goal as a planning checkpoint; no agent call until reset
            st = self.checkpoint_only(goal, lead, chosen, why, H, direct, parallel, old and fresh,
                                      reason=why, nxt=capacity_pause_args(H)[0], kind=capacity_kind(H))
            self.arm_wake(st)
            return 2
        with Lock(self.project):
            self.same_checkpoint(old, 'nothing started')
            if old and fresh:
                self.archive()
            st = self.new_state(goal, lead, chosen, direct, parallel, wake)
            self.decide(st, why + (' · direct mode: no delegation, serial' if direct else
                                   '' if st['parallel'] else ' · parallel disabled'))
            self.warn_capacity(st, H)
            self.track(st, H)            # initial fallback: persist the return intent before any call
            self.save(st)
            rc = self.loop(st, cont=False)
        return self.after_pause(st, rc)

    def new_state(self, goal, pref, lead, direct, parallel, wake=False):
        return dict(version=2, project=str(self.project), goal=goal, preferred=pref, direct=direct,
                    parallel=parallel, lead=lead or (pref if pref in AGENTS else DEFAULT_LEAD), owner=None,
                    running={}, status='planning', pause_reason='', next='plan the goal', steps=[], decisions=[],
                    transfers=0, blocks={}, created_at=time.time(), wake=bool(wake), wake_armed=False,
                    check=getattr(self, 'check', None), structured=getattr(self, 'structured', False),
                    **({'note': self.note} if getattr(self, 'note', None) else {}),
                    **({'run_token': self.run_token} if getattr(self, 'run_token', None) else {}),
                    **{'return': new_return(pref, getattr(self, 'no_return', False))})

    def same_checkpoint(self, expected, what):
        """Called with the project lock held: refuse when the checkpoint is no longer `expected` (None: none)."""
        now = load_state(self.project)
        dump = lambda x: json.dumps(x, sort_keys=True) if x is not None else None
        if dump(now) != dump(expected):
            raise Refused(f'the checkpoint changed while waiting for the project lock (another resume or run wrote '
                          f'it); {what}: check `crosstalk status`')

    def archive(self):
        os.replace(self.rdir / 'state.json', self.rdir / f'state.{int(time.time())}.json')

    def checkpoint_only(self, goal, pref, lead, why, H, direct, parallel, archive, reason, nxt, scheduled=False,
                        kind=None):
        """A paused planning checkpoint for the goal; no agent is called. The lead is provisional and
        is chosen again (without a transfer) when planning really starts."""
        with Lock(self.project):
            if hasattr(self, 'expected_old'):
                self.same_checkpoint(self.expected_old, 'nothing saved')
            if archive:
                self.archive()
            st = self.new_state(goal, pref, lead, direct, parallel, wake=not getattr(self, 'no_wake', False))
            st.update(provisional_lead=True, scheduled=bool(scheduled))
            self.decide(st, why)
            self.warn_capacity(st, H)
            self.track(st, H)            # both down: the preferred CLI's limiting window and reset are kept
            st.update(status='paused', pause_reason=clip(reason, 400), next=nxt, pause_kind=kind or pause_kind(nxt))
            self.decide(st, f'paused before planning: {clip(reason, 200)}')
            self.save(st)
        self.out(f'checkpoint saved (no agent called). Next: {nxt}')
        return st

    def wake_target(self, at):
        from . import wake as wk
        try:
            t = wk.parse_at(at, time.time())
        except wk.Refused as e:
            raise Refused(str(e).replace('--at', '--wake-at'))
        if t - time.time() > wk.MAX_AHEAD:
            raise Refused(f'--wake-at {at}: more than 8 days away')
        return t

    def after_pause(self, st, rc):
        """Wake (default for `crosstalk run`, off with --no-wake): after a pause for capacity with a known
        reset, arm one bounded local wake. Other pauses (BLOCKED, partial or unverified edits, errors) are
        refused by wake's own checkpoint checks."""
        if rc == 2 and st.get('wake') and st.get('status') == 'paused':
            self.arm_wake(st)
        return rc

    def arm_wake(self, st, at=None):
        """Arm a local wake timer for this run (at most MAX_WAKES per run, one at a time). True when armed.
        Eligibility (capacity pause, no BLOCKED/interrupted/unverified/changed checkpoint) and the reset
        time are wake's checks; an unknown reset is never guessed."""
        from . import wake as wk
        if os.environ.get(wk.WAKE_ENV):
            self.out('wake: this run was resumed by a wake job; that job re-arms itself once more if this '
                     'pause is for capacity with a known later reset (bounded)')
            return False
        p = wk.paths(self.project)
        job = wk.read_json(p['job']) or {}
        pid = locks.holder(p['lock'])
        if job.get('status') in wk.ACTIVE and pid is not None:        # one timer per project, never two
            self.out(f'wake: already armed for this project (pid {pid}); not arming a second timer. It refuses '
                     'at fire time if this checkpoint changed; see `crosstalk wake status`')
            return False
        if (st.get('wakes') or 0) >= MAX_WAKES:
            self.out(f'wake: limit reached ({MAX_WAKES} per run); use `crosstalk wake` to arm again')
            return False
        try:
            wk.check_checkpoint(self.project)      # BLOCKED, interrupted, done...: never armed
        except wk.Refused as e:
            self.out(f'wake: not armed: {e}')
            return False
        try:
            with Lock(self.project):   # never save over a checkpoint another resume changed meanwhile
                self.same_checkpoint(st, 'no wake armed')
                st['wake_armed'] = True
                st['wakes'] = (st.get('wakes') or 0) + 1
                self.decide(st, 'wake: arming one local wake timer' + (f' for {at}' if at else
                                                                       ' for the capacity reset')
                            + f' ({st["wakes"]}/{MAX_WAKES} this run)')
                self.save(st)          # saved before arming: the wake hashes this exact checkpoint
                try:
                    sha = hashlib.sha256((self.rdir / 'state.json').read_bytes()).hexdigest()   # under the lock
                except OSError as e:
                    st['wake_armed'] = False
                    st['wakes'] -= 1
                    self.decide(st, f'wake not armed: the checkpoint could not be read back ({e.strerror})')
                    self.save(st)
                    raise Refused(f'the checkpoint could not be read back ({e.strerror})')
        except (Refused, OSError) as e:
            self.out(f'wake: not armed: {e}')
            return False
        fn = self.wake_fn or (lambda project, at: wk.arm(project, at=at, background=True, out=self.out,
                                                         auto=True, expect_sha=sha))
        try:
            rc = fn(self.project, at)
            err = None if rc == 0 else f'exit {rc}'
        except (wk.Refused, Refused) as e:
            err = str(e)
        if err:
            try:
                with Lock(self.project):
                    self.same_checkpoint(st, 'the failed wake was not recorded')
                    st['wake_armed'] = False
                    st['wakes'] -= 1
                    self.decide(st, f'wake not armed: {clip(err, 200)}')
                    self.save(st)
            except Refused as e:
                self.out(f'wake: not armed ({clip(err, 200)}); {e}')
            self.out('  arm it yourself later with `crosstalk wake --at HH:MM` (or wait and `crosstalk resume`)')
            return False
        return True

    def resume(self, dry=False, cont=False, answer=None, check=None, check_timeout=None, expect_run=None,
               expect_sha=None):
        """expect_run: the created_at of the run the caller means (the ready queue passes it). Checked again
        under the project lock, so a checkpoint replaced meanwhile is never resumed in its place."""
        guard()
        whole(answer, ANSWER_MAX, 'answer')
        chk = parse_check(check, check_timeout) if check is not None else None
        def exact():                                      # a wake: exactly the checkpoint it was armed for
            try:
                raw = (self.rdir / 'state.json').read_bytes()
            except OSError:
                raw = b''
            if hashlib.sha256(raw).hexdigest() != expect_sha:
                raise Refused('the checkpoint changed since the wake checked it; nothing resumed')
        if expect_sha is not None:
            exact()
        st = load_state(self.project)
        if expect_sha is not None:
            exact()                   # before and after the load: what was loaded is that checkpoint
        if not st:
            raise Refused('no run checkpoint for this project; start one with `crosstalk run "goal"`')
        as_loaded = json.dumps(st, sort_keys=True)        # compared again under the project lock
        if chk and not dry:
            st['check'] = chk
            self.decide(st, f'check set by you for remaining write steps: {check_text(chk)}')
        if st['status'] == 'done':
            self.out('run already finished: ' + clip(st['goal'], 120))
            return 0
        st['blocks'] = {a: u for a, u in st.get('blocks', {}).items() if u and u > time.time()}
        H = self.healths(st)
        self.out(f'crosstalk resume · {clip(st["goal"], 100)}')
        self.show_health(H)
        nxt = next((s for s in st['steps'] if s['state'] != 'done'), None)
        if dry:
            self.out(f'dry run: would continue as {st["lead"]} lead; next: {st.get("next") or "plan"}')
            self.out(f'  return: {return_text(st.get("return"), st["lead"])}')
            ret = st.get('return')
            if ret and ret.get('enabled') and st['lead'] != ret.get('preferred'):
                snap = self.snapshot()
                action, why = return_decision(ret, st['lead'], H, snap, time.time())
                self.out('  at the next safe checkpoint: ' + {
                    'return': f'would ask {ret["preferred"]} for `ACK: lead` (read-only) to take the lead back: {why}',
                    'probe': f'would send one bounded read-only ACK probe to {ret["preferred"]}: {why}'}.get(
                        action, f'no return yet: {why}'))
            if nxt and nxt['state'] in ('interrupted', 'running') and not cont:
                self.out('  step was interrupted mid-write: resume needs --continue-interrupted after you inspect it')
            chk = chk or st.get('check')
            if nxt and nxt['state'] in ('unverified', 'check', 'checking'):
                self.out(f'  step {nxt["id"]} is not verified: ' + (f'would re-run only your check: {check_text(chk)}'
                         if chk else 'needs --check "..." or --continue-interrupted'))
            return 0
        if expect_run is not None and st.get('created_at') != expect_run:
            raise Refused('the checkpoint is not the run you expected (it was replaced); nothing resumed')
        with Lock(self.project):
            now_st = load_state(self.project)
            if not now_st or json.dumps(now_st, sort_keys=True) != as_loaded:
                raise Refused('the checkpoint changed while waiting for the project lock (another resume or run '
                              'wrote it); nothing resumed: check `crosstalk status` and resume again')
            if st.get('pause_reason'):         # handoff evidence for the incoming agent
                st['last_pause'] = dict(reason=clip(st['pause_reason'], 400), next=clip(st.get('next'), 200))
            st['status'] = 'running' if st['steps'] else 'planning'
            st['pause_reason'], st['pause_kind'] = '', None
            st['scheduled'] = False
            self.decide(st, 'resumed; completed steps are kept' + (' · answer supplied' if answer else ''))
            rc = self.loop(st, cont=cont, answer=answer)
        return self.after_pause(st, rc)

    def dry_run(self, goal, pref, lead, why, H, direct, parallel=True, wake=False, wake_at=None, target=None):
        self.out(f'dry run: no agent is started and no checkpoint is written. Goal: {clip(goal, 120)}')
        self.out(f'• {why}')
        chk = getattr(self, 'check', None)
        self.out(f'• after each write, would run your check (not now): {check_text(chk)}' if chk else
                 '• no --check: write steps rely on the agent-reported VERIFIED outcome')
        self.out('• ' + self.return_plan(pref, lead, H))
        if wake_at:
            self.out(f'• --wake-at {wake_at}: would save a planning checkpoint and arm one background wake for '
                     f'{hhmm(target)}; no agent starts now. Then, once: crosstalk resume (never --continue-interrupted)')
            return 0
        if lead is None:
            if not wake:
                return 1
            from . import wake as wk
            try:
                snap = self.snap_fn() or {}
            except Exception:
                snap = {}
            now = time.time()
            R = wk.readiness(snap, {}, now, FRESH)
            for a in AGENTS:
                self.out(f'  {R[a][1]}')
            known = [r[0] for r in R.values() if r[0] is not None and r[0] > now]
            self.out('• wake: would save a planning checkpoint (no agent call) and arm one background wake '
                     + (f'for about {hhmm(min(known) + wk.GRACE)}' if known else
                        'only with a known reset (unknown is not a reset; use --wake-at HH:MM)'))
            return 0
        if wake:
            self.out(f'• wake: after a pause for capacity, arms a background wake for the known reset '
                     f'(up to {MAX_WAKES} per run; --no-wake: off)')
        o = other(lead)
        so = getattr(self, 'structured', False)
        if so:
            self.out('• --structured: provider JSON output; only the final answer is parsed; validated session '
                     'ids are kept in the private checkpoint; raw events are not stored')
        self.out(f'• plan + reviews: {lead} (read-only): '
                 f'{" ".join(build_argv(lead, H[lead]["path"], "planner", self.project, structured=so))}')
        for size in ('small', 'substantial'):
            ex, r, _ = choose_executor(size, lead, H, direct)
            argv = ' '.join(build_argv(ex, H[ex]['path'], 'executor', self.project, structured=so, skip_permissions=claude_skip_permissions(project=self.project))) if ex else '-'
            self.out(f'• {size} steps -> {ex or "none"}: {r}; {argv}')
        self.out('• independent steps run in parallel (one call per CLI, one writer at a time)' if parallel
                 else '• serial: one agent call at a time')
        self.out(f'• usage is re-checked before every step; checkpoint would go to {self.rdir}')
        if not usable(H[o]):
            self.out(f'• {o} is {H[o]["status"]}: single-CLI mode')
        return 0

    def return_plan(self, pref, lead, H):
        """Dry-run line: what automatic return would do for this run (nothing is called or written)."""
        ret = new_return(pref, getattr(self, 'no_return', False))
        if not ret['enabled']:
            return f'return: off ({ret["off"]})'
        h = H[pref]
        if lead == pref:
            return (f'return: on · {pref} leads; if it falls back to {other(pref)}, the lead returns to {pref} at a '
                    'safe checkpoint once both its windows are fresh with headroom, or after one read-only ACK '
                    'probe once its known reset has passed (--no-return: off)')
        window, reset = limit_info(pref, h, self.snapshot(), {}, time.time())
        return (f'return: on · {lead or "nobody"} leads now; {pref} (preferred) is {h["status"]}: limiting {window}, '
                f'expected reset {hhmm(reset) if reset else "unknown (no probe on an unknown reset)"}; the lead '
                f'returns to {pref} at a safe checkpoint once it has capacity')

    # --- main loop ---
    #
    # Concurrency model: this (coordinator) thread is the only one that reads or writes `st`
    # and the checkpoint. Worker threads only run one CLI subprocess each and post the result
    # to a queue. At most one call per agent, at most one writing step at a time; with
    # parallel off (or --direct) at most one call overall.

    def stop_all(self):
        """Kill the user's check and every agent group, refuse new starts, and wait (bounded) for workers.
        A second interrupt meanwhile is absorbed: it can never cut this short."""
        with procs.shielded():
            p = getattr(self, 'check_proc', None)
            if p is not None and p.poll() is None:
                kill_group(p)             # never leave the user's check running unattended
            procs.kill_all()              # nor any agent: no writer outlives the run that says it stopped
            for t in list(getattr(self, 'workers', [])):
                try:
                    t.join(procs.JOIN_SECS)    # bounded: their results are discarded
                except RuntimeError:      # never started
                    pass

    def loop(self, st, cont, answer=None):
        procs.reset()                     # a new run in this process may start agents again
        self.inflight, self.results, self.halt = {}, queue.Queue(), None
        self.max_inflight = len(AGENTS) if st.get('parallel') and not st.get('direct') else 1
        self.take_answer(st, answer)     # before planning or any pause, so it is never lost
        try:
            if not st['steps']:
                if st.get('provisional_lead'):            # nobody has led yet: choose now, no transfer
                    H = self.healths(st)
                    new, why = choose_lead(st['preferred'], H)
                    if new is None:                       # still provisional: the next resume chooses again
                        nxt, kind = capacity_pause_args(H, st)
                        self.pause(st, why, nxt, kind=kind)
                    st.pop('provisional_lead', None)
                    st['lead'] = new
                    self.decide(st, why)
                    self.warn_capacity(st, H)
                    self.track(st, H)
                else:
                    self.ensure_lead(st)
                self.plan(st)
            normalize(st)
            self.prepare(st, cont)
            self.run_dag(st)
            st.update(status='done', owner=None, running={}, next='', pause_reason='', pause_kind=None)
            self.decide(st, f'done: {len(st["steps"])} steps completed')
            self.save(st)
            return 0
        except Paused:
            st.update(owner=None, running={})
            self.save(st)
            self.out(f'checkpoint saved. Next: {st["next"]}. Continue with `crosstalk resume`.')
            return 2
        except KeyboardInterrupt:
            self.stop_all()               # before the checkpoint says stopped and the lock is released
            for s in st['steps']:
                if s['state'] == 'running':
                    s['state'] = 'interrupted' if s['kind'] == 'write' else 'pending'
                elif s['state'] == 'reviewing':
                    s['state'] = 'review'
                elif s['state'] == 'checking':
                    s['state'] = 'check'
            st.update(status='paused', owner=None, running={}, pause_reason='interrupted by user',
                      next='inspect the working tree, then `crosstalk resume`', pause_kind='interrupted')
            self.save(st)
            self.out('interrupted; checkpoint saved')
            return 130
        except BaseException:
            self.stop_all()               # any other failure: no agent keeps writing after the lock is released
            raise

    def take_answer(self, st, answer):
        """Save `--answer` on every blocked step, or for every prompt when none is blocked. Answers are kept in
        order with the question they answer, so a second answer never replaces the first."""
        answer = (answer or '').strip()
        if not answer:
            return
        blocked = [s for s in st['steps'] if s['state'] == 'blocked']
        for s in blocked:
            if 'answers' not in s and s.get('answer'):     # a checkpoint from before answers were kept in order
                s['answers'] = [dict(question='', answer=s['answer'])]
            s.setdefault('answers', []).append(dict(question=clip(s.get('blocked') or '', 400), answer=answer))
            again = 'rework' if s.get('run_kind') == 'rework' and s.get('notes') else 'pending'
            s.update(state=again, answer=answer, blocked='')       # a blocked rework keeps its review notes
        if not blocked:
            asked = (st.get('last_pause') or {}).get('reason') or st.get('pause_reason') or ''
            st.setdefault('answers', []).append(dict(question=clip(asked, 400), answer=answer))
        self.save(st)

    def prepare(self, st, cont):
        """Make a loaded checkpoint safe to schedule: nothing is left 'running'."""
        for s in st['steps']:
            label = self.label(st, s)
            if s['state'] in ('running', 'interrupted') and s['kind'] == 'write':
                if not cont:
                    s['state'] = 'interrupted'
                    self.pause(st, f'{label} was interrupted mid-write; it may have left partial changes',
                               'inspect the working tree, then `crosstalk resume --continue-interrupted`')
                again = 'rework' if s.get('run_kind') == 'rework' and s.get('notes') else 'pending'
                s.update(state=again, resume_note=True)     # a rework keeps its review notes
            elif s['state'] in ('running', 'interrupted'):
                s['state'] = 'pending'            # read-only: safe to run again
            elif s['state'] == 'reviewing':
                s['state'] = 'review'
            elif s['state'] in ('check', 'checking', 'unverified'):
                if st.get('check'):
                    s['state'] = 'check'          # re-run only the check; completed edits are not redone
                elif s['state'] != 'unverified':
                    s['state'] = 'unverified'
                if s['state'] == 'unverified':
                    if not cont:
                        self.pause(st, f'{label} is not verified and kept its changes; inspect them',
                                   'resume with --check "<command>" to verify independently, or '
                                   '--continue-interrupted to let the executor finish')
                    s.update(state=s.get('retry') or 'pending', resume_note=True)

    @staticmethod
    def label(st, s):
        return f'step {s["id"]}/{len(st["steps"])} "{s["title"]}"'

    def run_dag(self, st):
        while True:
            if not self.halt:
                if not self.inflight:
                    if all(s['state'] == 'done' for s in st['steps']):
                        return                   # finished: no lead check, transfer or capacity pause
                    self.ensure_lead(st)
                self.dispatch(st)
            self.refresh(st)
            if not self.inflight:
                if self.halt:
                    self.pause(st, *self.halt)
                if all(s['state'] == 'done' for s in st['steps']):
                    return
                blocked = [s for s in st['steps'] if s['state'] == 'blocked']
                if blocked:
                    self.pause(st, 'BLOCKED: ' + '; '.join(f'step {s["id"]}: {s["blocked"]}' for s in blocked),
                               'answer with `crosstalk resume --answer "..."`')
                waits = '; '.join(f'step {s["id"]}: {s["wait"]}' for s in st['steps']
                                  if s['state'] != 'done' and s.get('wait'))
                nxt, kind = capacity_pause_args(self.healths(st), st)
                self.pause(st, f'nothing can run ({waits or "no ready step"})', nxt, kind=kind)
            while True:
                try:
                    job, r = self.results.get(timeout=0.5)
                    break
                except queue.Empty:
                    continue
            del self.inflight[job['agent']]
            pre = self.halt
            if job['kind'] != 'check':
                self.record_tokens(job['record'], r)
                self.record_session(st, job['step'], job['kind'], job['agent'], r)
            self.finish(st, job, r)
            s = job['step']
            if self.halt and self.halt is not pre and s['state'] in ('interrupted', 'unverified'):
                s['stopped'] = clip(self.halt[0], 240)      # handoff: why this attempt stopped

    def refresh(self, st):
        st['running'] = {a: f'step {j["step"]["id"]} {j["kind"]} since {datetime.fromtimestamp(j["t0"]).strftime("%H:%M:%S")}'
                         for a, j in self.inflight.items()}
        st['owner'] = ','.join(sorted(self.inflight)) or None
        parts = [f'{a}: {v}' for a, v in sorted(st['running'].items())]
        parts += [f'step {s["id"]} {s["wait"]}' for s in st['steps'] if s['state'] not in ('done',) and s.get('wait')]
        st['next'] = '; '.join(parts) or st.get('next', '')
        self.save(st)

    def dispatch(self, st):
        """Start every ready job that the limits allow, without waiting for unrelated work."""
        progressed = True
        while progressed and len(self.inflight) < self.max_inflight:
            progressed = False
            H = self.healths(st)
            done = {s['id'] for s in st['steps'] if s['state'] == 'done'}
            writer = next((j for j in self.inflight.values() if j['write']), None)
            order = sorted(st['steps'], key=lambda s: (s['state'] not in ('check', 'review'), s['id']))
            for s in order:
                if s['state'] not in ('pending', 'rework', 'review', 'check'):
                    if s['state'] != 'blocked':
                        s['wait'] = ''
                    continue
                missing = [d for d in s['deps'] if d not in done]
                if missing:
                    s['wait'] = 'waiting on step ' + ', '.join(map(str, missing))
                    continue
                if s['state'] == 'check':
                    if writer:                       # the check never runs while anything writes
                        s['wait'] = f'check waits: step {writer["step"]["id"]} is writing'
                        continue
                    self.launch_check(st, s)
                    progressed = True
                    break
                if s['state'] == 'review':
                    # a step waiting for review was delegated work; if its executor has since become the lead
                    # (a capacity handover), the other CLI reviews it: nobody reviews their own write
                    lead = st['lead']
                    rev = lead if s['owner'] != lead else other(s['owner'])
                    role = 'lead' if rev == lead else 'former lead'
                    if rev in self.inflight:
                        s['wait'] = f'review queued: {role} {rev} is busy'
                        continue
                    if not unprotected(H[rev]):
                        s['wait'] = f'review waits: {role} {rev} is {H[rev]["status"]} (protected)'
                        continue
                    self.launch(st, 'review', s, rev, H, f'{rev} reviews (read-only)'
                                + ('' if rev == lead else f'; {s["owner"]} executed it and now leads'))
                    progressed = True
                    break
                if s['kind'] == 'write' and writer:
                    s['wait'] = f'waiting: step {writer["step"]["id"]} is writing (one writer at a time)'
                    continue
                agent, why = self.pick(st, s, H)
                if agent is None:
                    s['wait'] = why
                    continue
                kind = 'rework' if s['state'] == 'rework' else 'research' if s['kind'] == 'read' else 'execute'
                self.launch(st, kind, s, agent, H, why)
                progressed = True
                break

    def pick(self, st, s, H):
        """(agent|None, reason) for a ready execute/research/rework step."""
        if s['state'] == 'rework':
            cands, why = [s['owner']], f'rework by {s["owner"]}'
        elif s.get('force'):
            cands, why = [s['force']], f'fallback to {s["force"]}'
        else:
            ex, why, _ = choose_executor(s['size'], st['lead'], H, st['direct'])
            if ex is None:
                return None, why
            cands = [ex]
            o = other(ex)
            lead, sec = st['lead'], other(st['lead'])
            # read-only work may use whichever allowed CLI is idle, but a busy secondary never pulls the
            # lead into work while the lead has less known capacity or is below its reserve
            spend_lead = o != lead or (spare(H[lead]) and not secondary_first(H[lead], H[sec]))
            if s['kind'] == 'read' and not st['direct'] and spend_lead and self.can_execute(st, o, s, H):
                cands.append(o)
        for a in cands:
            if a not in self.inflight and self.can_execute(st, a, s, H):
                return a, why if a == cands[0] else f'{cands[0]} is busy; {a} is idle and allowed'
        busy = [a for a in cands if a in self.inflight]
        if busy:
            return None, f'queued: {busy[0]} is busy with step {self.inflight[busy[0]]["step"]["id"]}'
        return None, f'{cands[0]} cannot run now (capacity: {H[cands[0]]["status"]})'

    @staticmethod
    def can_execute(st, a, s, H):
        """Capacity rule for running a step: the lead conserves, the secondary works until depleted."""
        if not H[a]['path']:
            return False
        if st.get('direct'):
            return unprotected(H[a])
        if a == st['lead']:
            return lead_may_execute(H[a], s['size'])
        return workable(H[a])

    def launch(self, st, kind, s, agent, H, why):
        role = {'research': 'researcher', 'execute': 'executor', 'rework': 'executor', 'review': 'reviewer'}[kind]
        label = self.label(st, s)
        if kind == 'review':
            extra = (f'Executor report: {s["summary"]} Verified (as reported): {s["verified"]} · '
                     f'Verification evidence: {verification_text(s.get("verification") or {})}')
        elif kind == 'rework':
            extra = f'Review notes to address: {s.get("notes", "")}'
            if s.get('resume_note'):
                extra += ('\nA previous rework attempt was interrupted and may have left partial changes. '
                          'Inspect the working tree first; address the notes without redoing completed parts.')
        elif s.get('resume_note'):
            extra = '\n'.join(['A previous attempt at this step was interrupted and may have left partial changes. '
                               'Inspect the working tree first and finish the step; do not redo completed parts.']
                              + [f'Handoff: {ln}' for ln in handoff_lines(st, s)])
        else:
            extra = ''
        write = role == 'executor'
        job = dict(kind=kind, step=s, agent=agent, write=write, t0=time.time(),
                   files0=file_state(self.project) if write else None)
        if kind == 'review':
            s['state'] = 'reviewing'
        else:
            # who reviews is fixed when the work is handed out: delegated work (and every rework, which follows a
            # review) needs one, whoever leads by the time it finishes
            need = (kind == 'rework' or agent != st['lead']
                    or bool(s.get('resume_note') and s.get('needs_review')))   # finishing a delegated partial write
            s.update(state='running', owner=agent, attempts=s['attempts'] + 1, run_kind=kind,
                     needs_review=need if role == 'executor' else False)
        s['wait'] = ''
        others = [f'{a} on step {j["step"]["id"]}' for a, j in self.inflight.items()]
        self.decide(st, f'{label}: {kind} -> {agent}: {why}' + (f' (parallel with {", ".join(others)})' if others else ''))
        self.inflight[agent] = job
        text, meta = prompt_meta(role, st, s, extra)
        job['record'] = self.record_call(st, kind, agent, role, meta, s)
        path = H[agent]['path']
        structured = bool(st.get('structured'))
        # trusted Claude write jobs only, and only with this invocation's explicit opt-in
        skip = (agent == 'claude' and role == 'executor' and s.get('kind', 'write') == 'write'
                and claude_skip_permissions(project=self.project))
        if skip:
            self.decide(st, f'{label}: claude runs with --dangerously-skip-permissions '
                            '(trusted project or explicit invocation)')
        self.refresh(st)

        def work():
            try:
                r = call(agent, path, role, text, self.project, self.rdir, structured=structured,
                         skip_permissions=skip)
            except BaseException as e:      # never lose a result: the coordinator waits for it
                r = dict(ok=False, code=-1, out='', err=clip(str(e), 300), quota=False, timeout=False)
            self.results.put((job, r))
        self.start_worker(work)

    def start_worker(self, work):
        t = threading.Thread(target=work, daemon=True)
        self.workers = [w for w in getattr(self, 'workers', []) if w.is_alive()] + [t]
        t.start()

    def launch_check(self, st, s):
        """Run the user's check (never agent text) as the only writer-class job: no write overlaps it."""
        chk = st.get('check')
        if not (isinstance(chk, dict) and chk.get('source') == 'user --check' and isinstance(chk.get('argv'), list)
                and chk['argv'] and all(isinstance(a, str) for a in chk['argv'])):
            s['state'] = 'unverified'
            return self.stop(f'{self.label(st, s)}: the saved check was not set with --check; not run (not verified)',
                             'resume with --check "<command>"')
        chk = dict(chk, timeout=min(float(chk.get('timeout') or CHECK_TIMEOUT), CHECK_TIMEOUT_MAX))
        job = dict(kind='check', step=s, agent='check', write=True, t0=time.time(), files0=file_state(self.project),
                   argv=list(chk['argv']))
        s.update(state='checking', wait='')
        self.decide(st, f'{self.label(st, s)}: running your check: {check_text(chk)}')
        self.inflight['check'] = job
        self.refresh(st)

        def started(p):
            self.check_proc = p

        def work():
            try:
                r = run_check(chk, self.project, on_start=started)
            except BaseException as e:
                r = dict(status='error', exit=None, secs=0.0, err=type(e).__name__)
            self.results.put((job, r))
        self.start_worker(work)

    def complete_write(self, st, s, agent):
        """A verified write: delegated work goes to the lead's review; the lead's own work is done."""
        need = s['needs_review'] if 'needs_review' in s else agent != st['lead']   # older checkpoints: as before
        s['state'] = 'review' if need else 'done'

    def finish_check(self, st, job, r):
        s, label = job['step'], self.label(st, job['step'])
        self.check_proc = None
        after = file_state(self.project)
        moved = files_changed(job['files0'], after)
        if moved:
            s['touched'] = touched(job['files0'], after, s.get('touched'))
        ev = dict(status=r['status'], exit=r.get('exit'), secs=r.get('secs', 0.0), at=time.time(),
                  files_changed=moved, argv=job.get('argv'))       # which command this step passed
        v = dict(s.get('verification') or {}, check=ev)
        v['level'] = 'independent' if r['status'] == 'pass' else 'agent-reported'
        s['verification'] = v
        s.pop('auto_check', None)              # one automatic check per agent reply, never a loop
        if r['status'] == 'pass':
            self.complete_write(st, s, s['owner'])
            return self.decide(st, f'{label}: your check passed ({ev["secs"]:g}s); ' + verification_text(v))
        s['state'] = 'unverified'
        what = {'fail': f'failed (exit {ev["exit"]})', 'timeout': 'timed out',
                'missing': 'could not start (command not found)'}.get(r['status'], f'could not run ({r.get("err", "error")})')
        self.stop(f'{label}: required check {what}; not marked complete, changes kept (verification failed); '
                  'output is not recorded: run the check yourself to see it',
                  'inspect and fix, then `crosstalk resume` (re-runs only the check; completed edits are not redone)')

    def stop(self, reason, nxt, kind=None):
        """Stop dispatching; pause once in-flight calls have finished (their results are kept)."""
        if not self.halt or (self.halt[2] == 'capacity' and kind != 'capacity'):
            self.halt = (reason, nxt, kind)      # a failure that needs a person outranks waiting for capacity

    def finish(self, st, job, r):
        s, agent, kind = job['step'], job['agent'], job['kind']
        label = self.label(st, s)
        if kind == 'review':
            return self.finish_review(st, s, agent, r, label)
        if kind == 'check':
            return self.finish_check(st, job, r)
        changed = False
        if job['write']:
            after = file_state(self.project)
            changed = files_changed(job['files0'], after)
            if changed:
                s['touched'] = touched(job['files0'], after, s.get('touched'))
        retry_state = 'rework' if kind == 'rework' else 'pending'
        # file changes are described neutrally: the agent, you or another tool may have made them
        moved = f'project files changed during {label} (origin unknown)'
        if r['ok']:
            blocked = blocked_tag(r['out'])                    # "BLOCKED: none" is not a block
            summary, verified = tag(r['out'], 'SUMMARY'), tag(r['out'], 'VERIFIED')
            if blocked and changed:
                s['state'] = 'interrupted'
                self.stop(f'{agent} is BLOCKED on {label}: {blocked}; {moved}',
                          'inspect the working tree, then `crosstalk resume --continue-interrupted`')
            elif blocked:
                s.update(state='blocked', blocked=clip(blocked, 300))
                self.decide(st, f'{label}: {agent} is BLOCKED ({clip(blocked, 100)}); independent work continues')
            elif not summary:
                s['state'] = 'interrupted' if changed else retry_state
                need = 'SUMMARY/VERIFIED' if job['write'] else 'SUMMARY'
                self.stop(f'{label}: {agent} reply lacks {need} lines; not marked complete',
                          'check the step, then `crosstalk resume`' + (' --continue-interrupted' if changed else ''))
            elif not job['write']:
                s.update(summary=clip(summary), force=None, resume_note=False, state='done',
                         result=clip(summary, RESULT_LEN))
                self.decide(st, f'{label}: {agent} answered (read-only)')
            else:
                outcome = verify_outcome(verified)
                s.update(summary=clip(summary), verified=clip(verified, 200), force=None,
                         verification=dict(reported=outcome, level='agent-reported', check=None))
                if outcome == 'unclear' and st.get('check') and checkable_unclear(verified):
                    # the agent could not confirm (e.g. its validation commands were denied): the user's
                    # check decides, once, on the current files; the write itself is never replayed
                    s.update(state='check', retry=retry_state, resume_note=False, auto_check='unclear')
                    self.decide(st, f'{label}: {agent} reported VERIFIED unclear ({clip(verified, 80)}); '
                                    'running your check once on the current files (write not repeated)')
                elif outcome != 'pass':
                    s.update(state='unverified' if changed else retry_state, retry=retry_state)
                    said = f'VERIFIED: {clip(verified, 80)}' if verified else 'no VERIFIED line'
                    self.stop(f'{label}: verification {outcome} ({agent} reported {said}); not marked complete'
                              + ('; changes kept' if changed else ''),
                              'inspect and fix, then `crosstalk resume`'
                              + (' with --check "<command>" or --continue-interrupted' if changed else ''))
                elif st.get('check'):
                    s.update(state='check', resume_note=False)
                    self.decide(st, f'{label}: {agent} reports VERIFIED pass; your check runs next')
                else:
                    s['resume_note'] = False
                    self.complete_write(st, s, agent)
                    self.decide(st, f'{label}: {agent} finished · verified (agent-reported only): '
                                    f'{clip(s["verified"], 80)}')
            return
        s['state'] = 'interrupted' if changed else retry_state
        if r['quota']:
            self.block(st, agent, r)
            if changed:
                return self.stop(f'{agent} hit a provider limit during {label}; {moved}; not retrying blindly',
                                 'inspect the working tree, then `crosstalk resume --continue-interrupted`')
            fb, H = other(agent), self.healths(st)
            if kind != 'rework' and s['fallbacks'] < MAX_FALLBACKS and self.can_execute(st, fb, s, H) \
                    and not st['direct']:
                s['fallbacks'] += 1
                s['force'] = fb
                self.decide(st, f'{label}: {agent} hit a quota limit before changing files; falling back to {fb}')
                return
        self.stop(self.failure(agent, label, r) + (f'; {moved}' if changed else ''),
                  'fix the cause, then `crosstalk resume`' + (' --continue-interrupted' if changed else ''),
                  kind='capacity' if r['quota'] and not changed else None)   # a quota stop before any write

    def finish_review(self, st, s, lead, r, label):
        s['state'] = 'review'
        if not r['ok']:
            if r['quota']:
                self.block(st, lead, r)
            return self.stop(self.failure(lead, f'review of {label}', r), 'then `crosstalk resume` to review again',
                             kind='capacity' if r['quota'] else None)
        verdict = tag(r['out'], 'VERDICT').lower()
        notes = clip(tag(r['out'], 'NOTES') or r['out'][-300:], 300)
        if verdict.startswith('pass'):
            s['state'] = 'done'
            return self.decide(st, f'{label}: review passed')
        if not verdict.startswith('fail'):
            return self.stop(f'review of {label} gave no clear verdict', 'read the diff, then `crosstalk resume`')
        if s['reworks'] >= MAX_REWORKS:
            return self.stop(f'review of {label} failed again: {notes}', 'fix by hand or adjust, then resume')
        s['reworks'] += 1
        s.update(state='rework', notes=notes)
        self.decide(st, f'{label}: review failed ({clip(notes, 100)}); one rework by {s["owner"]}')

    def ensure_lead(self, st):
        """Before new work: keep the lead down to WARN; hand over at <= WARN only to known headroom,
        at <= PROTECT to any healthy CLI (with ACK); otherwise pause and protect what is left."""
        snap = self.snapshot()
        H = self.healths(st, snap)
        self.warn_capacity(st, H)
        self.track(st, H, snap)          # kept at WARN/PROTECT too, even when both are down and the run pauses
        cur = st['lead']
        new, why = choose_lead(st['preferred'], H, current=cur)
        if new is None:
            nxt, kind = capacity_pause_args(H, st)
            self.pause(st, why, nxt, kind=kind)
        if new != cur:
            self.transfer(st, new, f'{cur} is {H[cur]["status"]} ({pct(H[cur])})')
            return
        self.maybe_return(st, H, snap)   # a healthy fallback lead hands back only at a safe checkpoint

    def transfer(self, st, new, reason):
        if st['transfers'] >= MAX_TRANSFERS:
            self.pause(st, f'lead transfer limit reached ({MAX_TRANSFERS}); {reason}',
                       'pick a lead and `crosstalk resume`')
        extra = '\n'.join([f'Reason: {reason}.'] + [f'Handoff: {ln}' for ln in handoff_lines(st)])
        r = self.agent_call(st, new, 'transfer', 'transfer', extra)
        if r.get('quota'):                         # recorded like any quota failure (a known reset holds it across resumes)
            self.block(st, new, r)
        if not (r['ok'] and ack_lead(r['out'])):   # exact `ACK: lead`, fail closed
            self.pause(st, f'{new} did not acknowledge the lead transfer ({reason})',
                       'confirm the lead, then `crosstalk resume`')
        st['transfers'] += 1
        old, st['lead'] = st['lead'], new
        retired = st.setdefault('retired', {})
        retired.pop(new, None)
        snap, now = self.snapshot(), time.time()
        h = health(old, snap, now, st.get('blocks', {}), self.which)
        note = ''
        if h['status'] in ('low', 'critical', 'exhausted', 'missing', 'unknown'):
            _, reset = limit_info(old, h, snap, st.get('blocks', {}), now)
            retired[old] = dict(at=round(now), reset=reset, status=h['status'])
            note = (f'; {old} is kept in reserve (no execution, review or lead) until '
                    + (f'its {hhmm(reset)} reset' if reset else 'it is known healthy'))
        self.decide(st, f'lead transferred {old} -> {new} ({reason}); acknowledged{note}')
        self.track(st)
        self.save(st)

    def plan(self, st):
        for attempt in range(2):
            lead = st['lead']
            h = self.healths(st)[lead]
            if h['path'] and not unprotected(h):     # hard floor: no planning call at <= PROTECT
                self.pause(st, f'lead {lead} is {h["status"]} ({h["note"]}): capacity protected at '
                               f'<= {PROTECT:g}%, no planning call', CAPACITY_NEXT)
            self.decide(st, f'planning with {lead} (read-only)')
            r = self.agent_call(st, lead, 'planner', 'plan')
            self.record_session(st, st, 'plan', lead, r)
            if r['ok']:
                if blocked_tag(r['out']):
                    self.pause(st, f'{lead} blocked: {blocked_tag(r["out"])}',
                               'clarify the goal with `crosstalk resume --answer "..."`')
                steps, err = parse_plan(r['out'])
                if not steps:
                    self.pause(st, f'{lead} returned no usable plan ({err})', 'rephrase the goal or resume to re-plan')
                st['steps'] = steps
                st['status'] = 'running'
                st['next'] = f'step 1: {steps[0]["title"]}'
                self.decide(st, f'plan: {len(steps)} steps (' + ', '.join(
                    f'{s["id"]}:{s["kind"]}/{s["size"]}' + (f'<-{",".join(map(str, s["deps"]))}' if s['deps'] else '')
                    for s in steps) + ')')
                self.save(st)
                return
            if r['quota'] and attempt == 0:
                self.block(st, lead, r)
                self.decide(st, f'{lead} hit a quota limit while planning (read-only, safe to move)')
                H = self.healths(st)
                if usable(H[other(lead)]):           # transfers only to healthy capacity
                    self.transfer(st, other(lead), f'{lead} quota failure')
                    continue
            self.pause(st, self.failure(lead, 'planning', r), 'check the CLI, then `crosstalk resume`',
                       kind='capacity' if r['quota'] else None)

    def failure(self, agent, what, r):
        kind = 'quota limit' if r['quota'] else 'timeout' if r['timeout'] else \
            f'exit {r["code"]}' if r['code'] != 0 else 'provider error' if r.get('failed') else 'empty reply'
        return f'{agent} {what} failed ({kind}){": " + r["err"] if r["err"] else ""}'


def guard():
    if os.environ.get(DEPTH_ENV):
        raise Refused('refusing to start a coordinated run from inside one (no recursive delegation)')


# ---------- status + CLI ----------

def status(project, out=print, snap_fn=None):
    raw_out = out
    out = lambda s: raw_out(strip_controls(s))   # a checkpoint saved before sanitizing can still hold escapes
    st = load_state(project)
    if not st:
        out(f'no coordinated run for {Path(project).resolve()}')
        return 1
    c = Coordinator(project, out=out, snap_fn=snap_fn)
    out(f'goal:   {clip(st["goal"], 160)}')
    out(f'status: {st["status"]}' + (f' ({st["pause_reason"]})' if st.get('pause_reason') else ''))
    out(f'lead:   {st["lead"]} (preferred {st["preferred"]}{", direct" if st.get("direct") else ""}) · '
        f'owner: {st.get("owner") or "none"} · transfers {st["transfers"]}/{MAX_TRANSFERS} · '
        f'{"parallel" if st.get("parallel") else "serial"}')
    if st.get('wake'):
        out('wake:   ' + (f'armed {st.get("wakes") or 1}/{MAX_WAKES} for this run (`crosstalk wake status`)'
                          if st.get('wake_armed') else
                          f'on; arms after a pause for capacity with a known reset (up to {MAX_WAKES}; --no-wake: off)'))
    else:
        out('wake:   off for this run')
    out(f'return: {return_text(st.get("return"), st["lead"])}')
    if st.get('structured'):
        out('output: structured (provider JSON; only final answers parsed; raw events not stored)')
        for kind, v in sorted((st.get('sessions') or {}).items()):
            out(f'session: {kind} {v.get("agent")} {v.get("id")}')
    out('check:  ' + (f'{check_text(st["check"])}, selected by you; output not recorded' if st.get('check') else
                      'none: write steps rely on agent-reported verification only'))
    for a, what in sorted((st.get('running') or {}).items()):
        out(f'running: {a} on {what}')
    for i, s in enumerate(st['steps'], 1):
        who = f' [{s["owner"]}]' if s.get('owner') else ''
        deps = f' <- {",".join(map(str, s["deps"]))}' if s.get('deps') else ''
        out(f'  {s.get("id", i)}. {s["state"]:11} {s.get("kind", "write"):5} {s["size"]:11} {s["title"]}{who}{deps}')
        if s.get('wait') and s['state'] != 'done':
            out(f'       {s["wait"]}')
        if s.get('blocked') and s['state'] == 'blocked':
            out(f'       BLOCKED: {clip(s["blocked"], 140)}  (answer with `crosstalk resume --answer "..."`)')
        if s.get('summary'):
            out(f'       {clip(s["summary"], 140)}')
        if s.get('verification'):
            out(f'       verification: {verification_text(s["verification"])}')
        for kind, v in sorted((s.get('sessions') or {}).items()):
            out(f'       session: {kind} {v.get("agent")} {v.get("id")}')
        if s.get('touched') and s['state'] != 'done':
            out(f'       files changed: {touched_text(s["touched"])}')
    out(f'next:   {st.get("next") or "-"}')
    calls = st.get('calls') or []          # absent in checkpoints written before calls were recorded
    if calls:
        out(f'recent calls (each a fresh process; {len(calls)} recorded):')
        for rec in calls[-6:]:
            out(f'  {call_text(rec)}')
    out('recent decisions:')
    for d in st['decisions'][-6:]:
        out(f'  {d}')
    out('usage now:')
    c.show_health(c.healths(st))
    out(f'checkpoint: {run_dir(project) / "state.json"}')
    return 0


term_as_interrupt = procs.term_as_interrupt      # SIGTERM takes the Ctrl-C path (see Coordinator.loop)


def main(argv):
    ap = argparse.ArgumentParser(prog='crosstalk', description='Opt-in coordination of local Codex and Claude CLIs.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run', help='plan, delegate and review a goal across both CLIs')
    r.add_argument('goal')
    r.add_argument('--lead', choices=['auto', 'codex', 'claude'], default='auto',
                   help='preferred lead (auto = the usable CLI with the most known capacity; ties -> Codex)')
    r.add_argument('--dry-run', action='store_true', help='show decisions and commands; start nothing')
    r.add_argument('--direct', action='store_true', help='small/direct mode: the lead executes every step itself')
    r.add_argument('--fresh', action='store_true', help='archive an unfinished run and start over')
    r.add_argument('--no-parallel', action='store_true', help='one agent call at a time (steps still follow deps)')
    r.add_argument('--wake', action='store_true',
                   help='default for coordinated runs (kept for compatibility): if the run pauses for capacity with '
                        'pending safe work (also when both CLIs are out at the start), save the checkpoint and arm '
                        'a bounded local background wake for the known reset (see docs/wake.md)')
    r.add_argument('--no-wake', action='store_true',
                   help='never arm a wake automatically for this run (an explicit --wake-at still schedules the start)')
    r.add_argument('--wake-at', metavar='HH:MM',
                   help='schedule this goal: save a planning checkpoint now, start no agent, and arm one local '
                        'wake that resumes it at HH:MM (or "YYYY-MM-DD HH:MM"), local time')
    r.add_argument('--no-return', action='store_true',
                   help='with --lead codex|claude: keep a fallback lead instead of returning the lead to your '
                        'preferred CLI after its reset (auto is always sticky)')
    r.add_argument('--structured', action='store_true',
                   help='opt-in: read provider JSON output (claude --output-format json, codex exec --json) and keep '
                        'validated session ids in the private checkpoint for follow-up; kept on resume')
    r.add_argument('--run-token', metavar='TOKEN',
                   help='an id saved in the checkpoint so a caller (the ready queue) can tell its own run apart')
    r.add_argument('--note', help=f'context for every prompt of this run, kept apart from the goal (at most '
                                  f'{NOTE_MAX} characters, refused when longer; a small prompt budget may shorten it '
                                  'in a prompt, with a notice)')
    s = sub.add_parser('status', help='show the checkpoint for this project')
    z = sub.add_parser('resume', help='continue a paused run without redoing completed steps')
    z.add_argument('--dry-run', action='store_true')
    z.add_argument('--continue-interrupted', action='store_true',
                   help='after you inspected partial changes, let the executor finish an interrupted step')
    z.add_argument('--answer', help='answer for BLOCKED steps (otherwise a note added to every prompt)')
    z.add_argument('--expect-sha', metavar='SHA256',
                   help='resume only if the checkpoint file has exactly this sha256 (a wake passes it)')
    z.add_argument('--expect-run', type=float, metavar='CREATED_AT',
                   help='resume only the run with this created_at (the ready queue passes it); refused otherwise')
    for p in (r, z):
        p.add_argument('--check', metavar='"ARGV"',
                       help='your own check command (e.g. "python3 -m pytest -q"), run in the project after each '
                            'write step, before it completes: shlex-split, no shell, output not recorded, never on '
                            '--dry-run. A failure, timeout or missing command blocks completion')
        p.add_argument('--check-timeout', type=float, metavar='SECS',
                       help=f'seconds before the check is killed and counts as failed (default {CHECK_TIMEOUT:g}, '
                            f'max {CHECK_TIMEOUT_MAX:g})')
    for p in (r, s, z):
        p.add_argument('--project', default='.', help='project directory (default: current)')
    a = ap.parse_args(argv)
    if a.cmd in ('run', 'resume'):
        term_as_interrupt()
    try:
        if a.cmd == 'status':
            return status(a.project)
        if getattr(a, 'check', None) is None and getattr(a, 'check_timeout', None) is not None:
            raise Refused('--check-timeout needs --check')
        c = Coordinator(a.project)
        if a.cmd == 'run':
            return c.start(a.goal, a.lead, a.dry_run, a.direct, a.fresh, parallel=not a.no_parallel,
                           wake=not a.no_wake, wake_at=a.wake_at, check=a.check, check_timeout=a.check_timeout,
                           no_return=a.no_return, structured=a.structured, no_wake=a.no_wake, note=a.note,
                           run_token=a.run_token)
        return c.resume(a.dry_run, a.continue_interrupted, a.answer, check=a.check, check_timeout=a.check_timeout,
                        expect_run=getattr(a, 'expect_run', None), expect_sha=getattr(a, 'expect_sha', None))
    except Refused as e:
        print(f'crosstalk: {e}', file=sys.stderr)
        return 1
