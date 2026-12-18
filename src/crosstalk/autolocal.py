"""Opt-in automatic local-first routing for short text tasks (docs/local-scout.md, "Automatic routing").

Fixed rules decide what is suitable; no model takes part in that choice. The local model gets one bounded
attempt and its answer is only ever shown as text. Counts are kept without any task, input or answer text.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

from . import local, scout

ENV = 'CROSSTALK_LOCAL_AUTO'            # 1 or 0 overrides the config file
DEPTH_ENV = 'CROSSTALK_RUN_DEPTH'
ROUTES = 'local-routes.json'
MAX_INSTRUCTION = 400                   # characters
MAX_TEXT = 8 * 1024                     # bytes, about 2k tokens of prose
MIN_TEXT = 40                           # characters; less than this is a question, not supplied text
ATTEMPT = 30                            # seconds for the single local attempt
COOLDOWN = 600                          # seconds without local attempts after one that wasted time
SUFFIXES = ('', '.txt', '.md', '.log', '.csv')

_KIND = re.compile(r'\s*(?:please\s+)?(summari[sz]e|classify|categori[sz]e|label|extract)\b', re.I)
_KINDS = {'summar': 'summarize', 'classi': 'classify', 'catego': 'classify', 'label': 'classify', 'extrac': 'extract'}
# Work that needs judgement, arithmetic, tools, other sources or an action goes to the normal cascade.
_UNSUITABLE = re.compile(
    r'\b(?:approv\w*|decid\w*|decision|recommend\w*|should|verif\w*|validat\w*|review|audit|prove|why|explain|'
    r'calculat\w*|comput\w*|count|total|average|sum|rank|compare|translate|rewrite|draft|write|edit|implement|fix|'
    r'debug|refactor|patch|code|script|run|execute|deploy|send|publish|pay|delete|install|search|browse|fetch|'
    r'latest|today|repo|repository|codebase|legal|medical|diagnos\w*)\b|https?://', re.I)
_SECRET = re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY|\b(?:sk|pk|rk|ghp|gho|xox[abp])[-_][A-Za-z0-9_-]{12,}|\bAKIA[0-9A-Z]{16}\b|'
    r'\bgithub_pat_\w+|\bBearer\s+[\w.-]{16,}|\b(?:password|passwd|secret|api[_ -]?key|token)\s*[:=]\s*\S{6,}|'
    r'\b\d{3}-\d{2}-\d{4}\b', re.I)
_NUMBER = re.compile(r'\d[\d,.]*\d')
_SLOW = {'timeout', 'server-error', 'bad-reply', 'remote-reply'}    # these start the cooldown


def config_file():
    return Path.home() / '.config' / 'crosstalk' / 'local-auto'


def enabled():
    """Off unless the user opted in: CROSSTALK_LOCAL_AUTO, else an owner-only file containing `on`."""
    value = os.environ.get(ENV)
    if value is not None:
        return value.strip() == '1'
    try:
        path = config_file()
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
                and info.st_size < 64 and path.read_text(encoding='utf-8').strip() == 'on')
    except (OSError, RuntimeError, ValueError):
        return False


def suitable(task, text=None, name=None):
    """-> (kind, None) for a short summary, classification or extraction of supplied text, else (None, reason)."""
    found = _KIND.match(task or '')
    if not found:
        return None, 'kind'
    if name and os.path.splitext(name)[1].lower() not in SUFFIXES:
        return None, 'file-type'
    inline = ''
    instruction = task
    if text is None:
        cut = re.search(r'[:\n]', task)
        if cut:
            instruction, inline = task[:cut.start()], task[cut.end():]
    if len((inline if text is None else text).strip()) < MIN_TEXT:
        return None, 'no-text'
    if len(instruction) > MAX_INSTRUCTION or len((text or inline).encode('utf-8', 'replace')) > MAX_TEXT:
        return None, 'too-long'
    if _UNSUITABLE.search(task):        # inline text is checked too: it may carry a second instruction
        return None, 'needs-more'
    return _KINDS[found[1].lower()[:6]], None


def _ungrounded(answer, source):
    """True when the answer has a number of two or more digits that the source does not contain."""
    known = {n.replace(',', '') for n in _NUMBER.findall(source)}
    return any(n.replace(',', '') not in known for n in _NUMBER.findall(answer))


# ---------- counts ----------

def _clean(data):
    data = data if isinstance(data, dict) else {}
    counts = data.get('counts') if isinstance(data.get('counts'), dict) else {}
    until = data.get('cooldown_until')
    return dict(v=1, counts={k: v for k, v in counts.items() if isinstance(k, str) and type(v) is int and v >= 0},
                cooldown_until=until if type(until) in (int, float) else 0,
                last=data.get('last') if isinstance(data.get('last'), dict) else None)


def routes():
    try:
        path = scout._cache() / ROUTES
        if path.is_symlink() or path.stat().st_size > 64 * 1024:
            return _clean(None)
        return _clean(json.loads(path.read_text(encoding='utf-8')))
    except (OSError, ValueError, RecursionError):
        return _clean(None)


def note(where, outcome, reason=None, cooldown=False):
    """Count one routing outcome. Never raises: bookkeeping must not break a task."""
    try:
        folder = scout._cache()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(folder / 'local-routes.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data, key = routes(), '.'.join(x for x in (where, outcome, reason) if x)
            data['counts'][key] = data['counts'].get(key, 0) + 1
            data['last'] = dict(at=scout._now(), route=key)
            if cooldown:
                data['cooldown_until'] = time.time() + COOLDOWN
            scout._atomic_write(folder / ROUTES, data)
        finally:
            os.close(fd)
    except Exception:
        pass


def print_routes():
    data = routes()
    left = data['cooldown_until'] - time.time()
    print(json.dumps(dict(enabled=enabled(), model=local.MODEL, counts=dict(sorted(data['counts'].items())),
                          last=data['last'], cooldown_seconds=max(0, round(min(left, COOLDOWN))))))
    return 0


# ---------- attempts ----------

def _check(reply, source):
    if reply['truncated']:
        raise local.LocalError('cut-off', 'the answer was cut off')
    if '</think>' in reply['answer']:
        raise local.LocalError('reasoning', 'the answer contains reasoning')
    if _ungrounded(reply['answer'], source):
        raise local.LocalError('new-number', 'the answer has a number the text does not')


def _attempt(where, who, prompt, source, timeout):
    """One local request -> answer, or None with the reason counted. Never retries, never raises."""
    if 0 < routes()['cooldown_until'] - time.time() <= COOLDOWN:
        note(where, 'skipped', 'cooldown')
        return None, 'cooldown'
    try:
        reply = local.run(where, who, prompt, timeout, lambda r: _check(r, source))
    except local.LocalError as e:
        note(where, 'failed', e.reason, cooldown=e.reason in _SLOW)
        return None, e.reason
    except OSError:
        note(where, 'failed', 'os-error')
        return None, 'os-error'
    note(where, 'local')
    return reply['answer'], None


def first(task, text, name, prompt, timeout, selected=lambda agent: None, who='you'):
    """The local step of `scout --cascade`. None means: carry on with the normal provider order."""
    if not enabled() or os.environ.get(DEPTH_ENV):
        return None
    kind, why = suitable(task, text, name)
    if not kind:
        note('cascade', 'skipped', why)
        return None
    selected('local')
    answer, why = _attempt('cascade', who, prompt, f'{task}\n{text or ""}', min(ATTEMPT, timeout / 2))
    if answer is None:
        selected('routing')             # a later failure must not be shown as the local model's
        print(f'local model not used ({why}); continuing with the normal cascade', file=sys.stderr)
        return None
    print(f'scout via local {local.MODEL} ({kind}), unverified draft. No provider was called', file=sys.stderr)
    return answer


def digest(output):
    """A short local summary of a finished queue job's output, or None. It never falls back to a provider."""
    if not enabled() or os.environ.get(DEPTH_ENV):
        return None
    output = (output or '').strip()
    size = len(output.encode('utf-8', 'replace'))
    why = ('no-text' if len(output) < 400 else 'too-long' if size > MAX_TEXT
           else 'sensitive' if _SECRET.search(output) else None)
    if why:
        note('queue', 'skipped', why)
        return None
    task = 'Summarize this job report in at most two plain sentences. State only what the report says.'
    answer, _why = _attempt('queue', 'script', scout._prompt(task, output), output, ATTEMPT)
    return ' '.join(answer.split())[:400] if answer else None
