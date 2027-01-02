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
import itertools
import json
import os
import re
import threading
import time
from .timefmt import LAST_TS as _LAST_TS, bounded, iso_epoch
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
CLAUDE_CALL = re.compile(r'\bclaude\b[^\n|;&]{0,300}?\s(-p|--print)\b')   # bounded: linear on 'claude claude …'
MAX_CMD = 20_000        # a tool call's arguments are summarized from at most this many characters


def _ts(s):
    try:
        t = bounded(iso_epoch(str(s)))
    except Exception:
        return 0.0
    return t or 0.0                             # 0 falls before every cutoff: the record is not shown


def _mtime(path):
    """A file's mtime, or None when it vanished (or cannot be read) since it was listed."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _finite(v):
    """A real number that JSON and round() can both carry (1e999 parses as infinity)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float('inf')


def _dict(v):
    return v if isinstance(v, dict) else {}


def _skip(state, n):
    """A record that did not parse as expected: drop what it added and count it, never stop the timeline."""
    del state['events'][n:]
    state['skipped'] = state.get('skipped', 0) + 1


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
    m = re.search(r'\bcmd\s*:\s*(?:[\w.]{1,100}\([^)]{0,2000}\)\s*\+\s*)?(["\'`])(.*?)(?:(?<!\\)\1|$)', raw, re.S)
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
        n = len(state['events'])
        try:
            _codex_record(json.loads(line), state)      # a broken line counts as skipped too
        except Exception:
            _skip(state, n)


def _bogus_time(d, at):
    """A record without a usable timestamp (missing, unparsable, before 1970, after 3000): skipped whole,
    so it changes no session state (who is talking, headless, open turns). Real records always carry one."""
    return at == 0.0


def _codex_record(d, state):
    if not isinstance(d, dict):
        raise ValueError('not a record')
    t, p = d.get('type'), d.get('payload')
    if t in ('event_msg', 'response_item') and not isinstance(p, dict):
        raise ValueError('payload is not an object')
    p = _dict(p)
    at = _ts(d.get('timestamp'))
    if _bogus_time(d, at):
        raise ValueError('unusable timestamp')
    out = state['events']
    n = len(out)
    if t == 'event_msg' and p.get('type') in ('task_started', 'turn_started'):
        _codex_turn_start(state, p, at)
        return
    if t == 'event_msg' and p.get('type') in ('task_complete', 'turn_complete', 'turn_aborted'):
        tid = p.get('turn_id')
        if isinstance(tid, str) and tid:
            state['turns'].pop(tid, None)
        else:                             # cannot tell which turn ended: stop all rather than guess
            state['turns'].clear()
        return
    if t == 'response_item' and p.get('type') == 'message':
        parts = p.get('content')
        if not (isinstance(parts, list) and all(isinstance(c, dict) for c in parts)):
            raise ValueError('message content is not a list of objects')    # before peer or any event
        text = '\n'.join(str(c.get('text') or '') for c in parts if c.get('type') in ('input_text', 'output_text'))
        text = re.sub(r'<image name=\[Image #\d{1,9}\][^>]{0,500}>', '[image]', text).strip()   # bounded: linear
        if _noise(text):
            return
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
        raw = str(raw)[:MAX_CMD]
        kind = 'call' if CLAUDE_CALL.search(raw) else 'work'
        out.append(dict(at=at, frm='codex', to=None, kind=kind, text=_codex_step(raw)))
    elif t == 'event_msg' and p.get('type') == 'token_count':
        info = p.get('info')                   # null before the first reply; anything else must be an object
        if info is not None and not isinstance(info, dict):
            raise ValueError('token info is not an object')
        tok = _dict(_dict(info).get('last_token_usage')).get('input_tokens')
        if tok is not None:
            if not (_finite(tok) and 0 <= tok < 1e12):   # infinity, a 400-digit number, a string: malformed
                raise ValueError('bad token count')
            if tok > 0:
                state['tokens'] = tok
    elif t == 'event_msg' and 'usage limit' in str(p.get('message', '')):
        out.append(dict(at=at, frm='codex', to=None, kind='limit', text=_clip(str(p['message']), 300)))
    for e in out[n:]:
        _codex_turn_note(state, e)


