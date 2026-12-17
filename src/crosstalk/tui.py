"""The terminal viewer. Keys: w work steps · h only agent handoffs · j/k scroll · g latest · q quit."""
import os
import re
import select
import shutil
import sys
import termios
import textwrap
import time
import tty
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from . import feed, usage, scout, agy_usage

RGB = {'you': (150, 165, 175), 'codex': (96, 165, 250), 'claude': (232, 128, 88), 'script': (180, 150, 220),
       'agy': (52, 211, 153)}
NAME = {'you': 'You', 'codex': 'Codex', 'claude': 'Claude', 'script': 'Script', 'agy': 'Antigravity', None: ''}
HOURS = 12
CSI = '\x1b['
IDLE_AFTER = 90          # seconds without a new event before an agent counts as idle (matches feed)
FETCH_EVERY = 3
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def fg(who, bold=False):
    r, g, b = RGB.get(who, (200, 200, 200))
    return f'{CSI}{"1;" if bold else ""}38;2;{r};{g};{b}m'


DIM, RESET, INV = f'{CSI}2m', f'{CSI}0m', f'{CSI}7m'


def fetch():
    try:
        data = feed.timeline(hours=HOURS, limit=400)
    except Exception:
        return None
    # Keep scout answers local to this terminal view, outside the shared web feed.
    try:
        results = scout.result_events(time.time())
        if results:
            events = sorted(data['events'] + results, key=lambda e: e['at'])
            return dict(data, events=events[-400:])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return data


def clean(t):
    t = re.sub(r'\*\*(.+?)\*\*', r'\1', t)
    t = re.sub(r'`([^`]+)`', r'\1', t)
    return t


def _cw(ch):
    if unicodedata.combining(ch) or ch in '​‍️':
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


def fit(s, width):
    """Cut s to `width` terminal columns, keeping ANSI escapes, so a row never wraps."""
    if width <= 0:
        return ''
    if s.isascii() and '\x1b' not in s:
        return s[:width]
    out, used, i, cut = [], 0, 0, False
    while i < len(s):
        m = ANSI.match(s, i) if s[i] == '\x1b' else None
        if m:
            out.append(m.group())
            i = m.end()
            continue
        w = _cw(s[i])
        if used + w > width:
            cut = True
            break
        out.append(s[i])
        used += w
        i += 1
    if cut:
        out.append(RESET)
    return ''.join(out)


def is_handoff(e):
    return (e['kind'] == 'say' and e['frm'] != e['to']
            and {e['frm'], e['to']} <= {'codex', 'claude', 'agy'})


def build_lines(d, width, show_work, only_hand):
    lines, last_day = [], ''
    ev = d['events']
    if only_hand:
        ev = [e for e in ev if is_handoff(e)]
    elif not show_work:
        ev = [e for e in ev if e['kind'] != 'work']
    i = 0
    body_w = max(8, width - 4)
    while i < len(ev):
        e = ev[i]
        t = datetime.fromtimestamp(e['at'])
        day = t.strftime('%A %b %-d')
        if day != last_day:
            lines += ['', f'{DIM}── {day} ──{RESET}']
            last_day = day
        stamp = t.strftime('%-I:%M %p')
        if e['kind'] == 'work':
            j = i
            while j + 1 < len(ev) and ev[j + 1]['kind'] == 'work' and ev[j + 1]['frm'] == e['frm']:
                j += 1
            run = ev[i:j + 1]
            if len(run) > 4:
                lines.append(f'  {fg(e["frm"])}{DIM}⋯ {len(run) - 4} more steps{RESET}')
            for s in run[-4:]:
                txt = clean(s['text']).replace('\n', ' ')
                lines.append(f'  {fg(s["frm"])}▸{RESET}{DIM} {txt[:body_w - 2]}{RESET}')
            i = j + 1
            continue
        hand = is_handoff(e)
        if e['kind'] == 'limit':
            head = f'{CSI}1;38;2;248;113;113m■ {NAME[e["frm"]]} hit its usage limit{RESET}'
        else:
            head = (f'{fg(e["frm"], True)}{NAME[e["frm"]]}{RESET} → {fg(e["to"], True)}{NAME[e["to"]]}{RESET}'
                    + (f' {INV}{fg(e["frm"])} handoff {RESET}' if hand else ''))
        lines += ['', f'{head}  {DIM}{stamp}{RESET}']
        out = []
        for p in clean(e['text']).split('\n'):
            out += textwrap.wrap(p, body_w) or ['']
        if len(out) > 14:
            out = out[:13] + [f'… ({len(out) - 13} more lines)']
        bar = fg(e['frm']) + '│' + RESET
        lines += [f'{bar} {ln}' for ln in out]
        i += 1
    return lines


