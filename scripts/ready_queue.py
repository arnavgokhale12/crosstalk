#!/usr/bin/env python3
"""ready_queue: an opt-in, private queue of explicit read-only local research jobs.

Separate from `crosstalk run` and its checkpoints: a paused coordinator never stalls this queue.
Each `tick` runs at most one ready job through

    claude -p <prompt> --permission-mode plan --tools Read,Grep,Glob
           --allowedTools Read Grep Glob --strict-mcp-config --mcp-config <empty.json>

with no dangerous flags. The only files written are the private queue state, lock, empty MCP config
and reports, all under a 0700 directory outside every job's cwd and outside this repo.

Rules:
- Jobs are added explicitly (`add`); nothing is ever ingested from Markdown.
- A job runs only when ready, pending, and all deps are `done`. Jobs with missing, failed or
  uncertain deps are reported as blocked and skipped; independent jobs keep moving.
- A job is marked `running` (atomically, under an exclusive lock) before the worker starts. A job
  found `running` at the next tick crashed mid-flight and becomes `uncertain`; it is never replayed
  automatically (`requeue ID` is the explicit user action). Timeouts and launch errors are `uncertain`.
- Quota: crosstalk.usage.snapshot(). No dispatch when the Claude 5-hour window is unknown, expired,
  stale or at/below --min-left, or the weekly window is unknown, expired or at 0% left.
- No recursion: refuses inside a worker or a coordinated run; the worker env marks both.
- No timers: run `tick` yourself (or from your own scheduler) when you want one job to run.

State dir: $READY_QUEUE_DIR, else $CROSSTALK_STATE_DIR/ready-queue,
else ${XDG_STATE_HOME:-~/.local/state}/crosstalk/ready-queue.
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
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
STATUSES = ('pending', 'running', 'done', 'failed', 'uncertain')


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
        data = json.loads(self.path.read_text())
        if data.get('version') != VERSION or not isinstance(data.get('jobs'), list):
            raise Refused(f'unrecognised queue format in {self.path}')
        return data

    def save(self, data):
        write_private(self.path, json.dumps(data, indent=2) + '\n')

    @contextlib.contextmanager
    def lock(self):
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

def quota_ok(snap, now=None, min_left=MIN_LEFT, stale=STALE):
    """(ok, reason) for Claude from a usage.snapshot() dict. Unknown never counts as capacity."""
    now = now or time.time()
    if not isinstance(snap, dict):
        return False, 'usage unknown'
    h5, wk = snap.get('claude'), snap.get('claude_wk')
    if not isinstance(h5, dict) or h5.get('pct') is None:
        return False, '5h window unknown'
    if h5.get('exhausted'):
        return False, '5h window exhausted'
    if not h5.get('resets_at') or h5['resets_at'] <= now:
        return False, '5h window expired or reset unknown'
    if not h5.get('seen_at') or now - h5['seen_at'] > stale:
        return False, '5h data stale'
    left5 = 100.0 - float(h5['pct'])
    if left5 <= min_left:
        return False, f'5h {left5:.0f}% left (needs > {min_left:.0f}%)'
    if not isinstance(wk, dict) or wk.get('pct') is None:
        return False, 'weekly window unknown'
    if not wk.get('resets_at') or wk['resets_at'] <= now:
        return False, 'weekly window expired or reset unknown'
    if 100.0 - float(wk['pct']) <= 0:
        return False, 'weekly 0% left'
    return True, f'5h {left5:.0f}% left, weekly {100.0 - float(wk["pct"]):.0f}% left'


def read_snapshot():
    if usage is None:
        return None
    try:
        return usage.snapshot()
    except Exception:
        return None


# ---------- selection ----------

def select(data):
    """(job or None, blocked [(id, reason)]) — first ready pending job whose deps are all done."""
    by_id = {j['id']: j for j in data['jobs']}
    blocked = []
    for j in data['jobs']:
        if j['status'] != 'pending' or not j.get('ready'):
            continue
        why = []
        for d in j.get('deps', []):
            dep = by_id.get(d)
            if dep is None:
                why.append(f'{d} missing')
            elif dep['status'] != 'done':
                why.append(f'{d} {dep["status"]}')
        if why:
            blocked.append((j['id'], ', '.join(why)))
            continue
        return j, blocked
    return None, blocked


# ---------- worker ----------

def prompt_for(job):
    return ('You are a read-only local research worker started by ready_queue.\n'
            'Rules: use only Read, Grep and Glob inside the current directory. Do not modify, create or '
            'delete files, run commands, use the network, or start or delegate to other agents. '
            'Reply with a concise findings report citing file paths.\n\n'
            f'Job id: {job["id"]}\nGoal: {job["goal"]}\n')


def claude_bin():
    b = os.environ.get('CROSSTALK_CLAUDE_BIN') or 'claude'
    found = shutil.which(b)
    if not found:
        raise Refused(f'claude executable not found ({b})')
    return found


def build_argv(binary, job, mcp_path):
    argv = [binary, '-p', prompt_for(job),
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
    return env


def run_worker(argv, cwd, timeout):
    """{'code', 'out', 'err', 'timeout', 'error'}; never raises."""
    try:
        p = subprocess.run(argv, cwd=str(cwd), env=worker_env(), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
        return {'code': p.returncode, 'out': p.stdout, 'err': p.stderr, 'timeout': False, 'error': None}
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors='replace') if isinstance(e.stdout, bytes) else (e.stdout or '')
        return {'code': None, 'out': out, 'err': '', 'timeout': True, 'error': 'timeout'}
    except OSError as e:
        return {'code': None, 'out': '', 'err': '', 'timeout': False, 'error': str(e)}


def guard():
    if os.environ.get(WORKER_ENV) or os.environ.get(DEPTH_ENV):
        raise Refused('refusing to tick from inside a worker or coordinated run (no recursive delegation)')


def tick(q, snapshot=read_snapshot, runner=run_worker, binary=None, timeout=TIMEOUT,
         min_left=MIN_LEFT, now=None, dry_run=False):
    """Run at most one ready job. Returns a result dict; raises Refused on unsafe setup."""
    guard()
    with q.lock():
        data = q.load()
        recovered = []
        for j in data['jobs']:
            if j['status'] == 'running':          # crash or kill mid-flight: never replay blindly
                j.update(status='uncertain', note='found running at next tick; result unknown')
                recovered.append(j['id'])
        if recovered:
            q.save(data)
        job, blocked = select(data)
        res = {'ran': None, 'recovered': recovered, 'blocked': blocked}
        if job is None:
            res['reason'] = 'no ready job'
            return res
        cwd = Path(job['cwd'])
        if not cwd.is_absolute() or not cwd.is_dir():
            job.update(status='failed', note=f'cwd not a directory: {cwd}')
            q.save(data)
            res.update(reason=f'{job["id"]}: cwd invalid', failed=job['id'])
            return res
        check_outside(q.dir, cwd)
        ok, why = quota_ok(snapshot(), now=now, min_left=min_left)
        res['quota'] = why
        if not ok:
            res['reason'] = f'quota gate: {why}'
            return res
        binary = binary or claude_bin()
        if not q.mcp.exists():
            write_private(q.mcp, '{"mcpServers": {}}\n')
        argv = build_argv(binary, job, q.mcp)
        if dry_run:
            res.update(reason='dry run', would_run=job['id'], argv=argv)
            return res
        started = time.time()
        job.update(status='running', started_at=started, attempts=job.get('attempts', 0) + 1)
        q.save(data)                                # committed before launch: no replay after a crash
        r = runner(argv, cwd, timeout)
        if r['timeout'] or r['error']:
            status = 'uncertain'
        elif r['code'] == 0 and r['out'].strip():
            status = 'done'
        else:
            status = 'failed'
        report = q.reports / f'{job["id"]}-{int(started)}.md'
        write_private(report, render_report(job, r, status, started))
        job.update(status=status, finished_at=time.time(), report=str(report),
                   note=r['error'] or (f'exit {r["code"]}' if status == 'failed' else ''))
        q.save(data)
        res.update(ran=job['id'], status=status, report=str(report))
        return res


def render_report(job, r, status, started):
    lines = [f'# {job["id"]}: {status}', '',
             f'- goal: {job["goal"]}', f'- cwd: {job["cwd"]}',
             f'- started: {time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started))}',
             f'- exit: {r["code"]}' + (f' ({r["error"]})' if r['error'] else ''), '',
             '## Output', '', (r['out'] or '').strip() or '(empty)']
    if r['err'].strip():
        lines += ['', '## Stderr (tail)', '', r['err'].strip()[-2000:]]
    return '\n'.join(lines) + '\n'


# ---------- edits ----------

def add_job(q, jid, goal, cwd, deps=(), ready=False):
    if not ID_RE.match(jid or ''):
        raise Refused('id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
    goal = (goal or '').strip()
    if not goal or len(goal) > GOAL_MAX:
        raise Refused(f'goal must be 1..{GOAL_MAX} characters')
    cwd = Path(cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise Refused(f'cwd {cwd} is not a directory')
    check_outside(q.dir, cwd)
    with q.lock():
        data = q.load()
        if any(j['id'] == jid for j in data['jobs']):
            raise Refused(f'duplicate id {jid!r}')
        deps = list(dict.fromkeys(deps))
        if jid in deps:
            raise Refused('a job cannot depend on itself')
        data['jobs'].append({'id': jid, 'goal': goal, 'cwd': str(cwd), 'ready': bool(ready),
                             'deps': deps, 'status': 'pending', 'added_at': time.time()})
        q.save(data)


def set_field(q, jid, **kw):
    with q.lock():
        data = q.load()
        j = find(data, jid)
        if 'status' in kw:
            if j['status'] not in ('failed', 'uncertain'):
                raise Refused(f'{jid} is {j["status"]}; only failed or uncertain jobs can be requeued')
            j.pop('note', None)
        j.update(kw)
        q.save(data)


def init(q):
    with q.lock():
        if q.exists():
            return False
        q.save({'version': VERSION, 'jobs': []})
        return True


# ---------- CLI ----------

def main(argv=None):
    ap = argparse.ArgumentParser(prog='ready_queue.py', description=__doc__.split('\n')[0])
    ap.add_argument('--dir', help='private state dir (default: see module docstring)')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('init', help='create an empty private queue (opt-in)')
    a = sub.add_parser('add', help='add an explicit read-only research job')
    a.add_argument('--id', required=True)
    a.add_argument('--goal', required=True)
    a.add_argument('--cwd', required=True)
    a.add_argument('--dep', action='append', default=[])
    a.add_argument('--ready', action='store_true')
    for name in ('ready', 'pause', 'requeue'):
        sub.add_parser(name).add_argument('id')
    sub.add_parser('list')
    t = sub.add_parser('tick', help='run at most one ready job, then exit')
    t.add_argument('--dry-run', action='store_true')
    t.add_argument('--timeout', type=float, default=TIMEOUT)
    t.add_argument('--min-left', type=float, default=MIN_LEFT)
    args = ap.parse_args(argv)
    try:
        q = Queue(args.dir)
        if args.cmd == 'init':
            print(('created ' if init(q) else 'exists ') + str(q.path))
        elif args.cmd == 'add':
            add_job(q, args.id, args.goal, args.cwd, args.dep, args.ready)
            print(f'added {args.id}')
        elif args.cmd in ('ready', 'pause'):
            set_field(q, args.id, ready=args.cmd == 'ready')
            print(f'{args.id}: ready={args.cmd == "ready"}')
        elif args.cmd == 'requeue':
            set_field(q, args.id, status='pending')
            print(f'{args.id}: pending')
        elif args.cmd == 'list':
            for j in q.load()['jobs']:
                deps = f' deps={",".join(j["deps"])}' if j.get('deps') else ''
                print(f'{j["id"]:<20} {j["status"]:<9} ready={j["ready"]!s:<5}{deps}  {j["goal"][:60]}')
        elif args.cmd == 'tick':
            r = tick(q, timeout=args.timeout, min_left=args.min_left, dry_run=args.dry_run)
            for jid in r['recovered']:
                print(f'uncertain: {jid} (was running; not replayed — `requeue {jid}` after review)')
            for jid, why in r['blocked']:
                print(f'blocked: {jid} ({why})')
            if r.get('ran'):
                print(f'ran {r["ran"]}: {r["status"]} -> {r["report"]}')
            else:
                print(f'idle: {r.get("reason")}')
                if r.get('argv'):
                    print('would run: ' + ' '.join(json.dumps(x) if ' ' in x else x for x in r['argv']))
            return 0 if r.get('status') in (None, 'done') else 1
    except Refused as e:
        print(f'BLOCKED: {e}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