def _codex_turn_start(state, p, at):
    since = p.get('started_at')
    since = float(since) if _finite(since) and 0 < since < _LAST_TS else at
    if not since:                             # no trustworthy start time: show no timer at all
        return
    tid = p.get('turn_id')                    # checked before any state changes
    tid = tid if isinstance(tid, str) and tid else f'?{since}'
    root = p.get('root_turn_id')
    root = root if isinstance(root, str) else None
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
            return _ts(m.group(1).decode('utf-8', 'replace'))
    return None


_codex_state = {}


def codex_events(path, cutoff):
    """Events from one Codex rollout. The first read goes back far enough to cover `cutoff`
    (rollouts reach hundreds of MB); later reads only parse lines appended since."""
    stat = os.stat(path)
    size, ino = stat.st_size, (stat.st_dev, stat.st_ino)
    st = _codex_state.get(path)
    if st is None or size < st['offset'] or cutoff < st['cutoff'] or st.get('ino') != ino:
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
                                       turns={}, ino=ino, gen=next(_gen))
        fresh = True          # the first read: MAX_BACK bounds it, and it keeps what it read
    else:
        fresh = False
        st['cutoff'] = max(st['cutoff'], cutoff)       # catching up: trim to this window's start as it goes
    if size > st['offset'] and size != st.get('stalled'):
        lines = _lines_from(path, st, _CODEX_SKIP)
        _parse_codex(lines if fresh else _bounded(lines, st, 'cutoff'), st)
    return st['events'], st['tokens']


_HEAD = 65_536      # a record's first bytes, enough to decide whether to skip it
_PIECE = 1 << 20    # skipped records are drained in pieces this size, never held whole
MAX_RECORD = 32_000_000   # a longer record is drained unread and counted as skipped, never held whole


def _lines_from(path, st, skip=None, cap=None, stub=None):
    """Stream complete lines from st['offset'], one record in memory at a time, advancing the offset
    past each line as it is handed out. A partial final record (still being written) is left for the
    next call, and st['stalled'] remembers the file size then, so an unchanged file is not reread.
    st['skip'] drops one leading partial line; records whose first 300 bytes match the `skip` pattern
    are drained unread. A record over `cap` bytes is drained and counted in st['skipped']; when `stub`
    is given, the whole drained record is scanned (piece by piece) for the first match of stub.mark,
    and stub(head, match) may return a small stand-in line that is handed out in its place."""
    cap = MAX_RECORD if cap is None else min(cap, MAX_RECORD)     # read at call time (tests patch it)
    with open(path, 'rb') as f:
        f.seek(st['offset'])
        while True:
            head = f.readline(_HEAD)
            if not head:
                return
            drop = st.get('skip') or (skip is not None and skip.search(head, 0, 300))
            parts, n, last, big, found, prev = ([] if drop else [head]), len(head), head, False, None, b''
            while not last.endswith(b'\n'):
                last = f.readline(_PIECE)
                if not last:
                    st['stalled'] = f.tell()      # partial final record: offset stays before it; EOF as read
                    return
                n += len(last)
                if not drop and n > cap:
                    drop, big = True, True
                    if stub is not None:                  # what was read so far, then each later piece
                        for piece in parts + [last]:
                            if found is None:
                                m = stub.mark.search(prev + piece)
                                found, prev = (m.group(1) if m else None), piece[-128:]
                    parts = []
                elif big and stub is not None and found is None:
                    m = stub.mark.search(prev + last)
                    found, prev = (m.group(1) if m else None), last[-128:]
                if not drop:
                    parts.append(last)
            st['offset'] += n
            if drop:
                st['skip'] = False
                if big:
                    st['skipped'] = st.get('skipped', 0) + 1
                    line = stub(head, found) if stub else None
                    if line:
                        yield line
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
        n = len(out)
        try:
            _claude_record(json.loads(line), st, out)   # a broken line counts as skipped too
        except Exception:
            _skip(st, n)


