#!/usr/bin/env python3
"""Opt-in LIVE recovery rehearsal for `crosstalk run` (never part of the unit suite).

Makes exactly three real CLI calls in a disposable clean git clone (the current directory):
  1. researcher (--first agent, read-only) answers a fixed read step and quotes a proof token
     that appears only in that step's instructions;
  2. simulated quota drop: the first agent's 5h window reads 0% left (this process only), so the
     coordinator hands the lead over: transfer call, the other agent must reply `ACK: lead`;
  3. executor (the new lead, direct mode) writes tests/test_handoff_live.py, reusing the token it
     only sees in step 1's result.
Then an independent check runs the new test. Compact evidence only; no transcript.

Usage (from the clean clone, with the installed Crosstalk interpreter):
  CROSSTALK_STATE_DIR=/tmp/xt-rehearsal python3 /abs/path/tests/live_recovery.py --first codex --live

Never: real usage caches/overrides, settings, commits, merges, deletions, installs, planner calls.
"""
import argparse
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

NEW_FILE = 'tests/test_handoff_live.py'
REQUIRED = ('src/crosstalk/usage.py', 'tests/test_usage.py')
CHECK = ['-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_handoff_live.py']
GOAL = ('Recovery rehearsal: add one stdlib unittest for the stale quota label in '
        f'{NEW_FILE}; no other changes.')


def fail(msg, code=1):
    print(f'live_recovery: FAIL: {msg}')
    sys.exit(code)


def git(project, *args):
    p = subprocess.run(['git', *args], cwd=str(project), capture_output=True, text=True)
    if p.returncode != 0:
        fail(f'git {" ".join(args)}: {p.stderr.strip()[:200]}')
    return p.stdout


def preflight(project):
    """Dedicated clean clone, dedicated state dir, required files, installed orchestrate."""
    here = Path(__file__).resolve()
    top = Path(git(project, 'rev-parse', '--show-toplevel').strip()).resolve()
    if top != project:
        fail(f'run from the clone root ({top}), not {project}')
    if project == here.parents[1] or project in here.parents:
        fail('cwd is the repository holding this driver; use a separate disposable clone')
    dirty = git(project, 'status', '--porcelain', '--untracked-files=all')
    if dirty.strip():
        fail('working tree is not clean:\n' + dirty[:400])
    for f in REQUIRED:
        if not (project / f).is_file():
            fail(f'test project lacks {f}')
    if (project / NEW_FILE).exists():
        fail(f'{NEW_FILE} already exists')
    sd = os.environ.get('CROSSTALK_STATE_DIR')
    if not sd:
        fail('set CROSSTALK_STATE_DIR to a dedicated temp folder')
    sd = Path(sd).expanduser().resolve()
    if sd == project or project in sd.parents or sd in project.parents:
        fail('CROSSTALK_STATE_DIR must be outside the project')
    if sd.exists() and any(sd.iterdir()):
        fail(f'CROSSTALK_STATE_DIR {sd} is not empty (use a fresh dedicated folder)')
    from crosstalk import orchestrate as orch
    src = Path(orch.__file__).resolve()
    if project in src.parents:
        fail(f'crosstalk.orchestrate imported from the test clone ({src}); use the installed interpreter')
    if os.environ.get(orch.DEPTH_ENV):
        fail(f'{orch.DEPTH_ENV} is set: refusing to run inside a coordinated run')
    for a in orch.AGENTS:
        if not orch.binary(a):
            fail(f'{a} CLI not found on PATH')
    return orch, sd, src


