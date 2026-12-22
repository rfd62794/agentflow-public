"""wake_lock — the single-instance guard for `agentflow wake watch`: pid
liveness plus the stale-stamp takeover rule.

Its own module so wake.py stays under the architecture size ratchet and so
"is the lock-holder dead" lives next to "is a pid alive". Nothing here imports
wake.py — wake.py imports this module and re-exports the moved names.

The lock carries `{pid, at}`; the watcher stamps `wake-health.json` every
round. A health stamp at or after the lock's own `at` belongs to the current
holder: fresh means a live watcher, stale (older than STALE_ROUNDS * its own
interval) means a dead one — regardless of what the pid probe says, because
a crashed watcher's pid can be recycled by an unrelated process (review
#1631). A stamp older than the lock's `at` is a previous watcher's leftover
and does not count — the new holder simply has not stamped yet, so the pid
probe decides.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

STALE_ROUNDS = 3                    # health older than 3x its own round = dead watcher


def _utc(now: datetime) -> datetime:
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _parse(value) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return _utc(at)


def watcher_healthy(health: dict | None, now: datetime) -> bool:
    """A dead watcher must never silence the loop: healthy means a readable
    record whose last_round is at most STALE_ROUNDS of its own pace old."""
    if not isinstance(health, dict):
        return False
    last = _parse(health.get("last_round"))
    try:
        interval = float(health.get("interval_s") or 0)
    except (TypeError, ValueError):
        interval = 0
    if last is None or interval <= 0:
        return False
    delta = (_utc(now) - last).total_seconds()
    # A negative delta means the clock moved backwards or the stamp is from
    # the future: that is not a healthy watcher, it is an unreadable clock
    # (review #1624 — it used to pass the <= window check and silence the
    # loop for up to the stamp's own future).
    return 0 <= delta <= STALE_ROUNDS * interval


def _pid_alive_nt(pid: int) -> bool:
    """The real Windows probe: OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)
    then GetExitCodeProcess == STILL_ACTIVE, CloseHandle always. os.kill is
    never an option — on Windows it terminates, it does not probe (review
    #1631). Access-denied means the pid exists but is protected -> alive;
    anything else unprovable reads alive too, the same bias the POSIX
    PermissionError arm uses: refuse to take a lock we cannot prove dead."""
    try:
        import ctypes
        import ctypes.wintypes
    except ImportError:
        return True                                    # cannot probe -> alive
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    ERROR_ACCESS_DENIED = 5
    STILL_ACTIVE = 259
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError):
        return True                                    # not actually Windows
    # 64-bit clean (review #1635): ctypes defaults to a 32-bit int return and
    # no argument coercion — a HANDLE on a 64-bit build does not fit in an int
    # return slot, so pin all three signatures before the first call.
    wintypes = ctypes.wintypes
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                     ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = ctypes.wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True                                # cannot tell -> alive
        return int(code.value) == STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _pid_alive(pid, *, os_name=None) -> bool:
    """Best-effort liveness for the single-instance lock. POSIX kill(pid, 0)
    is a real probe; Windows goes through the OpenProcess probe; anything
    else is 'unknown -> assume alive'. `os_name` is the fake-platform seam
    the tests drive."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    name = os_name if os_name is not None else os.name
    if name == "nt":
        return _pid_alive_nt(pid)
    if name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def lock_alive(other, health, now: datetime, *, own_pid: int,
               pid_alive=None) -> bool:
    """True = a live watcher holds the lock; False = the lock is dead and may
    be taken. `other` is the lock record, `health` the state dir's
    wake-health.json, `now` the caller's clock.

    A health stamp at or after the lock's own `at` is the holder's: healthy
    -> live watcher (the pid probe need not run); stale -> dead watcher even
    if its pid still reads alive, because the pid may have been recycled
    (review #1631). Anything else — no stamp, a stamp older than the lock —
    cannot prove the holder dead, so the pid probe decides.
    """
    try:
        pid = int((other or {}).get("pid"))
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == own_pid:
        return False
    last = _parse((health or {}).get("last_round"))
    lock_at = _parse((other or {}).get("at"))
    holder_health = last is not None and (lock_at is None or last >= lock_at)
    if holder_health:
        return watcher_healthy(health, now)
    probe = pid_alive or _pid_alive
    return bool(probe(pid))
