"""`crosstalk doctor [--project DIR] [--json] [--probe]`: a read-only check of the local setup.

Reports CLI paths, the state of every quota window, Claude status line conflicts and whether the run
checkpoint and HANDOFF.md can be read. It writes nothing, starts no agent or model and uses no
network. Only --probe starts a process: one `agy usage --json` quota query. File contents are never
shown; a status line is reduced to its command name. Missing data stays absent or unknown.

Levels: ok | info (nothing to fix) | warn | fail. Exit code: 0 no warn or fail, 1 warn, 2 fail.
"""
import argparse
import glob
import json
import math
import os
import re
import shlex
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from . import agy_usage, report, usage

WINDOWS = ('five_hour', 'seven_day')
CODEX_SOURCE = 'codex rollout'
CLAUDE_SOURCE = 'claude status line cache'
AGY_SOURCE = 'agy usage'
CLOCK_SKEW = 60       # seconds a capture time may lie in the future
HOOK_RE = re.compile(r'-m\s+crosstalk\.usage\s+statusline\b')
ASSIGN_RE = re.compile(r'[A-Za-z_]\w*=')
NAME_RE = re.compile(r'[A-Za-z0-9._+-]{1,40}')
MARK = {'ok': 'ok', 'info': '-', 'warn': 'WARN', 'fail': 'FAIL'}


# ---------- CLIs ----------

def check_clis():
    from . import orchestrate
    out = []
    for name in ('codex', 'claude', 'agy'):
        var = f'CROSSTALK_{name.upper()}_BIN'
        override = name != 'agy' and bool(os.environ.get(var))     # nothing reads an agy override
        path = shutil.which('agy') if name == 'agy' else orchestrate.binary(name)
        level = 'ok' if path else 'warn' if name == 'agy' else 'fail'
        note = '' if path else f'{var} does not name an executable' if override else 'not found on PATH'
        out.append(dict(name=name, level=level, state='found' if path else 'missing', path=path,
                        override=var if override else None, note=note))
    return out


# ---------- quota windows ----------

def _finite(v):
    return v if v is not None and math.isfinite(v) else None


def quota(agent, window, entry, now, source, note='', state=None, need_reset=True):
    """One window. `entry` is a raw {'pct','resets_at','seen_at'} reading that may be expired or
    incomplete, or None (absent unless `state` says otherwise)."""
    r = dict(agent=agent, window=window, level='warn', state=state or 'absent', left_pct=None,
             age_seconds=None, stale=None, resets_at=None, source=source, note=note)
    if not entry:
        return r
    pct, reset, seen = entry.get('pct'), _finite(entry.get('resets_at')), _finite(entry.get('seen_at'))
    notes = [note] if note else []
    if not seen:
        notes.append('capture time unknown')
    elif seen > now + CLOCK_SKEW:
        notes.append('capture time is in the future')
        seen = None
    age = max(0, int(now - seen)) if seen else None
    stale = age is None or usage.is_stale(entry, now)
    r.update(age_seconds=age, stale=stale, resets_at=reset)
    if pct is None or (reset is None and need_reset):
        r['state'] = 'malformed'
        notes.append('no usable percentage' if pct is None else 'no usable reset time')
    elif reset is not None and reset <= now:
        r['state'] = 'expired'               # the percentage belongs to a past window: not reported
    else:
        r['left_pct'] = round(100.0 - pct, 2)
        r['state'] = 'exhausted' if pct >= 100 else 'stale' if stale else 'ok'
        r['level'] = 'ok' if r['state'] == 'ok' else 'warn'
        if r['level'] == 'ok' and r['left_pct'] <= usage.WARN_LEFT:     # the same lines coordinated runs use
            r['level'] = 'warn'
            notes.append(f'at or below the {usage.PROTECT_LEFT:g}% protect line: coordinated runs pause'
                         if r['left_pct'] <= usage.PROTECT_LEFT else
                         f'at or below the {usage.WARN_LEFT:g}% warn line: a run hands over the lead')
    r['note'] = '; '.join(notes)
    return r


