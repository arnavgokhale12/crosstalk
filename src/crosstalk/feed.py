"""Read Codex CLI and Claude Code session logs and merge them into one timeline.

Read-only. Nothing here writes to the logs or talks to either agent.

Each event is a dict:
    at    unix time
    frm   'you' | 'codex' | 'claude' | 'script' | 'qwen' (local model calls, see qwen.py)
    to    'you' | 'codex' | 'claude' | None
    kind  'say' (a message) | 'work' (a command, file edit, search) | 'limit'
    text  the message or a one-line summary of the step
    phase (agent messages, when the log says) 'final' = the turn's answer, 'progress' = narration mid-turn
"""
import glob
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from . import qwen
from .safetext import strip_controls

HOME = Path.home()
CODEX_HOME = Path(os.environ.get('CODEX_HOME', HOME / '.codex'))
CLAUDE_HOME = Path(os.environ.get('CLAUDE_CONFIG_DIR', HOME / '.claude'))
MAX_BACK = 400_000_000   # never read more than this far back into one Codex rollout
MAX_TEXT = 4000
LINK_WINDOW = 180        # seconds between a Codex `claude -p` call and the Claude session it started
# An open turn whose log file has not been written for this long is treated as dead (crash, killed
# terminal, a prompt waiting on you). Better to drop a timer than to show one that keeps counting.
STALE_AFTER = int(os.environ.get('CROSSTALK_STALE_AFTER', 900))
STEP_LEN = 80            # `doing` is a short label, not the full command
CLAUDE_END = ('end_turn', 'stop_sequence', 'max_tokens', 'refusal')
CODEX_PHASE = {'final_answer': 'final', 'commentary': 'progress'}
_cache = {}   # unused; tests/bench_local.py still reads it


NOISE_PREFIXES = (
    '<environment_context', '# AGENTS.md', '<user_instructions', '<permissions', '<command-',
    '<local-command', '<system-reminder', '<task-notification', 'Base directory for this skill',
)
# Messages typed into Codex that start with one of these came from Claude, not you
# (for example a script that lets Claude ask Codex a question). Comma-separated override.
FROM_CLAUDE = tuple(p.strip() for p in os.environ.get('CROSSTALK_FROM_CLAUDE', '[from Claude]').split(',') if p.strip())
CLAUDE_CALL = re.compile(r'\bclaude\b[^\n|;&]*?\s(-p|--print)\b')


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace('Z', '+00:00')).timestamp()
    except Exception:
        return 0.0


def _clip(t, n=MAX_TEXT):
    t = (t or '').strip()
    return t if len(t) <= n else t[:n] + ' …'


def _unjson(text):
    """Structured answers (codex exec --output-schema) read better as lines than as raw JSON."""
    t = text.strip()
    if t.startswith('{') and t.endswith('}'):
        try:
            d = json.loads(t)
            if isinstance(d, dict):
                return '\n'.join(f'{k.replace("_", " ")}: {v}' for k, v in d.items() if v not in ('', None))
        except Exception:
            pass
    return text


def _noise(text):
    return not text or text.startswith(NOISE_PREFIXES) or 'Caveat: The messages below' in text


def _one_line(s, n=220):
    s = re.sub(r'\s+', ' ', str(s)).strip()
    return s[:n] + (' …' if len(s) > n else '')


def _codex_step(raw):
    """Codex wraps tool use in small scripts; show the command itself, not the wrapper."""
    raw = str(raw)
    m = re.search(r'\bcmd\s*:\s*(?:[\w.]+\([^)]*\)\s*\+\s*)?(["\'`])(.*?)(?:(?<!\\)\1|$)', raw, re.S)
    if m:
        return _one_line(m.group(2).replace('\\n', ' '))
    if 'write_stdin' in raw:
        return 'waiting on a running command'
    m = re.search(r'tools\.(\w+?)__(\w+)', raw)
    if m:
        return _one_line(f"{m.group(1)}: {m.group(2)} " + re.sub(r'^.*?\(\{', '', raw)[:160])
    return _one_line(raw)


