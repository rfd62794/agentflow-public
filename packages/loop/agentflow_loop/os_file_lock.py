"""An OS-level exclusive file lock: msvcrt.locking (LK_NBLCK) on Windows,
fcntl.flock elsewhere. The OS drops the lock when the holding process dies,
so a stale lock cannot exist and nothing ever needs stealing - the reason this
replaced pid-file exclusion. Keep the fd open for as long as the lock is held;
never unlink the lock file (an unlink-then-recreate is how two holders appear).

Owns only the primitive: try_lock/unlock on an fd, and `held`, a bounded-wait
context manager. Who-holds-it text, re-entrancy and policy live in the callers.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path

_POLL_S = 0.02


class LockTimeout(OSError):
    """The lock stayed held past the wait."""


def try_lock(fd: int) -> bool:
    """One non-blocking attempt at the exclusive lock on `fd`."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def info_path(lock_path: Path) -> Path:
    """The informational sidecar of a lock file (holder pid/verb). Never read
    for a decision - the OS lock is the only truth."""
    lock_path = Path(lock_path)
    return lock_path.with_name(lock_path.name + ".info")


@contextmanager
def held(path: Path, timeout: float, poll: float = _POLL_S, label: str = "lock"):
    """Hold the exclusive lock on `path` for the body; LockTimeout after
    `timeout` seconds of waiting."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        deadline = time.monotonic() + timeout
        while not try_lock(fd):
            if time.monotonic() >= deadline:
                raise LockTimeout(f"{label} {path} still held after {timeout:g}s")
            time.sleep(poll)
        try:
            yield
        finally:
            unlock(fd)
    finally:
        os.close(fd)
