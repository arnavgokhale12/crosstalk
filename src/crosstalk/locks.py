"""Project locks the kernel keeps honest.

A lock is an exclusive fcntl.flock on a lock file that stays on disk. The kernel drops it when its holder
exits, however that happens, so a crashed run or wake never blocks a project, a reused pid never makes a
dead holder look alive, and two takers can never both hold it. The file also names the holder's pid, for
messages only: whether a lock is held is always asked of the kernel (holder()), never of that pid.

A lock can be handed to a child process (the background wake): the child inherits the open file (and
with it the lock) through pass_fds, and the parent closes its copy without unlocking.

Upgrades: stop every running crosstalk process (runs, resumes, background wakes, the ready queue) before
upgrading. An older crosstalk holds a lock only by writing its pid into the file; as a best effort, a file
without this version's marker that names a live pid (or is still being written) counts as held until that
process exits, but mixed versions running at the same moment are not supported."""
import fcntl
import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

RETRIES = 10                 # a brief probe by holder(), or a file being written, must not look like a holder
RETRY_SECS = 0.02


class Busy(Exception):
    def __init__(self, pid):
        super().__init__(f'held by pid {pid or "unknown"}')
        self.pid = pid


def _open(path, create):
    flags = (os.O_RDWR | os.O_CREAT) if create else os.O_RDONLY
    return os.open(str(path), flags | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0), 0o600)


MARK = 'flock'               # in every file this version writes; older versions never wrote it


def _content(fd):
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        d = json.loads(os.read(fd, 4096) or b'{}')
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _pid_in(fd):
    pid = _content(fd).get('pid')
    return pid if type(pid) is int and pid > 0 else 0


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


LEGACY_WRITE_SECS = 2        # an older version creates its file, then writes its pid: an empty file this
                             # young may be that moment, so it counts as held


def _legacy_holder(fd):
    """None when no older-version holder can own this file; else its pid (0 while it is still writing it).
    Older versions held a lock by the pid in the file: one without this version's marker names a holder
    while that pid is alive and was already running when the file was written (a reused pid is not)."""
    try:
        st = os.fstat(fd)                            # before reading: a write completing meanwhile is seen below
    except OSError:
        return None
    d = _content(fd)
    if d != _content(fd):                            # changing while we read it: being written
        return 0
    if d.get(MARK):
        return None
    pid = d.get('pid')
    if not d:
        young = st.st_size == 0 and time.time() - st.st_mtime < LEGACY_WRITE_SECS
        if young or os.fstat(fd).st_size != st.st_size:
            return 0                                 # empty a moment ago, or written since: being written
        return None                                  # unreadable or long-empty content names nobody
    if type(pid) is not int or pid <= 0 or pid == os.getpid() or not _alive(pid):
        return None
    at, began = d.get('at'), started_at(pid)
    if isinstance(at, (int, float)) and began is not None and began > at + LEGACY_WRITE_SECS:
        return None                                  # the pid now belongs to a later process
    return pid


def _write_pid(fd, pid):
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, json.dumps({'pid': pid, 'at': time.time(), MARK: 1}).encode())


def _same_file(fd, path):
    try:
        a, b = os.fstat(fd), os.stat(str(path))
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


class FileLock:
    """Exclusive, non-blocking. acquire() raises Busy(pid) when another process holds it."""

    def __init__(self, path):
        self.path, self.fd, self.shared = Path(path), None, False

    @property
    def owned(self):
        return self.fd is not None

    def acquire(self):
        for i in range(RETRIES):
            try:                                     # created here: mark it at once, before any lock, so no
                fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT | os.O_EXCL |   # taker takes it for an
                             getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0), 0o600)   # older one's
                os.write(fd, json.dumps({'pid': 0, MARK: 1}).encode())               # half-written file
                created = True
            except FileExistsError:
                fd, created = _open(self.path, create=True), False
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if i == RETRIES - 1:
                        raise Busy(_pid_in(fd))
                    os.close(fd)
                    time.sleep(RETRY_SECS)
                    continue
                if not _same_file(fd, self.path):    # unlinked or replaced meanwhile: lock the file that is there
                    os.close(fd)
                    continue
                old = None if created else _legacy_holder(fd)
                if old == 0 and i < RETRIES - 1:     # being written (by its creator): give it a moment
                    os.close(fd)
                    time.sleep(RETRY_SECS)
                    continue
                if old is not None:                  # an older crosstalk holds it its own way
                    raise Busy(old)
                if not _same_file(fd, self.path):    # replaced while we looked: lock the file that is there
                    os.close(fd)
                    continue
                _write_pid(fd, os.getpid())
            except BaseException:
                os.close(fd)                         # closing drops our flock (nothing else shares this file)
                raise
            self.fd, self.shared = fd, False
            return self
        raise Busy(0)

    def share(self):
        """A child is about to inherit this open file: from now on never unlock it here, only close."""
        self.shared = True

    def handoff(self, pid):
        """After a child inherited the open file (pass_fds): name it, and close this copy without
        unlocking (the lock belongs to the shared open file, which the child keeps)."""
        if self.fd is None:
            return
        try:
            _write_pid(self.fd, pid)
        finally:
            os.close(self.fd)
            self.fd = None

    def release(self):
        if self.fd is None:
            return
        try:
            if not self.shared:                      # unlocking a shared open file would unlock the child too
                _write_pid(self.fd, 0)               # marked and empty of a pid: released, never legacy
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


def adopt(path, fd):
    """Child side of a handoff: the inherited `fd` must be the lock file at `path` and hold its lock.
    -> FileLock owning it. Raises Busy(0) otherwise."""
    lock = FileLock(path)
    try:
        st, here = os.fstat(fd), os.stat(str(path))
        if (st.st_dev, st.st_ino) != (here.st_dev, here.st_ino):
            raise Busy(0)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)       # already ours: succeeds at once
    except (OSError, BlockingIOError):
        raise Busy(0)
    _write_pid(fd, os.getpid())
    lock.fd, lock.shared = fd, False
    return lock


def holder(path):
    """None when nobody holds the lock at `path` (or there is no lock file); else the holder's pid as the
    file names it (0 when unknown). Asks the kernel, never a pid."""
    try:
        fd = _open(path, create=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return 0
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return _pid_in(fd)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return _legacy_holder(fd)                    # None, or an older-version holder (0: pid not written yet)
    finally:
        os.close(fd)


def started_at(pid):
    """Start time (epoch seconds) of process `pid`, or None when unknown or gone."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        out = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, timeout=5,
                             env=dict(os.environ, LC_ALL='C', LANG='C')).stdout.strip()
        return datetime.strptime(' '.join(out.split()), '%a %b %d %H:%M:%S %Y').timestamp() if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