def content_key(d):
    """Small fingerprint of the events; the body is rewrapped only when it changes."""
    return hash(tuple((e['at'], e['frm'], e['to'], e['kind'], len(e['text'])) for e in d['events']))


class Body:
    """Wrapped body lines, cached until the events, the filter or the width change."""

    def __init__(self):
        self.key, self.lines = None, []

    def get(self, d, width, show_work, only_hand):
        key = (content_key(d), width, show_work, only_hand)
        grew = 0
        if key != self.key:
            new = build_lines(d, width, show_work, only_hand)
            if self.key and self.key[1:] == key[1:]:
                grew = len(new) - len(self.lines)
            self.key, self.lines = key, new
        return self.lines, grew


def busy(st, now, at=None):
    """True while the agent is really active. `at` is when the snapshot was taken: a fresh snapshot's
    `active` is trusted (feed keeps open turns active past 90s silence until they go stale); an old
    one (fetches failing) goes idle on its own. Without `at`, fall back to the last event time."""
    if not st or not st.get('active'):
        return False
    ref = at if at else st.get('last')
    return not ref or now - ref < IDLE_AFTER


def tasks_of(st):
    """Running tasks, newest first. Falls back to the single since/doing pair when `tasks` is absent."""
    ts = st.get('tasks')
    if ts is None:
        return [dict(since=st['since'], doing=st.get('doing'), kind='turn')] if st.get('since') else []
    return [t for t in ts if isinstance(t, dict)]


def dur(since, now):
    if not since or since > now + 5:
        return 'time unknown'
    s = max(0, int(now - since))
    if s >= 3600:
        return f'{s // 3600}h {s % 3600 // 60:02d}m'
    return f'{s // 60}m {s % 60:02d}s' if s >= 60 else f'{s}s'


# ---------- footer sheen: a soft light that slides across running timers only ----------

FRAME = 1 / 9            # seconds between sheen frames while something runs (~9 fps)
SHEEN_PERIOD = 3.0       # one sweep, then rest until the period ends (no strobing)
SHEEN_SWEEP = 1.8        # seconds the light takes to cross a row
SHEEN_RADIUS = 3.0       # half-width of the light, in columns
SHEEN_LIFT = 0.4         # at most 40% of the way to white: gentle, never a flash
SHEEN_STEPS = 4          # brightness levels; fewer escapes and smooth steps


def reduced_motion():
    return os.environ.get('CROSSTALK_REDUCED_MOTION', '').strip() == '1'


def sheen(who, text, now):
    """`text` in the agent's bold color, with a soft highlight at a position set only by `now`.
    The visible characters are unchanged; only color escapes are added."""
    base = RGB.get(who, (200, 200, 200))
    out, cur = [fg(who, True)], 0
    t = now % SHEEN_PERIOD
    pos = t / SHEEN_SWEEP * (len(text) + 2 * SHEEN_RADIUS) - SHEEN_RADIUS if t < SHEEN_SWEEP else None
    for i, ch in enumerate(text):
        lvl = 0
        if pos is not None:
            near = max(0.0, 1 - abs(i - pos) / SHEEN_RADIUS)
            lvl = round(near * near * SHEEN_STEPS)
        if lvl != cur:
            k = SHEEN_LIFT * lvl / SHEEN_STEPS
            r, g, b = (round(c + (255 - c) * k) for c in base)
            out.append(f'{CSI}1;38;2;{r};{g};{b}m')
            cur = lvl
        out.append(ch)
    return ''.join(out)


