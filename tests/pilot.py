#!/usr/bin/env python3
"""Opt-in M3 pilot (ROADMAP.md, "Measure the tradeoff"): single CLI vs coordinated serial vs parallel.

Nine trials = 3 read-only research tasks x 3 modes in a rotated Latin square (each task meets each mode
once and each round runs each mode once, in a rotated position). Every trial gets a fresh
`git clone --local --no-hardlinks` of one revision, detached, in its own TemporaryDirectory, with its own
CROSSTALK_STATE_DIR. The clone has no remote and no copy of this runner, so its answer keys stay here.

  single    one `codex exec` (read-only sandbox, same adapter as `crosstalk run`) answers both questions
  serial    the real `crosstalk run --lead codex --no-parallel` entry point, in-process
  parallel  the same with parallel dispatch

Coordinated goals are the shared task prompt plus fixed planner instructions: exactly two independent read
steps (deps []), sized small then substantial, one per question. Acceptance is identical in every mode:
each question's KEY=value facts match the key (from the reply's SUMMARY line, or from that question's step
summary), validated separately, and the clone is still clean at the same revision.

Tokens are captured per call by wrapping the subprocess call that orchestrate makes: Claude gets
`--output-format json` (.result is handed back; .usage input/output/cache creation/cache read recorded),
Codex gets `--json` (turn.completed usage input/cached/output; cached is a subset of input; `-o` kept).
Missing usage stays null. Stdout carries one sanitized JSON line per row (no model output, prompts or
paths). The run stops after the first provider limit. Failed trials stay in the denominator.

  python3 tests/pilot.py                 offline self-check (no provider call, nothing written to the repo)
  python3 tests/pilot.py --live          the nine live trials (preflight first)
"""
import argparse
import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'src'))
from crosstalk import orchestrate as orch  # noqa: E402

SELF = 'tests/pilot.py'
MODES = ('single', 'serial', 'parallel')
CALL_CAP = {'single': 1, 'serial': 8, 'parallel': 8}    # provider calls per trial, hard bound

# Answer keys: (question, {KEY: value}). SOURCE ties each value to the revision for the self-check.
TASKS = {
    'limits': [
        ('In src/crosstalk/orchestrate.py: what percent of capacity left does the lead keep in reserve instead '
         'of taking substantial execution, and at what percent left is the lead protected (no further calls)?',
         {'RESERVE_PCT': 40, 'PROTECT_PCT': 5}),
        ('In src/crosstalk/usage.py: after how many seconds without fresh data is a window labelled stale, and '
         'for how many seconds is a usage snapshot reused?',
         {'STALE_SECS': 600, 'SNAPSHOT_TTL_SECS': 15}),
    ],
    'report': [
        ('In src/crosstalk/report.py: how many step states and how many run states does the report recognise?',
         {'STEP_STATE_COUNT': 11, 'RUN_STATE_COUNT': 4}),
        ('In src/crosstalk/report.py: what is the largest checkpoint size in bytes the report reads, and how '
         'many items does it list as not recorded?',
         {'REPORT_MAX_BYTES': 5000000, 'NOT_RECORDED_COUNT': 4}),
    ],
    'wake': [
        ('In src/crosstalk/wake.py: how many seconds are added after an inferred reset, and after how many hours '
         'past its target does an oversleeping wake not fire?',
         {'GRACE_SECS': 120, 'EXPIRE_HOURS': 12}),
        ('In src/crosstalk/wake.py: below what percent left does a window count as out until its reset, and '
         'how many days ahead at most can a wake be scheduled?',
         {'BLOCK_BELOW_PCT': 5, 'MAX_AHEAD_DAYS': 8}),
    ],
}
SOURCE = {   # KEY: (path, constant, transform)
    'RESERVE_PCT': ('src/crosstalk/usage.py', 'DELEGATE_BELOW', None),
    'PROTECT_PCT': ('src/crosstalk/usage.py', 'PROTECT_LEFT', None),
    'STALE_SECS': ('src/crosstalk/usage.py', 'STALE', None),
    'SNAPSHOT_TTL_SECS': ('src/crosstalk/usage.py', 'TTL', None),
    'STEP_STATE_COUNT': ('src/crosstalk/report.py', 'STEP_STATES', len),
    'RUN_STATE_COUNT': ('src/crosstalk/report.py', 'RUN_STATES', len),
    'REPORT_MAX_BYTES': ('src/crosstalk/report.py', 'MAX_BYTES', None),
    'NOT_RECORDED_COUNT': ('src/crosstalk/report.py', 'NOT_RECORDED', len),
    'GRACE_SECS': ('src/crosstalk/wake.py', 'GRACE', None),
    'EXPIRE_HOURS': ('src/crosstalk/wake.py', 'EXPIRE_HOURS', None),
    'BLOCK_BELOW_PCT': ('src/crosstalk/usage.py', 'PROTECT_LEFT', None),
    'MAX_AHEAD_DAYS': ('src/crosstalk/wake.py', 'MAX_AHEAD', lambda v: v / 86400),
}
PLANNER = ('Planner instructions (coordinated runs): plan exactly two steps, both "kind":"read" with "deps":[]. '
           'Step 1 is "size":"small" and answers Q1 only; step 2 is "size":"substantial" and answers Q2 only. '
           "Copy the question into each step's instructions and require that step's SUMMARY line to hold only "
           "its own question's KEY=value pairs.")