def main(argv=None):
    ap = argparse.ArgumentParser(description='Opt-in live recovery rehearsal (3 real CLI calls).')
    ap.add_argument('--first', choices=['codex', 'claude'], required=True,
                    help='initial lead/researcher; its 5h window drops to 0%% after step 1')
    ap.add_argument('--live', action='store_true', help='required: really call the CLIs')
    a = ap.parse_args(argv)
    project = Path.cwd().resolve()
    orch, sd, src = preflight(project)
    first, second = a.first, orch.other(a.first)
    if not a.live:
        print(f'live_recovery: preflight ok; dry: would call {first} researcher, {second} transfer, '
              f'{second} executor in {project}. Add --live to run.')
        return 2

    # This process only: keep real usage overrides/caches untouched even on a real limit error.
    orch.mark_exhausted = lambda *x, **k: None
    iso = sd / 'usage'
    iso.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ['CROSSTALK_USAGE_DIR'] = str(iso)
    os.environ['CROSSTALK_CLAUDE_USAGE'] = str(iso / 'claude-usage.json')

    sim = {'dropped': False}

    def snap():
        now = time.time()
        def e(pct):
            return dict(pct=pct, seen_at=now, resets_at=now + 3 * 3600)
        s = {k: e(50.0) for a_ in orch.AGENTS for k in (a_, f'{a_}_wk')}
        if sim['dropped']:
            s[first] = e(100.0)          # 0% left in the 5h window: exhausted
        return s

    calls = []
    real_call = orch.call

    def counted(agent, path, role, text, proj, rdir):
        r = real_call(agent, path, role, text, proj, rdir)
        calls.append((agent, role, bool(r.get('ok')), r.get('code')))
        return r
    orch.call = counted                  # launch() and agent_call() look it up at call time

    token = 'XT' + secrets.token_hex(4).upper()
    read_instr = (f'Read src/crosstalk/usage.py (STALE, is_stale, variants) and tests/test_usage.py. In two or '
                  f'three sentences say how a usage entry gets the "stale" label and which pure call a stdlib '
                  f'unittest can make to assert it. Proof token for this run: {token}. Your SUMMARY line must '
                  f'start with `proof {token};` verbatim.')
    write_instr = (f'Create exactly one new file, {NEW_FILE}: a stdlib unittest (unittest only, no pytest or '
                   'third-party imports) with one test asserting that an old usage reading gets the "stale" '
                   'label (e.g. usage.variants or usage.is_stale with an explicit old seen_at and an explicit '
                   'now; no real files, caches or network). Put src on sys.path the way tests/test_usage.py '
                   'does. Near the top add a comment line `# proof: <token>` using the proof token quoted in '
                   'the result of the step this one depends on. Change, create or delete nothing else; no '
                   f'commits. Verify with `python3 {" ".join(CHECK)}` (PYTHONPATH=src if needed).')
    for t in (GOAL, write_instr):
        assert token not in t

    class Rehearsal(orch.Coordinator):
        def plan(self, st):              # deterministic plan, no planner call
            st['steps'] = [
                orch.new_step(1, 'Analyse the stale quota label', 'small', read_instr, 'read', []),
                orch.new_step(2, 'Add the stale-label unittest', 'small', write_instr, 'write', [1]),
            ]
            st['status'], st['next'] = 'running', 'step 1'
            self.decide(st, 'plan: fixed rehearsal plan (1:read/small, 2:write/small<-1)')
            self.save(st)

        def finish(self, st, job, r):
            super().finish(st, job, r)
            s = job['step']
            if s['id'] == 1 and job['kind'] == 'research' and s['state'] == 'done':
                sim['dropped'] = True    # first agent's 5h window now reads 0% left

    log = []
    c = Rehearsal(project, out=log.append, snap_fn=snap, wake_fn=lambda *x: 1)
    t0 = time.time()
    try:
        rc = c.start(GOAL, lead=first, direct=True)
    except orch.Refused as e:
        fail(f'refused: {e}')
    st = orch.load_state(project) or {}
    secs = time.time() - t0

    problems = []
    steps = {s.get('id'): s for s in st.get('steps', [])}
    s1, s2 = steps.get(1, {}), steps.get(2, {})
    want = [(first, 'researcher'), (second, 'transfer'), (second, 'executor')]
    if [(x[0], x[1]) for x in calls] != want or not all(x[2] for x in calls):
        problems.append(f'calls {calls} != {want} (all ok)')
    if rc != 0 or st.get('status') != 'done':
        problems.append(f'run rc={rc} status={st.get("status")} reason={st.get("pause_reason", "")[:160]}')
    if not (sim['dropped'] and st.get('transfers') == 1 and st.get('lead') == second):
        problems.append(f'no ACKed transfer (dropped={sim["dropped"]}, transfers={st.get("transfers")}, '
                        f'lead={st.get("lead")})')
    if not any('acknowledged' in d and f'{first} -> {second}' in d for d in st.get('decisions', [])):
        problems.append('transfer decision missing')
    if s1.get('owner') != first or s2.get('owner') != second or s2.get('deps') != [1]:
        problems.append(f'owners/deps: s1={s1.get("owner")} s2={s2.get("owner")} deps={s2.get("deps")}')
    if token not in (s1.get('result') or ''):
        problems.append('proof token missing from step 1 result')
    if token in (s2.get('instructions') or '') + st.get('goal', '') + (s1.get('title') or ''):
        problems.append('proof token leaked outside step 1 instructions')

    status = git(project, 'status', '--porcelain', '--untracked-files=all').splitlines()
    if status != [f'?? {NEW_FILE}']:
        problems.append(f'unexpected diff: {status[:6]}')
    body = (project / NEW_FILE).read_text() if (project / NEW_FILE).is_file() else ''
    proof = any(token in ln and ln.lstrip().startswith('#') for ln in body.splitlines())
    if not proof:
        problems.append('proof token not reused in a comment in the new test')
    if 'unittest' not in body or 'stale' not in body.lower():
        problems.append('new test does not look like a stdlib stale-label unittest')

    py = shutil.which('python3') or sys.executable
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=os.pathsep.join(filter(None, [str(project / 'src'), os.environ.get('PYTHONPATH')])))
    env.pop(orch.DEPTH_ENV, None)
    try:
        p = subprocess.run([py, *CHECK], cwd=str(project), env=env, capture_output=True, text=True, timeout=180)
        out, chk_rc = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired:
        out, chk_rc = 'timeout', -1
    m = re.search(r'^Ran (\d+) tests?', out, re.M)
    ran = int(m.group(1)) if m else 0
    ok_line = bool(re.search(r'^OK\b', out, re.M))
    if chk_rc != 0 or ran < 1 or not ok_line:
        problems.append(f'independent check rc={chk_rc} ran={ran} ok={ok_line}: {out.strip()[-200:]}')
    if git(project, 'status', '--porcelain', '--untracked-files=all').splitlines() != [f'?? {NEW_FILE}']:
        problems.append('independent check changed the tree')

    print(f'orchestrate: {src}')
    print(f'project: {project} · state: {orch.run_dir(project)} · {secs:.0f}s')
    print('calls: ' + ', '.join(f'{x[0]}/{x[1]}={"ok" if x[2] else "FAIL(" + str(x[3]) + ")"}' for x in calls))
    print(f'lead: {first} -> {st.get("lead")} · transfers {st.get("transfers")} · run {st.get("status")} rc={rc}')
    print(f'steps: 1 read [{s1.get("owner")}] {s1.get("state")} · 2 write [{s2.get("owner")}] {s2.get("state")} '
          f'deps={s2.get("deps")} · verified: {orch.clip(s2.get("verified"), 80)}')
    print(f'proof {token}: in s1 result={token in (s1.get("result") or "")} · reused in test comment={proof}')
    print(f'diff: {status} · check: {py} {" ".join(CHECK)} rc={chk_rc} ran={ran}')
    if problems:
        for d in log[-8:]:
            print(f'  log {orch.clip(d, 160)}')
        for pr in problems:
            print(f'FAIL: {pr}')
        print('live_recovery: FAIL (changes kept for inspection; nothing committed or deleted)')
        return 1
    print('live_recovery: PASS (nothing committed; review and discard the clone yourself)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
