"""Opt-in local text scout: one bounded request to Ollama on this machine, for `crosstalk scout --local`.

The host is fixed to 127.0.0.1, proxies and redirects are never followed, and the model must be a local
copy (Ollama can list models that forward to a remote host). There is no fallback to any provider: every
problem is a named error. The only things written are an empty lock file and the activity record in qwen.py
(times, caller and reason code, never text). No input or server text appears in errors, and the answer is an untrusted draft that Crosstalk never interprets.
"""
from __future__ import annotations

import fcntl
import http.client
import json
import os
import re
import shutil
import socket
import sys
import threading
import time

from . import qwen, scout

HOST = '127.0.0.1'
PORT = 11434
PORT_ENV = 'CROSSTALK_LOCAL_PORT'
# The plain qwen3:4b tag is the thinking-only build (same digest as 4b-thinking-2507), so it is not used.
MODEL = 'qwen3:4b-instruct'
NUM_CTX = 8192
NUM_PREDICT = 1024
KEEP_ALIVE = '5m'
MAX_FILE = 16 * 1024            # about 4k tokens of prose; leaves room in NUM_CTX for denser text
MAX_TASK = 2 * 1024
MAX_ANSWER = 16 * 1024          # characters printed
MAX_REPLY = 256 * 1024          # bytes read from the server
CHECK_TIMEOUT = 5
CONNECT_TIMEOUT = 2             # loopback answers at once; a silent port is as good as closed
DISK_GATE_GIB = 20              # docs/local-model-plan.md, free space before an install

FAILED, USAGE, UNAVAILABLE = 1, 2, 3
_UNAVAILABLE = {'not-running', 'not-ollama', 'model-missing', 'model-not-local', 'busy', 'nested'}
_THINK = re.compile(r'\A\s*<think>.*?</think>', re.S)