def _strip_pasted(c):
    """Replace <pasted_content …>…</pasted_content …> blocks with '[pasted text]' in one forward pass
    (the old regex backtracked quadratically on thousands of unclosed tags). Matches what
    re.sub(r'<pasted_content[^>]*>.*?</pasted_content[^>]*>', …) did; an unclosed block is left as is."""
    out, i = [], 0
    while True:
        j = c.find('<pasted_content', i)
        g = c.find('>', j) if j >= 0 else -1            # end of the opening tag
        k = c.find('</pasted_content', g + 1) if g >= 0 else -1
        e = c.find('>', k) if k >= 0 else -1            # end of the closing tag
        if e < 0:
            out.append(c[i:])
            return ''.join(out)
        out += [c[i:j], '[pasted text]']
        i = e + 1


def _claude_record(d, st, out):
    if not isinstance(d, dict):
        raise ValueError('not a record')
    at = _ts(d.get('timestamp'))
    if _bogus_time(d, at):
        raise ValueError('unusable timestamp')
    typ = d.get('type')
    # Shapes are checked before any session state changes, so a malformed record decides nothing.
    m = d.get('message')
    if m is not None and not isinstance(m, dict):
        raise ValueError('message is not an object')
    c = _dict(m).get('content')
    if (typ == 'queue-operation' and d.get('operation') == 'enqueue'
            and not (isinstance(d.get('content'), str) and d['content'].strip())):
        raise ValueError('queued prompt has no text')       # a headless session always queues its prompt
    if typ == 'user' and not isinstance(c, (str, list)):
        raise ValueError('user content is not text or a list')
    if typ == 'assistant' and not isinstance(c, list):
        raise ValueError('assistant content is not a list')
    if isinstance(c, list) and not all(isinstance(x, dict) for x in c):
        raise ValueError('content holds a non-object part')
    if typ == 'queue-operation' and d.get('operation') == 'enqueue':
        if at and st['headless'] is None and not st['seen_user']:     # an unusable stamp decides nothing
            st['headless'] = True
            out.append(dict(at=at, frm='script', to='claude', kind='say', text=_clip(d['content']),
                            headless=True, sid=st['sid']))
        return
    if d.get('isSidechain'):
        return
    prev_at, st['last_at'] = st['last_at'], at or st['last_at']
    m = _dict(m)
    if typ == 'system':
        if d.get('subtype') == 'turn_duration':
            st['turn'] = None
        return
    if typ == 'user':
        st['seen_user'] = True
        if isinstance(c, list):
            texts = [str(x.get('text') or '') for x in c if isinstance(x, dict) and x.get('type') == 'text']
            if any(t.lstrip().startswith('[Request interrupted') for t in texts):
                st['turn'] = None
                return
            if any(isinstance(x, dict) and x.get('type') == 'tool_result' for x in c):
                return
            c = '\n'.join(texts)
        if not isinstance(c, str):
            return
        if c.lstrip().startswith('[Request interrupted'):
            st['turn'] = None
            return
        text = _strip_pasted(c).strip()            # linear, and MAX_RECORD bounds c
        if not (d.get('isMeta') or d.get('isCompactSummary') or text.startswith('<local-command')) and at:
            cur = st['turn']
            # A prompt queued while Claude is busy joins the running turn; after a long silence the
            # old turn's end was lost, so start fresh.
            if not (cur and not cur['pending'] and prev_at and at - prev_at < STALE_AFTER):
                st['turn'] = dict(since=at, doing=None, pending=_noise(text))
        if st['headless']:
            return
        if not _noise(text):
            out.append(dict(at=at, frm='you', to='claude', kind='say', text=_clip(text), sid=st['sid']))
    elif typ == 'assistant' and isinstance(c, list):
        turn = st['turn']
        if turn:
            turn['pending'] = False
        for x in c:
            if not isinstance(x, dict):
                continue
            if x.get('type') == 'text' and isinstance(x.get('text'), str) and x['text'].strip():
                e = dict(at=at, frm='claude', to='script' if st['headless'] else 'you', kind='say',
                         text=_clip(x['text']), sid=st['sid'])
                sr = m.get('stop_reason')
                if sr in CLAUDE_END or sr == 'tool_use':
                    e['phase'] = 'final' if sr in CLAUDE_END else 'progress'
                out.append(e)
            elif x.get('type') == 'tool_use' and isinstance(x.get('name'), str) and x['name']:
                inp = _dict(x.get('input'))
                desc = (inp.get('description') or inp.get('file_path') or inp.get('query')
                        or inp.get('command') or inp.get('prompt') or '')
                step = f"{x.get('name')}: {_one_line(desc)}"
                out.append(dict(at=at, frm='claude', to=None, kind='work', text=step, sid=st['sid']))
                if turn:
                    turn['doing'] = _one_line(step, STEP_LEN)
        if m.get('stop_reason') in CLAUDE_END or d.get('isApiErrorMessage'):
            st['turn'] = None