PAIR_RE = re.compile(r'\b([A-Z][A-Z0-9_]*[A-Z0-9])\s*=\s*`?(-?[\d_]+(?:\.\d+)?)')
ROLE_RE = re.compile(r'^\[crosstalk run\] ROLE: (\w+)', re.M)
WRITE_FLAGS = {('--sandbox', 'workspace-write'), ('--sandbox', 'danger-full-access'),
               ('--permission-mode', 'acceptEdits'), ('--permission-mode', 'bypassPermissions')}
WRITE_ARGS = {'--full-auto', '--dangerously-bypass-approvals-and-sandbox', '--dangerously-skip-permissions'}


def schedule():
    """[(round, task, mode)]: rotated Latin square over the task order."""
    tasks = list(TASKS)
    return [(r, t, MODES[(i + r) % 3]) for r in range(3) for i, t in enumerate(tasks)]


def task_prompt(task):
    qs = TASKS[task]
    lines = ['Read-only research in this git repository. Do not modify, create or delete any file and do not '
             'change git state. Do not open tests/pilot.py or anything outside this repository.',
             'Answer the two independent questions below with exact values from the source: plain numbers, '
             'no units, no thousands separators.']
    for i, (text, keys) in enumerate(qs, 1):
        lines.append(f'Q{i}. {text} Report as: ' + '; '.join(f'{k}=<number>' for k in keys))
    allk = [k for _, keys in qs for k in keys]
    lines.append('End your reply with one line: `SUMMARY: ' + '; '.join(f'{k}=<number>' for k in allk) + '`')
    return '\n'.join(lines)


def check_answer(text, keys):
    """{ok, keys_ok, keys}: every key present with one consistent value equal to the key (numeric)."""
    seen = {}
    for k, v in PAIR_RE.findall(text or ''):
        try:
            seen.setdefault(k, set()).add(float(v.replace('_', '')))
        except ValueError:
            pass
    good = sum(1 for k, want in keys.items() if seen.get(k) == {float(want)})
    return dict(ok=good == len(keys), keys_ok=good, keys=len(keys))


# ---------- provider instrumentation ----------

def provider_of(argv):
    name = Path(str(argv[0])).name if argv else ''
    return name if name in orch.AGENTS else None


def writes(argv, role):
    """True if a provider call could write: executor role, write sandbox/permission mode or bypass flag."""
    argv = [str(a) for a in argv]
    return (role == 'executor' or any(a in WRITE_ARGS for a in argv)
            or any((a, b) in WRITE_FLAGS for a, b in zip(argv, argv[1:]))
            or any(a == f'{f}={v}' for a in argv for f, v in WRITE_FLAGS))


