#!/usr/bin/env python3
"""Opt-in local Mac helper: refresh Claude's five-hour quota cache via a disposable /usage session.

Interactive Claude Code writes rate_limits to the installed crosstalk status line after /usage
then Escape; headless events never do. This helper does that once, only when needed:

  * five_hour in the crosstalk cache is missing or stale (usage.STALE), and
  * real assistant activity appears in a recent ~/.claude/projects/*/*.jsonl since the previous
    attempt (skipped with --force; our own disposable sessions are excluded), and
  * no attempt within COOLDOWN and no other refresh holds the lock.

It starts a NEW claude process in a pseudo-terminal from an explicit, already trusted --cwd with
--setting-sources user --strict-mcp-config --mcp-config <empty> --tools "" --session-id <new uuid>.
It never resumes or attaches to a session, never sends prompt text, and never answers a trust,
permission, login or onboarding screen: any of those aborts. Keys sent: "/usage" once a trusted
idle-prompt cue has stayed visible for STABLE seconds, Enter once after the typed command is echoed,
Escape once after the usage screen settles, then Ctrl-C to exit (SIGTERM/SIGKILL after a grace period).

Prompt readiness does not depend on output going quiet (the intro animates indefinitely). Output is
applied to an in-memory model of the visible terminal, and a cue counts only while it is on screen:
an erase, overwrite, scroll, clear or alternate-screen switch removes it at once. A cue that is not
redrawn within REDRAW_GRACE restarts the wait, and the echo and usage cues must be drawn after the
key that should produce them. The echo must be exactly "/usage" on the input row, so "/usage-other"
never counts. Blocking markers are sticky and are checked before every key, including immediately
before Enter and Escape. Screens with no known positive cue time out with no input sent. Terminal
output stays in memory only and is never printed or logged. Success is reported only when the cache
holds a valid five_hour written after the launch.

Exit codes: 0 refreshed or skipped, 1 failed (closed), 2 bad arguments.
"""
import argparse
import codecs
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import sys
import tempfile
import termios
import time
import unicodedata
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import usage  # noqa: E402

COOLDOWN = 900          # seconds between attempts (success or failure)
RECENT = 1800           # only transcripts with assistant activity this recent count
TRANSCRIPTS = 5         # newest transcripts inspected
TAIL = 256_000          # bytes read from the end of each transcript
KEEP_SESSIONS = 10      # own session ids remembered for self-trigger exclusion
STARTUP, USAGE_WAIT, CACHE_WAIT, EXIT_WAIT = 30.0, 20.0, 20.0, 5.0
STABLE = 2.0            # idle prompt must stay current this long (output may continue meanwhile)
REDRAW_GRACE = 1.0      # a cue removed by a clear must be redrawn within this, or evidence resets
ECHO_WAIT, SETTLE = 5.0, 0.5   # typed command must appear and stay current before Enter
SCREEN_MAX = 64_000

# Normalised (lowercase, no whitespace) screen markers. Unknown screens fail closed.
IDLE = ('?forshortcuts',)                            # on one screen row
IDLE_FOOTER = ('❯', 'shift+tabtocycle', '/effort')   # all required on screen (newer footer variant)
ECHO = '/usage'
# Input row holding exactly the typed command (dim hint text ignored), e.g. "│ > /usage │" or "❯ /usage".
_ECHO_ROW = re.compile(r'^[│┃|]*[❯>]/usage[│┃|]*$')
BLOCKED = ('trust', 'doyouwantto', 'login', 'apikey', 'textstyle', 'pressentertocontinue', 'permission')
USAGE_SCREEN = ('currentsession',)
KEYS = {'command': b'/usage', 'enter': b'\r', 'escape': b'\x1b', 'interrupt': b'\x03'}
ROWS, COLS = 40, 120    # pseudo-terminal size; the in-memory screen model uses the same

# One terminal token: CSI, OSC, DCS/APC/PM/SOS, charset designator, other ESC sequence, or C0 control.
_TOKEN = re.compile(r'\x1b\[([0-9;:?<>=]*)([ -/]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)'
                    r'|\x1b[P_^X][^\x1b]*\x1b\\|\x1b[()*+][ -~]|\x1b[ -/]*[0-~]|[\x00-\x1f\x7f]')
