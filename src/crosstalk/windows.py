"""Five-hour quota history: per-agent native windows plus a shared session timeline.

record(snapshot) stores what usage.snapshot() actually observed. A window is identified by the
provider's own 5h reset time (its "reset ID"); nothing is invented: no window is opened at a reset
until a provider reports the next one, no 100% is assumed, and Antigravity (weekly quota only) gets
no 5h window. Each window keeps a bounded list of readings (time, % used), so we know the latest and
lowest trustworthy reading, its age, and whether a closed window's figure was the last one seen or a
confirmed final (0% left).

Sessions are the shared timeline. They follow the Codex windows first; any time covered only by
another agent's window (a head or tail around Codex, or no Codex at all) becomes its own session
for exactly the uncovered portion. Sessions never overlap and together cover every observed
window, and the timeline is recomputed from the stored windows on every report, so a window that
appears later reshapes it without leaving gaps. Usage from an agent whose windows are offset is
split by reading: each increase between two readings counts once, in the session of the later
reading.

Summaries use structured evidence only: run checkpoints (step counts by owner, status and the
generic next action from `crosstalk report`), public scout labels and the user's own `--done`
notes. No prompts, step titles, agent output or transcripts are stored, and nothing calls a model.
A session with no change is called idle only when evidence was actually checked during it;
otherwise the summary says the history is missing. Goals, focus, handoff and done notes are short
text the user enters. Notes are stored by timestamp, not by session, so they stay attached to
whichever session covers their time when the timeline changes. State is one private JSON file
outside the repo, written atomically under a lock and bounded in size.
"""
import argparse
import json
import os
import re
import stat
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .timefmt import bounded
from .safetext import strip_controls

AGENTS = ('codex', 'claude')
ANCHOR = 'codex'
NATIVE_5H = {'codex', 'claude'}          # agy reports a weekly bucket only
WINDOW = 5 * 3600
SKEW = 120                               # seconds of reset jitter treated as the same window
STALE = 600                              # matches usage.STALE
PROTECT_LEFT = 10.0                      # matches usage.PROTECT_LEFT
FUTURE_SKEW = 300
MAX_WINDOWS = 120
MAX_READINGS = 48
MAX_SAMPLES = 240
MAX_SESSIONS = 60
MAX_NOTES = 120
GOAL_DAYS = 14
MAX_GOALS = 10
MAX_DONE = 6                             # done notes per annotation and shown per session
DONE_CHARS = 400                         # bound on the done text inside one summary
TEXT_MAX = 160
MAX_RUNS = 8
RUN_MAX_BYTES = 5_000_000
STATE_MAX_BYTES = 2_000_000
BAD_KEPT = 3                             # unreadable history files kept aside (windows.json.bad-<time>)
CTRL = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x1f\x7f]')


# ---------- state ----------

def state_dir():
    from . import orchestrate        # same root as run checkpoints (outside the repo)
    return orchestrate.state_root()


def _paths():
    d = state_dir()
    return d, d / 'windows.json', d / 'windows.lock'


def _empty():
    return {'v': 1, 'windows': [], 'samples': [], 'notes': [], 'goals': {}}


def _note(n, t=None):
    """A sanitized note entry {t, focus?, handoff?, done?}, or None."""
    if not isinstance(n, dict):
        return None
    t = _num(n.get('t')) if t is None else t
    if t is None:
        return None
    out = {'t': t}
    for k in ('focus', 'handoff'):
        if isinstance(n.get(k), str):
            out[k] = clean(n[k])
    if isinstance(n.get('done'), list):
        done = [clean(d) for d in n['done'] if isinstance(d, str) and clean(d)]
        if done:
            out['done'] = done[:MAX_DONE]
    return out if len(out) > 1 else None


def _load_notes(raw):
    """Timestamped notes. Older state keyed notes by session ('agent:end' or 'next'); each keeps
    its own annotation time (or the end of its session) so it lands in the same place."""
    out = []
    if isinstance(raw, list):
        out = [n for n in (_note(x) for x in raw) if n]
    elif isinstance(raw, dict):
        for key, n in raw.items():
            t = _num(n.get('t')) if isinstance(n, dict) else None
            if t is None:
                try:
                    t = float(str(key).rsplit(':', 1)[1]) - 1
                except (IndexError, ValueError):
                    continue
            n = _note(n, t)
            if n:
                out.append(n)
    return sorted(out, key=lambda n: n['t'])


def _unusable(why):
    """An empty history that remembers why the file on disk could not be used: it is moved aside, never
    written over, before anything new is saved."""
    out = _empty()
    out['_bad'] = why
    return out


MAX_CREDIT = 1e6     # % carried by one reading after compaction; far above anything real, far below overflow


def _is_reading(r):
    """[time, % used (0-100), kind] plus, after compaction, the % a dropped neighbour carried onto it."""
    return (isinstance(r, list) and len(r) in (3, 4) and _time(r[0]) and _num(r[1]) is not None
            and 0 <= r[1] <= 100 and (len(r) == 3 or (_num(r[3]) is not None and 0 <= r[3] <= MAX_CREDIT)))


