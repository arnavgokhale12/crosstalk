"""The terminal viewer. Keys: w work steps · h only agent handoffs · c compact/full text · u quota windows
report (u/Esc closes) · j/k scroll · g latest · q quit."""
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

from . import compact as compact_mod, feed, qwen, retry, usage, scout, agy_usage, web

RGB = {'you': (150, 165, 175), 'codex': (96, 165, 250), 'claude': (232, 128, 88), 'script': (180, 150, 220),
       'agy': (52, 211, 153), 'qwen': (168, 110, 255)}
NAME = {'you': 'You', 'codex': 'Codex', 'claude': 'Claude', 'script': 'Script', 'agy': 'Antigravity',
        'qwen': qwen.NAME, None: ''}
HOURS = 12
CSI = '\x1b['
IDLE_AFTER = 90          # seconds without a new event before an agent counts as idle (matches feed)
FETCH_EVERY = 3
RETRY_EVERY = 5          # seconds between reads of the saved retry state (local files only)
COMPACT_DEFAULT = True   # compact telemetry on start; `c` toggles the full original text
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


def build_lines(d, width, show_work, only_hand, compact=False):
    """compact: completed agent turns and `[crosstalk run]` envelopes become one state-change line
    (see compact.py); your messages and handoffs stay in full. Press c for the original text."""
    lines, last_day, prev_compact = [], '', False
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
            prev_compact = False
            continue
        c = compact_mod.summary(e) if compact else None
        if c:
            if not prev_compact:
                lines.append('')
            text = clean(c['line'])
            if c['who'] == 'qwen':
                text = text.replace(qwen.NAME, f'{fg("qwen", True)}{qwen.NAME}{RESET}', 1)
            lines.append(f'{DIM}{stamp:>8}{RESET} {fg(c["who"], True)}{c["icon"]}{RESET} {text}')
            prev_compact = True
            i += 1
            continue
        prev_compact = False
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
    return hash((d.get('rev'), tuple((e['at'], e['frm'], e['to'], e['kind'], e['text'] if e['frm'] == 'qwen' else len(e['text']))
                                     for e in d['events'])))      # rev: the feed rebuilt its events


class Body:
    """Wrapped body lines, cached until the events, the filter or the width change."""

    def __init__(self):
        self.key, self.lines = None, []

    def get(self, d, width, show_work, only_hand, compact=False):
        key = (content_key(d), width, show_work, only_hand, compact)
        grew = 0
        if key != self.key:
            new = build_lines(d, width, show_work, only_hand, compact)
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


# Playful word after a running timer only. Changes every VERB_EVERY seconds; each agent starts at its
# own place in the list so rows differ. Never shown for completed rows or with reduced motion.
VERBS = ('tinkering', 'noodling', 'percolating', 'puzzling', 'whittling', 'brewing', 'spelunking',
         'untangling', 'pondering', 'sleuthing', 'conjuring', 'tidying', 'wrangling', 'mulling',
         'simmering', 'sketching', 'rummaging', 'calibrating', 'finessing', 'scheming', 'polishing',
         'weaving', 'fiddling', 'distilling', 'juggling')
VERB_EVERY = 15
VERB_STRIDE = 7          # coprime with len(VERBS): consecutive words are far apart in the list