class Live(str):
    """A footer row for work still running. Renders like a plain row; `at(now)` redraws it with
    the sheen at another moment, so frames between full repaints touch only these rows."""

    def __new__(cls, who, head, tail, width, now, extra=''):
        s = super().__new__(cls, cls.paint(who, head, tail, width, now, extra))
        s.who, s.head, s.tail, s.width, s.extra = who, head, tail, width, extra
        return s

    @staticmethod
    def paint(who, head, tail, width, now, extra=''):
        return fit(f'{sheen(who, head, now)}{RESET}{DIM}{tail}{RESET}', width) + extra

    def at(self, now):
        return self.paint(self.who, self.head, self.tail, self.width, now, self.extra)


def shimmer(lines, view_state, now):
    """The cached screen with only its running footer rows redrawn for `now`."""
    out = list(lines)
    for i, row, cols in view_state.get('live', ()):
        if i < len(out):
            out[i] = fit(row.at(now), cols)
    return out


def _row(who, indent, label, since, doing, now, width, spin, live=True):
    head = f'{indent}{spin} {label} {dur(since, now)}'
    room = width - len(head) - 3
    tail = f' · {doing}' if doing and room >= 8 else ''
    if live and not reduced_motion():
        return Live(who, head, tail, width, now)
    return fit(f'{fg(who, True)}{head}{RESET}{DIM}{tail}{RESET}', width)