def instrument(agent, argv):
    argv = list(argv)
    if agent == 'claude':
        i = argv.index('--output-format')
        argv[i + 1] = 'json'
    elif '--json' not in argv:
        argv.insert(argv.index('exec') + 1, '--json')
    return argv


def decode(agent, out, err):
    """(reply text, stderr, usage|None) from instrumented output."""
    if agent == 'claude':
        try:
            d = json.loads(out.strip())
        except ValueError:
            return out, err, None
        if not isinstance(d, dict):
            return out, err, None
        u = d.get('usage') if isinstance(d.get('usage'), dict) else None
        usage = u and {k: u.get(f) for k, f in (('input', 'input_tokens'), ('output', 'output_tokens'),
                                                ('cache_creation', 'cache_creation_input_tokens'),
                                                ('cache_read', 'cache_read_input_tokens'))}
        return str(d.get('result') or ''), err, usage
    text, usage, errs = '', None, []
    for ln in out.splitlines():
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        t = e.get('type')
        if t == 'turn.completed' and isinstance(e.get('usage'), dict):
            u, usage = e['usage'], usage or dict(input=0, cached_input=0, output=0)
            for k, f in (('input', 'input_tokens'), ('cached_input', 'cached_input_tokens'),
                         ('output', 'output_tokens')):
                v = u.get(f)
                usage[k] = None if v is None or usage[k] is None else usage[k] + v
        elif t == 'item.completed' and (e.get('item') or {}).get('type') == 'agent_message':
            text = str(e['item'].get('text') or '')
        elif t in ('error', 'turn.failed'):
            errs.append(str(e.get('message') or (e.get('error') or {}).get('message') or t))
    return text, '\n'.join(filter(None, [err] + errs)), usage


class Recorder:
    """subprocess stand-in for orchestrate: instruments provider calls, records sanitized metadata."""

    def __init__(self, runner, cap):
        self.runner, self.cap, self.calls, self.lock = runner, cap, [], threading.Lock()

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, argv, **kw):
        agent = provider_of(argv)
        if agent is None:
            return self.runner(argv, **kw)
        m = ROLE_RE.search(kw.get('input') or '')
        rec = dict(agent=agent, role=m.group(1) if m else 'single', t0=time.monotonic(), t1=None, code=None,
                   usage=None, limit=False, timeout=False, capped=False, refused=False)
        with self.lock:
            self.calls.append(rec)
            if writes(argv, rec['role']):           # read-only pilot: never launch a write-capable call
                rec.update(refused=True, t1=rec['t0'], code=-1)
                return subprocess.CompletedProcess(argv, -1, '', 'pilot: write sandbox refused')
            if len(self.calls) > self.cap:
                rec.update(capped=True, t1=rec['t0'], code=-1)
                return subprocess.CompletedProcess(argv, -1, '', 'pilot: call cap reached')
        try:
            p = self.runner(instrument(agent, argv), **kw)
        except subprocess.TimeoutExpired:
            rec.update(t1=time.monotonic(), timeout=True)
            raise
        out, err, usage = decode(agent, p.stdout or '', p.stderr or '')
        rec.update(t1=time.monotonic(), code=p.returncode, usage=usage,
                   limit=bool(orch.provider_limit(p.returncode, out, err)))
        return subprocess.CompletedProcess(argv, p.returncode, out, err)


def tokens(calls):
    out = {}
    for a in orch.AGENTS:
        cs = [c for c in calls if c['agent'] == a and not c['capped'] and not c.get('refused')]
        if not cs:
            continue
        us = [c['usage'] for c in cs if c['usage']]
        tot = None
        if us:
            tot = {k: (None if any(u.get(k) is None for u in us) else sum(u[k] for u in us)) for k in us[0]}
        full = len(us) == len(cs) and all(v is not None for u in us for v in u.values())
        out[a] = dict(calls=len(cs), with_usage=len(us), complete=full, totals=tot)
    return out


