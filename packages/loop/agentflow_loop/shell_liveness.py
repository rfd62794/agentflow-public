"""Supervisor liveness: the shell pid file and the heartbeat it rewrites.

`agentflow up` idempotence and `pulse --serve` claim/release both go through
here. The pid file (<state_dir>/shell.pid) records {"pid", "started"} in the
same shape state._read_lock reads, and the same pid-plus-start-time check
(state._pid_alive) decides whether the recorded holder is still that process -
a recycled pid is a different process. claim() refuses while a live owner
holds the file and reclaims one whose pid is gone, was reused, or whose
heartbeat is older than stale_after_s. The heartbeat
(<state_dir>/shell-heartbeat.json) is rewritten every supervisor tick; the
overview and doctor's staleness check read it through read() so a quiet
supervisor and a blind one differ.

All process and clock access is injected (pid_alive check, now).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import state

PID_FILE = "shell.pid"
HEARTBEAT_FILE = "shell-heartbeat.json"
#: A heartbeat older than this while a pid file exists is stale - long enough
#: that several missed ticks (default interval 60s) mean the supervisor is hung,
#: not busy.
STALE_AFTER_S = 3 * 60


@dataclass(frozen=True)
class Liveness:
    """What read() sees: the recorded pid, whether that process is alive, the
    heartbeat's age in seconds (None when there is no heartbeat file), and
    whether the heartbeat is past stale_after_s."""
    pid: int | None
    alive: bool
    heartbeat_age_s: float | None
    stale: bool


def pid_path(state_dir) -> Path:
    return Path(state_dir) / PID_FILE


def heartbeat_path(state_dir) -> Path:
    return Path(state_dir) / HEARTBEAT_FILE


def _now_ts(now) -> float:
    if now is None:
        return time.time()
    if callable(now):
        return float(now())
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


def _proc_started(pid: int) -> float | None:
    """`pid`'s creation epoch, for the pid-plus-start-time identity in the pid
    file. Our own process goes through state._self_started; a just-spawned child
    through the queue's read-only probe. Unreadable is None - the pid-only check
    stays safe."""
    try:
        if pid == os.getpid():
            return state._self_started()
        from directive_queue_mcp.runner import _proc_started as probe
        return probe(pid)
    except Exception:                                                   # noqa: BLE001
        return None


def heartbeat_age_s(state_dir, *, now=None) -> float | None:
    """Seconds since the heartbeat's own `at` stamp (its file mtime when the
    content is unreadable); None when no heartbeat file exists."""
    path = heartbeat_path(state_dir)
    now_ts = _now_ts(now)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict):
        try:
            stamp = datetime.fromisoformat(str(raw.get("at")))
            if stamp.tzinfo is None:
                stamp = stamp.astimezone()
            return max(0.0, now_ts - stamp.timestamp())
        except (TypeError, ValueError, OSError):
            pass
    try:
        return max(0.0, now_ts - path.stat().st_mtime)
    except OSError:
        return None


def read(state_dir, *, pid_alive=None, now=None,
         stale_after_s: float = STALE_AFTER_S) -> Liveness:
    """One look at the supervisor's liveness; missing/unreadable files degrade
    to pid=None rather than raising."""
    try:
        pid, started = state._read_lock(pid_path(state_dir))
    except OSError:
        pid, started = None, None
    alive = pid is not None and state._pid_alive(pid, started, pid_alive)
    age = heartbeat_age_s(state_dir, now=now)
    stale = pid is not None and age is not None and age >= stale_after_s
    return Liveness(pid=pid, alive=alive, heartbeat_age_s=age, stale=stale)


def _owner_fresh(state_dir, owner: int | None, started, check, now,
                 stale_after_s: float) -> bool:
    """Does the recorded owner still own the claim? A live pid holding a missing
    or fresh heartbeat is still the owner (a supervisor that has not ticked yet
    is starting, not stale); a dead/recycled pid or an old heartbeat is not."""
    if owner is None:
        return False                        # unreadable content is nobody's claim
    if not state._pid_alive(owner, started, check):
        return False
    age = heartbeat_age_s(state_dir, now=now)
    return age is None or age < stale_after_s


def _venv_shim() -> bool:
    """Is this interpreter started through a Windows venv's pythonw.exe shim?"""
    return os.name == "nt" and sys.prefix != sys.base_prefix