_PARTIAL = re.compile(r'\x1b(?:\[[0-9;:?<>=]*[ -/]*|\][^\x07\x1b]*\x1b?|[P_^X][^\x1b]*\x1b?|[()*+]|[ -/]+)?$')
_ALT = {'1049', '1047', '47'}


def state_path():
    return usage.usage_dir() / 'refresh-claude.json'


def load_state(path=None):
    try:
        d = json.loads(Path(path or state_path()).read_text())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_state(data, path=None):
    usage._write_private(Path(path or state_path()), data)


def five_hour_fresh(now, cache=None):
    """True only when the cache holds a valid five_hour seen within usage.STALE."""
    e = usage._read_claude_cache(cache or usage.claude_cache_path()).get('five_hour')
    e = usage._valid(e, now)
    return bool(e and now - (e.get('seen_at') or 0) < usage.STALE)


def cache_written_since(started, now=None, cache=None):
    """Valid five_hour written at or after `started` (the launch); never trusts older values."""
    now = now or time.time()
    e = usage._valid(usage._read_claude_cache(cache or usage.claude_cache_path()).get('five_hour'), now)
    return bool(e and (e.get('seen_at') or 0) >= started)


def _real_assistant(obj):
    if not isinstance(obj, dict) or obj.get('type') != 'assistant' or obj.get('isApiErrorMessage'):
        return False
    msg = obj.get('message')
    return isinstance(msg, dict) and msg.get('role') == 'assistant' and msg.get('model') not in (None, '<synthetic>')


def recent_activity(since, now, projects=None, exclude=()):
    """True if a recent transcript (not one of ours) has a real assistant entry after `since`."""
    root = Path(projects or usage.CLAUDE_PROJECTS)
    files = []
    for f in root.glob('*/*.jsonl'):
        try:
            m = f.stat().st_mtime
        except OSError:
            continue
        if m > since and now - m < RECENT and f.stem not in exclude:
            files.append((m, f))
    for _, f in sorted(files, reverse=True)[:TRANSCRIPTS]:
        try:
            with open(f, 'rb') as fh:
                fh.seek(max(0, fh.seek(0, 2) - TAIL))
                lines = fh.read().splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            if b'"assistant"' not in raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if obj.get('sessionId') in exclude or not _real_assistant(obj):
                continue
            ts = usage._epoch(obj.get('timestamp'))
            if ts and since < ts <= now + 60:
                return True
    return False


def _flat(text):
    return re.sub(r'\s+', '', text).lower()