_claude_state = {}
CLAUDE_RECORD = 2_000_000     # a longer Claude record (a pasted file, an image) is drained and counted
# The first unescaped ISO timestamp key in a record: in Claude Code's layout, its own timestamp (a
# timestamp inside message text is escaped, \"timestamp\").
_BIG_TIME = re.compile(rb'(?<!\\)"timestamp":\s*"(\d{4}-\d\d-\d\dT[^"\\]{1,40})"')
_gen = itertools.count(1)     # bumped whenever a session's cached events change (see _timeline's signature)


class _claude_activity:
    """For a Claude record over CLAUDE_RECORD (a pasted file, an image, a huge tool result): no event and
    no turn change, but its time still counts as activity, so a busy turn is not mistaken for a stale one.
    The time is the record's first unescaped timestamp key, wherever it sits in the record."""
    mark = _BIG_TIME

    def __init__(self, st):
        self.st = st

    def __call__(self, head, found):
        if re.match(rb'\{[^{]*"isSidechain":true', head) or not found:
            return None
        t = _ts(found.decode('utf-8', 'replace'))
        if t:
            self.st['last_at'] = t
        return None


def _bounded(lines, st, key, floor=4096):
    """Pass lines through, trimming st['events'] to st[key] whenever the list has doubled since the last
    trim (and holds at least `floor` events), so replaying a long history keeps about the window in
    memory, never every expired event. Each event's text is clipped, so the count bounds the bytes."""
    limit = max(floor, 2 * len(st['events']))
    for line in lines:
        yield line
        if len(st['events']) >= limit and key in st:
            _trim(st, st[key], key)
            limit = max(floor, 2 * len(st['events']))


def claude_session(path, cutoff=None):
    """Events and turn state for one Claude Code session file; later calls only parse appended lines.
    Events before an earlier trim (see _trim) are gone, so a wider window than that, or a call with no
    window at all, rereads the file. A file replaced under the same name (new inode) is reread too."""
    stat = os.stat(path)
    size, ino = stat.st_size, (stat.st_dev, stat.st_ino)
    st = _claude_state.get(path)
    if (st is None or size < st['offset'] or st.get('ino') != ino
            or ('trimmed' in st and (cutoff is None or cutoff < st['trimmed']))):
        st = _claude_state[path] = dict(offset=0, events=[], headless=None, seen_user=False, turn=None,
                                        last_at=0.0, sid=Path(path).stem, ino=ino, gen=next(_gen))
    if cutoff is not None:
        st['trimmed'] = max(st.get('trimmed', cutoff), cutoff)    # replay trims to this window's start
    if size > st['offset'] and size != st.get('stalled'):
        _parse_claude(_bounded(_lines_from(path, st, cap=CLAUDE_RECORD, stub=_claude_activity(st)), st, 'trimmed'), st)
    return st


def _trim(st, cutoff, key):
    """Drop cached events older than the window so a long-running viewer stays bounded. st[key] records
    how far back the cache still reaches; a later, wider window rereads the file. Events stamped in the
    future are kept (a bad clock on the writing machine is shown, not hidden)."""
    ev = st['events']
    if any(e['at'] < cutoff for e in ev):            # log order is not always time order
        ev[:] = [e for e in ev if e['at'] >= cutoff]  # in place: a running parser holds this list
        st['gen'] = next(_gen)
    st[key] = max(st.get(key, cutoff), cutoff)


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
        _merged.clear()


_merged = {}      # the last merged timeline and the file signature it was built from