# Record types _parse_codex ignores; these hold tool output and reasoning, often many MB per line.
# Matches only unescaped quotes, so text inside a JSON string can never trigger it.
_CODEX_SKIP = re.compile(rb'"type":\s*"compacted"|'
                         rb'"payload":\s*\{"type":\s*"(?:function_call_output|custom_tool_call_output|reasoning)"')


def _parse_codex(lines, state):
    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue
        t, p = d.get('type'), d.get('payload') or {}
        at = _ts(d.get('timestamp'))
        out = state['events']
        n = len(out)
        if t == 'event_msg' and p.get('type') in ('task_started', 'turn_started'):
            _codex_turn_start(state, p, at)
            continue
        if t == 'event_msg' and p.get('type') in ('task_complete', 'turn_complete', 'turn_aborted'):
            tid = p.get('turn_id')
            if tid:
                state['turns'].pop(tid, None)
            else:                             # cannot tell which turn ended: stop all rather than guess
                state['turns'].clear()
            continue
        if t == 'response_item' and p.get('type') == 'message':
            text = '\n'.join(c.get('text', '') for c in p.get('content', [])
                             if c.get('type') in ('input_text', 'output_text'))
            text = re.sub(r'<image name=\[Image #\d+\][^>]*>', '[image]', text).strip()
            if _noise(text):
                continue
            if p.get('role') == 'user':
                # `crosstalk run` envelopes are coordinator prompts, never something you typed
                frm = ('claude' if text.startswith(FROM_CLAUDE) else
                       'script' if text.startswith('[crosstalk run]') else 'you')
                state.setdefault('peer', frm)
                out.append(dict(at=at, frm=frm, to='codex', kind='say', text=_clip(text)))
            elif p.get('role') == 'assistant':
                e = dict(at=at, frm='codex', to=state.get('peer', 'you'), kind='say', text=_clip(_unjson(text)))
                phase = CODEX_PHASE.get(p.get('phase'))
                if phase:
                    e['phase'] = phase
                out.append(e)
        elif t == 'response_item' and p.get('type') in ('custom_tool_call', 'function_call'):
            raw = p.get('input') or p.get('arguments') or ''
            if isinstance(raw, dict):
                raw = json.dumps(raw)
            try:
                j = json.loads(raw)
                if isinstance(j, dict):
                    raw = j.get('cmd') or j.get('command') or raw
                if isinstance(raw, list):
                    raw = ' '.join(map(str, raw))
            except Exception:
                pass
            kind = 'call' if CLAUDE_CALL.search(str(raw)) else 'work'
            out.append(dict(at=at, frm='codex', to=None, kind=kind, text=_codex_step(raw)))
        elif t == 'event_msg' and p.get('type') == 'token_count':
            tok = ((p.get('info') or {}).get('last_token_usage') or {}).get('input_tokens')
            if tok:
                state['tokens'] = tok
        elif t == 'event_msg' and 'usage limit' in str(p.get('message', '')):
            out.append(dict(at=at, frm='codex', to=None, kind='limit', text=_clip(str(p['message']), 300)))
        for e in out[n:]:
            _codex_turn_note(state, e)


def _codex_turn_start(state, p, at):
    since = p.get('started_at')
    since = float(since) if isinstance(since, (int, float)) and since > 0 else at
    if not since:                             # no trustworthy start time: show no timer at all
        return
    tid = p.get('turn_id') or f'?{since}'
    root = p.get('root_turn_id')
    # A thread runs one turn at a time; a new start means any earlier open turn ended without a
    # completion record (crash, resume). Keep only a parent this turn says it is nested under.
    for old in list(state['turns']):
        if old != root:
            del state['turns'][old]
    kind = 'turn'
    pend = state.pop('pending_from', None)
    if pend and abs(pend[0] - since) <= 5:
        kind = 'delegated' if pend[1] == 'claude' else 'turn'
    state['turns'][tid] = dict(since=since, doing=None, kind=kind, typed=pend is not None)


