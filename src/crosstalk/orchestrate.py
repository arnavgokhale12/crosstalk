"""Opt-in coordination: `crosstalk run "goal"`, `crosstalk status`, `crosstalk resume`.

Separate from the viewer, which stays passive.

  plan (lead, read-only; steps are read|write with explicit earlier-step deps) -> schedule the DAG:
  every ready step starts as soon as its deps are done and a CLI is free (one call per CLI, one
  writer at a time) -> delegated writes are reviewed by the lead (read-only). --direct or
  --no-parallel: one call at a time.

Capacity: the lead conserves (keeps a 25% reserve, stays lead down to 5%, is protected at <= 2%);
the secondary does substantial work until depleted. Readings older than 10 minutes are unknown.
--wake arms one local wake timer after a pause for capacity; --wake-at HH:MM schedules the goal
without starting any agent now (see docs/wake.md).

Agents are the real local CLIs, started with argv + stdin and normal permissions:
  claude -p --permission-mode plan|acceptEdits --output-format text      (prompt on stdin)
  codex exec --sandbox read-only|workspace-write -C <project> ... -       (prompt on stdin)
No bypass flags, no trust/config changes, no network setup, no credential access.

State is a small private checkpoint outside the repo (atomic writes, 0600):
  $CROSSTALK_STATE_DIR, else ${XDG_STATE_HOME:-~/.local/state}/crosstalk, then runs/<project-id>/
"""
import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import usage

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
WARN = 5.0                      # % left: warn; a lead this low hands over only to a CLI with headroom
PROTECT = 2.0                   # % left: the lead's remaining capacity is protected (no calls)
RESERVE = 25.0                  # % left the lead keeps instead of taking substantial execution
HEADROOM = RESERVE              # known % left a CLI needs to take over from a low (<= WARN) lead
LOW = WARN                      # compatibility alias
EXHAUSTED = 0.0                 # % left treated as no capacity at all
FRESH = float(os.environ.get('CROSSTALK_USAGE_FRESH_SECS', getattr(usage, 'STALE', 600)))  # older = unknown
TIMEOUT = float(os.environ.get('CROSSTALK_STEP_TIMEOUT', 3600))
MAX_STEPS = 8
MAX_TRANSFERS = 2               # lead changes per run (no ping-pong)
MAX_FALLBACKS = 1               # quota fallbacks per step
MAX_REWORKS = 1                 # executor retries after a failed review
SUMMARY_LEN = 400
DECISIONS_KEPT = 40
DEPTH_ENV = 'CROSSTALK_RUN_DEPTH'
QUOTA_RE = re.compile(r'usage limit|rate[ _-]?limit|quota|too many requests|\b429\b|limit reached|'
                      r'hit your [\w -]{0,20}limit|out of credits|insufficient credits', re.I)
FIVE_H_RE = re.compile(r'hit your 5[- ]?hour limit', re.I)
RESET_RE = re.compile(r'resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b\s*(?:\(([^)]+)\))?', re.I)
RESULT_LEN = 1500               # research answer kept for dependent steps
SKIP_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', '.mypy_cache', '.pytest_cache', '.tox'}
FP_MAX_FILES = 50_000


WARN_TEXT = {'low': f'  ⚠ low (<= {WARN:g}%)', 'critical': f'  ⚠ <= {PROTECT:g}%: protected as lead',
             'exhausted': '  ■ out until reset'}


class Paused(Exception):
    pass


class Refused(Exception):
    pass


# ---------- small helpers ----------

def other(agent):
    return 'claude' if agent == 'codex' else 'codex'


def clip(text, n=SUMMARY_LEN):
    s = ' '.join(str(text or '').split())
    return s if len(s) <= n else s[:n - 1] + '…'


def tag(text, name):
    """Last `NAME: value` line in an agent reply (markdown bold tolerated)."""
    found = re.findall(rf'^[\s>*_`-]*{name}[*_`]*\s*:\s*(.+)$', text or '', re.I | re.M)
    return found[-1].strip().strip('*_` ') if found else ''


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