def _time(v):
    """A saved Unix time the report can format: after 1970, before 3000 (never year 59009)."""
    return bounded(_num(v)) is not None


def _opt(v, kind):
    return v is None or isinstance(v, kind)


def _run_ok(r):
    """A saved run summary as _runs() writes it (the report reads every one of these fields)."""
    if not isinstance(r, dict):
        return False
    done = r.get('done', {})
    return (isinstance(done, dict) and all(isinstance(k, str) and isinstance(n, int) and not isinstance(n, bool)
                                           for k, n in done.items())
            and all(_opt(r.get(k), str) for k in ('status', 'owner', 'lead', 'blocker', 'next'))
            and (r.get('steps') is None or _num(r['steps']) is not None)
            and (r.get('updated') is None or _time(r['updated'])))


def _scout_ok(e):
    """A saved scout event as _scouts() writes it."""
    return (isinstance(e, dict) and _time(e.get('at')) and isinstance(e.get('id'), str)
            and e.get('type') in ('req', 'ok', 'fail') and isinstance(e.get('who'), str)
            and _opt(e.get('label'), str))


def _shape_problem(data):
    """Why a v1 history object cannot be used as saved, or None. Anything present must have its
    saved shape, so a damaged file is moved aside instead of silently read as empty and overwritten."""
    for k in ('windows', 'samples'):
        if k in data and not (isinstance(data[k], list) and all(isinstance(x, dict) for x in data[k])):
            return f'{k} is not a list of records'
    for w in data.get('windows', []):
        if not isinstance(w.get('agent'), str) or not _time(w.get('reset')) or not _time(w.get('start')):
            return 'a window lacks agent, start or reset'
        if not (isinstance(w.get('readings', []), list) and all(_is_reading(r) for r in w.get('readings', []))):
            return 'a window has malformed readings'
    for s in data.get('samples', []):
        if (not _time(s.get('t')) or ('seen' in s and not _time(s['seen']))
                or not isinstance(s.get('runs', {}), dict) or not all(map(_run_ok, s.get('runs', {}).values()))
                or not isinstance(s.get('scouts', []), list) or not all(map(_scout_ok, s.get('scouts', [])))):
            return 'a sample is malformed'
    if 'notes' in data and not isinstance(data['notes'], (list, dict)):
        return 'notes are malformed'
    if 'goals' in data and not isinstance(data['goals'], dict):
        return 'goals are malformed'
    return None


def _load(path):
    try:
        # O_NONBLOCK: a FIFO in its place must not hang the load (and hold the history lock)
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return _empty()
    except OSError as e:
        return _unusable(f'cannot open ({e.__class__.__name__})')
    try:
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                return _unusable('not a regular file')
            if st.st_size > STATE_MAX_BYTES:
                return _unusable(f'over {STATE_MAX_BYTES} bytes')
            data = json.loads(f.read().decode('utf-8'))
    except (OSError, ValueError, RecursionError) as e:
        return _unusable(f'unreadable ({e.__class__.__name__})')
    if not isinstance(data, dict):
        return _unusable('not a history object')
    if data.get('v') != 1:
        return _unusable(f'unknown version {str(data.get("v"))[:20]}')
    bad = _shape_problem(data)
    if bad:
        return _unusable(bad)
    out = _empty()
    for k in ('windows', 'samples'):
        if k in data:
            out[k] = list(data[k])
    out['notes'] = _load_notes(data.get('notes'))
    if isinstance(data.get('goals'), dict):
        out['goals'] = {str(d): [clean(g) for g in v if isinstance(g, str)][:MAX_GOALS]
                        for d, v in data['goals'].items() if isinstance(v, list)}
    return out