def codex_raw():
    """({window: newest raw entry}, note). Unlike usage.codex_windows, expired entries are kept."""
    files = []
    for f in glob.glob(str(usage.CODEX_HOME / 'sessions/*/*/*/rollout-*.jsonl')):
        try:
            files.append((os.path.getmtime(f), f))
        except OSError:
            continue
    newest = [f for _, f in sorted(files)[-usage.FILES:]]
    if not newest:
        return {}, 'no Codex rollout files'
    out = usage.codex_merge(newest)              # the same readings and veto as every other reader
    bad = sum(not os.access(f, os.R_OK) for f in newest)
    return out, f'{bad} of the newest {len(newest)} rollout files unreadable' if bad else ''


def _no_constant(name):
    raise ValueError(name)           # NaN and Infinity are not JSON


def claude_raw():
    """({window: raw entry}, {window: state when there is no entry}, note)."""
    bad = dict.fromkeys(WINDOWS, 'malformed')
    try:
        d = json.loads(usage.claude_cache_path().read_text(encoding='utf-8'), parse_constant=_no_constant)
    except FileNotFoundError:
        return {}, {}, 'no Claude usage cache'
    except OSError as e:
        return {}, bad, f'Claude usage cache unreadable ({type(e).__name__})'
    except ValueError:
        return {}, bad, 'Claude usage cache is not valid JSON'
    if not isinstance(d, dict):
        return {}, bad, 'Claude usage cache is not a JSON object'
    out, states = {}, {}
    for name in WINDOWS:
        b = d.get(name)
        if isinstance(b, dict):
            per_window = 'version' in d          # as usage reads it: only unversioned files share one time
            top = None if per_window else usage._epoch(d.get('captured_at'))
            out[name] = dict(usage._claude_block(b), seen_at=usage._epoch(b.get('captured_at')) or top)
        elif b is not None:
            states[name] = 'malformed'
    return out, states, ''


def check_quotas(now, probe=False):
    codex, codex_note = codex_raw()
    claude, claude_states, claude_note = claude_raw()
    out = []
    for agent, raw, states, note, source in (('codex', codex, {}, codex_note, CODEX_SOURCE),
                                             ('claude', claude, claude_states, claude_note, CLAUDE_SOURCE)):
        for window in WINDOWS:
            r = quota(agent, window, raw.get(window), now, source, note, states.get(window))
            if window == 'five_hour':
                r = _limit_hit(agent, r, raw.get(window), now)
            out.append(r)
    out.append(check_agy(now, probe))
    return out


def _limit_hit(agent, r, entry, now):
    """A confirmed 5-hour limit error beats the regular reading, as in usage.snapshot()."""
    hit = usage.exhausted(agent, now, usage._valid(entry, now))
    if hit:
        reset = _finite(hit['resets_at'])
        return dict(r, level='warn', state='exhausted', left_pct=0.0, stale=False, resets_at=reset,
                    age_seconds=max(0, int(now - hit['marked_at'])), source='confirmed limit error',
                    note='' if reset else 'reset unknown')
    if os.path.lexists(usage.override_path(agent)) and usage._read_override(agent) is None:
        note = 'saved limit record is unreadable or malformed and is ignored'
        return dict(r, level='warn', note='; '.join(n for n in (r['note'], note) if n))
    return r


def check_agy(now, probe):
    if not probe:
        return dict(quota('agy', 'seven_day', None, now, AGY_SOURCE, 'not checked; use --probe', 'unknown'),
                    level='info')
    entry, reason = agy_usage.diagnose(now=now)
    if entry:
        note = '' if entry.get('resets_at') else 'reset unknown'
        return quota('agy', 'seven_day', entry, now, AGY_SOURCE, note, need_reset=False)
    state = {agy_usage.ABSENT: 'absent', agy_usage.NO_BUCKET: 'absent', agy_usage.BAD_BUCKET: 'malformed',
             agy_usage.UNPARSEABLE: 'malformed'}.get(reason, 'unknown')
    return quota('agy', 'seven_day', None, now, AGY_SOURCE,
                 'agy not found on PATH' if reason == agy_usage.ABSENT else f'probe: {reason}', state)


