"""`crosstalk report [--project DIR] [--json]`: a private, read-only summary of one coordinated run.

Reads only the existing orchestrate checkpoint (state.json). It starts no agent, makes no model or
network call and writes nothing. Output is built from structured metadata only: free text that may
hold prompts, commands, paths or agent output (goal, step titles, summaries, BLOCKED questions,
pause reasons, decisions, check argv, changed file names) is never printed. Anything the checkpoint
does not record is reported as unknown, never estimated. See docs/report.md.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

AGENTS = ('codex', 'claude')
STEP_STATES = ('done', 'pending', 'running', 'review', 'reviewing', 'rework', 'check', 'checking',
               'unverified', 'interrupted', 'blocked')
RUN_STATES = ('planning', 'running', 'paused', 'done')
MAX_BYTES = 5_000_000
UNKNOWN = 'unknown'
NOT_RECORDED = ('provider tokens', 'cost', 'per-call durations', 'savings vs a single CLI')

# Pause reasons are free text; only these orchestrate-generated shapes are classified. The text
# itself is never shown. Order matters: first match wins.
PAUSE_KINDS = (
    (r'^interrupted by user$', 'interrupted by user',
     'inspect the working tree, then `crosstalk resume`'),
    (r'^scheduled start at ', 'scheduled start (no agent started yet)',
     'wait for the wake timer (`crosstalk wake status`) or `crosstalk resume`'),
    (r'^lead transfer limit reached', 'lead transfer limit reached',
     'pick a lead, then `crosstalk resume`'),
    (r' did not acknowledge the lead transfer', 'lead transfer not acknowledged',
     'confirm the lead, then `crosstalk resume`'),
    (r'^no (?:healthy|usable) CLI|^no CLI can execute|^direct mode: .* protected', 'no CLI with usable capacity',
     'wait for capacity, then `crosstalk resume`'),
    (r' returned no usable plan', 'lead returned no usable plan',
     'rephrase the goal or `crosstalk resume` to re-plan'),
    (r'^\w+ blocked: ', 'lead reported BLOCKED while planning (question not shown)',
     'read it with `crosstalk status`, clarify the goal, then `crosstalk resume`'),
    (r'\(quota limit\)', 'provider quota limit',
     'wait for capacity, then `crosstalk resume`'),
    (r'\(timeout\)', 'agent call timed out', 'check the CLI, then `crosstalk resume`'),
    (r'\(exit -?\d+\)|\(empty reply\)', 'agent call failed', 'check the CLI, then `crosstalk resume`'),
    (r'review of .* (?:gave no clear verdict|failed again)', 'review did not pass',
     'read the diff, then fix by hand or `crosstalk resume`'),
)


class Malformed(Exception):
    pass


# ---------- reading ----------

def checkpoint_path(project):
    from . import orchestrate           # same path rules as run/status; importing it has no side effects
    return orchestrate.run_dir(project) / 'state.json'


def read_checkpoint(path):
    """-> dict, None if missing; raises Malformed if unreadable, oversized or not a JSON object."""
    path = Path(path)
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_BYTES:
            raise Malformed('checkpoint is larger than expected')
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise Malformed(f'checkpoint unreadable ({type(e).__name__})')
    except ValueError:
        raise Malformed('checkpoint is not valid JSON')
    if not isinstance(data, dict):
        raise Malformed('checkpoint is not a JSON object')
    return data


def archived_count(path):
    try:
        return sum(1 for p in Path(path).parent.glob('state.*.json') if re.fullmatch(r'state\.\d+\.json', p.name))
    except OSError:
        return None


# ---------- typed field access (wrong types become unknown, never guessed) ----------

def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else None


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _agent(v):
    return v if v in AGENTS else None


def _enum(v, allowed):
    return v if v in allowed else None


def _bool(v):
    return v if isinstance(v, bool) else None


# ---------- building the report ----------

def touched_count(t):
    """(exact count or None, lower bound or None) of changed paths; names are never shown.
    A missing `touched` means not recorded, so unknown: legacy checkpoints lack the field and current
    runs leave it out when nothing changed, and the two cannot be told apart. A known zero comes only
    from an explicit dict with an empty paths list, more == 0 and unknown not True.
    orchestrate keeps up to 20 distinct paths; overflow (`more`) may count a path twice across attempts
    and `unknown` means the project was too large to compare, so neither is an exact count."""
    if t is None:
        return None, None
    if not isinstance(t, dict) or not isinstance(t.get('paths'), list):
        return None, None
    listed = len(t['paths'])
    more = _count(t.get('more'))
    if more == 0 and t.get('unknown') is not True:
        return listed, listed
    return None, listed


def step_record(i, s):
    if not isinstance(s, dict):
        return dict(id=i, state=None, kind=None, size=None, owner=None, attempts=None, fallbacks=None,
                    reworks=None, verification=None, files_changed=None, files_changed_at_least=None,
                    files_changed_known=False, malformed=True)
    sid = _count(s.get('id'))
    rec = dict(id=sid if sid else i, state=_enum(s.get('state'), STEP_STATES),
               kind=_enum(s.get('kind', 'write'), ('read', 'write')),   # pre-dependency checkpoints: write
               size=_enum(s.get('size'), ('small', 'substantial')), owner=_agent(s.get('owner')),
               attempts=_count(s.get('attempts')), fallbacks=_count(s.get('fallbacks')),
               reworks=_count(s.get('reworks')), verification=None, files_changed=None)
    if rec['kind'] == 'read':        # read steps carry no file snapshot: not applicable, not zero
        rec['files_changed'] = rec['files_changed_at_least'] = rec['files_changed_known'] = None
    else:
        rec['files_changed'], rec['files_changed_at_least'] = touched_count(s.get('touched'))
        rec['files_changed_known'] = rec['files_changed'] is not None
    v = s.get('verification')
    if rec['kind'] == 'write':
        rec['verification'] = verification_record(v)
    return rec


def verification_record(v):
    """Agent claim vs independent check. The claim text and check command are not kept."""
    if not isinstance(v, dict):      # None: no verification recorded yet (or a pre-M1 checkpoint)
        none = v is None
        return dict(claimed=None if none else UNKNOWN, level='none' if none else UNKNOWN, check=None,
                    check_exit=None, check_secs=None, files_changed_during_check=None)
    c = v.get('check')
    rec = dict(claimed=_enum(v.get('reported'), ('pass', 'fail', 'unclear', 'missing')) or UNKNOWN,
               level=_enum(v.get('level'), ('independent', 'agent-reported')) or UNKNOWN,
               check=None, check_exit=None, check_secs=None, files_changed_during_check=None)
    if isinstance(c, dict):
        rec.update(check=_enum(c.get('status'), ('pass', 'fail', 'timeout', 'missing', 'error')) or UNKNOWN,
                   check_exit=c.get('exit') if isinstance(c.get('exit'), int) and not isinstance(c.get('exit'), bool)
                   else None,
                   check_secs=_num(c.get('secs')), files_changed_during_check=_bool(c.get('files_changed')))
    elif c is not None:
        rec['check'] = UNKNOWN
    return rec


def _sum(vals):
    """Exact sum, or None when any value is unknown (no partial totals presented as complete)."""
    vals = list(vals)
    return None if any(v is None for v in vals) else sum(vals)


def files_summary(steps):
    """File totals over write steps (and steps of unknown kind); read steps are excluded, not zero.
    total: exact only when every such step has a known count. at_least: sum of known lower bounds."""
    f = [s for s in steps if s['kind'] != 'read']
    total = _sum(s['files_changed'] for s in f)
    at_least = sum(s['files_changed_at_least'] or 0 for s in f)
    evidence = dict(recorded=sum(1 for s in f if s['files_changed_known']),
                    missing=sum(1 for s in f if not s['files_changed_known']),
                    read_steps_excluded=len(steps) - len(f))
    return total, at_least, evidence


def tally(values):
    out = {}
    for v in values:
        k = v if v is not None else UNKNOWN
        out[k] = out.get(k, 0) + 1
    return out


def verification_summary(steps):
    w = [s for s in steps if s['kind'] == 'write']
    out = dict(write_steps=len(w), independent_pass=0, check_failed=0, agent_reported_pass_only=0,
               claim_not_pass=0, no_record=0, unknown=0, claim_contradicted_by_check=0)
    for s in w:
        v = s['verification'] or {}
        claim, chk = v.get('claimed'), v.get('check')
        if chk == 'pass':
            out['independent_pass'] += 1
        elif chk in ('fail', 'timeout', 'missing', 'error'):
            out['check_failed'] += 1
        elif chk == UNKNOWN or claim == UNKNOWN:
            out['unknown'] += 1
        elif v.get('level') == 'none':
            out['no_record'] += 1
        elif claim == 'pass':
            out['agent_reported_pass_only'] += 1
        else:
            out['claim_not_pass'] += 1
        if claim == 'pass' and chk in ('fail', 'timeout'):
            out['claim_contradicted_by_check'] += 1
    return out


def blocker_and_next(status, steps, pause_reason):
    """Derived from structured state first, then from a classified pause reason. Never echoes text."""
    if status == 'done':
        return None, 'none pending: review the changes before you commit'

    def first(state):
        return next((s for s in steps if s['state'] == state), None)
    s = first('interrupted')
    if s:
        return (f'step {s["id"]} was interrupted mid-write and may have left partial changes',
                'inspect the working tree, then `crosstalk resume --continue-interrupted`')
    s = first('unverified')
    if s:
        chk = (s['verification'] or {}).get('check')
        why = f'its independent check {chk}' if chk and chk != 'pass' else 'verification did not pass'
        return (f'step {s["id"]} is not verified ({why}); changes kept',
                'inspect and fix, then `crosstalk resume` (with --check "<command>" to verify independently)')
    s = first('blocked')
    if s:
        return (f'step {s["id"]}: an agent reported BLOCKED (question not shown here)',
                'read it with `crosstalk status`, then `crosstalk resume --answer "..."`')
    if isinstance(pause_reason, str) and pause_reason and status == 'paused':
        for rx, kind, nxt in PAUSE_KINDS:
            if re.search(rx, pause_reason):
                return kind, nxt
        return 'paused (reason is free text and not shown)', 'read it with `crosstalk status`, then decide'
    s = first('check') or first('checking')
    if s:
        return f'step {s["id"]} awaits its independent check', '`crosstalk resume` (re-runs only the check)'
    s = first('review') or first('reviewing') or first('rework')
    if s:
        return f'step {s["id"]} awaits review or rework', '`crosstalk resume`'
    if status == 'paused':
        return 'paused (no reason recorded)', '`crosstalk status`, then `crosstalk resume`'
    if status in ('running', 'planning'):
        return None, 'recorded as in progress; watch with `crosstalk status`'
    return UNKNOWN, '`crosstalk status`'


def lock_state(path):
    """'held' when a live process holds the run lock, 'none' when absent, else unknown. Read-only."""
    from . import orchestrate
    lock = Path(path).parent / 'lock'
    try:
        if not lock.exists():
            return 'none'
        pid = json.loads(lock.read_text()).get('pid')
        if isinstance(pid, int) and pid > 0:
            return 'held' if orchestrate._alive(pid) else 'stale'
    except (OSError, ValueError, AttributeError):
        pass
    return UNKNOWN


def build(st, now=None, archived=None, lock=None):
    now = time.time() if now is None else now
    raw_steps = st.get('steps')
    steps_ok = isinstance(raw_steps, list)
    steps = [step_record(i, s) for i, s in enumerate(raw_steps if steps_ok else [], 1)]
    status = _enum(st.get('status'), RUN_STATES)
    created, updated = _num(st.get('created_at')), _num(st.get('updated_at'))
    elapsed = updated - created if created is not None and updated is not None and updated >= created else None
    blocks = st.get('blocks')
    running = st.get('running')
    blocker, nxt = blocker_and_next(status, steps, st.get('pause_reason'))
    chk = st.get('check')
    pause = st.get('pause_reason')
    files_total, files_min, files_ev = files_summary(steps)
    return dict(
        report_version=1,
        outcome=status or UNKNOWN,
        provisional_lead=bool(st.get('provisional_lead')),
        lock=lock or UNKNOWN,
        lead=_agent(st.get('lead')) or UNKNOWN,
        preferred=_enum(st.get('preferred'), AGENTS + ('auto',)) or UNKNOWN,
        owner=_agent(st.get('owner')) or ('none' if st.get('owner') is None else UNKNOWN),
        running=sorted(a for a in running if a in AGENTS + ('check',)) if isinstance(running, dict) else [],
        mode=('direct' if st.get('direct') is True else 'parallel' if st.get('parallel') is True
              else 'serial' if st.get('parallel') is False else UNKNOWN),
        transfers_acknowledged=_count(st.get('transfers')),
        quota_blocked_agents=sorted(a for a in blocks if a in AGENTS) if isinstance(blocks, dict) else None,
        user_check='set' if isinstance(chk, dict) else 'none' if chk is None else UNKNOWN,
        steps_total=len(steps) if steps_ok else None,
        steps_by_state=tally(s['state'] for s in steps),
        steps_by_kind=tally(s['kind'] for s in steps),
        malformed_steps=sum(1 for s in steps if s.get('malformed')),
        verification=verification_summary(steps),
        attempts_total=_sum(s['attempts'] for s in steps),
        quota_fallbacks_total=_sum(s['fallbacks'] for s in steps),
        reworks_total=_sum(s['reworks'] for s in steps),
        files_changed_total=files_total if steps_ok else None,
        files_changed_at_least=files_min if steps_ok else None,
        files_changed_evidence=files_ev if steps_ok else None,
        elapsed_secs=round(elapsed, 1) if elapsed is not None else None,
        elapsed_basis='first checkpoint write to last checkpoint write' if elapsed is not None else None,
        last_write_age_secs=round(now - updated, 1) if updated is not None and now >= updated else None,
        paused_reason_recorded=bool(pause) if isinstance(pause, str) else False,
        blocker=blocker,
        next_safe_action=nxt,
        archived_runs=archived,
        steps=[{k: v for k, v in s.items() if k != 'malformed'} for s in steps],
        not_recorded=list(NOT_RECORDED),
    )


# ---------- rendering ----------

def dur(secs):
    if secs is None:
        return UNKNOWN
    secs = int(round(secs))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f'{h}h {m:02d}m' if h else f'{m}m {s:02d}s' if m else f'{s}s'


def _n(v):
    return UNKNOWN if v is None else str(v)


def _tally_text(d, order):
    keys = [k for k in order if k in d] + sorted(k for k in d if k not in order)
    return ' · '.join(f'{k} {d[k]}' for k in keys) or 'none'


def text(r):
    lines = []
    lead = r['lead'] + (' (provisional)' if r['provisional_lead'] else '')
    lines.append(f'outcome: {r["outcome"]}' + (' · lock held by a live run' if r['lock'] == 'held' else ''))
    lines.append(f'lead: {lead} (preferred {r["preferred"]}) · owner: {r["owner"]}'
                 + (f' · running: {", ".join(r["running"])}' if r['running'] else '')
                 + f' · mode: {r["mode"]}')
    lines.append(f'transfers: {_n(r["transfers_acknowledged"])} acknowledged · quota-blocked: '
                 + (', '.join(r['quota_blocked_agents']) or 'none' if r['quota_blocked_agents'] is not None
                    else UNKNOWN))
    age = f' (last write {dur(r["last_write_age_secs"])} ago)' if r['last_write_age_secs'] is not None else ''
    lines.append(f'elapsed: {dur(r["elapsed_secs"])}'
                 + (f', {r["elapsed_basis"]}' if r['elapsed_secs'] is not None else ', not recorded') + age)
    if r['steps_total'] is None:
        lines.append('steps: unknown (step list missing or malformed)')
    else:
        lines.append(f'steps: {r["steps_total"]} ({_tally_text(r["steps_by_kind"], ("write", "read"))}) · '
                     + _tally_text(r['steps_by_state'], STEP_STATES)
                     + (f' · malformed {r["malformed_steps"]}' if r['malformed_steps'] else ''))
    v = r['verification']
    if v['write_steps']:
        parts = [f'independent check pass {v["independent_pass"]}', f'check failed {v["check_failed"]}',
                 f'agent-reported pass only {v["agent_reported_pass_only"]}',
                 f'claim not pass {v["claim_not_pass"]}', f'no record {v["no_record"]}']
        if v['unknown']:
            parts.append(f'unknown {v["unknown"]}')
        if v['claim_contradicted_by_check']:
            parts.append(f'claimed pass but check failed {v["claim_contradicted_by_check"]}')
        lines.append(f'verified vs claims ({v["write_steps"]} write): ' + ' · '.join(parts))
    if r['files_changed_total'] is not None:
        files = f'files changed {r["files_changed_total"]}'
    elif r['files_changed_at_least']:
        files = f'files changed at least {r["files_changed_at_least"]} (exact count unknown)'
    else:
        files = 'files changed unknown'
    ev = r['files_changed_evidence']
    if ev and ev['missing']:
        files += f' (no file evidence for {ev["missing"]} of {ev["recorded"] + ev["missing"]} write steps)'
    lines.append(f'user check: {r["user_check"]} · attempts {_n(r["attempts_total"])} · quota fallbacks '
                 f'{_n(r["quota_fallbacks_total"])} · reworks {_n(r["reworks_total"])} · {files}')
    for s in r['steps']:
        bits = [f'  {s["id"]}. {_n(s["state"]):11} {_n(s["kind"]):5} {_n(s["size"]):11}',
                f'owner {s["owner"] or "-"}', f'attempts {_n(s["attempts"])}']
        if s['fallbacks']:
            bits.append(f'fallbacks {s["fallbacks"]}')
        if s['reworks']:
            bits.append(f'reworks {s["reworks"]}')
        sv = s['verification']
        if sv:
            vb = f'claimed {sv["claimed"]}'
            if sv['check']:
                vb += f', check {sv["check"]}' + (f' exit {sv["check_exit"]}' if sv['check_exit'] is not None else '')
                vb += f' {sv["check_secs"]:g}s' if sv['check_secs'] is not None else ''
            bits.append(vb)
        if s['kind'] == 'read':
            pass                                 # no file snapshot for read steps
        elif s['files_changed'] is not None:
            bits.append(f'files {s["files_changed"]}')
        elif s['files_changed_at_least']:
            bits.append(f'files >= {s["files_changed_at_least"]}')
        else:
            bits.append('files unknown')
        lines.append(' · '.join(bits))
    lines.append(f'blocker: {r["blocker"] or "none"}')
    lines.append(f'next safe action: {r["next_safe_action"]}')
    if r['archived_runs']:
        lines.append(f'earlier runs archived: {r["archived_runs"]} (not summarized)')
    lines.append(f'not recorded: {", ".join(r["not_recorded"])}')
    return '\n'.join(lines)


def error_doc(code, message):
    return dict(report_version=1, error=code, message=message)


# ---------- CLI ----------

def main(argv=None, out=print):
    ap = argparse.ArgumentParser(prog='crosstalk report',
                                 description='Read-only summary of the coordinated run checkpoint for a project. '
                                             'No agent or model is called; nothing is written.')
    ap.add_argument('--project', default='.', help='project directory (default: current directory)')
    ap.add_argument('--json', action='store_true', help='machine-readable JSON')
    a = ap.parse_args(argv)

    def fail(code, msg, rc):
        out(json.dumps(error_doc(code, msg), indent=1) if a.json else f'crosstalk report: {msg}')
        return rc
    try:
        path = checkpoint_path(a.project)
    except Exception as e:           # e.g. state dir inside the project (orchestrate.Refused)
        return fail('state_dir', f'checkpoint location unavailable ({type(e).__name__})', 2)
    try:
        st = read_checkpoint(path)
    except Malformed as e:
        return fail('malformed', str(e), 2)
    if st is None:
        return fail('no_checkpoint', 'no coordinated run checkpoint for this project', 1)
    r = build(st, archived=archived_count(path), lock=lock_state(path))
    out(json.dumps(r, indent=1, sort_keys=False) if a.json else text(r))
    return 0


if __name__ == '__main__':          # pragma: no cover
    sys.exit(main())