def save_state(st):
    d = run_dir(st['project'])
    _private_dir(d)
    st['updated_at'] = time.time()
    st['decisions'] = st['decisions'][-DECISIONS_KEPT:]
    fd, tmp = tempfile.mkstemp(prefix='.state.', suffix='.tmp', dir=str(d))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as fh:
            json.dump(st, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, d / 'state.json')
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Lock:
    """One coordinated run per project. A lock whose pid is gone is taken over."""

    def __init__(self, project):
        self.path = run_dir(project) / 'lock'

    def __enter__(self):
        _private_dir(self.path.parent)
        for _ in range(2):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    pid = int(json.loads(self.path.read_text()).get('pid', 0))
                except (OSError, ValueError, AttributeError):
                    pid = 0
                if pid and _alive(pid):
                    raise Refused(f'another crosstalk run (pid {pid}) holds this project; wait for it or stop it')
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, 'w') as fh:
                json.dump({'pid': os.getpid(), 'at': time.time()}, fh)
            return self
        raise Refused('could not take the project lock')

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def fingerprint(project):
    """Hash of (path, size, mtime) for project files; None if too large to tell."""
    h, n = hashlib.sha256(), 0
    for root, dirs, files in os.walk(project):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for f in sorted(files):
            p = os.path.join(root, f)
            try:
                s = os.lstat(p)
            except OSError:
                continue
            h.update(f'{os.path.relpath(p, project)}\0{s.st_size}\0{s.st_mtime_ns}\n'.encode())
            n += 1
            if n > FP_MAX_FILES:
                return None
    return h.hexdigest()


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


def choose_executor(size, lead, H, direct):
    """(agent|None, reason, delegated). The lead conserves: it executes small steps only while it
    keeps its RESERVE; the secondary takes substantial work (and small work the lead declines) while it
    has anything left. The lead executes when the secondary cannot, within lead_may_execute."""
    o = other(lead)
    L, O = H[lead], H[o]
    if direct:
        if unprotected(L):
            return lead, f'direct mode: {lead} does it', False
        return None, (f'direct mode: {lead} is {L["status"]} ({L["note"]}), protected at <= {PROTECT:g}%; '
                      'no delegation in direct mode'), False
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


# ---------- agent adapters ----------

def build_argv(agent, path, role, project, outfile=None):
    write = role == 'executor'
    if agent == 'claude':
        return [path, '-p', '--permission-mode', 'acceptEdits' if write else 'plan', '--output-format', 'text']
    argv = [path, 'exec', '--sandbox', 'workspace-write' if write else 'read-only',
            '-C', str(project), '--color', 'never']
    return argv + (['-o', outfile] if outfile else []) + ['-']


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
                'independent steps may run at the same time.'),
    'researcher': ('read-only. Do not modify files. Research exactly the current step and answer it. '
                   'End with lines `SUMMARY: <your answer>` and `NEXT: ...`.'),
    'executor': ('you implement exactly the current step, then verify it (run the relevant tests). '
                 'End with lines `SUMMARY: ...`, `VERIFIED: ...` and `NEXT: ...`.'),
    'reviewer': ('read-only. Do not modify files. Review the current step as implemented in the working tree '
                 'against its instructions and the executor report. End with `VERDICT: pass` or '
                 '`VERDICT: fail` and a line `NOTES: ...`.'),
    'transfer': ('read-only. The lead role for this run is being transferred to you. If you accept, reply with a '
                 'line `ACK: lead` and one sentence. Do not start any work yet.'),
}


