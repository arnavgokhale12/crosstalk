"""Agent subprocesses that never outlive their call.

Every agent call (and the user's check) runs in its own session (process group) and is registered while
it runs. On a timeout the whole group is killed, not just the direct child, so the shells, test runners
and servers it started stop too; the same happens when the agent exits. On Ctrl-C, SIGTERM or any other
exit the coordinator calls kill_all() before it saves the checkpoint and releases the project lock:
kill_all() also refuses every later start (until reset()), so a call that was about to start when the
run stopped never starts, and no writer keeps editing after the run says it stopped.

Output is read in the calling thread with select (no reader threads), decoded as UTF-8 with replacement
(a stray byte never crashes a finished call) and bounded: beyond `limit` bytes per stream only the head
and the tail are kept, with a marker between them, and the result says so (`output_cut`). When a process
outside the group keeps the pipes open after the group is gone, reading stops after a short grace and
the result says the output may be incomplete (`output_incomplete`)."""
import os
import selectors
import signal
import subprocess
import threading
import time
from collections import deque

OUT_MAX = 8_000_000                      # bytes kept per stream (head + tail)
CHUNK = 65536
JOIN_SECS = 5
GRACE = 2.0                              # seconds to drain pipes after the group is gone
CUT_MARK = '\n[... output cut: only the start and the end are kept ...]\n'

_live = set()
_live_lock = threading.Lock()
_closing = threading.Event()


class Stopped(RuntimeError):
    """A start refused because the run is stopping (kill_all was called)."""