def activity_verb(who, now):
    """Stable for `who` within each VERB_EVERY-second window (deterministic across restarts)."""
    seed = sum(map(ord, str(who))) * 11
    return VERBS[(seed + int(now // VERB_EVERY) * VERB_STRIDE) % len(VERBS)]


def _row(who, indent, label, since, doing, now, width, spin, live=True):
    head = f'{indent}{spin} {label} {dur(since, now)}'
    animate = live and not reduced_motion()
    verb = f' {activity_verb(who, now)}…' if animate else ''
    room = width - len(head) - 3
    if len(verb) > room + 3:
        verb = ''
    room -= len(verb)
    tail = verb + (f' · {doing}' if doing and room >= 8 else '')
    if animate:
        return Live(who, head, tail, width, now)
    return fit(f'{fg(who, True)}{head}{RESET}{DIM}{tail}{RESET}', width)


def scout_row(record, now, width, spin):
    """One scout timer. Completed jobs stay visible for two minutes with a frozen duration."""
    state = record.get('state')
    provider = record.get('provider', 'agy')
    if provider not in ('agy', 'codex', 'claude', 'routing', 'local') or state not in ('running', 'done', 'failed'):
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
    label = {'routing': 'Scout routing', 'local': 'Local scout'}.get(provider) or NAME[provider] + ' scout'
    if state != 'running':
        spin = '✓' if state == 'done' else '×'
        label += ' ' + state + ' in'
    return _row('script' if provider in ('routing', 'local') else provider, '', label,
                start, '', finish, width, spin, live=state == 'running')


def qwen_rows(st, now, at, width, spin):
    """[(priority, row)] for the local model: a live timer per running call, else the last result for two
    minutes, so a call shorter than one refresh is still seen."""
    if busy(st, now, at):
        return [(0 if k == 0 else 3, _row('qwen', '', NAME['qwen'], t.get('since'), t.get('doing'), now, width, spin))
                for k, t in enumerate(tasks_of(st))]
    r = (st or {}).get('recent')
    if not r or not -5 <= now - r['finished'] <= qwen.RECENT:
        return []
    return [(4, fit(f'{fg("qwen", True)}{"✓" if r["ok"] else "×"} {NAME["qwen"]} {r["text"]}{RESET}'
                    f'{DIM} · {r["doing"]}{RESET}', width))]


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
    out += qwen_rows(st.get('qwen'), now, at, width, spin)
    scout_line = scout_row(scout_record or {}, now, width, spin)
    if scout_line and not ('qwen' in st and scout_record.get('provider') == 'local'):   # shown as Qwen above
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


def agents_line(d, now, agy_state=None, width=None, note=''):
    """'crosstalk  ● You  ● Codex  ● Claude  ○ Antigravity  ○ Qwen (local)': all five, even when idle or
    absent. With `width`, the Qwen label, then the note, then Antigravity shorten to keep all of them visible."""
    names = ((NAME['agy'], NAME['qwen']), (NAME['agy'], 'Qwen'), ('Agy', 'Qwen'))
    rows = [_agents(d, now, agy_state, *n) for n in names]
    if width is None:
        return rows[0]
    if note:
        notes = [f'   {n}' for n in (note, note.replace('Codex last input', 'Codex input'))]
        for size in (usage.vlen, lambda n: usage.vlen(n.split('▲')[0].rstrip())):   # whole note, then without its badge
            for row in rows:
                for n in notes:
                    if usage.vlen(row) + size(n) <= width:
                        return row + n
    return next((r for r in rows if usage.vlen(r) <= width), rows[-1])


def _agents(d, now, agy_state, agy, local):
    parts = []
    for who in ('you', 'codex', 'claude'):
        s = d['status'].get(who, {})
        active = busy(s, now, d.get('now')) if who != 'you' else s.get('active')
        dot = f'{CSI}38;2;74;222;128m●' if active else (f'{CSI}38;2;248;113;113m●' if s.get('limited') else f'{DIM}○')
        parts.append(f'{dot}{RESET} {fg(who, True)}{NAME[who]}{RESET}')
    dot = f'{CSI}38;2;74;222;128m●' if agy_state == 'running' else f'{DIM}○'
    parts.append(f'{dot}{RESET} {fg("agy", True)}{agy}{RESET}')
    dot = f'{CSI}38;2;74;222;128m●' if busy(d['status'].get('qwen'), now, d.get('now')) else f'{DIM}○'
    parts.append(f'{dot}{RESET} {fg("qwen", True)}{local}{RESET}')
    return f'{CSI}1mcrosstalk{RESET}  ' + '  '.join(parts)


CONTEXT_HEAVY, CONTEXT_ROTATE = 135_000, 170_000   # Codex last-input tokens (mirrored in index.html)


def context_badge(tok):
    """Codex last-input size -> (level, label). level is None, 'heavy' (>= 135k) or 'rotate' (>= 170k).
    Only describes the measured input size; makes no claim about cost or about any session reset."""
    if not isinstance(tok, (int, float)) or isinstance(tok, bool) or tok < CONTEXT_HEAVY:
        return None, ''
    if tok >= CONTEXT_ROTATE:
        return 'rotate', 'very large context: checkpoint and rotate'
    return 'heavy', 'large context'


def context_note(tok):
    """Header note: 'Codex last input 142k' plus a compact colored badge when heavy."""
    if not tok:
        return ''
    note = f'{DIM}Codex last input {round(tok / 1000)}k{RESET}'
    level, label = context_badge(tok)
    if level:
        color = '248;113;113' if level == 'rotate' else '251;191;36'
        note += f' {CSI}38;2;{color}m▲ {label}{RESET}'
    return note


def header(d, width, show_work, only_hand, now=None, agy_state=None, compact=False):
    now = time.time() if now is None else now
    note = context_note(d.get('codex_context_tokens'))
    mode = 'agent handoffs' if only_hand else ('all + work' if show_work else 'messages')
    mode += ' · compact' if compact else ''
    n = d.get('skipped')                  # log records the feed could not read: shown first, never cut off
    warn = f'{RETRY_WARN}{n} log record{"s" if n != 1 else ""} skipped{RESET} ' if n else ''
    title = agents_line(d, now, agy_state, width, note)
    keys = (f'{warn}{DIM}[w] work [h] handoffs [c] {"full" if compact else "compact"} [u] windows [j/k] scroll [g] latest [q] quit · {mode} · '
            f'{datetime.fromtimestamp(now):%-I:%M:%S %p}{RESET}')
    return [title, keys, DIM + '─' * width + RESET]


# ---------- lead capacity banner ----------

STALE_AFTER = 600        # seconds; older usage readings are ignored (except a confirmed limit of 0)
LEAD_TTL = 15            # seconds the lead lookup is reused (no file IO per frame)
WARN_AT, SAVE_AT = usage.WARN_LEFT, usage.PROTECT_LEFT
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
    """(level, text) for the lead's capacity, or None. Levels: warn (<= WARN_AT), save (<= SAVE_AT), out, both."""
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
    """Remembers, per viewer and only in memory, which agent this viewer saw low (<= WARN_AT, protected
    or confirmed exhausted), and says when it is back. Healthy needs both 5h and weekly fresh and > WARN_AT."""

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


QUOTA_SHORT = {'codex': 'Codex', 'claude': 'Claude', 'agy': 'Agy'}
QUOTA_TINY = {'codex': 'Cod', 'claude': 'Cla', 'agy': 'Agy'}
# (names, gap, bar_n, show_left, show_reset, show_tag, show_stale, pad_pct, na_text, sep)
QUOTA_TIERS = (
    (NAME,        '  ', 10, True,  True,  True,  True,  True,  'unavailable', f'  {DIM}│{RESET}  '),
    (NAME,        '  ', 10, False, True,  True,  True,  True,  'unavailable', f'  {DIM}│{RESET}  '),
    (NAME,        '  ',  5, False, True,  True,  True,  True,  'unavailable', f' {DIM}│{RESET} '),
    (NAME,        ' ',   0, False, True,  True,  True,  True,  'n/a',         f' {DIM}│{RESET} '),
    (NAME,        ' ',   0, False, False, True,  True,  True,  'n/a',         f' {DIM}│{RESET} '),
    (QUOTA_SHORT, ' ',   0, False, False, True,  True,  False, 'n/a',         ' '),
    (QUOTA_TINY,  ' ',   0, False, False, True,  True,  False, 'n/a',         ' '),
    (QUOTA_TINY,  ' ',   0, False, False, False, True,  False, 'n/a',         ' '),
    (QUOTA_TINY,  ' ',   0, False, False, False, False, False, 'n/a',         ' '),
)


def promoted(snap, lead, now, quota):
    peer = 'claude' if lead == 'codex' else 'codex'
    return (any(left <= 0 for left, _, _ in _windows(snap, peer, now))
            and bool(_usable(quota, now)) and quota['pct'] < 100)


def _quota_cell(who, entry, weekly, now, tier):
    """Render one 5h or weekly cell for `who` at the given QUOTA_TIERS spec."""
    _, _, bar_n, show_left, show_reset, show_tag, show_stale, pad_pct, na_text, _ = tier
    win = 'wk' if weekly else '5h'
    tag = f'{DIM}{win}{RESET} ' if show_tag else ''
    if not isinstance(entry, dict) or entry.get('pct') is None:
        return f'{tag}{DIM}{na_text}{RESET}'
    c = fg(who)
    rem = max(0.0, min(100.0, usage.left(entry)))
    parts = [tag] if tag else []
    if bar_n:
        k = int(round(rem / 100 * bar_n))
        parts.append(f'{c}{"█" * k}{RESET}{DIM}{"░" * (bar_n - k)}{RESET} ')
    pct = f'{round(rem)}%'
    parts.append(f'{c}{pct:>4}{RESET}' if pad_pct else f'{c}{pct}{RESET}')
    if show_left:
        parts.append(' left')
    if show_reset:
        rt = '↻' + usage.reset_text(entry, weekly)
        pad = 8 if not weekly else (10 if show_stale and usage.is_stale(entry, now) else 0)
        parts.append(f' {DIM}{rt:<{pad}}{RESET}' if pad else f' {DIM}{rt}{RESET}')
    if show_stale and usage.is_stale(entry, now):
        parts.append(f' {DIM}stale{RESET}')
    return ''.join(parts)


def _render_quota_tier(entries, now, tier):
    """Render all three agent quota rows with aligned columns for one tier."""
    names, gap, _, _, _, _, _, _, _, sep = tier
    nw = max(len(names[who]) for who, _, _ in entries)
    c5s = [_quota_cell(who, e5, False, now, tier) for who, e5, _ in entries]
    cws = [_quota_cell(who, ew, True, now, tier) for who, _, ew in entries]
    w5 = max(usage.vlen(c) for c in c5s)
    rows = []
    for (who, _, _), c5, cw in zip(entries, c5s, cws):
        label = f'{fg(who, True)}{names[who]:<{nw}}{RESET}'
        pad5 = ' ' * (w5 - usage.vlen(c5))
        rows.append(f'{label}{gap}{c5}{pad5}{sep}{cw}')
    return rows


def _quota_entries(snap, now):
    """[(who, 5h_entry, wk_entry)] for Codex, Claude, Antigravity. Never estimates Antigravity 5h."""
    snap = snap or {}
    agy_5h = snap.get('agy') if isinstance(snap.get('agy'), dict) and snap['agy'].get('pct') is not None else None
    try:
        agy_wk = snap['agy_wk'] if 'agy_wk' in snap else agy_usage.cached(now)
    except Exception:
        agy_wk = None
    return [
        ('codex', snap.get('codex'), snap.get('codex_wk')),
        ('claude', snap.get('claude'), snap.get('claude_wk')),
        ('agy', agy_5h, agy_wk),
    ]


def quota_rows(snap, now, cols):
    """Three aligned quota rows (Codex, Claude, Antigravity), richest tier fitting `cols`."""
    try:
        entries = _quota_entries(snap, now)
    except Exception:
        entries = [('codex', None, None), ('claude', None, None), ('agy', None, None)]
    for tier in QUOTA_TIERS:
        rows = _render_quota_tier(entries, now, tier)
        if max(usage.vlen(r) for r in rows) <= cols:
            return rows
    return [fit(r, cols) for r in rows]


# ---------- next workflow retry (saved scheduler state, see retry.py) ----------

RETRY_TINY = {'codex': 'Cod', 'claude': 'Cla', 'agy': 'Agy', 'qwen': 'Qwn', None: 'Run'}
RETRY_WARN = f'{CSI}38;2;250;204;21m'
RETRY_PROBLEMS = {
    'wake-not-running': 'armed wake is not running',
    'wake-expired': 'armed wake has expired',
    'wake-checkpoint-changed': 'armed wake no longer matches its run',
    'wake-unverified': 'armed wake could not be verified',
    'runs-unreadable': 'wake records unreadable',
    'runs-truncated': 'too many wake records, some not checked',
    'queue-unreadable': 'queue state unreadable',
    'queue-truncated': 'too many queue jobs, some not checked',
    'queue-job-invalid': 'damaged queue job ignored',
    'queue-time-invalid': 'queue job has an unusable time',
    'checks-unreadable': 'queue check settings unreadable',
}
# (label, wording, show_checks, show_reason, task_chars, show_clock, show_countdown)
RETRY_TIERS = (
    (True,  'full',  True,  True,  99, True,  True),
    (True,  'full',  False, True,  99, True,  True),
    (True,  'full',  False, False, 99, True,  True),
    (True,  'full',  False, False, 18, True,  True),
    (True,  'full',  False, False, 10, True,  True),
    (True,  'full',  False, False, 0,  True,  True),
    (True,  'short', False, False, 0,  True,  True),
    (False, 'short', False, False, 0,  True,  True),
    (False, 'tiny',  False, False, 0,  True,  True),
    (False, 'tiny',  False, False, 0,  True,  False),
    (False, 'tiny',  False, False, 0,  False, True),
    (False, 'tiny',  False, False, 0,  False, False),
)
RETRY_SECOND = 2         # the second agent's row never shows the checks or a reason


def _retry_checks(checks, now):
    """How often the queue looks, and when it last did. Never a guess at the next check."""
    state, every, last = checks.get('state'), checks.get('interval'), checks.get('last_check')
    if state == 'on' and every:
        text = 'queue checks every ' + re.sub(r' 00[sm]$', '', retry.countdown(every))
    else:
        text = {'busy': 'queue busy with a job', 'off': 'queue checks off', 'stale': 'queue checks stopped'}.get(state)
    if text and last and state != 'off':
        text += f' · last {retry.countdown(now - last).split()[0]} ago'
    return text


def _retry_when(e, now, words, clock, count):
    """The kind and time of one entry. Only a verified wake `wakes`; a queue time is always `after`."""
    kind, at = e['kind'], e['at']
    wakes, full, tiny = kind == 'scheduled', words == 'full', words == 'tiny'
    if at is None:
        lead = 'wake' if wakes else 'recheck' if kind == 'recheck' else 'eligible'
        if full and kind == 'recheck':
            lead = 'queue looks again'
        return lead + (' ?' if tiny else ', time unknown')
    if at <= now:
        if wakes:
            return 'wake due now'
        return 'eligible now' + (', waiting for the next queue check' if full else '')
    verb = 'wakes' if wakes else ('queue looks again after' if full else 'recheck') if kind == 'recheck' \
        else ('eligible after' if full else 'after')
    when, left = retry.clock(at, now), retry.countdown(at - now)
    if tiny:
        return ' '.join([verb] + [when.replace(' AM', 'AM').replace(' PM', 'PM')] * clock + [left.replace(' ', '')] * count)
    return f'{verb} {when} · in {left}'


def _retry_row(e, checks, now, tier, label):
    show_label, words, show_checks, show_reason, task_n, clock, count = tier
    who, full, tiny = e['owner'], words == 'full', words == 'tiny'
    name = (NAME[who] if who else 'Paused run') if full else RETRY_TINY[who] if tiny else QUOTA_SHORT.get(who) or (
        'Qwen' if who else 'Run')
    sep = f' {DIM}·{RESET} '
    if full and e['kind'] == 'recheck' and (e['at'] is None or e['at'] > now):
        name_gap = sep                  # it is the queue that looks again, not the agent
    else:
        name_gap = ' '
    out = f'{fg(who, True)}{name}{RESET}{name_gap}' + _retry_when(e, now, words, clock, count)
    if show_label:
        out = f'{label if full else label.replace("Next retry", "Retry")}  {out}'
    if e.get('held'):
        word = 'queue checks off' if checks.get('state') == 'off' else 'queue checks stopped'
        out += f' {DIM}held{RESET}' if tiny else f'{sep}{RETRY_WARN}{word if full else word[6:]}{RESET}'
    if show_reason:
        out += sep + ('reset unknown' if e['kind'] == 'recheck' else e['reason'])
    task = e['task'] or ''
    if task and task_n:
        out += f'{sep}{DIM}{task if len(task) <= task_n else task[:task_n - 1] + "…"}{RESET}'
    # A wake does not depend on the queue, so queue checks being off says nothing about it.
    text = _retry_checks(checks, now) if show_checks and not e.get('held') else None
    if text and (e['kind'] != 'scheduled' or checks.get('state') in ('on', 'busy')):
        out += f'{sep}{DIM}{text}{RESET}'
    return out


def _retry_fit(options, cols):
    """The first option that fits, else the last one cut to `cols`."""
    for i, row in enumerate(options):
        if usage.vlen(row) <= cols:
            return i, row
    return len(options) - 1, fit(options[-1], cols)


def _retry_rows(status, now, cols):
    state, e, checks = status['state'], status['next'], status['checks']
    rows = []
    if e:
        used, row = _retry_fit([_retry_row(e, checks, now, t, 'Next retry') for t in RETRY_TIERS], cols)
        rows.append(row)
        others = [x for a, x in status['agents'].items() if x and a != e['owner']]
        if others:
            x = min(others, key=lambda x: (x['at'] is None, x['at'] or 0))
            tiers = RETRY_TIERS[max(used, RETRY_SECOND):]        # not wider in style than the row above
            rows.append(_retry_fit([_retry_row(x, checks, now, t, f'{"Also":<{10 if t[1] == "full" else 5}}')
                                    for t in tiers], cols)[1])
    elif state == 'unavailable':
        rows.append(_retry_fit([f'Next retry  {RETRY_WARN}unknown · queue state unreadable{RESET}',
                                f'Retry  {RETRY_WARN}unknown · queue unreadable{RESET}',
                                f'Retry  {RETRY_WARN}unknown{RESET}'], cols)[1])
    elif state != 'absent':
        text = _retry_checks(checks, now)
        rows.append(_retry_fit([f'{DIM}Next retry  none pending{" · " + text if text else ""}{RESET}',
                                f'{DIM}Next retry  none pending{RESET}', f'{DIM}Retry  none{RESET}'], cols)[1])
    hide = {'internal-error'} if e else {'internal-error', 'queue-unreadable'}      # already said above
    if state == 'absent':
        hide.add('checks-unreadable')       # no queue to check
    bad = [p for p in status['problems'] if p['code'] not in hide]
    if bad:
        text = '! ' + RETRY_PROBLEMS.get(bad[0]['code'], 'saved retry state has a problem')
        more = f' · +{len(bad) - 1} more' if len(bad) > 1 else ''
        task = f' · {bad[0]["task"]}' if bad[0]['task'] else ''
        short = text if len(text) <= cols else text[:max(0, cols - 1)] + '…'
        rows.append(_retry_fit([f'{RETRY_WARN}{t}{RESET}' for t in (text + task + more, text + more, short)], cols)[1])
    return rows


def retry_rows(status, now, cols):
    """Header rows for a retry.status() dict: the next retry, another agent's own entry, a warning.
    Pure: times are recomputed from `now`, nothing is read. No value or no scheduler gives no rows."""
    if not status:
        return []
    try:
        return _retry_rows(status, now, cols)
    except Exception:
        return []


# ---------- windows report overlay (u opens, u/Esc closes, j/k scroll) ----------

REPORT_TTL = 5           # seconds a windows.report() result is reused while the overlay is open


def windows_text(view_state, now):
    """Plain text of windows.render(windows.report()), cached for REPORT_TTL seconds. Never raises."""
    c = view_state.get('wreport')
    if c and 0 <= now - c[0] < REPORT_TTL:
        return c[1]
    try:
        from . import windows
        text = windows.render(windows.report())
        text = text if isinstance(text, str) else ''
    except Exception:
        text = None
    if not text or not text.strip():
        text = ('No quota windows recorded yet.\n\nReadings are saved quietly while the viewer or '
                '`crosstalk web` runs.' if text is not None else 'Windows report unavailable (crosstalk.windows not readable).')
    view_state['wreport'] = (now, text)
    return text


def windows_body(text, cols):
    """Report lines wrapped to `cols`, keeping each line's indent. Control characters are dropped."""
    out, w = [], max(8, cols - 2)
    for raw in text.splitlines():
        ln = ANSI.sub('', raw.replace('\t', '    '))
        ln = ''.join(ch for ch in ln if ch >= ' ' and ch != '\x7f')
        if not ln.strip():
            out.append('')
            continue
        ind = ' ' * min(len(ln) - len(ln.lstrip(' ')), w // 2)
        out += textwrap.wrap(ln.strip(), w, initial_indent=ind, subsequent_indent=ind + '  ') or ['']
    return out


def windows_screen(d, cols, rows, view_state, now, record):
    title = agents_line(d, now, None, cols) if d else f'{CSI}1mcrosstalk{RESET}'
    keys = f'{INV} Quota windows {RESET}{DIM}  [j/k] scroll  [g] top  [u/Esc] close  [q] quit{RESET}'
    head = [title, keys, DIM + '─' * cols + RESET]
    foot = footer(d, cols, rows, now, record) if d else []
    body = windows_body(windows_text(view_state, now), cols)
    room = max(0, rows - len(head) - len(foot))
    top = max(0, min(view_state.get('wscroll', 0), max(0, len(body) - room)))
    view_state['wscroll'] = top
    view = body[top:top + room]
    if top + room < len(body) and view:
        view[-1] = f'{DIM}  ↓ {len(body) - top - room + 1} more lines · j to scroll{RESET}'
    return head + view + [''] * (room - len(view)) + foot


def compose(d, cols, rows, view_state, body, now=None, snap=None, lead=None):
    """The full screen as exactly `rows` lines, each at most `cols` wide. Updates view_state['scroll']."""
    now = time.time() if now is None else now
    rows, cols = max(1, rows), max(1, cols)
    if view_state.get('windows'):
        try:
            screen = windows_screen(d, cols, rows, view_state, now, view_state.get('scout_record', {}))
        except Exception:
            screen = ['crosstalk', '', 'Windows report unavailable. Press u to close.']
    elif d is None:
        screen = ['crosstalk', '', 'Could not read the session logs yet. Retrying…']
    else:
        sw, oh, cp = view_state['show_work'], view_state['only_hand'], view_state.get('compact', False)
        # Local, prompt-free scout state. Read at most once per second per viewer.
        if now >= view_state.get('scout_next', 0):
            view_state['scout_next'] = now + 1
            try:
                view_state['scout_record'] = scout.status()
            except Exception:
                view_state['scout_record'] = {}
        record = view_state.get('scout_record', {})
        sstate = record.get('state') if record.get('provider','agy') == 'agy' else None
        if snap is None:
            try:
                snap = usage.snapshot()
            except Exception:
                snap = {}
        head = header(d, cols, sw, oh, now, sstate, cp)
        quota = quota_rows(snap, now, cols)
        head[2:2] = quota                           # Codex, Claude, Antigravity 5h | wk above the rule
        lines, grew = body.get(d, cols, sw, oh, cp)
        scroll = view_state['scroll']
        if scroll and grew > 0:
            scroll += grew        # keep the scrolled-back view still while new lines arrive
        scroll_line = f'{INV} scrolled back {scroll} lines · g for latest {RESET}' if scroll else None
        foot = footer(d, cols, rows, now, record)
        warn = banner_line(snap, now, lead)
        if warn:
            head.append(warn)                        # just below the rule, above the messages
        if scroll_line:
            head.append(scroll_line)
        back = return_line(view_state, snap, now, cols)
        if back and rows >= len(head) + len(foot) + 4:
            head.append(back)                        # below the lead warning; dropped first when short
        # Below the quota rows; only as many as leave everything else in place.
        spare = rows - len(head) - len(foot) - 4
        head[2 + len(quota):2 + len(quota)] = retry_rows(view_state.get('retry'), now, cols)[:max(0, spare)]
        if rows < len(head) + len(foot) + 3:        # tiny pane: keep the title, drop the rest of the header
            head = ([head[0]] + ([warn] if warn and rows >= len(foot) + 3 else [])
                    + ([scroll_line] if scroll_line and rows >= len(foot) + 4 + bool(warn) else []))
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


KEYS = {'q': 'quit', '\x03': 'quit', 'w': 'work', 'h': 'hand', 'c': 'compact', 'k': 'up', 'j': 'down', 'g': 'latest',
        'u': 'windows', '\x1b': 'close',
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
    if action == 'windows':
        vs['windows'] = not vs.get('windows')
        vs['wscroll'], vs['wreport'] = 0, None
        return
    if action == 'close':
        vs['windows'] = False
        return
    if vs.get('windows'):        # the report reads top-down: j/down moves forward, g returns to the top
        step = {'down': 3, 'up': -3, 'pgdn': max(1, page), 'pgup': -max(1, page)}.get(action)
        if step is not None:
            vs['wscroll'] = max(0, vs.get('wscroll', 0) + step)
        elif action == 'latest':
            vs['wscroll'] = 0
        return
    if action == 'work':
        vs['show_work'] = not vs['show_work']
    elif action == 'hand':
        vs['only_hand'] = not vs['only_hand']
    elif action == 'compact':
        vs['compact'] = not vs.get('compact', False)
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
    out = sys.stdout
    try:                          # from here on, however main ends, the terminal is given back
        tty.setcbreak(fd)
        out.write(f'{CSI}?1049h{CSI}?25l{CSI}?7l')     # alt screen, hide cursor, no autowrap
        out.flush()
        vs = dict(show_work=True, only_hand=False, scroll=0, compact=COMPACT_DEFAULT)
        agy_usage.start()             # single background daemon: quota query only, every 5 minutes
        recorder = web.QuotaRecorder()   # passive quota history: at most one local write every 2 minutes, off-thread
        body, scr = Body(), Screen(out)
        d, last_fetch, last_local, last_retry, last_tick, dirty, frame = None, 0.0, 0.0, 0.0, -1, True, []
        while True:
            now = time.time()
            if now - last_fetch > FETCH_EVERY:
                nd = fetch()
                last_fetch = time.time()
                if nd is not None:
                    d, dirty = nd, True
            if now - last_local >= 1:    # one small file: local calls are often shorter than a fetch
                last_local = now
                qwen.refresh(d, now)
            if now - last_retry >= RETRY_EVERY:      # compose only counts down from this
                last_retry = now
                vs['retry'] = retry.status(now)
            recorder.maybe(now)       # non-blocking; returns at once unless a recording is due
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