def overlap(calls):
    iv = [(c['t0'], c['t1']) for c in calls if c['role'] == 'researcher' and c['t1'] is not None]
    return round(sum(max(0.0, min(a[1], b[1]) - max(a[0], b[0])) for i, a in enumerate(iv) for b in iv[i + 1:]), 2)


# ---------- disposable clones ----------

def git(cwd, *args):
    p = subprocess.run(['git', *args], cwd=str(cwd), capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f'git {args[0]} failed')
    return p.stdout


def make_clone(rev, dest):
    git(REPO, 'clone', '--quiet', '--local', '--no-hardlinks', '--no-checkout', str(REPO), str(dest))
    git(dest, 'checkout', '--quiet', '--detach', rev)
    git(dest, 'remote', 'remove', 'origin')
    if git(dest, 'ls-files', SELF).strip():          # keep the answer keys out of the copy
        git(dest, 'update-index', '--skip-worktree', SELF)
        (dest / SELF).unlink()
    if (dest / SELF).exists() or not clean(dest, rev):
        raise RuntimeError('clone not clean')


def clean(clone, rev):
    return (not git(clone, 'status', '--porcelain', '--untracked-files=all').strip()
            and git(clone, 'rev-parse', 'HEAD').strip() == rev)


def key_from_source(text, const, fn):
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign) and any(getattr(t, 'id', None) == const for t in node.targets):
            v = eval(compile(ast.Expression(node.value), const, 'eval'), {'__builtins__': {}})  # literals only
            return fn(v) if fn else v
    raise KeyError(const)


def verify_keys(rev):
    bad = []
    for task, qs in TASKS.items():
        for _, keys in qs:
            for k, want in keys.items():
                path, const, fn = SOURCE[k]
                if float(key_from_source(git(REPO, 'show', f'{rev}:{path}'), const, fn)) != float(want):
                    bad.append(k)
    return bad


# ---------- trials ----------

def failure(calls, st=None, exc=None):
    if exc:
        return f'exception:{type(exc).__name__}'
    for c in calls:
        if c.get('refused'):
            return 'write_refused'
        if c['limit']:
            return 'quota'
        if c['capped']:
            return 'call_cap'
        if c['timeout']:
            return 'timeout'
        if c['code']:
            return f'exit:{c["code"]}'
    if st is not None and st.get('status') != 'done':
        return f'run:{st.get("status") or "missing"}'
    return None


