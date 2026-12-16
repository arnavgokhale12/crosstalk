"""The terminal viewer. Keys: w work steps · h only Codex<->Claude · j/k scroll · g latest · q quit."""
import os
import re
import select
import shutil
import sys
import termios
import textwrap
import time
import tty
from datetime import datetime

from . import feed

RGB = {'you': (150, 165, 175), 'codex': (96, 165, 250), 'claude': (232, 128, 88), 'script': (180, 150, 220)}
NAME = {'you': 'You', 'codex': 'Codex', 'claude': 'Claude', 'script': 'Script', None: ''}
HOURS = 12
CSI = '\x1b['


def fg(who, bold=False):
    r, g, b = RGB.get(who, (200, 200, 200))
    return f'{CSI}{"1;" if bold else ""}38;2;{r};{g};{b}m'


DIM, RESET, INV = f'{CSI}2m', f'{CSI}0m', f'{CSI}7m'


def fetch():
    try:
        return feed.timeline(hours=HOURS, limit=400)
    except Exception:
        return None


def clean(t):
    t = re.sub(r'\*\*(.+?)\*\*', r'\1', t)
    t = re.sub(r'`([^`]+)`', r'\1', t)
    return t


def build_lines(d, width, show_work, only_hand):
    lines, last_day = [], ''
    ev = d['events']
    if only_hand:
        ev = [e for e in ev if e['kind'] == 'say' and {e['frm'], e['to']} == {'codex', 'claude'}]
    elif not show_work:
        ev = [e for e in ev if e['kind'] != 'work']
    i = 0
    body_w = max(20, width - 4)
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
        hand = {e['frm'], e['to']} == {'codex', 'claude'}
        if e['kind'] == 'limit':
            head = f'{CSI}1;38;2;248;113;113m■ {NAME[e["frm"]]} hit its usage limit{RESET}'
        else:
            head = (f'{fg(e["frm"], True)}{NAME[e["frm"]]}{RESET} → {fg(e["to"], True)}{NAME[e["to"]]}{RESET}'
                    + (f' {INV}{fg(e["frm"])} handoff {RESET}' if hand else ''))
        lines += ['', f'{head}  {DIM}{stamp}{RESET}']
        text = clean(e['text'])
        paras = text.split('\n')
        out = []
        for p in paras:
            out += textwrap.wrap(p, body_w) or ['']
        if len(out) > 14:
            out = out[:13] + [f'… ({len(out) - 13} more lines)']
        bar = fg(e['frm']) + '│' + RESET
        lines += [f'{bar} {ln}' for ln in out]
        i += 1
    return lines


def header(d, width, show_work, only_hand):
    now = time.time()
    parts = []
    for who in ('you', 'codex', 'claude'):
        s = d['status'][who]
        active, limited = s['active'], s['limited']
        dot = f'{CSI}38;2;74;222;128m●' if active else (f'{CSI}38;2;248;113;113m●' if limited else f'{DIM}○')
        parts.append(f'{dot}{RESET} {fg(who, True)}{NAME[who]}{RESET}')
    tok = d.get('codex_context_tokens')
    note = f'{DIM}Codex context {round(tok / 1000)}k tokens/step{RESET}' if tok else ''
    mode = 'Codex↔Claude only' if only_hand else ('all + work' if show_work else 'messages')
    title = f'{CSI}1mcrosstalk{RESET}  ' + '  '.join(parts) + f'   {note}'
    keys = f'{DIM}[w] work  [h] handoffs  [j/k] scroll  [g] latest  [q] quit · {mode} · {datetime.now():%-I:%M:%S %p}{RESET}'
    return [title, keys, DIM + '─' * width + RESET]


def footer(d, width):
    """Codex-style 'Working (3m 34s)' lines pinned to the bottom, one per busy agent."""
    now = time.time()
    out = []
    for who in ('codex', 'claude'):
        st = d['status'][who]
        if not st.get('since'):
            continue
        secs = int(now - st['since'])
        dur = f'{secs // 60}m {secs % 60:02d}s' if secs >= 60 else f'{secs}s'
        spin = '◐◓◑◒'[int(now * 2) % 4]
        head = f'{spin} {NAME[who]} working ({dur})'
        room = width - len(head) - 4
        doing = f' · {st["doing"][:room]}' if st.get('doing') and room > 10 else ''
        out.append(f'{fg(who, True)}{head}{RESET}{DIM}{doing}{RESET}')
    return ([''] + out) if out else []


def main():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    sys.stdout.write(f'{CSI}?1049h{CSI}?25l')
    show_work, only_hand, scroll = True, False, 0
    d, last_fetch, dirty = None, 0, True
    try:
        while True:
            if time.time() - last_fetch > 3:
                nd = fetch()
                last_fetch = time.time()
                if nd is not None:
                    d, dirty = nd, True
            if dirty:
                cols, rows = shutil.get_terminal_size((100, 30))
                if d is None:
                    screen = ['crosstalk', '', 'Could not read the session logs yet. Retrying…']
                else:
                    head = header(d, cols, show_work, only_hand)
                    body = build_lines(d, cols, show_work, only_hand)
                    foot = footer(d, cols)
                    room = rows - len(head) - len(foot)
                    scroll = max(0, min(scroll, max(0, len(body) - room)))
                    end = len(body) - scroll
                    view = body[max(0, end - room):end]
                    if scroll:
                        head[1] += f'  {INV} scrolled back {scroll} lines · g for latest {RESET}'
                    screen = head + view + [''] * (room - len(view)) + foot
                sys.stdout.write(f'{CSI}H{CSI}2J' + '\n'.join(s for s in screen) + RESET)
                sys.stdout.flush()
                dirty = False
            if d is not None and any(st.get('since') for st in d['status'].values()):
                dirty = True
            r, _, _ = select.select([sys.stdin], [], [], 0.5)
            if r:
                ch = os.read(fd, 8).decode(errors='ignore')
                if ch in ('q', '\x03'):
                    break
                if ch == 'w':
                    show_work = not show_work
                elif ch == 'h':
                    only_hand = not only_hand
                elif ch in ('k', '\x1b[A'):
                    scroll += 3
                elif ch in ('j', '\x1b[B'):
                    scroll = max(0, scroll - 3)
                elif ch == 'g':
                    scroll = 0
                dirty = True
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write(f'{RESET}{CSI}?25h{CSI}?1049l')
        sys.stdout.flush()