def check_freshness():
    """The coordinator's own freshness limit can be changed by an environment variable."""
    from . import orchestrate
    same = orchestrate.FRESH == usage.STALE
    return dict(level='ok' if same else 'warn', stale_after_seconds=usage.STALE,
                coordinator_fresh_seconds=_finite(orchestrate.FRESH),
                note='' if same else 'CROSSTALK_USAGE_FRESH_SECS makes the coordinator use a different limit')


# ---------- Claude status line ----------

def command_name(cmd):
    """Only the program's base name. Arguments, directories and variable values are never returned."""
    unnamed = '(unnamed command)'
    try:
        words = shlex.split(cmd)
    except ValueError:
        return unnamed
    for w in words:
        if ASSIGN_RE.match(w):
            if '$(' in w or '`' in w:
                return unnamed
            continue
        name = w.rsplit('/', 1)[-1]
        return name if NAME_RE.fullmatch(name) else unnamed
    return unnamed


def settings_files(project):
    """(scope, path), lowest precedence first. The same file is listed once."""
    home = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude').expanduser()
    out, seen = [], set()
    for scope, p in (('user', home / 'settings.json'),
                     ('project', project / '.claude' / 'settings.json'),
                     ('project local', project / '.claude' / 'settings.local.json')):
        real = os.path.realpath(p)
        if real not in seen:
            seen.add(real)
            out.append((scope, p))
    return out


def read_status_line(path):
    """{'state', 'command'}: absent | unreadable | malformed | not set | crosstalk | other."""
    def r(state, command=None):
        return dict(state=state, command=command)
    try:
        d = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return r('absent')
    except OSError:
        return r('unreadable')
    except ValueError:
        return r('malformed')
    if not isinstance(d, dict):
        return r('malformed')
    line = d.get('statusLine')
    if line is None:
        return r('not set')
    cmd = line.get('command') if isinstance(line, dict) else None
    if not isinstance(cmd, str) or not cmd.strip():
        return r('malformed')
    return r('crosstalk' if HOOK_RE.search(cmd) else 'other', command_name(cmd))


def check_status_line(project):
    files = [dict(scope=scope, **read_status_line(p)) for scope, p in settings_files(project)]
    active = [f for f in files if f['state'] in ('crosstalk', 'other')]
    eff = active[-1] if active else None
    notes = [f'{f["scope"]} settings {f["state"]}' for f in files if f['state'] in ('unreadable', 'malformed')]
    if eff is None:
        notes.append('no status line found, so Claude quota readings are not cached')
    elif eff['state'] == 'other':
        over = any(f['state'] == 'crosstalk' for f in active)
        notes.append(f'{eff["scope"]} settings use `{eff["command"]}`'
                     + (' instead of the crosstalk hook set elsewhere' if over else ', not the crosstalk hook')
                     + '; quota readings are cached only if it passes its input on')
    return dict(level='warn' if notes else 'ok', effective_scope=eff and eff['scope'], files=files,
                note='; '.join(notes))


# ---------- workflow files ----------

def check_checkpoint(project):
    try:
        path = report.checkpoint_path(project)
    except Exception as e:           # e.g. state dir inside the project (orchestrate.Refused)
        return dict(level='fail', state='unavailable', note=f'checkpoint location unusable ({type(e).__name__})')
    try:
        found = report.read_checkpoint(path) is not None
    except report.Malformed as e:
        return dict(level='fail', state='unreadable', note=str(e))
    return dict(level='ok', state='readable', note='') if found else \
        dict(level='info', state='absent', note='no coordinated run for this project')


def check_handoff(project):
    path = project / 'HANDOFF.md'
    if not os.path.lexists(path):
        return dict(level='info', state='absent', note='')
    if not path.is_file():           # also keeps a FIFO from blocking the read
        return dict(level='fail', state='unreadable', note='not a regular file')
    try:
        path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as e:
        return dict(level='fail', state='unreadable', note=type(e).__name__)
    return dict(level='ok', state='readable', note='')


# ---------- report ----------