def scout_row(record, now, width, spin):
    """One scout timer. Completed jobs stay visible for two minutes with a frozen duration."""
    state = record.get('state')
    provider = record.get('provider', 'agy')
    if provider not in ('agy', 'codex', 'claude', 'routing') or state not in ('running', 'done', 'failed'):
        return None
    try:
        def stamp(key):
            return datetime.strptime(record[key], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
        start = stamp('started')
        finish = now if state == 'running' else stamp('finished')
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        return None
    if not 0 < start <= finish <= now or now - finish > 120:
        return None
    label = 'Scout routing' if provider == 'routing' else NAME[provider] + ' scout'
    if state != 'running':
        spin = '✓' if state == 'done' else '×'
        label += ' ' + state + ' in'
    return _row('script' if provider == 'routing' else provider, '', label,
                start, '', finish, width, spin, live=state == 'running')


def footer(d, width, rows=30, now=None, scout_record=None):
    """Live timers pinned to the bottom. Codex turns, with the Claude tasks Codex delegated nested
    under them; Claude's own turns stay separate (they are other sessions). Nothing when idle."""
    now = time.time() if now is None else now
    st = d['status']
    spin = '◐◓◑◒'[int(now * 2) % 4]
    at = d.get('now')
    codex = tasks_of(st.get('codex', {})) if busy(st.get('codex'), now, at) else []
    claude = tasks_of(st.get('claude', {})) if busy(st.get('claude'), now, at) else []
    deleg = [t for t in claude if t.get('kind') == 'delegated']
    own = [t for t in claude if t.get('kind') != 'delegated']
    out = []          # (priority, line): lower priority survives a small window
    for n, t in enumerate(codex):
        out.append((0 if n == 0 else 2, _row('codex', '', 'Codex turn', t.get('since'), t.get('doing'), now, width, spin)))
        if len(codex) == 1:   # several Codex turns: can't tell which one delegated, so don't guess
            for k, c in enumerate(deleg):
                out.append((1 if k == 0 else 3, _row('claude', '  └ ', 'Claude task for Codex', c.get('since'),
                                                     c.get('doing'), now, width, spin)))
    if deleg and len(codex) != 1:
        for k, c in enumerate(deleg):
            out.append((1 if k == 0 else 3, _row('claude', '', 'Claude task for Codex', c.get('since'),
                                                 c.get('doing'), now, width, spin)))
    for k, t in enumerate(own):
        out.append((1 if k == 0 else 3, _row('claude', '', 'Claude turn', t.get('since'), t.get('doing'), now, width, spin)))
    scout_line = scout_row(scout_record or {}, now, width, spin)
    if scout_line:
        out.append((0 if scout_record['state'] == 'running' else 4, scout_line))
    if not out:
        return []
    cap = max(1, min(6, (rows - 6) // 3))
    if len(out) > cap:
        keep = sorted(range(len(out)), key=lambda i: (out[i][0], i))[:cap - 1 if cap > 1 else 1]
        hidden = len(out) - len(keep)
        lines = [out[i][1] for i in sorted(keep)]
        if cap > 1:
            lines.append(fit(f'{DIM}  +{hidden} more running{RESET}', width))
        else:
            room, more = max(0, width - 8 - len(str(hidden))), f'{DIM} +{hidden} more{RESET}'
            first = lines[0]
            lines[0] = (Live(first.who, first.head, first.tail, room, now, more) if isinstance(first, Live)
                        else fit(first, room) + more)
    else:
        lines = [l for _, l in out]
    return ([''] + lines) if rows - len(lines) > 8 else lines


def agents_line(d, now, agy_state=None):
    """'crosstalk  ● You  ● Codex  ● Claude  ○ Antigravity': all four, even when idle or absent."""
    parts = []
    for who in ('you', 'codex', 'claude'):
        s = d['status'].get(who, {})
        active = busy(s, now, d.get('now')) if who != 'you' else s.get('active')
        dot = f'{CSI}38;2;74;222;128m●' if active else (f'{CSI}38;2;248;113;113m●' if s.get('limited') else f'{DIM}○')
        parts.append(f'{dot}{RESET} {fg(who, True)}{NAME[who]}{RESET}')
    dot = f'{CSI}38;2;74;222;128m●' if agy_state == 'running' else f'{DIM}○'
    parts.append(f'{dot}{RESET} {fg("agy", True)}{NAME["agy"]}{RESET}')
    return f'{CSI}1mcrosstalk{RESET}  ' + '  '.join(parts)


def header(d, width, show_work, only_hand, now=None, agy_state=None):
    now = time.time() if now is None else now
    tok = d.get('codex_context_tokens')
    note = f'{DIM}Codex context {round(tok / 1000)}k tokens/step{RESET}' if tok else ''
    mode = 'agent handoffs' if only_hand else ('all + work' if show_work else 'messages')
    title = agents_line(d, now, agy_state) + f'   {note}'
    keys = (f'{DIM}[w] work  [h] handoffs  [j/k] scroll  [g] latest  [q] quit · {mode} · '
            f'{datetime.fromtimestamp(now):%-I:%M:%S %p}{RESET}')
    return [title, keys, DIM + '─' * width + RESET]


# ---------- lead capacity banner ----------

STALE_AFTER = 600        # seconds; older usage readings are ignored (except a confirmed limit of 0)
LEAD_TTL = 15            # seconds the lead lookup is reused (no file IO per frame)
WARN_AT, SAVE_AT = 5.0, 2.0
_lead_cache = {'at': None, 'cwd': None, 'val': None}


def _state_lead(project):
    """Lead of an unfinished `crosstalk run` for this project, or None. Read-only; never creates files."""
    try:
        from . import orchestrate
        st = orchestrate.load_state(project)
    except Exception:
        return None
    if isinstance(st, dict) and st.get('status') != 'done' and st.get('lead') in ('codex', 'claude'):
        return st['lead']
    return None


def lead_agent(now=None, project=None):
    """Active run's lead for this project, else CROSSTALK_LEAD, else Codex. Cached for LEAD_TTL seconds."""
    now = time.time() if now is None else now
    project = project or os.getcwd()
    c = _lead_cache
    if c['at'] is not None and c['cwd'] == project and 0 <= now - c['at'] < LEAD_TTL:
        return c['val']
    env = os.environ.get('CROSSTALK_LEAD', '').strip().lower()
    val = _state_lead(Path(project)) or (env if env in ('codex', 'claude') else 'codex')
    c.update(at=now, cwd=project, val=val)
    return val


def _usable(entry, now):
    """Entry if it is trustworthy now: not reset yet, and fresh, or a confirmed limit of 0 left
    (a confirmed limit may have no known reset: resets_at None)."""
    if not isinstance(entry, dict) or entry.get('pct') is None:
        return None
    if not entry.get('resets_at'):
        return entry if entry.get('exhausted') else None
    if entry['resets_at'] <= now:
        return None
    seen = entry.get('seen_at')
    if seen is not None and now - seen > STALE_AFTER and entry['pct'] < 100:
        return None
    return entry


def _when(ts, now):
    if not ts:
        return '(reset unknown)'
    t = datetime.fromtimestamp(ts)
    if t.date() == datetime.fromtimestamp(now).date():
        return t.strftime('%-I:%M%p').lower()
    return t.strftime('%a %-m/%-d %-I:%M%p').replace('AM', 'am').replace('PM', 'pm')


def _windows(snap, who, now):
    """[(remaining %, label, entry)] for the usable 5h and weekly windows of one agent."""
    out = []
    for key, label in ((who, '5h'), (f'{who}_wk', 'weekly')):
        e = _usable(snap.get(key), now)
        if e:
            out.append((100.0 - e['pct'], label, e))
    return out


def _back_at(wins):
    """When an exhausted agent can work again (latest reset of its exhausted windows): an epoch,
    0 when exhausted with an unknown reset (confirmed limit), or None when not exhausted."""
    gone = [e.get('resets_at') for rem, _, e in wins if rem <= 0]
    if not gone:
        return None
    return 0 if any(not g for g in gone) else max(gone)


def lead_banner(snap, lead, now):
    """(level, text) for the lead's capacity, or None. Levels: warn (<=5%), save (<=2%), out, both."""
    if not snap or lead not in ('codex', 'claude'):
        return None
    mine = _windows(snap, lead, now)
    if not mine:
        return None
    name, peer = NAME[lead], 'claude' if lead == 'codex' else 'codex'
    back = _back_at(mine)
    if back is not None:
        peer_back = _back_at(_windows(snap, peer, now))
        lim = '/'.join(lbl for rem, lbl, _ in mine if rem <= 0)
        if peer_back is not None:
            return 'both', (f'■ Both agents exhausted · wait for reset · {name} back {_when(back, now)}, '
                            f'{NAME[peer]} back {_when(peer_back, now)}')
        until = f'until {_when(back, now)}' if back else '(reset unknown)'
        return 'out', f'■ {name} (lead) {lim} usage exhausted {until} · hand the lead to {NAME[peer]}'
    rem, lbl, e = min(mine, key=lambda w: w[0])
    pct = f'{rem:.0f}%' if rem >= 1 else f'{rem:.1f}%'
    if rem <= SAVE_AT:
        return 'save', (f'▲ {name} (lead) {pct} {lbl} left · Save remaining usage until '
                        f'{_when(e["resets_at"], now)} reset')
    if rem <= WARN_AT:
        return 'warn', f'▲ {name} (lead) {pct} {lbl} left · checkpoint now (resets {_when(e["resets_at"], now)})'
    return None


BANNER_STYLE = {'warn': f'{CSI}1;38;2;250;204;21m', 'save': f'{CSI}1;7;38;2;248;113;113m',
                'out': f'{CSI}1;7;38;2;248;113;113m', 'both': f'{CSI}1;7;38;2;248;113;113m'}


def banner_line(snap, now, lead=None):
    """Styled banner row, or None when the lead has enough capacity (or nothing trustworthy is known)."""
    try:
        b = lead_banner(snap, lead or lead_agent(now), now)
    except Exception:
        return None
    return f'{BANNER_STYLE[b[0]]} {b[1]} {RESET}' if b else None


# ---------- back-after-reset banner (passive, in memory, per viewer) ----------

RESTORED_FOR = 90        # seconds the "capacity restored" line stays up
PASSED_FOR = 20          # seconds the "reset time passed · awaiting usage" line stays up
RECOVER_HOLD = 5         # healthy readings must hold this long before we call it restored (debounce)
RESTORE_COOLDOWN = 600   # at most one "restored" line per agent in this window (flapping)
RETURN_STYLE = {'restored': f'{CSI}1;38;2;74;222;128m', 'passed': DIM}


class ReturnWatch:
    """Remembers, per viewer and only in memory, which agent this viewer saw low (<=5%, protected
    or confirmed exhausted), and says when it is back. Healthy needs both 5h and weekly fresh and >5%."""

    def __init__(self):
        self.low = {}        # who -> {key: (resets_at, seen_at)} of the limiting windows last seen low
        self.ok_since = {}   # who -> first time the current run of healthy readings was seen
        self.passed = set()  # agents whose "reset time passed" line was already shown this episode
        self.last_restored = {}
        self.shown = None    # (kind, who, text, until)

    @staticmethod
    def _fresh(e, now):
        return (isinstance(e, dict) and e.get('pct') is not None and e.get('resets_at')
                and e['resets_at'] > now and e.get('seen_at') is not None
                and 0 <= now - e['seen_at'] <= STALE_AFTER)

    def observe(self, snap, now):
        snap = snap or {}
        for who in ('codex', 'claude'):
            keys = (who, f'{who}_wk')
            low = {}
            for k in keys:
                e = _usable(snap.get(k), now)
                if e and 100.0 - e['pct'] <= WARN_AT:
                    low[k] = (e.get('resets_at'), e.get('seen_at'))
            if low:
                self.low[who] = low
                self.ok_since.pop(who, None)
                self.passed.discard(who)
                if self.shown and self.shown[1] == who:
                    self.shown = None
                continue
            seen = self.low.get(who)
            if not seen:
                continue
            ents = [snap.get(k) for k in keys]
            newer = all(isinstance(snap.get(k), dict) and (snap[k].get('seen_at') or 0) > (s or 0)
                        for k, (_, s) in seen.items())
            healthy = newer and all(self._fresh(e, now) and 100.0 - e['pct'] > WARN_AT for e in ents)
            if healthy:
                start = self.ok_since.setdefault(who, now)
                if now - start >= RECOVER_HOLD:
                    del self.low[who]
                    self.ok_since.pop(who, None)
                    self.passed.discard(who)
                    last = self.last_restored.get(who)
                    if last is None or not 0 <= now - last < RESTORE_COOLDOWN:
                        self.last_restored[who] = now
                        rem = [100.0 - e['pct'] for e in ents]
                        self.shown = ('restored', who, (rem[0], rem[1]), now + RESTORED_FOR)
                    elif self.shown and self.shown[1] == who:
                        self.shown = None
                continue
            self.ok_since.pop(who, None)
            resets = [r for r, _ in seen.values()]
            if (who not in self.passed and resets and all(resets) and now >= max(resets)
                    and not (self.shown and self.shown[0] == 'restored')):
                self.passed.add(who)
                self.shown = ('passed', who, None, now + PASSED_FOR)

    def line(self, now, cols):
        if not self.shown or now >= self.shown[3]:
            self.shown = None
            return None
        kind, who, rem, _ = self.shown
        name = NAME[who]
        if kind == 'restored':
            pct = [f'{r:.0f}%' for r in rem]
            opts = [f'● {name} capacity restored · 5h {pct[0]} left · wk {pct[1]} left',
                    f'● {name} capacity restored · 5h {pct[0]} · wk {pct[1]}',
                    f'● {name} back · 5h {pct[0]} · wk {pct[1]}', f'● {name} back']
        else:
            opts = [f'○ {name} reset time passed · awaiting usage', f'○ {name} reset passed · awaiting usage',
                    f'○ {name} reset passed']
        txt = next((o for o in opts if len(o) + 2 <= cols), opts[-1])
        return f'{RETURN_STYLE[kind]} {txt} {RESET}'


def return_line(view_state, snap, now, cols):
    """Viewer-local return banner row, or None. Never raises."""
    try:
        w = view_state.setdefault('returns', ReturnWatch())
        w.observe(snap, now)
        return w.line(now, cols)
    except Exception:
        return None


def _title_row(title, d, now, agy_state, snap, cols):
    """Title with the Codex 5h meter. Agent names are never cut for it; only the note may be."""
    try:
        keep = usage.vlen(agents_line(d, now, agy_state))
        return usage.place(title, usage.variants('Codex', (snap or {}).get('codex'), RGB['codex']),
                           cols - 1, keep=keep)
    except Exception:
        return title


def agy_5h_row(left, snap, now, cols):
    """Third header row, under Claude 5h: Antigravity reports no 5h window, so it says so
    ('unavailable') unless the caller supplies a real snap['agy'] reading. Never estimated."""
    try:
        e = (snap or {}).get('agy')
        opts = usage.variants(NAME['agy'], e if isinstance(e, dict) else None, RGB['agy'], False, now)
        return usage.place(left, opts, cols - 1, keep=usage.vlen(left))
    except Exception:
        return left


def promoted(snap, lead, now, quota):
    peer = 'claude' if lead == 'codex' else 'codex'
    return (any(left <= 0 for left, _, _ in _windows(snap, peer, now))
            and bool(_usable(quota, now)) and quota['pct'] < 100)


def agy_row(agy_state, snap, now, cols, lead=None):
    """Sixth header row: scout status left, Antigravity weekly meter right. The quota is
    snap['agy_wk'] when the caller supplies it, else the in-memory background reading (never runs agy)."""
    left = f'{DIM}scout · {agy_state}{RESET}' if agy_state else ''
    try:
        snap = snap or {}
        e = snap['agy_wk'] if 'agy_wk' in snap else agy_usage.cached(now)
        if promoted(snap, lead or lead_agent(now), now, e):
            left = f'{fg("agy", True)}Antigravity · secondary{RESET}' + (f' · {agy_state}' if agy_state else '')
        opts = usage.variants(NAME['agy'], e, RGB['agy'], True, now)
        return usage.place(left, opts, cols - 1, keep=usage.vlen(left))
    except Exception:
        return left


def compose(d, cols, rows, view_state, body, now=None, snap=None, lead=None):
    """The full screen as exactly `rows` lines, each at most `cols` wide. Updates view_state['scroll']."""
    now = time.time() if now is None else now
    rows, cols = max(1, rows), max(1, cols)
    if d is None:
        screen = ['crosstalk', '', 'Could not read the session logs yet. Retrying…']
    else:
        sw, oh = view_state['show_work'], view_state['only_hand']
        # Local, prompt-free scout state. Read at most once per second per viewer.
        if now >= view_state.get('scout_next', 0):
            view_state['scout_next'] = now + 1
            try:
                view_state['scout_record'] = scout.status()
            except Exception:
                view_state['scout_record'] = {}
        record = view_state.get('scout_record', {})
        sstate = record.get('state') if record.get('provider','agy') == 'agy' else None
        head = header(d, cols, sw, oh, now, sstate)
        head[2:2] = ['', '', '', '']  # Antigravity 5h, then weekly Codex, Claude, Antigravity; above the rule
        lines, grew = body.get(d, cols, sw, oh)
        scroll = view_state['scroll']
        if scroll and grew > 0:
            scroll += grew        # keep the scrolled-back view still while new lines arrive
        foot = footer(d, cols, rows, now, record)
        if scroll:
            head[2] = f'{INV} scrolled back {scroll} lines · g for latest {RESET}'
        if snap is None:
            try:
                snap = usage.snapshot()
            except Exception:
                snap = {}
        title = head[0]
        quota = usage.overlay([head[0], head[1], head[3], head[4]], cols, RGB, snap)
        head[0], head[1], head[3], head[4] = quota
        head[0] = _title_row(title, d, now, sstate, snap, cols)
        head[2] = agy_5h_row(head[2], snap, now, cols)
        head[5] = agy_row(sstate, snap, now, cols, lead)
        warn = banner_line(snap, now, lead)
        if warn:
            head.append(warn)                        # just below the rule, above the messages
        back = return_line(view_state, snap, now, cols)
        if back and rows >= len(head) + len(foot) + 4:
            head.append(back)                        # below the lead warning; dropped first when short
        if rows < len(head) + len(foot) + 3:        # tiny pane: keep the title, drop the rest of the header
            head = ([head[0]] + ([warn] if warn and rows >= len(foot) + 3 else [])
                    + ([head[2]] if scroll and rows >= len(foot) + 4 + bool(warn) else []))
        room = max(0, rows - len(head) - len(foot))
        scroll = max(0, min(scroll, max(0, len(lines) - room)))
        view_state['scroll'] = scroll
        end = len(lines) - scroll
        view = lines[max(0, end - room):end] if room else []
        screen = head + view + [''] * (room - len(view)) + foot
    screen = screen[:rows] + [''] * (rows - len(screen))
    view_state['live'] = [(i, s, cols) for i, s in enumerate(screen) if isinstance(s, Live)]
    return [fit(s, cols) for s in screen]


class Screen:
    """Writes only the rows that changed since the last frame; full repaint after a resize."""

    def __init__(self, out):
        self.out, self.prev, self.size = out, None, None

    def draw(self, lines, size):
        buf = []
        if self.prev is None or size != self.size:
            buf.append(f'{CSI}H{CSI}2J')
            self.prev = [None] * len(lines)
            self.size = size
        for i, ln in enumerate(lines):
            if ln != self.prev[i]:
                buf.append(f'{CSI}{i + 1};1H{ln}{RESET}{CSI}K')
        self.prev = list(lines)
        if buf:
            self.out.write(''.join(buf))
            self.out.flush()
        return len(buf)


KEYS = {'q': 'quit', '\x03': 'quit', 'w': 'work', 'h': 'hand', 'k': 'up', 'j': 'down', 'g': 'latest',
        '\x1b[A': 'up', '\x1b[B': 'down', '\x1b[5~': 'pgup', '\x1b[6~': 'pgdn'}


def keys(s):
    """Split a read() chunk into actions; arrow and page keys arrive as escape sequences."""
    i = 0
    while i < len(s):
        for seq in ('\x1b[A', '\x1b[B', '\x1b[5~', '\x1b[6~'):
            if s.startswith(seq, i):
                yield KEYS[seq]
                i += len(seq)
                break
        else:
            m = ANSI.match(s, i) if s[i] == '\x1b' else None
            if m:
                i = m.end()
                continue
            if s[i] in KEYS:
                yield KEYS[s[i]]
            i += 1


def apply_key(action, vs, page):
    if action == 'work':
        vs['show_work'] = not vs['show_work']
    elif action == 'hand':
        vs['only_hand'] = not vs['only_hand']
    elif action == 'up':
        vs['scroll'] += 3
    elif action == 'down':
        vs['scroll'] = max(0, vs['scroll'] - 3)
    elif action == 'pgup':
        vs['scroll'] += max(1, page)
    elif action == 'pgdn':
        vs['scroll'] = max(0, vs['scroll'] - max(1, page))
    elif action == 'latest':
        vs['scroll'] = 0


def main():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    out = sys.stdout
    out.write(f'{CSI}?1049h{CSI}?25l{CSI}?7l')     # alt screen, hide cursor, no autowrap
    out.flush()
    vs = dict(show_work=True, only_hand=False, scroll=0)
    agy_usage.start()             # single background daemon: quota query only, every 5 minutes
    body, scr = Body(), Screen(out)
    d, last_fetch, last_tick, dirty, frame = None, 0.0, -1, True, []
    try:
        while True:
            now = time.time()
            if now - last_fetch > FETCH_EVERY:
                nd = fetch()
                last_fetch = time.time()
                if nd is not None:
                    d, dirty = nd, True
            cols, rows = shutil.get_terminal_size((100, 30))
            tick = int(now * 2)       # header clock and spinner; Screen only rewrites rows that changed
            if dirty or tick != last_tick or (cols, rows) != scr.size:
                frame = compose(d, cols, rows, vs, body, now)   # cached until the next tick
                scr.draw(frame, (cols, rows))
                dirty, last_tick = False, tick
            elif vs.get('live'):
                scr.draw(shimmer(frame, vs, now), (cols, rows))  # sheen only: no fetch, no compose
            r, _, _ = select.select([sys.stdin], [], [], FRAME if vs.get('live') else 0.5)
            if r:
                for action in keys(os.read(fd, 64).decode(errors='ignore')):
                    if action == 'quit':
                        return
                    apply_key(action, vs, rows - 8)
                dirty = True
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        out.write(f'{RESET}{CSI}?7h{CSI}?25h{CSI}?1049l')
        out.flush()