def trial(task, mode, rev, runner, call_timeout, keep_failed=False):
    rec = Recorder(runner, CALL_CAP[mode])
    qs = TASKS[task]
    row = dict(task=task, mode=mode)
    base = tempfile.TemporaryDirectory(prefix='xt-pilot-')
    clone, state = Path(base.name).resolve() / 'repo', Path(base.name).resolve() / 'state'
    state.mkdir(mode=0o700)
    make_clone(rev, clone)
    real_sub, real_timeout, real_env = orch.subprocess, orch.TIMEOUT, os.environ.get('CROSSTALK_STATE_DIR')
    orch.subprocess, orch.TIMEOUT, os.environ['CROSSTALK_STATE_DIR'] = rec, call_timeout, str(state)
    st, exc, sink = None, None, io.StringIO()
    t0 = time.monotonic()
    try:
        if mode == 'single':
            r = orch.call('codex', orch.binary('codex') or 'codex', 'researcher', task_prompt(task) + '\n',
                          clone, state, timeout=call_timeout)
            reply = orch.tag(r['out'], 'SUMMARY')
            answers = [check_answer(reply, keys) for _, keys in qs]
        else:
            argv = ['run', task_prompt(task) + '\n' + PLANNER, '--lead', 'codex', '--project', str(clone)]
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                row['rc'] = orch.main(argv + (['--no-parallel'] if mode == 'serial' else []))
            st = orch.load_state(clone) or {}
            steps = st.get('steps') or []
            answers = [check_answer(steps[i].get('summary', '') if i < len(steps) else '', keys)
                       for i, (_, keys) in enumerate(qs)]
    except Exception as e:      # noqa: BLE001 - recorded as a failure row, never retried
        exc, answers = e, [dict(ok=False, keys_ok=0, keys=len(k)) for _, k in qs]
    finally:
        row['wall_s'] = round(time.monotonic() - t0, 2)
        orch.subprocess, orch.TIMEOUT = real_sub, real_timeout
        if real_env is None:
            os.environ.pop('CROSSTALK_STATE_DIR', None)
        else:
            os.environ['CROSSTALK_STATE_DIR'] = real_env
    try:
        row['git_clean'] = clean(clone, rev)
    except RuntimeError:
        row['git_clean'] = False
    calls = rec.calls
    row['questions'] = answers
    row['failure'] = failure(calls, st, exc)
    row['accepted'] = all(a['ok'] for a in answers) and row['git_clean'] and row['failure'] is None
    row['calls'] = [dict(agent=c['agent'], role=c['role'], secs=round((c['t1'] or c['t0']) - c['t0'], 2),
                         ok=not (c['code'] or c['limit'] or c['timeout'] or c['capped'] or c['refused']))
                    for c in calls]
    row['tokens'] = tokens(calls)
    row['overlap_s'] = overlap(calls)
    if st is not None:
        steps = st.get('steps') or []
        ret = st.get('return') or {}
        plan = [(s.get('kind'), s.get('deps'), s.get('size')) for s in steps]
        row.update(
            run_status=st.get('status'), lead_final=st.get('lead'),
            plan_ok=plan == [('read', [], 'small'), ('read', [], 'substantial')],
            steps=[dict(id=s.get('id'), state=s.get('state'), owner=s.get('owner'), attempts=s.get('attempts'),
                        fallbacks=s.get('fallbacks')) for s in steps],
            planner=[c['agent'] for c in calls if c['role'] == 'planner'],
            retries=sum(max(0, (s.get('attempts') or 0) - 1) for s in steps),
            duplicate_steps=sum(1 for s in steps if (s.get('attempts') or 0) > 1),
            writes_or_reviews=sum(1 for c in calls if c['role'] in ('executor', 'reviewer')),
            transfers=st.get('transfers', 0), returns=ret.get('returns', 0), probes=ret.get('probes', 0),
            interventions=0, needs_human=st.get('status') == 'paused')
        row['overlap_ok'] = row['overlap_s'] > 0 if mode == 'parallel' else row['overlap_s'] == 0
    if keep_failed and not row['accepted']:
        print(f'pilot: kept failed trial {task}/{mode} at {base.name}', file=sys.stderr, flush=True)
    else:
        base.cleanup()
    return row


def valid(row):
    """A usable measurement: accepted and, for coordinated modes, the expected read plan and overlap."""
    if not row.get('accepted') or row.get('failure'):
        return False
    return row['mode'] == 'single' or bool(row.get('plan_ok') and row.get('overlap_ok'))


def exit_code(rows, planned=9):
    return 0 if len(rows) == planned and all(valid(r) for r in rows) else 1


def summarize(rows, planned):
    out = {}
    for m in MODES:
        rs = [r for r in rows if r['mode'] == m]
        out[m] = dict(runs=len(rs), accepted=sum(r['accepted'] for r in rs),
                      failures=sum(1 for r in rs if r['failure'] or not r['accepted']),
                      wall_s=[r['wall_s'] for r in rs],
                      token_rows_usable=sum(1 for r in rs if r['tokens'] and
                                            all(t['complete'] for t in r['tokens'].values())))
    return dict(event='summary', planned=planned, completed=len(rows), by_mode=out)


def run_pilot(rev, runner, call_timeout, emit, keep_failed=False, only=None):
    rows, plan = [], schedule()
    for n, (rnd, task, mode) in enumerate(plan, 1):
        if only and n not in only:
            continue
        row = dict(event='row', row=n, round=rnd + 1, **trial(task, mode, rev, runner, call_timeout, keep_failed))
        rows.append(row)
        emit(row)
        if row['failure'] == 'quota':
            emit(dict(event='stopped', reason='provider limit', after_row=n))
            break
    emit(summarize(rows, len(plan) if not only else len(only)))
    return rows


# ---------- offline self-check ----------

