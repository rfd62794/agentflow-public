"""A cross-process lock for the hub's JSONL store.

Store.append (the hub) and the mailbox janitor both rewrite the whole store
file; the in-process threading.Lock cannot order two processes. store_lock()
takes an exclusive OS lock on a sidecar file (<store>.lock) - msvcrt.locking
on Windows, fcntl.flock elsewhere - with a bounded wait, and raises LockTimeout
rather than waiting forever. Hold it only across local file work, never across
a network call. unique_tmp() gives each writer its own tmp file name.
"""

from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from pathlib import Path

from agentflow_loop import os_file_lock

LOCK_WAIT_S = 10.0
_POLL_S = 0.02


# LockTimeout, try_lock and unlock live in os_file_lock (shared, neutral); the
# names stay importable from here.
LockTimeout = os_file_lock.LockTimeout
_try_lock = os_file_lock.try_lock
_unlock = os_file_lock.unlock


def lock_path(store: Path) -> Path:
    return Path(store).with_name(Path(store).name + ".lock")


def unique_tmp(path: Path) -> Path:
    """A tmp name no other writer shares: <name>.<pid>.<random>.tmp beside `path`."""
    return Path(path).with_name(f"{Path(path).name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")


@contextmanager
def store_lock(store: Path, timeout: float | None = None):
    """Exclusive cross-process lock for `store`; LockTimeout after `timeout` seconds."""
    timeout = LOCK_WAIT_S if timeout is None else timeout
    with os_file_lock.held(lock_path(store), timeout, _POLL_S, label="store lock"):
        yield