def _codex_turn_note(state, e):
    """Attach a message or step to the open turn it happened in (the newest one)."""
    turns = state['turns']
    if e['frm'] in ('you', 'claude', 'script') and e['kind'] == 'say':
        cur = max(turns.values(), key=lambda x: x['since'], default=None)
        if cur is not None and not cur['typed']:
            cur['typed'] = True
            cur['kind'] = 'delegated' if e['frm'] == 'claude' else 'turn'
        elif cur is None:
            state['pending_from'] = (e['at'], e['frm'])
    elif e['frm'] == 'codex' and e['kind'] in ('work', 'call'):
        cur = max(turns.values(), key=lambda x: x['since'], default=None)
        if cur is not None and e['at'] >= cur['since'] - 1:
            cur['doing'] = _one_line(e['text'], STEP_LEN)


def _first_ts(blob):
    for line in blob.splitlines()[1:50]:
        m = re.search(rb'"timestamp":\s*"([^"]+)"', line)
        if m:
            return _ts(m.group(1).decode())
    return None


_codex_state = {}


def codex_events(path, cutoff):
    """Events from one Codex rollout. The first read goes back far enough to cover `cutoff`
    (rollouts reach hundreds of MB); later reads only parse lines appended since."""
    size = os.path.getsize(path)
    st = _codex_state.get(path)
    if st is None or size < st['offset'] or cutoff < st['cutoff']:
        start, chunk = size, 8_000_000
        with open(path, 'rb') as f:
            while start > 0:
                start = max(0, size - chunk)
                f.seek(start)
                ts = _first_ts(f.read(200_000))
                if start == 0 or (ts and ts < cutoff) or chunk >= MAX_BACK:
                    break
                chunk *= 2
            skip = False
            if start > 0:                     # mid-file start: drop the cut first line, unless it is whole
                f.seek(start - 1)
                skip = f.read(1) != b'\n'
        st = _codex_state[path] = dict(offset=start, cutoff=cutoff, events=[], tokens=None, skip=skip,
                                       turns={})
    if size > st['offset']:
        _parse_codex(_lines_from(path, st, _CODEX_SKIP), st)
    return st['events'], st['tokens']


_HEAD = 65_536      # a record's first bytes, enough to decide whether to skip it
_PIECE = 1 << 20    # skipped records are drained in pieces this size, never held whole


def _lines_from(path, st, skip=None):
    """Stream complete lines from st['offset'], one record in memory at a time, advancing the offset
    past each line as it is handed out. A partial final record (still being written) is left for the
    next call. st['skip'] drops one leading partial line; records whose first 300 bytes match the
    `skip` pattern are drained unread."""
    with open(path, 'rb') as f:
        f.seek(st['offset'])
        while True:
            head = f.readline(_HEAD)
            if not head:
                return
            drop = st.get('skip') or (skip is not None and skip.search(head, 0, 300))
            parts, n, last = ([] if drop else [head]), len(head), head
            while not last.endswith(b'\n'):
                last = f.readline(_PIECE)
                if not last:
                    return                    # partial final record: offset stays before it
                n += len(last)
                if not drop:
                    parts.append(last)
            st['offset'] += n
            if drop:
                st['skip'] = False
                continue
            yield (head if len(parts) == 1 else b''.join(parts)).decode('utf-8', 'replace')