def prompt(role, st, step=None, extra=''):
    lines = [f'[crosstalk run] ROLE: {role}', f'Project: {st["project"]}', f'Goal: {clip(st["goal"], 2000)}',
             f'Your role: {ROLE_TEXT[role].format(n=MAX_STEPS)}', RULES]
    if st['steps']:
        lines.append('Plan so far:')
        for i, s in enumerate(st['steps'], 1):
            done = f' - {s["summary"]}' if s.get('summary') else ''
            lines.append(f'  {s.get("id", i)}. [{s["state"]}] ({s.get("kind", "write")}) {s["title"]}{clip(done, 300)}')
    if st.get('note'):
        lines.append(f'User note: {st["note"]}')
    if step:
        lines += [f'Current step: {step["title"]} ({step["size"]})', f'Instructions: {step["instructions"]}']
        byid = {s.get('id'): s for s in st['steps']}
        deps = [byid[d] for d in step.get('deps', []) if d in byid]
        if deps:
            lines.append('Results of the steps this one depends on:')
            for d in deps:
                lines.append(f'  [step {d["id"]}: {d["title"]}] {d.get("result") or d.get("summary") or "(no report)"}')
        if step.get('answer'):
            lines.append(f'Answer to your earlier BLOCKED question: {step["answer"]}')
    if extra:
        lines.append(extra)
    return '\n'.join(lines) + '\n'


def call(agent, path, role, text, project, rdir):
    """Run one agent turn. -> dict(ok, code, out, quota, timeout)."""
    outfile = None
    if agent == 'codex':
        fd, outfile = tempfile.mkstemp(prefix='.codex-last.', suffix='.txt', dir=str(rdir))
        os.close(fd)
    env = dict(os.environ, **{DEPTH_ENV: '1'})
    argv = build_argv(agent, path, role, project, outfile)
    try:
        p = subprocess.run(argv, input=text, capture_output=True, text=True, cwd=str(project),
                           env=env, timeout=TIMEOUT)
        code, out, err, timeout = p.returncode, p.stdout, p.stderr, False
    except subprocess.TimeoutExpired as e:
        code, out, err, timeout = -1, e.stdout or '', e.stderr or '', True
        out = out.decode(errors='replace') if isinstance(out, bytes) else out
        err = err.decode(errors='replace') if isinstance(err, bytes) else err
    except OSError as e:
        code, out, err, timeout = -1, '', str(e), False
    if outfile:
        try:
            last = Path(outfile).read_text()
            out = last if last.strip() else out
        except OSError:
            pass
        try:
            os.unlink(outfile)
        except OSError:
            pass
    quota = code != 0 and bool(QUOTA_RE.search(f'{out}\n{err}'))
    return dict(ok=code == 0 and bool(out.strip()), code=code, out=out, err=clip(err, 300),
                quota=quota, timeout=timeout)


def new_step(i, title, size='substantial', instructions='', kind='write', deps=None):
    return dict(id=i, title=clip(title, 120), size='small' if size == 'small' else 'substantial',
                kind=kind, deps=list(deps if deps is not None else ([i - 1] if i > 1 else [])),
                instructions=clip(instructions or title, 1500), state='pending', owner=None, summary='',
                verified='', result='', attempts=0, fallbacks=0, reworks=0, wait='', force=None)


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


# ---------- the coordinator ----------