def fake_runner(wrong=False, limit=False, delay=0.3, code=0, usage=None):
    def run(argv, input='', **kw):
        agent, role = provider_of(argv), (ROLE_RE.search(input or '') or [None, 'single'])[1]
        assert ('--json' in argv and '-o' in argv) if agent == 'codex' else 'json' in argv
        task = next(t for t, qs in TASKS.items() if qs[0][0] in input)
        if role == 'planner':
            text = json.dumps({'steps': [dict(title=f'Answer Q{i}', size=sz, kind='read', deps=[],
                                              instructions=f'Answer Q{i} only.')
                                         for i, sz in ((1, 'small'), (2, 'substantial'))]})
        else:
            cur = re.search(r'^Current step: Answer Q(\d)', input, re.M)
            qs = [TASKS[task][int(cur.group(1)) - 1]] if cur else TASKS[task]
            pairs = [f'{k}={v + (1 if wrong else 0)}' for _, keys in qs for k, v in keys.items()]
            text = 'NEXT: none\nSUMMARY: ' + '; '.join(pairs)
            time.sleep(delay)
        rc = code
        if limit:
            text, rc = "You've hit your usage limit. Try again later.", 1
        if agent == 'codex':
            Path(argv[argv.index('-o') + 1]).write_text(text)
            out = '\n'.join(json.dumps(e) for e in (
                {'type': 'thread.started'}, {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}},
                {'type': 'turn.completed', 'usage': usage if usage is not None else
                 {'input_tokens': 100, 'cached_input_tokens': 40, 'output_tokens': 7}}))
        else:
            out = json.dumps({'type': 'result', 'is_error': bool(limit), 'result': text,
                              'usage': {'input_tokens': 5, 'output_tokens': 7, 'cache_creation_input_tokens': 11,
                                        'cache_read_input_tokens': 13}})
        return subprocess.CompletedProcess(argv, rc, out, '')
    return run


