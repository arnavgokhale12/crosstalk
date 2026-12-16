"""Read Codex CLI and Claude Code session logs and merge them into one timeline.

Read-only. Nothing here writes to the logs or talks to either agent.

Each event is a dict:
    at    unix time
    frm   'you' | 'codex' | 'claude' | 'script'
    to    'you' | 'codex' | 'claude' | None
    kind  'say' (a message) | 'work' (a command, file edit, search) | 'limit'
    text  the message or a one-line summary of the step
"""
import glob
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
CODEX_HOME = Path(os.environ.get('CODEX_HOME', HOME / '.codex'))
CLAUDE_HOME = Path(os.environ.get('CLAUDE_CONFIG_DIR', HOME / '.claude'))
MAX_BACK = 400_000_000   # never read more than this far back into one Codex rollout
MAX_TEXT = 4000
LINK_WINDOW = 180        # seconds between a Codex `claude -p` call and the Claude session it started

_cache = {}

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


def _cached(path, fn):
    st = os.stat(path)
    key = (st.st_mtime, st.st_size)
    hit = _cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    val = fn(path)
    _cache[path] = (key, val)
    return val


def _parse_codex(lines, state):
    for line in lines:
        try:
            d = json.loads(line)
        except Exception:
            continue
        t, p = d.get('type'), d.get('payload') or {}
        at = _ts(d.get('timestamp'))
        out = state['events']
        if t == 'response_item' and p.get('type') == 'message':
            text = '\n'.join(c.get('text', '') for c in p.get('content', [])
                             if c.get('type') in ('input_text', 'output_text'))
            text = re.sub(r'<image name=\[Image #\d+\][^>]*>', '[image]', text).strip()
            if _noise(text):
                continue
            if p.get('role') == 'user':
                frm = 'claude' if text.startswith(FROM_CLAUDE) else 'you'
                state.setdefault('peer', frm)
                out.append(dict(at=at, frm=frm, to='codex', kind='say', text=_clip(text)))
            elif p.get('role') == 'assistant':
                out.append(dict(at=at, frm='codex', to=state.get('peer', 'you'), kind='say', text=_clip(_unjson(text))))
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
        st = _codex_state[path] = dict(offset=start, cutoff=cutoff, events=[], tokens=None, skip=start > 0)
    if size > st['offset']:
        with open(path, 'rb') as f:
            f.seek(st['offset'])
            blob = f.read(size - st['offset'])
        end = blob.rfind(b'\n') + 1
        lines = blob[:end].decode('utf-8', 'replace').splitlines()
        if st['skip'] and lines:
            lines, st['skip'] = lines[1:], False
        _parse_codex(lines, st)
        st['offset'] += end
    return st['events'], st['tokens']


def claude_events(path):
    """Events from one Claude Code session file. Headless sessions (`claude -p`) start with a queued prompt."""
    out, headless, seen_user = [], None, False
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            if '"type":"user"' not in line and '"type":"assistant"' not in line and '"queue-operation"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            at = _ts(d.get('timestamp'))
            if d.get('type') == 'queue-operation' and d.get('operation') == 'enqueue':
                if headless is None and not seen_user:
                    headless = True
                    out.append(dict(at=at, frm='script', to='claude', kind='say', text=_clip(d.get('content', '')),
                                    headless=True))
                continue
            if d.get('isSidechain'):
                continue
            m = d.get('message') or {}
            c = m.get('content')
            if d.get('type') == 'user':
                seen_user = True
                if headless:
                    continue
                if isinstance(c, list):
                    if any(isinstance(x, dict) and x.get('type') == 'tool_result' for x in c):
                        continue
                    c = '\n'.join(x.get('text', '') for x in c if isinstance(x, dict) and x.get('type') == 'text')
                if not isinstance(c, str):
                    continue
                text = re.sub(r'<pasted_content[^>]*>.*?</pasted_content[^>]*>', '[pasted text]', c, flags=re.S).strip()
                if not _noise(text):
                    out.append(dict(at=at, frm='you', to='claude', kind='say', text=_clip(text)))
            elif d.get('type') == 'assistant' and isinstance(c, list):
                for x in c:
                    if not isinstance(x, dict):
                        continue
                    if x.get('type') == 'text' and x.get('text', '').strip():
                        out.append(dict(at=at, frm='claude', to='script' if headless else 'you', kind='say',
                                        text=_clip(x['text'])))
                    elif x.get('type') == 'tool_use':
                        inp = x.get('input') or {}
                        desc = (inp.get('description') or inp.get('file_path') or inp.get('query')
                                or inp.get('command') or inp.get('prompt') or '')
                        out.append(dict(at=at, frm='claude', to=None, kind='work',
                                        text=f"{x.get('name')}: {_one_line(desc)}"))
    sid = Path(path).stem
    for e in out:
        e['sid'] = sid
    return out


def timeline(hours=36, limit=None):
    """The merged timeline for the last `hours`, plus who is active and Codex's per-step context size."""
    cutoff = time.time() - hours * 3600
    events, codex_tokens = [], None
    codex_files = sorted(glob.glob(str(CODEX_HOME / 'sessions/*/*/*/rollout-*.jsonl')),
                         key=os.path.getmtime, reverse=True)[:5]
    for p in codex_files:
        if os.path.getmtime(p) < cutoff:
            continue
        ev, tok = codex_events(p, cutoff)
        events += ev
        if codex_tokens is None:
            codex_tokens = tok
    for p in glob.glob(str(CLAUDE_HOME / 'projects/*/*.jsonl')):
        if os.path.getmtime(p) >= cutoff:
            events += _cached(p, claude_events)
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
    events = [dict(e, kind='work' if e['kind'] == 'call' else e['kind'],
                   text=('started a Claude task: ' + e['text']) if e['kind'] == 'call' else e['text'])
              for e in events]
    for e in events:
        e.pop('headless', None)
        e.pop('sid', None)

    now = time.time()
    status = {}
    for who in ('you', 'codex', 'claude'):
        mine = [e for e in events if e['frm'] == who]
        last = mine[-1]['at'] if mine else 0
        limited = any(e['kind'] == 'limit' and e['at'] >= last - 5 for e in mine)
        active = now - last < 90
        since, doing = None, None
        if active and who != 'you':
            since = last
            for e in reversed(mine):          # walk back while the agent kept going without a long pause
                if since - e['at'] > 120:
                    break
                since = e['at']
            step = next((e for e in reversed(mine) if e['kind'] == 'work'), None)
            doing = step['text'] if step and step['at'] >= since else None
        status[who] = dict(last=last, active=active, limited=limited and not active, since=since, doing=doing)
    if limit:
        events = events[-limit:]
    return dict(now=now, events=events, status=status, codex_context_tokens=codex_tokens)
