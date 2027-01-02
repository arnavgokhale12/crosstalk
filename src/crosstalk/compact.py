"""Compact telemetry: one scannable line per completed agent turn or coordinator envelope.

Pure and read-only. The original event text is never changed; `summary(e)` only describes it, so a
viewer can show the line by default and the full text on demand.

What gets a compact line
  * an agent's reply to you or to a script (a completed turn), and
  * a `[crosstalk run]` envelope (the prompt `crosstalk run` sends an agent, including restarts after an
    interrupted attempt) or any other script prompt, which is never shown raw by default.
  * a call to the local Qwen model (caller, duration and outcome), and
  * narration an agent writes mid-turn (`phase: progress`), even when addressed to the other agent.
What never does
  * your own messages, agent-to-agent messages that are not mid-turn narration (handoffs, their final
    replies and Antigravity scout results),
    replies that accept a lead transfer (`ACK:`), usage-limit notices and work steps.

Outcomes come only from what the text says. `VERIFIED: pass` is labelled agent-reported, never a
verified success; a reply with no report lines is just "replied".
"""
import re

from .safetext import blocker

AGENTS = ('codex', 'claude', 'agy')
NAME = {'you': 'You', 'codex': 'Codex', 'claude': 'Claude', 'script': 'Script', 'agy': 'Antigravity',
        'qwen': 'Qwen (local)'}
ENVELOPE = '[crosstalk run]'
SNIP = 110

_TAG = re.compile(r'^[\s>*_`-]*(SUMMARY|VERIFIED|VERDICT|ACK|BLOCKED|NEXT|NOTES)[*_`]*\s*:\s*(.*)$', re.I | re.M)
_NEG = re.compile(r"\b(?:fail\w*|errors?|not (?:run|pass\w*|verified|tested)|did ?n[o'’]t|could ?n[o'’]t|"
                  r"unable|skipped|unclear|cannot|can[o'’]?t|no tests? (?:were |was )?(?:run|ran)|"
                  r"nothing (?:was )?(?:run|tested)|untested)(?!\w)|(?<![\w/.])n/a(?![\w/]|\.\w)", re.I)
_ROLE = re.compile(r'^\[crosstalk run\] ROLE:\s*(\w+)', re.M)
_STEP = re.compile(r'^Current step:\s*(.+?)\s*(?:\((?:small|substantial)\))?\s*$', re.M)
_GOAL = re.compile(r'^Goal:\s*(.+)$', re.M)
RESTART_CUES = ('A previous attempt at this step was interrupted', 'Answer to your earlier BLOCKED question',
                'Review notes to address:')


def _flat(s, n=SNIP):
    s = re.sub(r'\*\*(.+?)\*\*', r'\1', str(s or ''))
    s = re.sub(r'`([^`]+)`', r'\1', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + '…'


def tags(text):
    """Last value of each report tag (SUMMARY, VERIFIED, ...), upper-cased keys."""
    out = {}
    for m in _TAG.finditer(text or ''):
        out[m.group(1).upper()] = m.group(2).strip()
    return out


def _first_line(text):
    for ln in (text or '').splitlines():
        ln = ln.strip().lstrip('#').strip()
        if ln and not _TAG.match(ln):
            return ln
    return ''


def outcome(text):
    """(state, label) from report lines only. state is one of
    blocked | fail | unclear | reported-pass | review-pass | review-fail | replied."""
    t = tags(text)
    if blocker(t.get('BLOCKED')):
        return 'blocked', 'blocked: ' + _flat(t['BLOCKED'], 70)
    if 'VERDICT' in t:
        v = t['VERDICT'].lower()
        if v.startswith('fail'):
            return 'review-fail', 'review verdict fail (agent-reported)'
        if v.startswith('pass') and not _NEG.search(v[4:]):
            return 'review-pass', 'review verdict pass (agent-reported)'
        return 'unclear', 'review verdict unclear'
    if 'VERIFIED' in t:
        v = t['VERIFIED'].lower().lstrip('*_` ')
        if v.startswith('fail'):
            return 'fail', 'reported fail'
        if v.startswith('pass') and not _NEG.search(v[4:]):
            return 'reported-pass', 'reported pass (agent-reported, not independently checked)'
        if v:
            return 'unclear', 'not verified (agent reported unclear)'
        return 'unclear', 'not verified (empty VERIFIED line)'
    return 'replied', 'replied, no verification reported'


def envelope(text):
    """Describe a `[crosstalk run]` prompt: (role, step-or-goal, restart?)."""
    role = (_ROLE.search(text) or [None, 'agent'])[1]
    step = _STEP.search(text)
    goal = _GOAL.search(text)
    what = step.group(1) if step else (goal.group(1) if goal else '')
    return role, what, any(c in text for c in RESTART_CUES)


def summary(e):
    """Compact description of event `e`, or None when it must stay as written.
    -> dict(state, icon, who, line) where `line` excludes the time (viewers add their own)."""
    if e.get('kind') != 'say':
        return None
    text, frm, to = e.get('text') or '', e.get('frm'), e.get('to')
    if frm == 'qwen':                            # already one line: caller and outcome, never any text
        state = e.get('state') if e.get('state') in ('running', 'ok') else 'fail'
        return dict(state=state, icon={'running': '◐', 'ok': '✓', 'fail': '✗'}[state], who=frm, line=_flat(text, 160))
    if text.lstrip().startswith(ENVELOPE):
        role, what, restart = envelope(text)
        state = 'restart' if restart else 'envelope'
        verb = 'restarted' if restart else 'sent'
        line = (f'{NAME.get(frm, "Crosstalk") if frm != "script" else "Crosstalk"} {verb} {role} prompt'
                f' → {NAME.get(to, to or "?")}' + (f' · {_flat(what, 80)}' if what else ''))
        return dict(state=state, icon='↻' if restart else '→', who=to or frm, line=line)
    if frm == 'script':                          # other automation prompts (e.g. scripts/ready_queue.py)
        job = re.search(r'^Job id:\s*(.+)$', text, re.M)
        goal = _GOAL.search(text)
        what = ' · '.join(_flat(m.group(1), 70) for m in (job, goal) if m) or _flat(_first_line(text), 80)
        return dict(state='envelope', icon='→', who=to or frm,
                    line=f'Script sent prompt → {NAME.get(to, to or "?")}' + (f' · {what}' if what else ''))
    if frm not in AGENTS:
        return None                              # your messages stay full
    progress = e.get('phase') == 'progress'
    if to not in ('you', 'script', None) and not progress:
        return None                              # agent-to-agent handoffs (and their final replies) stay full
    if progress:                                 # narration mid-turn, not an outcome
        snip = _flat(_first_line(text))
        return dict(state='progress', icon='·', who=frm,
                    line=f'{NAME.get(frm, frm)} update' + (f' — {snip}' if snip else ''))
    t = tags(text)
    if 'ACK' in t:
        return None                              # accepting a lead transfer is a handoff
    state, label = outcome(text)
    snip = _flat(t.get('SUMMARY') or _first_line(text))
    icon = {'blocked': '⏸', 'fail': '✗', 'review-fail': '✗', 'unclear': '?'}.get(state, '•')
    line = f'{NAME.get(frm, frm)} turn ended · {label}' + (f' — {snip}' if snip else '')
    return dict(state=state, icon=icon, who=frm, line=line)


def annotate(events):
    """Copies of `events` with a `c` summary where one applies (for the browser feed)."""
    out = []
    for e in events:
        c = summary(e)
        out.append(dict(e, c=c) if c else e)
    return out