def build(project, now=None, probe=False):
    now = time.time() if now is None else now
    project = Path(project).resolve()
    r = dict(doctor_version=1, status=None, exit_code=None, project=str(project), probed=probe,
             clis=check_clis(), quotas=check_quotas(now, probe), freshness=check_freshness(),
             status_line=check_status_line(project), checkpoint=check_checkpoint(project),
             handoff=check_handoff(project))
    levels = [x['level'] for x in r['clis'] + r['quotas']]
    levels += [r[k]['level'] for k in ('freshness', 'status_line', 'checkpoint', 'handoff')]
    code = 2 if 'fail' in levels else 1 if 'warn' in levels else 0
    r.update(status=('ok', 'warnings', 'failures')[code], exit_code=code)
    return r


def _age(secs):
    if secs is None:
        return 'age unknown'
    for size, unit in ((86400, 'd'), (3600, 'h'), (60, 'm')):
        if secs >= size:
            return f'{secs // size}{unit} old'
    return f'{secs}s old'


def _when(ts):
    try:
        return datetime.fromtimestamp(ts).strftime('%a %Y-%m-%d %H:%M')
    except (OverflowError, OSError, ValueError):
        return 'unknown'


def text(r):
    def row(level, label, *bits):
        return f'  {MARK[level]:4}  {label:15} ' + ' · '.join(b for b in bits if b)
    lines = [f'crosstalk doctor · {r["project"]}', '', 'CLIs']
    for c in r['clis']:
        lines.append(row(c['level'], c['name'], c['path'] or 'missing',
                         f'from {c["override"]}' if c['override'] else '', c['note']))
    lines += ['', 'Quota windows']
    for q in r['quotas']:
        seen = q['stale'] is not None            # there was a reading, whatever its state
        lines.append(row(q['level'], f'{q["agent"]} {"5h" if q["window"] == "five_hour" else "weekly"}', q['state'],
                         f'{q["left_pct"]:.0f}% left' if q['left_pct'] is not None else '',
                         _age(q['age_seconds']) if seen else '',
                         f'{"reset passed" if q["state"] == "expired" else "resets"} {_when(q["resets_at"])}'
                         if q['resets_at'] else '', q['source'], q['note']))
    f = r['freshness']
    lines.append(row(f['level'], 'stale after', f'{f["stale_after_seconds"]}s', f['note']))
    s = r['status_line']
    lines += ['', 'Claude status line']
    for x in s['files']:
        lines.append(f'        {x["scope"]:15} {x["state"]}' + (f' ({x["command"]})' if x['command'] else ''))
    lines.append(row(s['level'], 'result', s['note'] or 'crosstalk hook active'))
    lines += ['', 'Workflow files']
    for key, label in (('checkpoint', 'run checkpoint'), ('handoff', 'HANDOFF.md')):
        lines.append(row(r[key]['level'], label, r[key]['state'], r[key]['note']))
    return '\n'.join(lines + ['', f'result: {r["status"]}'])


def main(argv=None, out=print):
    ap = argparse.ArgumentParser(prog='crosstalk doctor',
                                 description='Read-only check of CLIs, quota readings, the Claude status line and '
                                             'workflow files. Writes nothing and starts no agent or model.',
                                 epilog='exit codes: 0 ok, 1 warnings, 2 failures')
    ap.add_argument('--project', default='.', help='project directory (default: current directory)')
    ap.add_argument('--json', action='store_true', help='print one JSON object')
    ap.add_argument('--probe', action='store_true',
                    help='also run `agy usage --json` once (a quota query, never a prompt)')
    a = ap.parse_args(argv)

    def fail(code, msg):
        out(json.dumps(dict(doctor_version=1, status='failures', exit_code=2, error=code, message=msg), indent=1)
            if a.json else f'crosstalk doctor: {msg}')
        return 2
    if not Path(a.project).is_dir():
        return fail('project', 'project directory not found')
    try:
        from . import orchestrate     # noqa: F401 - reads numeric settings from the environment on import
    except ValueError:
        return fail('environment', 'CROSSTALK_USAGE_FRESH_SECS, CROSSTALK_STEP_TIMEOUT or '
                                   'CROSSTALK_PROBE_TIMEOUT is not a number')
    r = build(a.project, probe=a.probe)
    out(json.dumps(r, indent=1, allow_nan=False) if a.json else text(r))
    return r['exit_code']


if __name__ == '__main__':          # pragma: no cover
    sys.exit(main())