def _parse_claude(lines, st):
    """Headless sessions (`claude -p`) start with a queued prompt.

    Turn tracking: a turn starts at a real prompt (never a tool result or injected meta text) and
    ends at a final assistant stop (end_turn …), a turn_duration record, an interrupt or an API
    error. Injected/command prompts only count once Claude actually answers them."""
    out = st['events']
    for line in lines:
        if ('"type":"user"' not in line and '"type":"assistant"' not in line and '"queue-operation"' not in line
                and '"type":"system"' not in line):
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        at = _ts(d.get('timestamp'))
        typ = d.get('type')
        if typ == 'queue-operation' and d.get('operation') == 'enqueue':
            if st['headless'] is None and not st['seen_user']:
                st['headless'] = True
                out.append(dict(at=at, frm='script', to='claude', kind='say', text=_clip(d.get('content', '')),
                                headless=True, sid=st['sid']))
            continue
        if d.get('isSidechain'):
            continue
        prev_at, st['last_at'] = st['last_at'], at or st['last_at']
        m = d.get('message') or {}
        c = m.get('content')
        if typ == 'system':
            if d.get('subtype') == 'turn_duration':
                st['turn'] = None
            continue
        if typ == 'user':
            st['seen_user'] = True
            if isinstance(c, list):
                texts = [x.get('text', '') for x in c if isinstance(x, dict) and x.get('type') == 'text']
                if any(t.lstrip().startswith('[Request interrupted') for t in texts):
                    st['turn'] = None
                    continue
                if any(isinstance(x, dict) and x.get('type') == 'tool_result' for x in c):
                    continue
                c = '\n'.join(texts)
            if not isinstance(c, str):
                continue
            if c.lstrip().startswith('[Request interrupted'):
                st['turn'] = None
                continue
            text = re.sub(r'<pasted_content[^>]*>.*?</pasted_content[^>]*>', '[pasted text]', c, flags=re.S).strip()
            if not (d.get('isMeta') or d.get('isCompactSummary') or text.startswith('<local-command')) and at:
                cur = st['turn']
                # A prompt queued while Claude is busy joins the running turn; after a long silence the
                # old turn's end was lost, so start fresh.
                if not (cur and not cur['pending'] and prev_at and at - prev_at < STALE_AFTER):
                    st['turn'] = dict(since=at, doing=None, pending=_noise(text))
            if st['headless']:
                continue
            if not _noise(text):
                out.append(dict(at=at, frm='you', to='claude', kind='say', text=_clip(text), sid=st['sid']))
        elif typ == 'assistant' and isinstance(c, list):
            turn = st['turn']
            if turn:
                turn['pending'] = False
            for x in c:
                if not isinstance(x, dict):
                    continue
                if x.get('type') == 'text' and x.get('text', '').strip():
                    e = dict(at=at, frm='claude', to='script' if st['headless'] else 'you', kind='say',
                             text=_clip(x['text']), sid=st['sid'])
                    sr = m.get('stop_reason')
                    if sr in CLAUDE_END or sr == 'tool_use':
                        e['phase'] = 'final' if sr in CLAUDE_END else 'progress'
                    out.append(e)
                elif x.get('type') == 'tool_use':
                    inp = x.get('input') or {}
                    desc = (inp.get('description') or inp.get('file_path') or inp.get('query')
                            or inp.get('command') or inp.get('prompt') or '')
                    step = f"{x.get('name')}: {_one_line(desc)}"
                    out.append(dict(at=at, frm='claude', to=None, kind='work', text=step, sid=st['sid']))
                    if turn:
                        turn['doing'] = _one_line(step, STEP_LEN)
            if m.get('stop_reason') in CLAUDE_END or d.get('isApiErrorMessage'):
                st['turn'] = None


_claude_state = {}


def claude_session(path):
    """Events and turn state for one Claude Code session file; later calls only parse appended lines."""
    size = os.path.getsize(path)
    st = _claude_state.get(path)
    if st is None or size < st['offset']:
        st = _claude_state[path] = dict(offset=0, events=[], headless=None, seen_user=False, turn=None,
                                        last_at=0.0, sid=Path(path).stem)
    if size > st['offset']:
        _parse_claude(_lines_from(path, st), st)
    return st


def claude_events(path):
    """Events from one Claude Code session file."""
    return claude_session(path)['events']


def _live(since, mtime, now):
    return bool(since) and now - mtime < STALE_AFTER and since <= now + 5


_lock = threading.RLock()   # `crosstalk web` serves /feed from several threads; the caches are shared


def timeline(hours=36, limit=None, now=None):
    with _lock:
        return _timeline(hours, limit, now)


def _prune(cache, keep):
    """Forget sessions that fell out of the window; they are re-read from disk if they come back."""
    for p in [p for p in cache if p not in keep]:
        del cache[p]