def _kill_group(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass


def shielded():
    """While stopping: further Ctrl-C, SIGTERM or SIGHUP are absorbed (the run is already stopping), so a
    second interrupt can never cut the cleanup short and leave an agent group alive."""
    return _Deferred(redeliver=False)


def deferring():
    """Hold Ctrl-C, SIGTERM and SIGHUP over a short critical write, then deliver the first one after it."""
    return _Deferred(redeliver=True)


def kill_all():
    """Stop: refuse every later start and kill every registered process group. Any thread, any number of
    times. -> how many groups were running."""
    with _live_lock:
        _closing.set()
        procs = list(_live)
    for p in procs:
        _kill_group(p)
    for p in procs:
        try:
            p.wait(timeout=JOIN_SECS)
        except Exception:
            pass
    return len(procs)


def reset():
    """Allow starts again (a new run in the same process)."""
    _closing.clear()


def live():
    with _live_lock:
        return len(_live)


class _Deferred:
    """On the main thread, hold Ctrl-C and SIGTERM while a child starts, then re-deliver them once it is
    registered: an interrupt can never land between the fork and the registration. Other threads never
    receive signals (Python runs handlers on the main thread), so nothing is needed there."""

    SIGNALS = tuple(getattr(signal, n) for n in ('SIGINT', 'SIGTERM', 'SIGHUP') if hasattr(signal, n))

    def __init__(self, redeliver=True):
        self.redeliver = redeliver

    def __enter__(self):
        self.old, self.got = {}, []
        if threading.current_thread() is threading.main_thread():
            for s in self.SIGNALS:
                try:
                    self.old[s] = signal.signal(s, lambda n, f: self.got.append(n))
                except (ValueError, OSError):
                    pass
        return self

    def __exit__(self, *exc):
        for s, h in self.old.items():
            signal.signal(s, h)
        for n in (self.got[:1] if self.redeliver else []):
            h = self.old.get(n)
            if callable(h):
                h(n, None)                # raises KeyboardInterrupt for SIGINT and (via _on_term) SIGTERM
            elif h == signal.SIG_DFL:
                os.kill(os.getpid(), n)
        return False


def spawn(argv, **kw):
    """Popen in a new session, registered atomically with the stop flag. Raises Stopped while stopping."""
    p = None
    try:
        with _Deferred(), _live_lock:
            if _closing.is_set():
                raise Stopped('the run is stopping; not started')
            p = subprocess.Popen(argv, start_new_session=True, close_fds=True, **kw)
            _live.add(p)
    except BaseException:                 # e.g. the Ctrl-C held during the start, re-delivered just now
        if p is not None:
            _kill_group(p)
            try:
                p.wait(timeout=JOIN_SECS)
            except Exception:
                pass
            release(p)
        raise
    return p


def release(p):
    with _live_lock:
        _live.discard(p)


class _Bounded:
    """Bytes from one stream: the first `head` bytes and the last `tail` bytes, and whether any were cut."""

    def __init__(self, limit):
        self.head_max, self.tail_max = limit // 4, limit - limit // 4
        self.head, self.tail, self.tail_len, self.cut = bytearray(), deque(), 0, False

    def add(self, b):
        room = self.head_max - len(self.head)
        if room > 0:
            self.head += b[:room]
            b = b[room:]
        if not b:
            return
        self.tail.append(b)
        self.tail_len += len(b)
        while self.tail_len > self.tail_max:
            first = self.tail[0]
            over = self.tail_len - self.tail_max
            if len(first) <= over:
                self.tail.popleft()
                self.tail_len -= len(first)
            else:
                self.tail[0] = first[over:]
                self.tail_len -= over
            self.cut = True

    def text(self):
        tail = b''.join(self.tail)
        if not self.cut:                  # one decode: a character across head and tail stays whole
            s = (bytes(self.head) + tail).decode('utf-8', errors='replace')
        else:
            s = self.head.decode('utf-8', errors='replace') + CUT_MARK + tail.decode('utf-8', errors='replace')
        return s.replace('\r\n', '\n').replace('\r', '\n')   # universal newlines, as text=True gave


def _result(argv, code, out, err, out_incomplete, err_incomplete):
    """output_cut / output_incomplete describe stdout only (the reply or events); stderr has its own flags,
    so a flood of diagnostics never discards a complete reply."""
    if out_incomplete or err_incomplete:
        err.add(b'\n[output may be incomplete: a process outside the agent kept its output open]\n')
    r = subprocess.CompletedProcess(argv, code, out.text(), err.text())
    r.output_cut, r.output_incomplete = out.cut, out_incomplete
    r.stderr_cut, r.stderr_incomplete = err.cut, err_incomplete
    return r


def run(argv, input=None, cwd=None, env=None, timeout=None, limit=OUT_MAX):
    """Like subprocess.run(argv, input=..., capture_output=True, text=True, timeout=...), in a new session.
    -> CompletedProcess with str stdout/stderr (+ output_cut, output_incomplete). On timeout the whole
    process group is killed and subprocess.TimeoutExpired is raised carrying the decoded output so far.
    Any exception in the caller (Ctrl-C, SIGTERM as KeyboardInterrupt) kills the group before it propagates.
    OSError as from Popen; Stopped while the run is stopping."""
    p = spawn(argv, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
              stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env)
    sel = None
    try:
        out, err = _Bounded(limit), _Bounded(limit)
        data = memoryview(input.encode('utf-8') if isinstance(input, str) else (input or b''))
        sel = selectors.DefaultSelector()
        bufs = {p.stdout.fileno(): out, p.stderr.fileno(): err}
        for fd in bufs:
            sel.register(fd, selectors.EVENT_READ)
        if input is not None:
            wfd = p.stdin.fileno()
            os.set_blocking(wfd, False)
            if data:
                sel.register(wfd, selectors.EVENT_WRITE)
            else:
                p.stdin.close()
        deadline = None if timeout is None else time.monotonic() + timeout
        drain_until = None                # set once the agent has exited and its group is gone
        code, timed_out, read_error = None, False, set()     # fds whose read failed
        while sel.get_map() or code is None:   # an agent that closed its pipes is still timed and killed
            now = time.monotonic()
            if code is None and p.poll() is not None:
                code = p.returncode
                _kill_group(p)            # the agent exited: stop anything it left running in its group
                drain_until = now + GRACE
            if deadline is not None and code is None and now >= deadline:
                timed_out = True
                _kill_group(p)
                p.wait()
                code = p.returncode
                drain_until = time.monotonic() + GRACE
            if drain_until is not None and time.monotonic() >= drain_until:
                break
            wait = 0.2
            if deadline is not None and code is None:
                wait = max(0.0, min(wait, deadline - now))
            if not sel.get_map():
                try:
                    p.wait(timeout=wait)
                except subprocess.TimeoutExpired:
                    pass
                continue
            for key, _ev in sel.select(wait):
                fd = key.fd
                if fd in bufs:
                    try:
                        b = os.read(fd, CHUNK)
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:               # not a clean end: what was not read may matter
                        read_error.add(fd)
                        b = b''
                    if b:
                        bufs[fd].add(b)
                    else:
                        sel.unregister(fd)
                else:
                    try:
                        n = os.write(fd, data[:CHUNK])
                        data = data[n:]
                    except (BlockingIOError, InterruptedError):
                        continue
                    except OSError:       # the child closed stdin early
                        data = data[:0]
                    if not data:
                        sel.unregister(fd)
                        p.stdin.close()
        left = set(sel.get_map()) | read_error
        out_incomplete, err_incomplete = p.stdout.fileno() in left, p.stderr.fileno() in left
        if timed_out:
            r = _result(argv, code, out, err, out_incomplete, err_incomplete)
            raise subprocess.TimeoutExpired(argv, timeout, output=r.stdout, stderr=r.stderr)
        return _result(argv, code, out, err, out_incomplete, err_incomplete)
    except BaseException:
        _kill_group(p)                    # never leave the group behind, whatever stopped the caller
        try:
            p.wait(timeout=JOIN_SECS)
        except Exception:
            pass
        raise
    finally:
        _kill_group(p)                    # every exit: nothing it started in its group keeps running
        if sel is not None:
            sel.close()
        for f in (p.stdin, p.stdout, p.stderr):
            if f is not None:
                try:
                    f.close()
                except OSError:
                    pass
        release(p)


def term_as_interrupt():
    """SIGTERM, and SIGHUP (a closed terminal) unless it is deliberately ignored (nohup), take the Ctrl-C
    path (KeyboardInterrupt), so callers kill their agent groups before they exit. Only the main thread
    can install them (a no-op elsewhere)."""
    if threading.current_thread() is not threading.main_thread():
        return
    signal.signal(signal.SIGTERM, _on_term)
    if hasattr(signal, 'SIGHUP') and signal.getsignal(signal.SIGHUP) == signal.SIG_DFL:
        signal.signal(signal.SIGHUP, _on_term)


def _on_term(signum, frame):
    raise KeyboardInterrupt(signal.Signals(signum).name)