class Screen:
    """In-memory model of the visible terminal (ROWS x COLS cells). Never printed or persisted.

    Positive cues are judged only against what is on screen *now*: text erased by an erase,
    overwrite, scroll, clear or alternate-screen switch stops counting immediately, while
    unrelated regions may keep animating. Post-keystroke cues must also have been drawn after
    the last `mark()`, so earlier screens never satisfy later checks. `blocked` is sticky: once
    any blocking marker appears anywhere in the output stream it never resets.
    """

    def __init__(self, rows=ROWS, cols=COLS):
        self.rows, self.cols = rows, cols
        self._dec = codecs.getincrementaldecoder('utf-8')('replace')
        self._held = ''
        self.full = ''           # rolling stream text, for blocking markers only
        self.fresh = ''          # stream text since the last mark()
        self.blocked = False
        self._reset_grid()

    # -- cues -------------------------------------------------------------------------------
    def lines(self, dim=True):
        """Visible rows as text; with dim=False, faint (hint/placeholder) cells are blanked."""
        return [''.join(c if dim or not d else ' ' for c, d in zip(ch, dm))
                for ch, dm in zip(self.ch, self.dm)]

    def idle(self):
        """A trusted, ready Claude Code input box is visible."""
        rows = [_flat(r) for r in self.lines()]
        flat = ''.join(rows)
        return any(m in r for r in rows for m in IDLE) or all(m in flat for m in IDLE_FOOTER)

    def echo(self):
        """The input row holds exactly the typed command, drawn since the keystroke."""
        return ECHO in _flat(self.fresh) and any(_ECHO_ROW.match(_flat(r)) for r in self.lines(dim=False))

    def usage(self):
        """The /usage screen is visible and was drawn since Enter."""
        flat, fresh = ''.join(_flat(r) for r in self.lines()), _flat(self.fresh)
        return any(m in flat and m in fresh for m in USAGE_SCREEN)

    def mark(self):
        """Call after each keystroke: only output drawn afterwards can satisfy the next check."""
        self.fresh = ''

    # -- input ------------------------------------------------------------------------------
    def feed(self, chunk):
        raw = self._held + self._dec.decode(chunk)
        tail = _PARTIAL.search(raw)               # hold an incomplete escape for the next chunk
        if tail and len(raw) - tail.start() <= 4096:
            raw, self._held = raw[:tail.start()], raw[tail.start():]
        else:
            self._held = ''
        text, pos = [], 0
        for m in _TOKEN.finditer(raw):
            self._print(raw[pos:m.start()], text)
            pos = m.end()
            tok = m.group(0)
            if m.group(3):
                if m.group(3) == 'C':
                    text.append(' ')
                self._csi(m.group(1), m.group(2), m.group(3))
            elif len(tok) == 1:
                self._control(tok, text)
            else:
                self._esc(tok)
        self._print(raw[pos:], text)
        s = ''.join(text)
        self.full = (self.full + s)[-SCREEN_MAX:]
        self.fresh = (self.fresh + s)[-SCREEN_MAX:]
        if any(m in _flat(self.full) for m in BLOCKED):
            self.blocked = True

    # -- grid -------------------------------------------------------------------------------
    def _reset_grid(self):
        self.ch = [[' '] * self.cols for _ in range(self.rows)]
        self.dm = [[False] * self.cols for _ in range(self.rows)]
        self.r = self.c = 0
        self.top, self.bot = 0, self.rows - 1
        self.dim = self.wrap = False
        self.saved = (0, 0)

    def _blank(self):
        return [' '] * self.cols, [False] * self.cols

    def _move(self, r=None, c=None):
        self.wrap = False
        if r is not None:
            self.r = min(max(r, 0), self.rows - 1)
        if c is not None:
            self.c = min(max(c, 0), self.cols - 1)

    def _scroll_up(self, n, top=None, bot=None):
        top, bot = self.top if top is None else top, self.bot if bot is None else bot
        for _ in range(min(n, bot - top + 1)):
            del self.ch[top], self.dm[top]
            ch, dm = self._blank()
            self.ch.insert(bot, ch)
            self.dm.insert(bot, dm)

    def _scroll_down(self, n, top=None, bot=None):
        top, bot = self.top if top is None else top, self.bot if bot is None else bot
        for _ in range(min(n, bot - top + 1)):
            del self.ch[bot], self.dm[bot]
            ch, dm = self._blank()
            self.ch.insert(top, ch)
            self.dm.insert(top, dm)

    def _linefeed(self):
        if self.r == self.bot:
            self._scroll_up(1)
        elif self.r < self.rows - 1:
            self.r += 1

    def _erase(self, r, a, b):
        for c in range(max(a, 0), min(b, self.cols)):
            self.ch[r][c], self.dm[r][c] = ' ', False

    def _print(self, s, text):
        if not s:
            return
        text.append(s)
        for ch in s:
            if unicodedata.combining(ch):
                continue
            w = 2 if unicodedata.east_asian_width(ch) in 'WF' else 1
            if self.wrap or self.c + w > self.cols:
                self.c, self.wrap = 0, False
                self._linefeed()
            self.ch[self.r][self.c], self.dm[self.r][self.c] = ch, self.dim
            if w == 2 and self.c + 1 < self.cols:
                self.ch[self.r][self.c + 1], self.dm[self.r][self.c + 1] = '', self.dim
            self.c += w
            if self.c >= self.cols:
                self.c, self.wrap = self.cols - 1, True

    def _control(self, ch, text):
        if ch == '\r':
            self._move(c=0)
        elif ch in '\n\x0b\x0c':
            text.append('\n')
            self.wrap = False
            self._linefeed()
        elif ch == '\b':
            self._move(c=self.c - 1)
        elif ch == '\t':
            text.append(' ')
            self._move(c=(self.c // 8 + 1) * 8)

    def _esc(self, tok):
        k = tok[1:]
        if k == 'c':                              # full reset
            self._reset_grid()
        elif k == '7':
            self.saved = (self.r, self.c)
        elif k == '8':
            self._move(*self.saved)
        elif k == 'D':
            self._linefeed()
        elif k == 'E':
            self._move(c=0)
            self._linefeed()
        elif k == 'M':
            if self.r == self.top:
                self._scroll_down(1)
            else:
                self._move(r=self.r - 1)

    def _csi(self, params, inter, final):
        private = params[:1] in ('?', '<', '>', '=')
        raw = params.lstrip('?<>=').replace(':', ';').split(';') if params else []
        nums = [int(x) if x.isdigit() else 0 for x in raw]

        def arg(i=0, default=1):
            return nums[i] if i < len(nums) and nums[i] else default
        if inter:
            return
        if private:
            if final in 'hl' and _ALT & set(raw):  # alternate screen: nothing drawn before survives
                self._reset_grid()
            return
        n, r, c = arg(), self.r, self.c
        if final == 'A':
            self._move(r=r - n)
        elif final in 'Be':
            self._move(r=r + n)
        elif final in 'Ca':
            self._move(c=c + n)
        elif final == 'D':
            self._move(c=c - n)
        elif final == 'E':
            self._move(r + n, 0)
        elif final == 'F':
            self._move(r - n, 0)
        elif final in 'G`':
            self._move(c=n - 1)
        elif final == 'd':
            self._move(r=n - 1)
        elif final in 'Hf':
            self._move(arg(0) - 1, arg(1) - 1)
        elif final == 'J':
            mode = arg(0, 0)
            if mode == 0:
                self._erase(r, c, self.cols)
                for i in range(r + 1, self.rows):
                    self._erase(i, 0, self.cols)
            elif mode == 1:
                self._erase(r, 0, c + 1)
                for i in range(r):
                    self._erase(i, 0, self.cols)
            else:
                for i in range(self.rows):
                    self._erase(i, 0, self.cols)
        elif final == 'K':
            mode = arg(0, 0)
            self._erase(r, *((c, self.cols), (0, c + 1), (0, self.cols))[min(mode, 2)])
        elif final == 'X':
            self._erase(r, c, c + n)
        elif final == 'P':
            for row, fill in ((self.ch[r], ' '), (self.dm[r], False)):
                del row[c:c + n]
                row.extend([fill] * (self.cols - len(row)))
        elif final == '@':
            for row, fill in ((self.ch[r], ' '), (self.dm[r], False)):
                row[c:c] = [fill] * n
                del row[self.cols:]
        elif final == 'L' and self.top <= r <= self.bot:
            self._scroll_down(n, r, self.bot)
        elif final == 'M' and self.top <= r <= self.bot:
            self._scroll_up(n, r, self.bot)
        elif final == 'S':
            self._scroll_up(n)
        elif final == 'T':
            self._scroll_down(n)
        elif final == 'r':
            top, bot = arg(0) - 1, arg(1, self.rows) - 1
            if 0 <= top < bot < self.rows:
                self.top, self.bot = top, bot
                self._move(0, 0)
        elif final == 's':
            self.saved = (r, c)
        elif final == 'u':
            self._move(*self.saved)
        elif final == 'm':
            i = 0
            while i < len(raw):
                p = nums[i]
                if p in (38, 48, 58) and i + 1 < len(nums):
                    i += {5: 2, 2: 4}.get(nums[i + 1], 1)
                elif p == 0:
                    self.dim = False
                elif p == 2:
                    self.dim = True
                elif p == 22:
                    self.dim = False
                i += 1
            if not raw:
                self.dim = False


class Evidence:
    """A positive cue that must stay on screen for `stable` seconds before it authorises a key.

    `test` reports whether the cue is visible now. If it disappears it has `grace` seconds to be
    redrawn (renderers that clear and repaint every frame); otherwise the evidence is discarded
    and the stability interval restarts from zero. A key is authorised only while the cue is
    visible at the moment of the check. Output volume and unrelated animation do not matter.
    """

    def __init__(self, test, stable, grace):
        self.test, self.stable, self.grace = test, stable, grace
        self.since = self.lost = None

    def update(self, now):
        if self.test():
            self.lost = None
            if self.since is None:
                self.since = now
        elif self.since is not None:
            if self.lost is None:
                self.lost = now
            if now - self.lost > self.grace:
                self.since = self.lost = None

    def ready(self, now):
        return (self.since is not None and self.lost is None and now - self.since >= self.stable
                and self.test())


def _pump(term, screen, seconds, clock):
    """Read for `seconds`. Returns (alive, got_output)."""
    end, got = clock() + seconds, False
    while clock() < end:
        chunk = term.read(min(0.2, max(0.0, end - clock())))
        if chunk is None:
            return False, got
        if chunk:
            screen.feed(chunk)
            got = True
    return True, got


def _await(term, screen, evidence, seconds, clock, timeout_reason):
    """Pump until `evidence` is stably current. Blocking markers win at every step."""
    deadline = clock() + seconds
    while True:
        alive, _ = _pump(term, screen, 0.2, clock)
        if screen.blocked:
            return 'blocked-screen'
        if not alive:
            return 'exited-early'
        now = clock()
        evidence.update(now)
        if evidence.ready(now):
            return None
        if now > deadline:
            return timeout_reason


def drive(term, cache_ok, clock=time.monotonic):
    """Keystroke state machine. Returns 'ok' or a failure reason. Sends no prompt text.

    Fails closed: unknown screens never produce a positive cue, so they end in a timeout with
    no input sent; any blocking marker aborts before the next key, including just before Enter
    and just before Escape.
    """
    screen = Screen()
    # 1. a trusted idle prompt, stably visible, nothing blocking
    err = _await(term, screen, Evidence(screen.idle, STABLE, REDRAW_GRACE), STARTUP, clock,
                 'startup-timeout')
    if err:
        return err
    screen.mark()
    term.write(KEYS['command'])
    # 2. exactly the typed command is echoed in the input row (keys reached the prompt)
    err = _await(term, screen, Evidence(screen.echo, SETTLE, REDRAW_GRACE), ECHO_WAIT, clock,
                 'no-command-echo')
    if err:
        return err
    if screen.blocked:                            # re-checked immediately before Enter
        return 'blocked-screen'
    screen.mark()
    term.write(KEYS['enter'])                     # exactly one Enter
    # 3. the usage screen, briefly settled so a blocker drawn with it still wins
    err = _await(term, screen, Evidence(screen.usage, SETTLE, REDRAW_GRACE), USAGE_WAIT, clock,
                 'no-usage-screen')
    if err:
        return err
    if screen.blocked:                            # re-checked immediately before Escape
        return 'blocked-screen'
    term.write(KEYS['escape'])                    # leave the usage screen; status line refreshes
    deadline = clock() + CACHE_WAIT
    while not cache_ok():
        if clock() > deadline:
            return 'cache-not-refreshed'
        alive, _ = _pump(term, screen, 0.2, clock)
        if not alive:
            return 'cache-not-refreshed' if not cache_ok() else 'ok'
    return 'ok'


class PtyTerm:
    """A disposable claude process on its own pseudo-terminal (separate process, own session)."""

    def __init__(self, argv, cwd, env):
        pid, fd = pty.fork()
        if pid == 0:                              # child
            try:
                os.chdir(cwd)
                os.execve(argv[0], argv, env)
            finally:
                os._exit(127)
        self.pid, self.fd, self.status = pid, fd, None
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 120, 0, 0))
        except OSError:
            pass

    def read(self, timeout):
        if self.fd is None:
            return None
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return None if not self.alive() else b''
        try:
            data = os.read(self.fd, 4096)
        except OSError:
            return None
        return data or None

    def write(self, data):
        os.write(self.fd, data)

    def alive(self):
        if self.status is None:
            try:
                pid, st = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                pid, st = self.pid, 0
            if pid:
                self.status = st
        return self.status is None

    def _wait(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if not self.alive():
                return True
            try:
                if select.select([self.fd], [], [], 0.1)[0]:
                    os.read(self.fd, 4096)
            except OSError:
                time.sleep(0.1)
        return not self.alive()

    def close(self):
        """Ctrl-C twice (Claude's exit), then SIGTERM, then SIGKILL."""
        try:
            for _ in range(2):
                if self.alive():
                    self.write(KEYS['interrupt'])
                    self._wait(1.0)
            if not self._wait(EXIT_WAIT):
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(self.pid, sig)
                    except OSError:
                        try:
                            os.kill(self.pid, sig)
                        except OSError:
                            pass
                    if self._wait(3.0):
                        break
        finally:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


def build_argv(claude, mcp_config, session_id):
    return [claude, '--setting-sources', 'user', '--strict-mcp-config', '--mcp-config', mcp_config,
            '--tools', '', '--session-id', session_id]


def _lock(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fh = open(path, 'a')
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def run(cwd, force=False, claude=None, now=None, term_factory=PtyTerm, clock=time.monotonic):
    """Returns (exit_code, status). Status strings are fixed; no terminal output is included."""
    now = now or time.time()
    lock = _lock(usage.usage_dir() / 'refresh-claude.lock')
    if lock is None:
        return 0, 'skip: another refresh is running'
    try:
        st = load_state()
        last = float(st.get('last_attempt') or 0)
        if now - last < COOLDOWN:
            return 0, 'skip: cooldown'
        if not force and five_hour_fresh(now):
            return 0, 'skip: five-hour data is fresh'
        own = [s for s in st.get('sessions', []) if isinstance(s, str)]
        if not force and not recent_activity(max(last, now - RECENT), now, exclude=set(own)):
            return 0, 'skip: no recent Claude activity'
        if not cwd or not os.path.isabs(cwd) or not os.path.isdir(cwd):
            return 2, 'fail: --cwd must be an existing absolute directory'
        exe = claude or shutil.which('claude')
        if not exe or not os.path.isabs(exe) or not os.access(exe, os.X_OK):
            return 1, 'fail: claude executable not found'
        sid = str(uuid.uuid4())
        save_state(dict(st, last_attempt=now, last_result='started', sessions=(own + [sid])[-KEEP_SESSIONS:]))
        with tempfile.TemporaryDirectory(prefix='crosstalk-refresh-') as tmp:
            mcp = Path(tmp, 'mcp.json')
            mcp.write_text('{"mcpServers": {}}')
            env = dict(os.environ, TERM='xterm-256color')
            started = time.time()
            term = None
            try:
                term = term_factory(build_argv(exe, str(mcp), sid), cwd, env)
                result = drive(term, lambda: cache_written_since(started), clock)
            except Exception as e:
                result = f'error {type(e).__name__}'
            finally:
                if term is not None:
                    term.close()
        if result == 'ok' and not cache_written_since(started):
            result = 'cache-not-refreshed'
        save_state(dict(load_state(), last_result=result))
        return (0, 'ok: five-hour refreshed') if result == 'ok' else (1, f'fail: {result}')
    finally:
        lock.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description='Refresh the Claude five-hour quota cache once via /usage.')
    ap.add_argument('--cwd', required=True, help='absolute path of an already trusted project directory')
    ap.add_argument('--force', action='store_true', help='manual run: skip the activity and freshness checks')
    ap.add_argument('--claude', help='absolute path of the claude executable (default: PATH lookup)')
    a = ap.parse_args(argv)
    if sys.platform != 'darwin':
        print('fail: macOS only')
        return 1
    code, status = run(a.cwd, force=a.force, claude=a.claude)
    print(status)
    return code


if __name__ == '__main__':
    sys.exit(main())