def _recorded_our_launcher(owner, started, pid: int, parent_pid: int | None) -> bool:
    """Does the pid file name this process's own venv-trampoline launcher? A Windows
    venv's pythonw.exe is a shim: the launcher records its pid, and the interpreter it
    starts has its own, so without this the child sees a live "other owner" and exits.
    Only for the current process under that shim, and only when the recorded owner
    started no later than we did: a parent pid that died and was recycled to a newer
    process is a different owner and must go through the ordinary live-owner check
    instead of being overwritten. An unreadable start time on either side still adopts
    (the pid-only check). Shared by claim() here and console_hider_liveness.claim()."""
    if parent_pid is None or owner != parent_pid or pid != os.getpid():
        return False
    if not _venv_shim():
        return False
    own = _proc_started(pid)
    return started is None or own is None or started <= own


def owns(state_dir, pid: int) -> bool:
    """Does the pid file still name `pid`? Only a missing file or another pid is a lost
    claim: content mid-write, or a read a rival's write briefly blocks, is looked at
    again next time rather than taken for a takeover."""
    try:
        owner, _started = state._read_lock(pid_path(state_dir))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return owner is None or owner == pid


def claim(state_dir, pid: int, *, pid_alive=None, now=None,
          stale_after_s: float = STALE_AFTER_S) -> bool:
    """Atomically claim the supervisor pid file for `pid`. True when the claim
    is held: we created the file, it already named `pid` (the launcher records
    the child's pid before the child itself claims), or a dead/reused/stale
    file was reclaimed. False while a live owner holds it."""
    path = pid_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                owner, started = state._read_lock(path)
            except OSError:
                owner, started = None, None
            if owner == pid:
                return True
            if _recorded_our_launcher(owner, started, pid, os.getppid()):
                # Our venv-trampoline launcher recorded the file on our behalf (see the
                # helper). Anywhere else a parent in the file is simply another owner.
                adopt(state_dir, pid)
                return True
            if _owner_fresh(state_dir, owner, started, pid_alive, now, stale_after_s):
                return False
            try:
                if state._read_lock(path) != (owner, started):
                    continue                # another claimant reclaimed it meanwhile: theirs, not ours to unlink
            except OSError:
                pass
            try:
                path.unlink()
            except OSError:
                return False
            continue
        os.write(fd, json.dumps({"pid": pid, "started": _proc_started(pid)}).encode())
        os.close(fd)
        return True
    return False


def adopt(state_dir, pid: int) -> None:
    """Rewrite the held pid file for `pid` - `up` claims with its own pid to
    fence out a racing `up`, then hands the claim to the supervisor it spawned."""
    pid_path(state_dir).write_text(
        json.dumps({"pid": pid, "started": _proc_started(pid)}), encoding="utf-8")


def release(state_dir) -> None:
    """Drop the claim; missing is fine (a takeover already removed it). Only
    unlinks while the file still names this process - a hung supervisor
    waking after a reclaim must not delete its successor's pid file."""
    path = pid_path(state_dir)
    try:
        owner, _started = state._read_lock(path)
    except OSError:
        return
    if owner != os.getpid():
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def write_heartbeat(state_dir, pid: int, *, now: datetime | None = None,
                    tick: int | None = None, last_event=None) -> dict:
    """Rewrite <state_dir>/shell-heartbeat.json atomically (tmp + os.replace):
    the supervisor's proof it is ticking. Carries the spec's four fields - pid,
    monotonic tick count, last event id (the wake seq while events.jsonl is
    still future work), UTC stamp."""
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    data = {"pid": pid, "at": stamp}
    if tick is not None:
        data["tick"] = tick
    if last_event is not None:
        data["last_event"] = last_event
    path = heartbeat_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".shell-hb-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data))
    os.replace(tmp, path)
    return data


def doctor_checks(state_dir, *, pid_alive=None, now=None,
                  stale_after_s: float = STALE_AFTER_S) -> list[tuple[bool, str]]:
    """`agentflow doctor`'s shell row: silent-ok when no supervisor was ever
    started (the one-minute pulse task is the backstop), a finding only when a
    recorded supervisor's heartbeat went stale or its pid is gone."""
    lv = read(state_dir, pid_alive=pid_alive, now=now, stale_after_s=stale_after_s)
    if lv.pid is None:
        return [(True, "shell: not running (pulse task is the backstop)")]
    age = "never" if lv.heartbeat_age_s is None else f"{int(lv.heartbeat_age_s)}s ago"
    if lv.alive and not lv.stale:
        return [(True, f"shell: supervisor alive (pid {lv.pid}), heartbeat {age}")]
    if lv.stale:
        return [(False, f"shell: supervisor (pid {lv.pid}) heartbeat stale "
                        f"({age}) - `agentflow up` reclaims it")]
    if lv.alive:
        return [(True, f"shell: supervisor alive (pid {lv.pid}), heartbeat {age}")]
    return [(False, f"shell: supervisor pid {lv.pid} is gone - `agentflow up` "
                    "reclaims the pid file")]