class LocalError(Exception):
    """reason: a stable code for scripts. The message never contains input or text from the server."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason

    @property
    def code(self):
        return UNAVAILABLE if self.reason in _UNAVAILABLE else FAILED


def port():
    raw = os.environ.get(PORT_ENV, '').strip()
    if not raw:
        return PORT
    if not (raw.isascii() and raw.isdigit() and 0 < int(raw[:6]) < 65536 and len(raw) < 6):
        raise LocalError('bad-port', f'{PORT_ENV} must be a port number from 1 to 65535')
    return int(raw)


def _request(method, path, payload, deadline):
    """-> (HTTP status, decoded JSON or None). The deadline covers connecting, headers and the whole body.
    http.client is used directly because it ignores proxy settings and never follows redirects."""
    late = LocalError('timeout', 'the local model did not finish in time')
    left = deadline - time.monotonic()
    if left <= 0:
        raise late
    where = port()
    conn = http.client.HTTPConnection(HOST, where, timeout=min(left, CONNECT_TIMEOUT))
    expired = threading.Event()
    timer = None
    try:
        try:
            conn.connect()
        except OSError:
            raise LocalError('not-running', f'nothing accepts connections on {HOST}:{where}. Start Ollama, or install it '
                                            'first (docs/local-scout.md). Nothing was sent') from None
        sock = conn.sock
        sock.settimeout(max(0.01, deadline - time.monotonic()))

        def cut():              # a socket timeout alone restarts with every byte a slow server sends
            expired.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(max(0, deadline - time.monotonic()), cut)
        timer.daemon = True
        timer.start()
        body = None if payload is None else json.dumps(payload).encode()
        try:
            conn.request(method, path, body, {'Content-Type': 'application/json', 'Connection': 'close'})
            resp = conn.getresponse()
            raw = resp.read(MAX_REPLY + 1)
        except (OSError, http.client.HTTPException) as e:
            if expired.is_set() or isinstance(e, socket.timeout):
                raise late from None
            raise LocalError('bad-reply', 'the connection to the local server broke off') from None
        if expired.is_set():
            raise late
        if len(raw) > MAX_REPLY:
            raise LocalError('bad-reply', f'the local server sent more than {MAX_REPLY // 1024} KiB')
        try:
            return resp.status, json.loads(raw.decode('utf-8'))
        except (ValueError, RecursionError):
            return resp.status, None
    finally:
        if timer:
            timer.cancel()
        conn.close()


def _remote(d):
    return bool(d.get('remote_host') or d.get('remote_model'))


def ready(deadline):
    """Check the server and the model without loading it or sending input -> dict(version, digest, size)."""
    code, d = _request('GET', '/api/version', None, deadline)
    version = d.get('version') if isinstance(d, dict) else None
    if code != 200 or not isinstance(version, str) or not re.fullmatch(r'[0-9A-Za-z.+-]{1,40}', version):
        raise LocalError('not-ollama', f'the service on {HOST}:{port()} does not answer like Ollama')
    code, d = _request('GET', '/api/tags', None, deadline)
    models = d.get('models') if isinstance(d, dict) else None
    if code != 200 or not isinstance(models, list):
        raise LocalError('not-ollama', 'the local server did not list its models')
    found = [m for m in models if isinstance(m, dict) and MODEL in (m.get('name'), m.get('model'))]
    if not found:
        raise LocalError('model-missing', f'{MODEL} is not installed in Ollama. Crosstalk never downloads it')
    size, digest = found[0].get('size'), found[0].get('digest')
    if any(_remote(m) for m in found):
        raise LocalError('model-not-local', f'{MODEL} forwards to a remote host here. Nothing was sent')
    if type(size) is not int or size < 10**8 or not isinstance(digest, str) \
            or not re.fullmatch(r'(sha256:)?[0-9a-f]{12,64}', digest):
        raise LocalError('model-not-local', f'cannot confirm that {MODEL} has local weights. Nothing was sent')
    return dict(version=version, digest=digest, size=size)


def _count(v):
    return v if type(v) is int and v >= 0 else None


def _answer(d):
    """Validate one /api/chat reply -> dict(answer, truncated, input_tokens, output_tokens)."""
    msg = d.get('message') if isinstance(d, dict) else None
    if not isinstance(msg, dict) or d.get('done') is not True or not isinstance(msg.get('content'), str):
        raise LocalError('bad-reply', 'the local server sent an incomplete or invalid reply')
    if _remote(d):
        raise LocalError('remote-reply', 'the reply came from a REMOTE host, so the input left this machine. '
                                         'Disable Ollama cloud features (docs/local-scout.md)')
    if msg.get('tool_calls'):
        raise LocalError('tool-request', 'the model asked for a tool. The local scout has none')
    used, made = _count(d.get('prompt_eval_count')), _count(d.get('eval_count'))
    if used is not None and (used >= NUM_CTX or used + (made or 0) > NUM_CTX):
        raise LocalError('too-long', f'the input did not fit in {NUM_CTX} tokens. Send a shorter file')
    text = _THINK.sub('', msg['content'], count=1)
    if text.lstrip().startswith('<think>'):
        raise LocalError('empty-answer', 'the model used its whole reply on reasoning')
    text = scout._ANSI.sub('', text)
    text = ''.join(c for c in text if c.isprintable() or c in '\n\t').strip()
    if not text:
        raise LocalError('empty-answer', 'the model returned no text')
    return dict(answer=text[:MAX_ANSWER].rstrip(), truncated=d.get('done_reason') == 'length' or len(text) > MAX_ANSWER,
                input_tokens=used, output_tokens=made)


def _payload(prompt):
    return dict(model=MODEL, messages=[dict(role='user', content=prompt)], stream=False, think=False,
                truncate=False, shift=False, keep_alive=KEEP_ALIVE,
                options=dict(num_ctx=NUM_CTX, num_predict=NUM_PREDICT, temperature=0))


def ask(prompt, timeout):
    deadline = time.monotonic() + timeout
    info = ready(deadline)
    code, d = _request('POST', '/api/chat', _payload(prompt), deadline)
    if code == 404:
        raise LocalError('model-missing', f'the local server no longer has {MODEL}')
    if code != 200:
        why = d.get('error') if isinstance(d, dict) else None
        if isinstance(why, str) and re.search(r'context (length|size|window)', why, re.I):
            raise LocalError('too-long', f'the input did not fit in {NUM_CTX} tokens. Send a shorter file')
        raise LocalError('server-error', f'the local server answered HTTP {code}')
    return dict(_answer(d), digest=info['digest'])


def _locked(fn):
    """One local request at a time. Separate from the Antigravity scout's lock and status."""
    d = scout._cache()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(d / 'local-scout.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LocalError('busy', 'another local scout is running') from None
        return fn()
    finally:
        os.close(fd)


def run(caller, who, prompt, timeout, check=lambda reply: None):
    """Every local inference goes through here, so the viewers see each one (qwen.py). `check` may reject
    the reply with a LocalError; the call then counts as failed."""
    def call():
        reply = _locked(lambda: ask(prompt, timeout))
        check(reply)
        return reply
    return qwen.track(caller, who, timeout, call)


def _fail(e, as_json):
    if as_json:
        print(json.dumps(dict(ok=False, reason=e.reason, error=str(e), model=MODEL)))
    else:
        print(f'local scout {"unavailable" if e.code == UNAVAILABLE else "failed"} ({e.reason}): {e}. '
              'No other provider was tried.', file=sys.stderr)
    return e.code


def check(as_json):
    """Readiness report. Sends no prompt, loads no model and starts no process."""
    try:
        info = ready(time.monotonic() + CHECK_TIMEOUT)
    except LocalError as e:
        rc = _fail(e, as_json)
        if not as_json and e.reason in ('not-running', 'model-missing'):
            free = shutil.disk_usage(os.path.expanduser('~')).free / 2**30
            print(f'ollama on PATH: {"yes" if shutil.which("ollama") else "no"} · free disk: {free:.1f} GiB '
                  f'(install gate: {DISK_GATE_GIB} GiB)', file=sys.stderr)
        return rc
    if as_json:
        print(json.dumps(dict(ok=True, model=MODEL, host=HOST, port=port(), **info)))
    else:
        print(f'ready: {MODEL} ({info["size"] / 1e9:.1f} GB, {info["digest"][:19]}) on {HOST}:{port()}, '
              f'Ollama {info["version"]}. No prompt was sent.')
    return 0


def main(task, file_path, timeout, as_json=False, dry_run=False):
    try:
        if not task or not task.strip() or len(task.encode('utf-8', 'replace')) > MAX_TASK:
            raise LocalError('bad-input', f'a nonempty task of at most {MAX_TASK // 1024} KiB is required')
        try:
            text = scout._read_safe_file(file_path) if file_path is not None else None
        except (OSError, ValueError):
            raise LocalError('bad-input', 'the file must be UTF-8 text under this folder, not hidden or a '
                                          'symlink') from None
        if text is not None and len(text.encode()) > MAX_FILE:
            raise LocalError('bad-input', f'the file exceeds {MAX_FILE // 1024} KiB')
        if dry_run:
            print(json.dumps(dict(model=MODEL, host=HOST, port=port(), timeout=timeout, file=file_path,
                                  num_ctx=NUM_CTX, num_predict=NUM_PREDICT, fallback=None)))
            return 0
        if os.environ.get('CROSSTALK_RUN_DEPTH'):
            raise LocalError('nested', 'a delegated agent cannot start a local scout')
        started = time.monotonic()
        r = run('scout', scout._requester(), scout._prompt(task, text), timeout)
    except LocalError as e:
        return USAGE if _fail(e, as_json) and e.reason in ('bad-input', 'bad-port') else e.code
    if as_json:
        print(json.dumps(dict(ok=True, model=MODEL, **r, seconds=round(time.monotonic() - started, 2))))
    else:
        print(r['answer'])
        print(f'local draft from {MODEL}, unverified' + (' · CUT OFF at the output limit' if r['truncated'] else ''),
              file=sys.stderr)
    return 0