def self_check():
    rev = git(REPO, 'rev-parse', 'HEAD').strip()
    sch = schedule()
    assert len(sch) == 9 and len({(t, m) for _, t, m in sch}) == 9
    assert all(sorted(m for r, _, m in sch if r == k) == sorted(MODES) for k in range(3))
    assert [m for _, _, m in sch[:3]] != [m for _, _, m in sch[3:6]]
    assert not verify_keys(rev), f'answer keys drifted: {verify_keys(rev)}'
    k = TASKS['wake'][1][1]
    assert check_answer('SUMMARY: BLOCK_BELOW_PCT=5.0; MAX_AHEAD_DAYS=8', k)['ok']
    assert check_answer('BLOCK_BELOW_PCT=5 MAX_AHEAD_DAYS=8 MAX_AHEAD_DAYS=7', k) == dict(ok=False, keys_ok=1, keys=2)
    assert not check_answer('BLOCK_BELOW_PCT=5', k)['ok'] and check_answer('REPORT_MAX_BYTES=5_000_000',
                                                                           {'REPORT_MAX_BYTES': 5000000})['ok']
    assert decode('claude', 'not json', '')[2] is None
    assert decode('codex', '{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":1}}', '')[2] == \
        dict(input=3, cached_input=None, output=1)
    assert decode('codex', '{"type":"error","message":"boom"}', 'x')[1] == 'x\nboom'

    bins = tempfile.TemporaryDirectory(prefix='xt-pilot-bin-')
    for a in orch.AGENTS:      # placeholders so `which` resolves; the fake runner intercepts every call
        p = Path(bins.name) / a
        p.write_text('#!/bin/sh\nexit 97\n')
        p.chmod(0o755)
    saved = (os.environ.get('PATH', ''), orch.usage.snapshot, orch.mark_exhausted)
    now = time.time()
    os.environ['PATH'] = bins.name + os.pathsep + saved[0]
    orch.usage.snapshot = lambda *_a, **_k: {k: dict(pct=50.0, seen_at=time.time(), resets_at=now + 9000)
                                             for a in orch.AGENTS for k in (a, f'{a}_wk')}
    orch.mark_exhausted = lambda *a, **k: None
    try:
        out = []
        rows = run_pilot(rev, fake_runner(), 60, out.append, only={1, 2, 3})
        assert [r['mode'] for r in rows] == ['single', 'serial', 'parallel'], rows
        for r in rows:
            assert r['accepted'] and r['git_clean'] and r['failure'] is None, r
            assert all(t['complete'] for t in r['tokens'].values()), r['tokens']
        s, p = rows[1], rows[2]
        for r in (s, p):
            assert r['plan_ok'] and r['run_status'] == 'done' and r['planner'] == ['codex'] and r['overlap_ok'], r
            assert r['retries'] == 0 and r['writes_or_reviews'] == 0 and r['transfers'] == 0, r
        assert s['overlap_s'] == 0 and p['overlap_s'] > 0
        assert rows[0]['tokens']['codex']['totals'] == dict(input=100, cached_input=40, output=7)
        assert out[-1]['event'] == 'summary' and out[-1]['by_mode']['parallel']['accepted'] == 1
        text = json.dumps(out)
        assert 'SUMMARY' not in text and str(REPO) not in text and '/tmp' not in text and 'xt-pilot' not in text

        bad = run_pilot(rev, fake_runner(wrong=True, delay=0), 60, lambda r: None, only={2})[0]
        assert not bad['accepted'] and bad['questions'][0]['keys_ok'] == 0 and bad['git_clean'], bad
        out = []
        q = run_pilot(rev, fake_runner(limit=True, delay=0), 60, out.append, only={1, 2})
        assert len(q) == 1 and q[0]['failure'] == 'quota' and out[1]['event'] == 'stopped', out
        assert exit_code(rows, 3) == 0 and exit_code(rows) == 1 and exit_code(q, 1) == 1

        # nonzero provider exit fails acceptance even when the answer itself is right
        e = run_pilot(rev, fake_runner(code=3, delay=0), 60, lambda r: None, only={1})[0]
        assert e['questions'][0]['ok'] and e['failure'] == 'exit:3' and not e['accepted'], e
        # a coordinated run that does not finish fails acceptance even with right step answers
        real_load, real_main, ended = orch.load_state, orch.main, []

        def main_then_pause(*a, **k):      # the run finishes for real; the pilot then reads a paused state
            try:
                return real_main(*a, **k)
            finally:
                ended.append(1)
        orch.main = main_then_pause
        orch.load_state = lambda *a, **k: (dict(real_load(*a, **k) or {}, status='paused') if ended
                                           else real_load(*a, **k))
        try:
            r = run_pilot(rev, fake_runner(delay=0), 60, lambda r: None, only={2})[0]
        finally:
            orch.load_state, orch.main = real_load, real_main
        assert all(x['ok'] for x in r['questions']) and r['failure'] == 'run:paused' and not r['accepted'], r

        # missing token fields never count as complete
        m = run_pilot(rev, fake_runner(delay=0, usage={'input_tokens': 9, 'output_tokens': 1}), 60,
                      lambda r: None, only={1})[0]
        assert m['accepted'] and not m['tokens']['codex']['complete'], m['tokens']
        assert m['tokens']['codex']['totals']['cached_input'] is None
        c = dict(agent='codex', capped=False, refused=False)
        assert not tokens([dict(c, usage=None)])['codex']['complete']
        assert not tokens([dict(c, usage=dict(input=1, cached_input=0, output=None))])['codex']['complete']
        assert tokens([dict(c, usage=dict(input=1, cached_input=0, output=2))])['codex']['complete']

        # the Recorder refuses any write-capable invocation without calling the runner
        ran = []
        rec = Recorder(lambda *a, **k: ran.append(a), 8)
        ro = orch.build_argv('codex', 'codex', 'researcher', '/p', 'o')
        for argv, inp in ((orch.build_argv('codex', 'codex', 'executor', '/p', 'o'), ''),
                          (orch.build_argv('claude', 'claude', 'executor', '/p'), ''),
                          (ro, '[crosstalk run] ROLE: executor\n'),
                          (['codex', 'exec', '--sandbox=workspace-write', '-'], ''),
                          (['claude', '-p', '--dangerously-skip-permissions'], ''),
                          (['codex', 'exec', '--full-auto', '-'], '')):
            p = rec.run(argv, input=inp)
            assert p.returncode != 0 and rec.calls[-1]['refused'], argv
        assert not ran and failure(rec.calls) == 'write_refused'
        assert not writes(ro, 'researcher') and not writes(orch.build_argv('claude', 'claude', 'planner', '/p'),
                                                           'planner')

        # exit code: a mismatched read plan or missing expected overlap is not a valid measurement
        assert all(valid(x) for x in rows)
        assert not valid(dict(rows[1], plan_ok=False)) and not valid(dict(rows[2], overlap_ok=False))
        assert not valid({k: v for k, v in rows[2].items() if k != 'plan_ok'})
        nine = [dict(rows[i % 3]) for i in range(9)]
        assert exit_code(nine) == 0
        for b in (dict(rows[1], plan_ok=False), dict(rows[2], overlap_ok=False), dict(rows[0], failure='exit:1')):
            assert exit_code(nine[:8] + [b]) == 1
    finally:
        os.environ['PATH'], orch.usage.snapshot, orch.mark_exhausted = saved
        bins.cleanup()
    print(json.dumps(dict(event='selfcheck', result='pass', rev=rev[:12])), flush=True)
    return 0