class Coordinator:
    def __init__(self, project, out=None, snap_fn=None, which=shutil.which, wake_fn=None):
        self.project = Path(project).resolve()
        self.rdir = run_dir(self.project)
        self.out = out or (lambda s: print(s, flush=True))
        self.snap_fn = snap_fn or (lambda: usage.snapshot(time.time()))
        self.which = which
        self.wake_fn = wake_fn          # (project, at|None) -> exit code; default: wake.arm in the background

    # --- usage ---
    def healths(self, st=None):
        now = time.time()
        try:
            snap = self.snap_fn() or {}
        except Exception:
            snap = {}
        blocks = (st or {}).get('blocks', {})
        return {a: health(a, snap, now, blocks, self.which) for a in AGENTS}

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
        st['decisions'].append(f'{datetime.now().strftime("%H:%M")} {msg}')
        self.out(f'• {msg}')

    def save(self, st):
        save_state(st)

    def pause(self, st, reason, nxt):
        st['status'], st['pause_reason'], st['next'] = 'paused', clip(reason, 400), nxt
        self.decide(st, f'paused: {clip(reason, 200)}')
        raise Paused(reason)

    def block(self, st, agent, r=None):
        """Quota failure: block the agent for this run; a confirmed 5-hour limit is reported to usage."""
        text = f'{r.get("out", "")}\n{r.get("err", "")}' if r else ''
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

    def agent_call(self, st, agent, role, text):
        h = self.healths(st)[agent]
        if not h['path']:
            return dict(ok=False, code=-1, out='', err=f'{agent} CLI not found', quota=False, timeout=False)
        st['owner'] = agent
        self.save(st)
        return call(agent, h['path'], role, text, self.project, self.rdir)

    # --- entry points ---
    def start(self, goal, lead='auto', dry=False, direct=False, fresh=False, parallel=True,
              wake=False, wake_at=None):
        guard()
        old = load_state(self.project)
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
                                      reason=why, nxt='wait for capacity, then `crosstalk resume`')
            self.arm_wake(st)
            return 2
        with Lock(self.project):
            if old and fresh:
                self.archive()
            st = self.new_state(goal, lead, chosen, direct, parallel, wake)
            self.decide(st, why + (' · direct mode: no delegation, serial' if direct else
                                   '' if st['parallel'] else ' · parallel disabled'))
            self.warn_capacity(st, H)
            self.save(st)
            rc = self.loop(st, cont=False)
        return self.after_pause(st, rc)

    def new_state(self, goal, pref, lead, direct, parallel, wake=False):
        return dict(version=2, project=str(self.project), goal=goal, preferred=pref, direct=direct,
                    parallel=parallel, lead=lead or (pref if pref in AGENTS else DEFAULT_LEAD), owner=None,
                    running={}, status='planning', pause_reason='', next='plan the goal', steps=[], decisions=[],
                    transfers=0, blocks={}, created_at=time.time(), wake=bool(wake), wake_armed=False)

    def archive(self):
        os.replace(self.rdir / 'state.json', self.rdir / f'state.{int(time.time())}.json')

    def checkpoint_only(self, goal, pref, lead, why, H, direct, parallel, archive, reason, nxt, scheduled=False):
        """A paused planning checkpoint for the goal; no agent is called. The lead is provisional and
        is chosen again (without a transfer) when planning really starts."""
        with Lock(self.project):
            if archive:
                self.archive()
            st = self.new_state(goal, pref, lead, direct, parallel, wake=True)
            st.update(provisional_lead=True, scheduled=bool(scheduled))
            self.decide(st, why)
            self.warn_capacity(st, H)
            st.update(status='paused', pause_reason=clip(reason, 400), next=nxt)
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
        """--wake: after a pause for capacity, arm one local wake (at most once per run)."""
        if rc == 2 and st.get('wake') and st.get('status') == 'paused':
            self.arm_wake(st)
        return rc

    def arm_wake(self, st, at=None):
        """Arm the opt-in wake timer once for this run. True when armed. Eligibility (capacity pause,
        no BLOCKED/interrupted/changed checkpoint) and the reset time are wake's checks."""
        from . import wake as wk
        if os.environ.get(wk.WAKE_ENV):
            self.out('wake: not re-armed from inside a wake job (a wake fires once; arm again yourself)')
            return False
        if st.get('wake_armed'):
            self.out('wake: already armed once for this run; use `crosstalk wake` to arm again')
            return False
        try:
            wk.check_checkpoint(self.project)      # BLOCKED, interrupted, done...: never armed
        except wk.Refused as e:
            self.out(f'wake: not armed: {e}')
            return False
        st['wake_armed'] = True
        self.decide(st, 'wake: arming one local wake timer' + (f' for {at}' if at else ' for the capacity reset'))
        self.save(st)                  # saved before arming: the wake hashes this exact checkpoint
        fn = self.wake_fn or (lambda project, at: wk.arm(project, at=at, background=True, out=self.out))
        try:
            rc = fn(self.project, at)
            err = None if rc == 0 else f'exit {rc}'
        except (wk.Refused, Refused) as e:
            err = str(e)
        if err:
            st['wake_armed'] = False
            self.decide(st, f'wake not armed: {clip(err, 200)}')
            self.save(st)
            self.out('  arm it yourself later with `crosstalk wake --at HH:MM` (or wait and `crosstalk resume`)')
            return False
        return True

    def resume(self, dry=False, cont=False, answer=None):
        guard()
        st = load_state(self.project)
        if not st:
            raise Refused('no run checkpoint for this project; start one with `crosstalk run "goal"`')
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
            if nxt and nxt['state'] in ('interrupted', 'running') and not cont:
                self.out('  step was interrupted mid-write: resume needs --continue-interrupted after you inspect it')
            return 0
        with Lock(self.project):
            st['status'] = 'running' if st['steps'] else 'planning'
            st['pause_reason'] = ''
            st['scheduled'] = False
            self.decide(st, 'resumed; completed steps are kept' + (' · answer supplied' if answer else ''))
            rc = self.loop(st, cont=cont, answer=answer)
        return self.after_pause(st, rc)

    def dry_run(self, goal, pref, lead, why, H, direct, parallel=True, wake=False, wake_at=None, target=None):
        self.out(f'dry run: no agent is started and no checkpoint is written. Goal: {clip(goal, 120)}')
        self.out(f'• {why}')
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
            self.out('• --wake: would save a planning checkpoint (no agent call) and arm one background wake '
                     + (f'for about {hhmm(min(known) + wk.GRACE)}' if known else
                        'only with a known reset (unknown is not a reset; use --wake-at HH:MM)'))
            return 0
        if wake:
            self.out('• --wake: after a pause for capacity, arms one background wake for the known reset (once per run)')
        o = other(lead)
        self.out(f'• plan + reviews: {lead} (read-only): {" ".join(build_argv(lead, H[lead]["path"], "planner", self.project))}')
        for size in ('small', 'substantial'):
            ex, r, _ = choose_executor(size, lead, H, direct)
            argv = ' '.join(build_argv(ex, H[ex]['path'], 'executor', self.project)) if ex else '-'
            self.out(f'• {size} steps -> {ex or "none"}: {r}; {argv}')
        self.out('• independent steps run in parallel (one call per CLI, one writer at a time)' if parallel
                 else '• serial: one agent call at a time')
        self.out(f'• usage is re-checked before every step; checkpoint would go to {self.rdir}')
        if not usable(H[o]):
            self.out(f'• {o} is {H[o]["status"]}: single-CLI mode')
        return 0

    # --- main loop ---
    #
    # Concurrency model: this (coordinator) thread is the only one that reads or writes `st`
    # and the checkpoint. Worker threads only run one CLI subprocess each and post the result
    # to a queue. At most one call per agent, at most one writing step at a time; with
    # parallel off (or --direct) at most one call overall.

    def loop(self, st, cont, answer=None):
        self.inflight, self.results, self.halt = {}, queue.Queue(), None
        self.max_inflight = len(AGENTS) if st.get('parallel') and not st.get('direct') else 1
        try:
            if not st['steps']:
                if st.pop('provisional_lead', False):     # nobody has led yet: choose now, no transfer
                    H = self.healths(st)
                    new, why = choose_lead(st['preferred'], H)
                    if new is None:
                        self.pause(st, why, 'wait for capacity, then `crosstalk resume`')
                    st['lead'] = new
                    self.decide(st, why)
                    self.warn_capacity(st, H)
                else:
                    self.ensure_lead(st)
                self.plan(st)
            normalize(st)
            self.prepare(st, cont, answer)
            self.run_dag(st)
            st.update(status='done', owner=None, running={}, next='', pause_reason='')
            self.decide(st, f'done: {len(st["steps"])} steps completed')
            self.save(st)
            return 0
        except Paused:
            st.update(owner=None, running={})
            self.save(st)
            self.out(f'checkpoint saved. Next: {st["next"]}. Continue with `crosstalk resume`.')
            return 2
        except KeyboardInterrupt:
            for s in st['steps']:
                if s['state'] == 'running':
                    s['state'] = 'interrupted' if s['kind'] == 'write' else 'pending'
                elif s['state'] == 'reviewing':
                    s['state'] = 'review'
            st.update(status='paused', owner=None, running={}, pause_reason='interrupted by user',
                      next='inspect the working tree, then `crosstalk resume`')
            self.save(st)
            self.out('interrupted; checkpoint saved')
            return 130

    def prepare(self, st, cont, answer):
        """Make a loaded checkpoint safe to schedule: nothing is left 'running'."""
        blocked = [s for s in st['steps'] if s['state'] == 'blocked']
        if answer and not blocked:
            st['note'] = clip(answer, 1000)
        for s in st['steps']:
            label = self.label(st, s)
            if s['state'] in ('running', 'interrupted') and s['kind'] == 'write':
                if not cont:
                    s['state'] = 'interrupted'
                    self.pause(st, f'{label} was interrupted mid-write; it may have left partial changes',
                               'inspect the working tree, then `crosstalk resume --continue-interrupted`')
                s.update(state='pending', resume_note=True)
            elif s['state'] in ('running', 'interrupted'):
                s['state'] = 'pending'            # read-only: safe to run again
            elif s['state'] == 'reviewing':
                s['state'] = 'review'
            elif s['state'] == 'blocked' and answer:
                s.update(state='pending', answer=clip(answer, 1000), blocked='')

    @staticmethod
    def label(st, s):
        return f'step {s["id"]}/{len(st["steps"])} "{s["title"]}"'

    def run_dag(self, st):
        while True:
            if not self.halt:
                if not self.inflight:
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
                self.pause(st, f'nothing can run ({waits or "no ready step"})', 'wait for capacity, then `crosstalk resume`')
            while True:
                try:
                    job, r = self.results.get(timeout=0.5)
                    break
                except queue.Empty:
                    continue
            del self.inflight[job['agent']]
            self.finish(st, job, r)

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
            order = sorted(st['steps'], key=lambda s: (s['state'] != 'review', s['id']))
            for s in order:
                if s['state'] not in ('pending', 'rework', 'review'):
                    if s['state'] != 'blocked':
                        s['wait'] = ''
                    continue
                missing = [d for d in s['deps'] if d not in done]
                if missing:
                    s['wait'] = 'waiting on step ' + ', '.join(map(str, missing))
                    continue
                if s['state'] == 'review':
                    lead = st['lead']
                    if s['owner'] == lead:
                        s['state'] = 'done'
                        progressed = True
                        break
                    if lead in self.inflight:
                        s['wait'] = f'review queued: lead {lead} is busy'
                        continue
                    if not unprotected(H[lead]):
                        s['wait'] = f'review waits: lead {lead} is {H[lead]["status"]} (protected)'
                        continue
                    self.launch(st, 'review', s, lead, H, f'{lead} reviews (read-only)')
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
            if s['kind'] == 'read' and not st['direct'] and self.can_execute(st, o, s, H):
                cands.append(o)          # read-only work may use whichever allowed CLI is idle
        for a in cands:
            if a not in self.inflight and self.can_execute(st, a, s, H):
                return a, why if a == cands[0] else f'{cands[0]} is busy; {a} is idle and allowed'
        busy = [a for a in cands if a in self.inflight]
        if busy:
            return None, f'queued: {busy[0]} is busy with step {self.inflight[busy[0]]["step"]["id"]}'
        return None, f'{cands[0]} cannot run ({H[cands[0]]["status"]})'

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
            extra = f'Executor report: {s["summary"]} Verified: {s["verified"]}'
        elif kind == 'rework':
            extra = f'Review notes to address: {s.get("notes", "")}'
        elif s.get('resume_note'):
            extra = ('A previous attempt at this step was interrupted and may have left partial changes. '
                     'Inspect the working tree first and finish the step; do not redo completed parts.')
        else:
            extra = ''
        write = role == 'executor'
        job = dict(kind=kind, step=s, agent=agent, write=write, t0=time.time(),
                   fp0=fingerprint(self.project) if write else None)
        if kind == 'review':
            s['state'] = 'reviewing'
        else:
            s.update(state='running', owner=agent, attempts=s['attempts'] + 1)
        s['wait'] = ''
        others = [f'{a} on step {j["step"]["id"]}' for a, j in self.inflight.items()]
        self.decide(st, f'{label}: {kind} -> {agent}: {why}' + (f' (parallel with {", ".join(others)})' if others else ''))
        self.inflight[agent] = job
        text = prompt(role, st, s, extra)
        path = H[agent]['path']
        self.refresh(st)

        def work():
            try:
                r = call(agent, path, role, text, self.project, self.rdir)
            except BaseException as e:      # never lose a result: the coordinator waits for it
                r = dict(ok=False, code=-1, out='', err=clip(str(e), 300), quota=False, timeout=False)
            self.results.put((job, r))
        threading.Thread(target=work, daemon=True).start()

    def stop(self, reason, nxt):
        """Stop dispatching; pause once in-flight calls have finished (their results are kept)."""
        if not self.halt:
            self.halt = (reason, nxt)

    def finish(self, st, job, r):
        s, agent, kind = job['step'], job['agent'], job['kind']
        label = self.label(st, s)
        if kind == 'review':
            return self.finish_review(st, s, agent, r, label)
        changed = job['write'] and (job['fp0'] is None or fingerprint(self.project) != job['fp0'])
        retry_state = 'rework' if kind == 'rework' else 'pending'
        if r['ok']:
            blocked = tag(r['out'], 'BLOCKED')
            summary, verified = tag(r['out'], 'SUMMARY'), tag(r['out'], 'VERIFIED')
            if blocked and changed:
                s['state'] = 'interrupted'
                self.stop(f'{agent} blocked on {label} after changing files: {blocked}',
                          'inspect the working tree, then `crosstalk resume --continue-interrupted`')
            elif blocked:
                s.update(state='blocked', blocked=clip(blocked, 300))
                self.decide(st, f'{label}: {agent} is BLOCKED ({clip(blocked, 100)}); independent work continues')
            elif not summary or (job['write'] and not verified):
                s['state'] = 'interrupted' if changed else retry_state
                need = 'SUMMARY/VERIFIED' if job['write'] else 'SUMMARY'
                self.stop(f'{label}: {agent} reply lacks {need} lines; not marked complete',
                          'check the step, then `crosstalk resume`' + (' --continue-interrupted' if changed else ''))
            else:
                s.update(summary=clip(summary), force=None, resume_note=False)
                if job['write']:
                    s['verified'] = clip(verified, 200)
                    s['state'] = 'review' if agent != st['lead'] else 'done'
                    self.decide(st, f'{label}: {agent} finished · verified: {clip(s["verified"], 80)}')
                else:
                    s.update(state='done', result=clip(summary, RESULT_LEN))
                    self.decide(st, f'{label}: {agent} answered (read-only)')
            return
        s['state'] = 'interrupted' if changed else retry_state
        if r['quota']:
            self.block(st, agent, r)
            if changed:
                return self.stop(f'{agent} hit a quota limit during {label} after changing files; not retrying blindly',
                                 'inspect the working tree, then `crosstalk resume --continue-interrupted`')
            fb, H = other(agent), self.healths(st)
            if kind != 'rework' and s['fallbacks'] < MAX_FALLBACKS and self.can_execute(st, fb, s, H) \
                    and not st['direct']:
                s['fallbacks'] += 1
                s['force'] = fb
                self.decide(st, f'{label}: {agent} hit a quota limit before changing files; falling back to {fb}')
                return
        self.stop(self.failure(agent, label, r) + ('; files changed' if changed else ''),
                  'fix the cause, then `crosstalk resume`' + (' --continue-interrupted' if changed else ''))

    def finish_review(self, st, s, lead, r, label):
        s['state'] = 'review'
        if not r['ok']:
            if r['quota']:
                self.block(st, lead, r)
            return self.stop(self.failure(lead, f'review of {label}', r), 'then `crosstalk resume` to review again')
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
        H = self.healths(st)
        self.warn_capacity(st, H)
        cur = st['lead']
        new, why = choose_lead(st['preferred'], H, current=cur)
        if new is None:
            self.pause(st, why, 'wait for capacity, then `crosstalk resume`')
        if new != cur:
            self.transfer(st, new, f'{cur} is {H[cur]["status"]} ({pct(H[cur])})')

    def transfer(self, st, new, reason):
        if st['transfers'] >= MAX_TRANSFERS:
            self.pause(st, f'lead transfer limit reached ({MAX_TRANSFERS}); {reason}',
                       'pick a lead and `crosstalk resume`')
        r = self.agent_call(st, new, 'transfer', prompt('transfer', st, extra=f'Reason: {reason}.'))
        if not (r['ok'] and re.match(r'lead\b', tag(r['out'], 'ACK'), re.I)):   # exact `ACK: lead`
            self.pause(st, f'{new} did not acknowledge the lead transfer ({reason})',
                       'confirm the lead, then `crosstalk resume`')
        st['transfers'] += 1
        old, st['lead'] = st['lead'], new
        self.decide(st, f'lead transferred {old} -> {new} ({reason}); acknowledged')
        self.save(st)

    def plan(self, st):
        for attempt in range(2):
            lead = st['lead']
            self.decide(st, f'planning with {lead} (read-only)')
            r = self.agent_call(st, lead, 'planner', prompt('planner', st))
            if r['ok']:
                if tag(r['out'], 'BLOCKED'):
                    self.pause(st, f'{lead} blocked: {tag(r["out"], "BLOCKED")}', 'clarify the goal, then resume')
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
            self.pause(st, self.failure(lead, 'planning', r), 'check the CLI, then `crosstalk resume`')

    def failure(self, agent, what, r):
        kind = 'quota limit' if r['quota'] else 'timeout' if r['timeout'] else \
            f'exit {r["code"]}' if r['code'] != 0 else 'empty reply'
        return f'{agent} {what} failed ({kind}){": " + r["err"] if r["err"] else ""}'