def _merge(events, cutoff):
    """-> (sorted, cleaned copies of the events in the window, {sid: who started that session}).
    The cached session events are read, never changed."""
    events = sorted((e for e in events if e['at'] >= cutoff), key=lambda e: e['at'])
    # A headless Claude session that began right after Codex ran `claude -p` was started by Codex.
    calls = [e['at'] for e in events if e['frm'] == 'codex' and e['kind'] == 'call']
    starter, frm = {}, {}
    for e in events:
        if e.get('headless'):
            by_codex = any(0 <= e['at'] - c <= LINK_WINDOW for c in calls)
            frm[id(e)] = starter[e['sid']] = 'codex' if by_codex else 'script'
    out = []
    for e in events:
        c = dict(e, kind='work' if e['kind'] == 'call' else e['kind'],      # log text is data: no escapes
                 text=strip_controls(('started a Claude task: ' + e['text']) if e['kind'] == 'call' else e['text']))
        if id(e) in frm:
            c['frm'] = frm[id(e)]
        if e['frm'] == 'claude' and e['to'] == 'script':
            c['to'] = starter.get(e.get('sid'), 'script')
        c.pop('headless', None)
        c.pop('sid', None)
        out.append(c)
    return out, starter


def _timeline(hours=36, limit=None, now=None):
    """The merged timeline for the last `hours`, plus who is active and Codex's per-step context size.

    status[who]['tasks'] lists open turns, newest first: {since, doing, kind}. One entry per Codex
    rollout / Claude session with a turn that has started and not yet completed, aborted or gone
    stale. kind is 'delegated' when the other agent started it, else 'turn'."""
    now = time.time() if now is None else now
    cutoff = now - hours * 3600
    events, codex_tokens = [], None
    tasks = {'you': [], 'codex': [], 'claude': []}
    codex_files = sorted(((m, p) for p in glob.glob(str(CODEX_HOME / 'sessions/*/*/*/rollout-*.jsonl'))
                          for m in [_mtime(p)] if m is not None), reverse=True)[:5]
    seen = set()
    skipped = 0
    sig = []
    for mtime, p in codex_files:
        if mtime < cutoff:
            continue
        try:
            ev, tok = codex_events(p, cutoff)
        except OSError:                       # removed or unreadable since it was listed
            continue
        seen.add(p)
        _trim(_codex_state[p], cutoff, 'cutoff')
        ev = _codex_state[p]['events']
        sig.append((p, _codex_state[p]['gen'], _codex_state[p]['offset'], len(ev)))
        skipped += _codex_state[p].get('skipped', 0)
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
        mtime = _mtime(p)
        if mtime is not None and mtime >= cutoff:
            try:
                st = claude_session(p, cutoff)
            except OSError:
                continue
            seen.add(p)
            _trim(st, cutoff, 'trimmed')
            sig.append((p, st['gen'], st['offset'], len(st['events'])))
            skipped += st.get('skipped', 0)
            events += st['events']
            turn = st['turn']
            if turn and not turn['pending'] and _live(turn['since'], mtime, now):
                claude_turns.append((st['sid'], turn))
    _prune(_claude_state, seen)
    # Every cached event is inside the window now (_trim); a session's gen changes whenever its cached
    # events are rebuilt or trimmed, and offset/count whenever they grow, so an equal signature means
    # equal events.
    sig = tuple(sig)
    if _merged.get('sig') == sig:                 # nothing new on disk: reuse the merged, cleaned events
        events, starter = _merged['events'], _merged['starter']
    else:
        events, starter = _merge(events, cutoff)
        _merged.update(sig=sig, events=events, starter=starter, rev=next(_gen))
    for sid, turn in claude_turns:
        kind = 'delegated' if starter.get(sid) == 'codex' else 'turn'
        tasks['claude'].append(dict(since=turn['since'], doing=strip_controls(turn['doing']) if turn['doing'] else turn['doing'], kind=kind))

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
    extra = [e for e in qwen.events(local) if e['at'] >= cutoff]
    if extra:
        events = sorted(events + extra, key=lambda e: e['at'])
    if limit:
        events = events[-limit:]
    events = [dict(e) for e in events]            # callers get copies; the merged cache stays clean
    return dict(now=now, rev=_merged['rev'], events=events, status=status, codex_context_tokens=codex_tokens, skipped=skipped)