def _timeline(hours=36, limit=None, now=None):
    """The merged timeline for the last `hours`, plus who is active and Codex's per-step context size.

    status[who]['tasks'] lists open turns, newest first: {since, doing, kind}. One entry per Codex
    rollout / Claude session with a turn that has started and not yet completed, aborted or gone
    stale. kind is 'delegated' when the other agent started it, else 'turn'."""
    now = time.time() if now is None else now
    cutoff = now - hours * 3600
    events, codex_tokens = [], None
    tasks = {'you': [], 'codex': [], 'claude': []}
    codex_files = sorted(glob.glob(str(CODEX_HOME / 'sessions/*/*/*/rollout-*.jsonl')),
                         key=os.path.getmtime, reverse=True)[:5]
    seen = set()
    for p in codex_files:
        mtime = os.path.getmtime(p)
        if mtime < cutoff:
            continue
        seen.add(p)
        ev, tok = codex_events(p, cutoff)
        events += ev
        if codex_tokens is None:
            codex_tokens = tok
        for turn in _codex_state[p]['turns'].values():
            if _live(turn['since'], mtime, now):
                tasks['codex'].append(dict(since=turn['since'], doing=strip_controls(turn['doing']) if turn['doing'] else turn['doing'],
                                            kind=turn['kind']))
    _prune(_codex_state, seen)
    claude_turns = []
    seen = set()
    for p in glob.glob(str(CLAUDE_HOME / 'projects/*/*.jsonl')):
        mtime = os.path.getmtime(p)
        if mtime >= cutoff:
            seen.add(p)
            st = claude_session(p)
            events += st['events']
            turn = st['turn']
            if turn and not turn['pending'] and _live(turn['since'], mtime, now):
                claude_turns.append((st['sid'], turn))
    _prune(_claude_state, seen)
    events = sorted((e for e in events if e['at'] >= cutoff), key=lambda e: e['at'])

    # A headless Claude session that began right after Codex ran `claude -p` was started by Codex.
    calls = [e['at'] for e in events if e['frm'] == 'codex' and e['kind'] == 'call']
    starter = {}
    for e in events:
        if e.get('headless'):
            by_codex = any(0 <= e['at'] - c <= LINK_WINDOW for c in calls)
            e['frm'] = starter[e['sid']] = 'codex' if by_codex else 'script'
    for e in events:
        if e['frm'] == 'claude' and e['to'] == 'script':
            e['to'] = starter.get(e.get('sid'), 'script')
    for sid, turn in claude_turns:
        kind = 'delegated' if starter.get(sid) == 'codex' else 'turn'
        tasks['claude'].append(dict(since=turn['since'], doing=strip_controls(turn['doing']) if turn['doing'] else turn['doing'], kind=kind))
    events = [dict(e, kind='work' if e['kind'] == 'call' else e['kind'],     # log text is data: no escapes
                   text=strip_controls(('started a Claude task: ' + e['text']) if e['kind'] == 'call' else e['text']))
              for e in events]
    for e in events:
        e.pop('headless', None)
        e.pop('sid', None)

    status = {}
    for who in ('you', 'codex', 'claude'):
        mine = [e for e in events if e['frm'] == who]
        last = mine[-1]['at'] if mine else 0
        limited = any(e['kind'] == 'limit' and e['at'] >= last - 5 for e in mine)
        mine_tasks = sorted(tasks[who], key=lambda x: -x['since'])
        active = now - last < 90 or bool(mine_tasks)
        # since/doing mirror the newest open turn; no open turn means no timer, never a guess.
        top = mine_tasks[0] if mine_tasks else {}
        status[who] = dict(last=last, active=active, limited=limited and not active,
                           since=top.get('since'), doing=top.get('doing'), tasks=mine_tasks)
    local = qwen.calls(now)
    status['qwen'] = qwen.status(local, now)
    events = sorted(events + [e for e in qwen.events(local) if e['at'] >= cutoff], key=lambda e: e['at'])
    if limit:
        events = events[-limit:]
    return dict(now=now, events=events, status=status, codex_context_tokens=codex_tokens)