def _encode(data):
    """The history as bytes, never over STATE_MAX_BYTES (a file that large would be unreadable next time):
    the oldest samples, windows and notes go first, half at a time."""
    while True:
        raw = json.dumps(data, separators=(',', ':')).encode('utf-8')
        if len(raw) <= STATE_MAX_BYTES:
            return raw
        for k in ('samples', 'windows', 'notes'):
            if data[k]:
                del data[k][:max(1, len(data[k]) // 2)]
                break
        else:
            if not data['goals']:
                return raw                   # nothing left to trim (never reached with the clipped fields)
            for d in sorted(data['goals'])[:max(1, len(data['goals']) // 2)]:
                data['goals'].pop(d)


def _set_aside(path, why, now=None):
    """Move an unusable history file to windows.json.bad-<time>; keep the newest BAD_KEPT."""
    now = time.time() if now is None else now
    dest = path.with_name(f'{path.name}.bad-{int(now)}')
    n = 0
    while dest.exists():
        n += 1
        dest = path.with_name(f'{path.name}.bad-{int(now)}-{n}')
    try:
        os.replace(path, dest)
    except FileNotFoundError:
        return None
    def order(p):                          # by the time it was set aside (its name), never its old mtime
        parts = p.name.rsplit('.bad-', 1)[-1].split('-')
        try:
            return (int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
        except ValueError:
            return (-1, 0)
    old = sorted((p for p in path.parent.glob(f'{path.name}.bad-*') if p != dest), key=order)
    for p in old[:max(0, len(old) - (BAD_KEPT - 1))]:     # the file just rescued always stays
        p.unlink(missing_ok=True)
    print(f'crosstalk windows: history file {why}; moved aside to {dest.name}, starting a new one',
          file=sys.stderr)
    return dest


def _save(path, data):
    raw = _encode(data)
    fd, tmp = tempfile.mkstemp(prefix='.windows-', suffix='.tmp', dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _locked(fn, write=True):
    """Run fn(state) under an exclusive lock; save the state when write is true."""
    import fcntl
    d, path, lock = _paths()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = _load(path)
        bad = data.pop('_bad', None)
        out = fn(data)
        if write:
            if bad:
                _set_aside(path, bad)
            _bound(data)
            _save(path, data)
        return out
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _bound(data):
    data['windows'] = sorted(data['windows'], key=lambda w: w.get('reset', 0))[-MAX_WINDOWS:]
    data['samples'] = sorted(data['samples'], key=lambda s: s.get('t', 0))[-MAX_SAMPLES:]
    data['notes'] = sorted(data['notes'], key=lambda n: n.get('t', 0))[-MAX_NOTES:]
    days = sorted(data['goals'])
    for k in days[:-GOAL_DAYS]:
        data['goals'].pop(k, None)


def _num(v):
    """A finite number as float, else None (NaN, infinity, a bool, or an integer too large for a float)."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except OverflowError:
        return None
    return f if f == f and abs(f) != float('inf') else None


def clean(text):
    t = CTRL.sub(' ', strip_controls(text or '').replace('\n', ' ').replace('\t', ' '))
    t = ' '.join(t.split())
    return t[:TEXT_MAX - 1] + '…' if len(t) > TEXT_MAX else t


def _day(t):
    return datetime.fromtimestamp(t).strftime('%Y-%m-%d')


# ---------- observations ----------

def _reading(entry, now):
    """(reset, seen_at, used %, kind) for a trustworthy 5h entry, else None.

    kind is 'reading' for a provider value or 'limit' for a confirmed limit marker (0% left)."""
    if not isinstance(entry, dict):
        return None
    reset, pct = _num(entry.get('resets_at')), _num(entry.get('pct'))
    if reset is None or pct is None or not 0 <= pct <= 100:
        return None
    if entry.get('exhausted'):
        seen = _num(entry.get('marked_at')) or _num(entry.get('seen_at'))
        kind = 'limit'
    else:
        seen = _num(entry.get('seen_at'))
        kind = 'reading'
    if seen is None or seen > now + FUTURE_SKEW:
        return None
    if not seen < reset <= seen + WINDOW + 60:
        return None                      # the reading does not fall inside the window it names
    return reset, seen, round(pct, 2), kind


def _find(windows, agent, reset):
    for w in windows:
        if w.get('agent') == agent and abs((_num(w.get('reset')) or 0) - reset) <= SKEW:
            return w
    return None


def _add_reading(w, seen, used, kind):
    rs = w.setdefault('readings', [])
    if rs and seen <= rs[-1][0]:
        return False                     # already recorded (snapshot cache or an older value)
    if rs and rs[-1][1] == used and rs[-1][2] == kind and len(rs) > 1 and rs[-2][1] == used:
        rs[-1] = [seen, used, kind] + rs[-1][3:]   # unchanged plateau: move its end (keeping its credit)
    else:
        rs.append([seen, used, kind])
    if len(rs) > MAX_READINGS:
        i = _least_moving(rs)
        lost = _delta(rs[i - 1], rs[i]) + _delta(rs[i], rs[i + 1]) - _pos(rs[i - 1], rs[i + 1])
        del rs[i]
        # The next reading now carries exactly what its rise from the new neighbour misses (a peak or
        # dip held usage), replacing any carry it had, so the total used never changes.
        rs[i] = rs[i][:3] + ([round(min(lost, MAX_CREDIT), 4)] if lost > 1e-9 else [])
    return True


def _pos(a, b):
    return max(0.0, (b[1] or 0) - (a[1] or 0))


def _delta(a, b):
    """% used between two readings: the rise, plus any usage carried onto b by a dropped reading."""
    return _pos(a, b) + (b[3] if len(b) > 3 else 0)


def _least_moving(rs):
    """Which middle reading to drop when the list is full. Dropping rs[i] credits its delta (rs[i] - rs[i-1])
    to rs[i+1]'s time instead: prefer a reading with no delta (nothing moves), else the one whose delta moves
    the shortest time. The first and last readings always stay, and the total used is kept."""
    def cost(i):
        lost = _delta(rs[i - 1], rs[i]) + _delta(rs[i], rs[i + 1]) - _pos(rs[i - 1], rs[i + 1])
        moved = _delta(rs[i - 1], rs[i])
        return (lost > 1e-9, moved > 0, rs[i + 1][0] - rs[i][0], i)
    return min(range(1, len(rs) - 1), key=cost)


def _observe(data, snap, now):
    seen_any = {}
    for agent in AGENTS:
        r = _reading((snap or {}).get(agent), now)
        if not r:
            continue
        reset, seen, used, kind = r
        if not (_time(seen) and _time(reset) and _time(reset - WINDOW)):
            continue                     # never save a time the next load would refuse
        w = _find(data['windows'], agent, reset)
        if w is None:
            w = {'agent': agent, 'reset': reset, 'start': reset - WINDOW, 'readings': []}
            data['windows'].append(w)
        if _add_reading(w, seen, used, kind):
            w['source'] = clean((snap[agent] or {}).get('source') or '')[:60] or None
        seen_any[agent] = seen
    return seen_any


# ---------- activity evidence (checkpoints, scout labels) ----------

def _runs():
    """{run_id: counters} from the newest run checkpoints. Metadata only, never free text."""
    from . import report
    root = state_dir() / 'runs'
    try:
        dirs = [p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]
    except FileNotFoundError:
        return {}                        # no runs yet: checked, and there is nothing
    except OSError:
        return None                      # could not check: never read as "no runs"
    files = []
    for d in dirs:
        f = d / 'state.json'
        try:
            st = f.lstat()
        except FileNotFoundError:
            continue                     # a run folder without a checkpoint yet
        except OSError:
            return None                  # could not check it: this sample proves nothing
        if not stat.S_ISREG(st.st_mode) or st.st_size > RUN_MAX_BYTES:
            return None                  # not a checkpoint we can read: never read as "no runs"
        files.append((st.st_mtime, d.name, f))
    out = {}
    for _, name, f in sorted(files, reverse=True)[:MAX_RUNS]:
        try:
            st = report.read_checkpoint(f)
            if not st:
                continue
            r = report.build(st)
        except Exception:
            return None                  # one unreadable checkpoint: this sample proves nothing
        done = {}
        for s in r['steps']:
            if s['state'] == 'done' and isinstance(s['owner'], str) and s['owner']:
                done[s['owner']] = done.get(s['owner'], 0) + 1
        rid = name.rsplit('-', 1)[-1][:12]
        text = lambda v: v if isinstance(v, str) else None
        upd = st.get('updated_at')
        summary = {'status': text(r['outcome']), 'done': done,
                   'steps': r['steps_total'] if _num(r['steps_total']) is not None else 0,
                   'owner': text(r['owner']), 'lead': text(r['lead']),
                   'blocker': clean(r['blocker']) if isinstance(r['blocker'], str) and r['blocker'] else None,
                   'next': clean(text(r['next_safe_action']) or ''),
                   'updated': _num(upd) if _time(upd) else None}     # year 33658 is no time at all
        if not _run_ok(summary):
            return None                  # never save what the next load would refuse
        out[rid] = summary
    return out


def _scout_items(path, now):
    """Recent scout events from one read of the scout history, or None when it could not be read as saved
    (scout's own loader turns every problem into an empty list, which would look like idle time).
    Absent means nothing ran: an empty list."""
    from . import scout
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return []
    except OSError:
        return None
    try:
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > scout.HISTORY_READ_CAP:
                return None
            data = json.loads(f.read(scout.HISTORY_READ_CAP + 1).decode('utf-8'))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    if any(k in data and not isinstance(data[k], list) for k in ('events', 'answers')):
        return None
    # Every record is checked (the file is capped at HISTORY_READ_CAP), then trimmed as scout trims it.
    answers = [scout._norm_item({'at': x.get('at'), 'id': f'l{i}', 'type': 'ok', 'who': 'you', 'text': x.get('text')})
               if isinstance(x, dict) else None for i, x in enumerate(data.get('answers', []))]
    events = [scout._norm_item(x) for x in data.get('events', [])]
    if not all(answers) or not all(events) or not all(_time(e['at']) for e in answers + events):
        return None                      # a record scout itself would not have written: damage, not "no jobs"
    legacy = data.get('answers', [])[-scout.HISTORY_MAX * 4:]
    off = len(data.get('answers', [])) - len(legacy)
    answers = [dict(a, id=f'l{i - off}') for i, a in enumerate(answers) if i >= off]   # ids as scout numbers them
    return scout._bound(answers + events[-scout.HISTORY_MAX * 8:], now)


def _scouts(now):
    """Public scout labels and outcome counts from the bounded scout history."""
    try:
        from . import scout
        items = _scout_items(scout._cache() / scout.HISTORY_FILE, now)
    except Exception:
        return None
    if items is None:
        return None                      # unreadable or damaged: never read as "no scout jobs"
    return [{'at': e['at'], 'id': e['id'], 'type': e['type'], 'who': e['who'],
             'label': e['text'] if e['type'] == 'req' else None} for e in items]


def _sample(data, now, runs, scouts):
    if not _time(now):
        return                           # a clock outside 1970-3000: record nothing the next load would refuse
    if runs is None or scouts is None:   # evidence could not be read: say so, never imply idle time
        data['samples'].append({'t': now, 'failed': True, 'runs': {}, 'scouts': []})
        return
    last = data['samples'][-1] if data['samples'] else None
    known = {e['id'] for s in data['samples'] for e in s.get('scouts', [])}
    new_scouts = [e for e in scouts if e['id'] + e['type'] not in known]
    s = {'t': now, 'runs': runs, 'scouts': [dict(e, id=e['id'] + e['type']) for e in new_scouts]}
    if last and not last.get('failed') and last.get('runs') == runs and not new_scouts:
        last['seen'] = max(now, _num(last.get('seen')) or 0)   # checked, unchanged: proves idle time
        return
    data['samples'].append(s)


def record(snapshot, now=None, evidence=True):
    """Store one usage.snapshot() observation (and activity counters). Returns the agents observed."""
    now = time.time() if now is None else float(now)
    runs, scouts = {}, []
    if evidence:
        try:
            runs = _runs()
        except Exception:
            runs = None
        try:
            scouts = _scouts(now)
        except Exception:
            scouts = None

    def fn(data):
        seen = _observe(data, snapshot, now)
        if evidence:
            _sample(data, now, runs, scouts)
        return sorted(seen)
    return _locked(fn)


def annotate(goals=(), focus=None, handoff=None, done=(), now=None):
    """Add today's goals and a timestamped focus/handoff/done note (user text, clipped).

    The note belongs to whichever session covers its time when a report is built, so it follows
    the timeline when windows appear later; a note outside every window carries into the next."""
    now = time.time() if now is None else float(now)
    items = list(dict.fromkeys(d for d in (clean(x) for x in (done or ())) if d))[:MAX_DONE]

    def fn(data):
        if goals:
            day = data['goals'].setdefault(_day(now), [])
            for g in goals:
                g = clean(g)
                if g and g not in day and len(day) < MAX_GOALS:
                    day.append(g)
        if focus is not None or handoff is not None or items:
            note = {'t': now}
            if focus is not None:
                note['focus'] = clean(focus)
            if handoff is not None:
                note['handoff'] = clean(handoff)
            if items:
                note['done'] = items
            data['notes'].append(note)
        return True
    return _locked(fn)


# ---------- report ----------

def _window_view(w, now):
    rs = w.get('readings') or []
    reset, start = w['reset'], w['start']
    last = rs[-1] if rs else None
    left = round(100 - last[1], 2) if last else None
    lowest = round(100 - max(r[1] for r in rs), 2) if rs else None
    ended = reset <= now
    limit = any(r[2] == 'limit' for r in rs) or (left is not None and left <= 0)
    age = round(now - last[0], 1) if last else None
    if limit:
        status = 'exhausted' if not ended else 'ended (limit reached, final 0% left)'
    elif ended:
        gap = reset - last[0] if last else None
        status = f'ended (last seen {_dur(gap)} before reset, not final)' if gap and gap > STALE else \
            'ended (last seen near reset)'
    elif age is not None and (age > STALE or age < -60):     # old, or stamped ahead of this clock
        status = 'stale'
    else:
        status = 'active'
    used = sum(_delta(a, b) for a, b in zip(rs, rs[1:]))
    return {'agent': w['agent'], 'start': start, 'reset': reset,
            'observed': last[0] if last else None, 'first_observed': rs[0][0] if rs else None,
            'left': left, 'lowest_left': lowest, 'age': age, 'readings': len(rs),
            'final': bool(limit), 'used_observed': round(used, 2), 'status': status,
            'source': w.get('source')}


def _subtract(a, b, taken):
    """Parts of [a, b) not covered by any interval in taken."""
    frags = [(a, b)]
    for s, e in taken:
        nxt = []
        for x, y in frags:
            if e <= x or s >= y:
                nxt.append((x, y))
                continue
            if x < s:
                nxt.append((x, s))
            if e < y:
                nxt.append((e, y))
        frags = nxt
    return frags


def _sessions(windows, now=None):
    """Non-overlapping timeline covering every observed window.

    Anchor (Codex) windows are placed first; each other window then contributes exactly the
    portions nobody covers yet (a head before Codex, a tail after it, or all of it), earliest
    start first. Slivers shorter than SKEW (reset jitter) are absorbed by a touching neighbour."""
    def rank(w):
        return (w.get('agent') != ANCHOR, w['start'], w['reset'])
    taken, out = [], []
    for w in sorted((w for w in windows if w.get('agent') in AGENTS), key=rank):
        s, e = w['start'], w['reset']
        for x, y in _subtract(s, e, taken):
            taken.append((x, y))
            out.append({'start': x, 'end': y, 'anchor': w['agent'], 'reset': e,
                        'partial': (x, y) != (s, e)})
    out.sort(key=lambda p: p['start'])
    merged = []
    for i, p in enumerate(out):
        if p['end'] - p['start'] < SKEW:
            if merged and merged[-1]['end'] == p['start']:
                merged[-1]['end'] = p['end']
                continue
            if i + 1 < len(out) and out[i + 1]['start'] == p['end']:
                out[i + 1]['start'] = p['start']
                continue
        merged.append(p)
    return [{'start': p['start'], 'end': p['end'], 'anchor': p['anchor'], 'partial': p['partial'],
             'key': f"{p['anchor']}:{int(p['reset'])}:{int(p['start'])}"} for p in merged]


def _used_in(windows, start, end):
    """Per-agent % used whose later reading falls in [start, end): each delta counted once."""
    out = {}
    for w in windows:
        rs = w.get('readings') or []
        for a, b in zip(rs, rs[1:]):
            if start <= b[0] < end and _delta(a, b) > 0:
                out[w['agent']] = round(out.get(w['agent'], 0) + _delta(a, b), 2)
    return out


def _quota_measured(windows, start, end):
    """True when some pair of readings measured quota change (or no change) inside [start, end)."""
    return any(start <= b[0] < end for w in windows
               for a, b in zip(w.get('readings') or [], (w.get('readings') or [])[1:]))


def _activity_checked(samples, start, end):
    """True when run/scout evidence was read at some point inside [start, end). A sample covers
    the span from when it was taken to when it was last confirmed unchanged ('seen')."""
    for s in samples:
        if s.get('failed'):
            continue
        t = _num(s.get('t')) or 0
        seen = max(t, _num(s.get('seen')) or 0)
        if t < end and seen >= start:
            return True
    return False


def _goals_for(goals_by_day, days):
    """(goals, carried_from_day): the goals of these days, else the latest earlier day's goals."""
    out = []
    for d in days:
        for g in goals_by_day.get(d) or []:
            if g not in out:
                out.append(g)
    if out:
        return out, None
    earlier = sorted(d for d, v in goals_by_day.items() if v and d < min(days))
    return (list(goals_by_day[earlier[-1]]), earlier[-1]) if earlier else ([], None)


def _work_in(samples, start, end):
    """Steps completed by owner, scout jobs and the latest run state within [start, end)."""
    before = None
    inside = []
    for s in samples:
        if s.get('failed'):              # evidence that could not be read adds nothing, not "no work"
            continue
        t = s.get('t', 0)
        if t < start:
            before = s
        elif t < end:
            inside.append(s)
    done, last = {}, None
    if before is None and inside:        # first sample ever: a baseline, not work done here
        before, inside = inside[0], inside[1:]
        last = before
    prev = (before or {}).get('runs') or {}
    for s in inside:
        runs = s.get('runs') or {}
        for rid, r in runs.items():
            if rid in prev:
                p = prev[rid].get('done') or {}
            elif (_num(r.get('updated')) or 0) >= start:
                p = {}                   # a run first seen here and written during this session
            else:
                continue                 # an older run entering view: its steps are not new work
            for who, n in (r.get('done') or {}).items():
                if isinstance(n, int) and n > p.get(who, 0):
                    done[who] = done.get(who, 0) + n - p.get(who, 0)
        if runs:
            prev = runs
        last = s
    scouts = [e for s in inside for e in s.get('scouts', [])]
    return done, scouts, last


def _latest(notes, field):
    """The most recent value of field among notes (sorted by time), or None when never set."""
    for n in reversed(notes):
        if field in n:
            return n[field]
    return None


def _clause(text):
    """Text without trailing separators, so joined clauses never read '.;' or '..'."""
    return str(text or '').strip().rstrip('.;,: ').strip()


def _done_text(items):
    items = [c for c in (_clause(d) for d in items) if c]
    shown = []
    for d in items[:MAX_DONE]:
        if sum(len(x) + 2 for x in shown) + len(d) > DONE_CHARS:
            break
        shown.append(d)
    more = len(items) - len(shown)
    return 'done: ' + '; '.join(shown) + (f' (+{more} more)' if more else '')


def _summarize(sess, windows, samples, notes, goals_by_day, carry, extra_done=()):
    start, end = sess['start'], sess['end']
    used = _used_in(windows, start, end)
    done, scouts, last = _work_in(samples, start, end)
    user_done = list(dict.fromkeys([*extra_done, *(d for n in notes for d in n.get('done') or [])]))
    parts = [_done_text(user_done)] if any(_clause(d) for d in user_done) else []
    for who in sorted(done):
        parts.append(f'{who} finished {done[who]} step{"s" * (done[who] != 1)}')
    reqs = [e for e in scouts if e['type'] == 'req']
    oks = sum(1 for e in scouts if e['type'] == 'ok')
    fails = sum(1 for e in scouts if e['type'] == 'fail')
    if reqs or oks or fails:
        labels = ', '.join(dict.fromkeys(e['label'] for e in reqs if e.get('label')))
        parts.append(f'agy scout: {oks} answered, {fails} failed' + (f' ({labels[:80]})' if labels else ''))
    for who in AGENTS:
        if who in used:
            parts.append(f'{who} used {used[who]:g}% of its 5h quota (observed)')
    nxt = None
    runs = (last or {}).get('runs') or {}
    for rid, r in sorted(runs.items(), key=lambda kv: kv[1].get('updated') or 0, reverse=True):
        if r.get('status') not in ('done', None, 'unknown'):
            owner = r.get('owner') if r.get('owner') not in (None, 'none', 'unknown') else r.get('lead')
            blocker, step = _clause(r.get('blocker')), _clause(r.get('next'))
            nxt = f"run {r['status']}" + (f": {blocker}" if blocker else '') + \
                  (f"; next {step}" if step else '') + (f' (owner {owner})' if owner else '')
            break
    focus = _latest(notes, 'focus') or carry.get('focus') or ''
    handoff = _latest(notes, 'handoff') or ''
    agents = sorted(set(used) | set(done) | ({'agy'} if scouts else set()))
    act = _activity_checked(samples, start, end)
    quo = _quota_measured(windows, start, end)
    parts = [c for c in (_clause(p) for p in parts) if c]
    if parts:
        summary = '; '.join(parts)
        if not act:
            summary += '; run/scout evidence not recorded for this period'
    elif act and quo:
        summary = 'idle: no completed steps, scout jobs or quota use observed'
    elif act:
        summary = 'idle: no completed steps or scout jobs observed (quota use not measured)'
    elif quo:
        summary = ('no quota use observed; run/scout evidence missing for this period '
                   '(history not recorded, not confirmed idle)')
    else:
        summary = 'no activity evidence recorded for this period (history missing, not idle)'
    if nxt:
        summary = f'{_clause(summary)}. {_clause(nxt)}'
    goals, goals_from = _goals_for(goals_by_day, [_day(start), _day(end - 1)])
    return {'start': start, 'end': end, 'anchor': sess['anchor'], 'partial': sess.get('partial', False),
            'focus': focus, 'summary': summary, 'handoff': handoff, 'goals': goals,
            'goals_from': goals_from, 'done': user_done[:MAX_DONE], 'agents': agents,
            'evidence': {'activity': act, 'quota': quo}, '_next': nxt}


def _auto_handoff(views_now, now):
    """Which agent has observed headroom now, from current (non-ended), fresh five-hour readings above the
    protect line only. The history keeps five-hour windows, so the advice says the weekly one is unchecked."""
    best = None
    for v in views_now:
        if v['reset'] > now and v['left'] is not None and v['status'] == 'active' and v['left'] > PROTECT_LEFT:
            if best is None or v['left'] > best['left']:
                best = v
    if not best:
        return ''
    when = datetime.fromtimestamp(best['reset']).strftime('%-I:%M%p').lower()
    return f"{best['agent']} has {best['left']:g}% of its five-hour window left until {when} (weekly not checked)"


def report(now=None):
    """JSON-safe history: windows, sessions (newest first), today's goals and the current focus."""
    now = time.time() if now is None else float(now)
    try:
        data = _locked(lambda d: d, write=False)
    except OSError:
        data = _empty()
    wins = [w for w in data['windows'] if _num(w.get('reset')) and w.get('agent') in AGENTS]
    views = sorted((_window_view(w, now) for w in wins), key=lambda v: v['reset'], reverse=True)
    sessions, carry = [], {}
    notes = sorted(data['notes'], key=lambda n: n['t'])
    timeline = _sessions(wins, now)
    loose = [n for n in notes if not any(p['start'] <= n['t'] < p['end'] for p in timeline)]
    for sess in timeline:
        # notes made outside every window before this session carry into it (nothing is dropped)
        before = [n for n in loose if n['t'] < sess['start']]
        loose = [n for n in loose if n['t'] >= sess['start']]
        for n in before:
            if n.get('handoff') or n.get('focus'):
                carry = {'focus': n.get('handoff') or n.get('focus')}
        inside = [n for n in notes if sess['start'] <= n['t'] < sess['end']]
        extra = [d for n in before for d in n.get('done') or []]
        s = _summarize(sess, wins, data['samples'], inside, data['goals'], carry, extra)
        if sess['end'] <= now and not s['handoff']:
            s['handoff'] = s['_next'] or ''
        carry = {'focus': s['handoff'] or s['focus']}
        s.pop('_next')
        s['status'] = 'current' if s['start'] <= now < s['end'] else 'ended' if s['end'] <= now else 'upcoming'
        sessions.append(s)
    cur = next((s for s in sessions if s['status'] == 'current'), None)
    pending = {'focus': _latest(loose, 'focus'), 'handoff': _latest(loose, 'handoff')}
    pending_done = list(dict.fromkeys(d for n in loose for d in n.get('done') or []))[:MAX_DONE]
    focus = (cur or {}).get('focus') or pending['focus'] or carry.get('focus') or ''
    live = [v for v in views if v['reset'] > now]
    if cur is not None and not cur['handoff']:
        cur['handoff'] = _auto_handoff(live, now)
    current = {}
    for a in AGENTS:
        v = next((v for v in live if v['agent'] == a), None)
        current[a] = {'status': v['status'], 'left': v['left'], 'reset': v['reset'], 'age': v['age']} if v \
            else {'status': 'unknown', 'left': None, 'reset': None, 'age': None}
    current['agy'] = {'status': 'no 5h window (weekly quota only)', 'left': None, 'reset': None, 'age': None}
    sessions.reverse()
    goals, goals_from = _goals_for(data['goals'], [_day(now)])
    return {'v': 1, 'now': now, 'windows': views, 'sessions': sessions,
            'goals': goals, 'goals_from': goals_from, 'focus': focus,
            'handoff': (cur or {}).get('handoff') or pending['handoff'] or '',
            'done': (cur or {}).get('done') or pending_done, 'current': current}


# ---------- rendering ----------

def _dur(s):
    if s is None:
        return '?'
    s = int(max(0, s))
    return f'{s // 3600}h{s % 3600 // 60:02d}m' if s >= 3600 else f'{s // 60}m'


def _hm(t):
    return datetime.fromtimestamp(t).strftime('%a %-I:%M%p').lower() if t else '?'


def render(rep):
    out = []
    if rep.get('goals'):
        src = f" (carried from {rep['goals_from']})" if rep.get('goals_from') else ''
        out.append(f'Goals today{src}: ' + '; '.join(rep['goals']))
    out.append(f"Focus: {rep.get('focus') or '(none set)'}")
    if rep.get('handoff'):
        out.append(f"Handoff: {rep['handoff']}")
    if rep.get('done'):
        out.append(_done_text(rep['done']).replace('done: ', 'Done: ', 1))
    cur = rep.get('current') or {}
    if cur:
        bits = []
        for a, c in cur.items():
            if c.get('left') is not None:
                bits.append(f"{a} {c['left']:g}% left, resets {_hm(c['reset'])} "
                            f"({c['status']}, read {_dur(c['age'])} ago)")
            else:
                bits.append(f"{a} {c['status']}")
        out.append('Now: ' + ' · '.join(bits))
    out.append('')
    out.append('Windows (5h, newest first)')
    if not rep.get('windows'):
        out.append('  none observed yet')
    for w in rep.get('windows', [])[:12]:
        left = '?' if w['left'] is None else f"{w['left']:g}%"
        low = '' if w['lowest_left'] in (None, w['left']) else f" (lowest {w['lowest_left']:g}%)"
        out.append(f"  {w['agent']:6} {_hm(w['start'])} → {_hm(w['reset'])}  left {left}{low}  "
                   f"{w['status']}, {w['readings']} reading{'s' * (w['readings'] != 1)}")
    out.append('')
    out.append('Sessions (newest first)')
    if not rep.get('sessions'):
        out.append('  none yet')
    for s in rep.get('sessions', [])[:8]:
        part = ' (uncovered part)' if s.get('partial') else ''
        out.append(f"  {_hm(s['start'])} → {_hm(s['end'])}  [{s.get('status', '')}, {s.get('anchor', '')} window{part}]"
                   + (f"  agents: {', '.join(s['agents'])}" if s['agents'] else ''))
        if s['focus']:
            out.append(f"    focus: {s['focus']}")
        out.append(f"    {s['summary']}")
        if s['handoff']:
            out.append(f"    handoff: {s['handoff']}")
    return '\n'.join(out)


# ---------- CLI ----------

def main(argv=None, out=print):
    ap = argparse.ArgumentParser(prog='crosstalk windows',
                                 description='Five-hour quota history and session summaries (local, private).')
    ap.add_argument('--goal', action='append', default=[], help="add a goal for today (repeatable)")
    ap.add_argument('--focus', help='set the focus of the current session')
    ap.add_argument('--handoff', help='set the handoff note for the current session')
    ap.add_argument('--done', action='append', default=[],
                    help='note real work finished in the current session (repeatable, shown in its summary)')
    ap.add_argument('--json', action='store_true', help='print the report as JSON')
    ap.add_argument('--no-record', action='store_true', help='do not record a fresh usage reading first')
    a = ap.parse_args(argv)
    if not a.no_record:
        try:
            from . import usage
            record(usage.snapshot())
        except Exception:
            pass                         # reporting still works from stored history
    if a.goal or a.focus is not None or a.handoff is not None or a.done:
        annotate(a.goal, a.focus, a.handoff, a.done)
    rep = report()
    out(json.dumps(rep, indent=2) if a.json else render(rep))
    return 0