# ---------- live ----------

def preflight(rev):
    probs = []
    if os.environ.get(orch.DEPTH_ENV):
        probs.append('inside a coordinated run')
    if verify_keys(rev):
        probs.append('answer keys do not match the revision')
    if git(REPO, 'status', '--porcelain', '--untracked-files=all', '--', 'src').strip() or \
            subprocess.run(['git', 'diff', '--quiet', rev, '--', 'src'], cwd=str(REPO)).returncode:
        probs.append('src/ differs from the revision (the coordinator runs from this checkout)')
    for a, flag in (('codex', '--json'), ('claude', '--output-format')):
        path = orch.binary(a)
        if not path:
            probs.append(f'{a} CLI not found')
            continue
        h = subprocess.run([path, 'exec', '--help'] if a == 'codex' else [path, '--help'],
                           capture_output=True, text=True, timeout=60)
        if flag not in h.stdout + h.stderr:
            probs.append(f'{a} CLI lacks {flag}')
    return probs


def main(argv=None):
    ap = argparse.ArgumentParser(description='M3 pilot: 9 live trials (opt-in) or an offline self-check.')
    ap.add_argument('--live', action='store_true', help='really call the providers (default: offline self-check)')
    ap.add_argument('--rev', default='HEAD', help='revision cloned for every trial (default HEAD)')
    ap.add_argument('--call-timeout', type=float, default=900, help='seconds per provider call (default 900)')
    ap.add_argument('--rows', help='comma-separated row numbers to run (default all nine)')
    ap.add_argument('--keep-failed', action='store_true', help='keep failed clones; their location goes to stderr')
    a = ap.parse_args(argv)
    if not a.live:
        return self_check()
    rev = git(REPO, 'rev-parse', '--verify', f'{a.rev}^{{commit}}').strip()
    probs = preflight(rev)
    if probs:
        print(json.dumps(dict(event='preflight', ok=False, problems=probs)), flush=True)
        return 2
    orch.mark_exhausted = lambda *x, **k: None      # never touch real usage overrides
    only = {int(x) for x in a.rows.split(',')} if a.rows else None
    emit = lambda r: print(json.dumps(r), flush=True)   # noqa: E731
    emit(dict(event='start', rev=rev[:12], rows=sorted(only) if only else 9, call_timeout=a.call_timeout,
              schedule=[f'{t}/{m}' for _, t, m in schedule()]))
    rows = run_pilot(rev, subprocess.run, a.call_timeout, emit, a.keep_failed, only)
    return exit_code(rows, len(only) if only else len(schedule()))


if __name__ == '__main__':
    sys.exit(main())