def guard():
    if os.environ.get(DEPTH_ENV):
        raise Refused('refusing to start a coordinated run from inside one (no recursive delegation)')


# ---------- status + CLI ----------

def status(project, out=print, snap_fn=None):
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
        out('wake:   ' + ('armed once for this run (`crosstalk wake status`)' if st.get('wake_armed')
                          else 'opt-in; arms once after a pause for capacity'))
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
    out(f'next:   {st.get("next") or "-"}')
    out('recent decisions:')
    for d in st['decisions'][-6:]:
        out(f'  {d}')
    out('usage now:')
    c.show_health(c.healths(st))
    out(f'checkpoint: {run_dir(project) / "state.json"}')
    return 0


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
                   help='opt-in: if the run pauses for capacity (also when both CLIs are out at the start), '
                        'save the checkpoint and arm one local background wake for the known reset (see docs/wake.md)')
    r.add_argument('--wake-at', metavar='HH:MM',
                   help='schedule this goal: save a planning checkpoint now, start no agent, and arm one local '
                        'wake that resumes it at HH:MM (or "YYYY-MM-DD HH:MM"), local time')
    s = sub.add_parser('status', help='show the checkpoint for this project')
    z = sub.add_parser('resume', help='continue a paused run without redoing completed steps')
    z.add_argument('--dry-run', action='store_true')
    z.add_argument('--continue-interrupted', action='store_true',
                   help='after you inspected partial changes, let the executor finish an interrupted step')
    z.add_argument('--answer', help='answer for BLOCKED steps (otherwise a note added to every prompt)')
    for p in (r, s, z):
        p.add_argument('--project', default='.', help='project directory (default: current)')
    a = ap.parse_args(argv)
    try:
        if a.cmd == 'status':
            return status(a.project)
        c = Coordinator(a.project)
        if a.cmd == 'run':
            return c.start(a.goal, a.lead, a.dry_run, a.direct, a.fresh, parallel=not a.no_parallel,
                           wake=a.wake, wake_at=a.wake_at)
        return c.resume(a.dry_run, a.continue_interrupted, a.answer)
    except Refused as e:
        print(f'crosstalk: {e}', file=sys.stderr)
        return 1
