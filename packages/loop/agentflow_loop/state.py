"""Heartbeat state: what's been handled, today's wake count, quiet hours, and the tick lock."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class State:
    handled: set[str] = field(default_factory=set)
    day: str = ""
    wakes: int = 0
    cap_notified: bool = False
    cpu: dict = field(default_factory=dict)   # the resource gate's sustained-CPU sample
    # Smart queue pacing: the wake-minute token bucket and the AIMD rate controller.
    wake_bucket: float = 0.0        # minutes currently available for wakes
    bucket_at: str = ""             # iso timestamp of the last refill
    rate_factor: float = 1.0        # AIMD multiplier on the refill rate, [0.25, 1.0]
    fail_streak: int = 0            # consecutive failed spawned runs
    cooldown_until: str = ""        # circuit-breaker: no new wakes before this iso time
    pace_notified: bool = False     # the "pacing" message went out for this depletion
    limit_mark: dict = field(default_factory=dict)   # agent -> signature of the limit already reacted to
    observed_capacity: dict = field(default_factory=dict)  # a real devin limit's measured day capacity
    observed_capacity_claude: dict = field(default_factory=dict)  # a real claude limit's: wake-ledger minutes at the hit
    flow_budget: dict = field(default_factory=dict)        # queue-row slice measurements/deferrals (flow_slices)


def _num(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def load(path: Path) -> State:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return State(
            handled=set(raw.get("handled", [])),
            day=raw.get("day", ""),
            wakes=int(raw.get("wakes", 0)),
            cap_notified=bool(raw.get("cap_notified", False)),
            cpu=raw.get("cpu") if isinstance(raw.get("cpu"), dict) else {},
            wake_bucket=_num(raw.get("wake_bucket"), 0.0),
            bucket_at=str(raw.get("bucket_at") or ""),
            rate_factor=_num(raw.get("rate_factor"), 1.0),
            fail_streak=int(raw.get("fail_streak") or 0),
            cooldown_until=str(raw.get("cooldown_until") or ""),
            pace_notified=bool(raw.get("pace_notified", False)),
            limit_mark=raw.get("limit_mark") if isinstance(raw.get("limit_mark"), dict) else {},
            observed_capacity=(raw.get("observed_capacity")
                               if isinstance(raw.get("observed_capacity"), dict) else {}),
            observed_capacity_claude=(raw.get("observed_capacity_claude")
                                      if isinstance(raw.get("observed_capacity_claude"), dict)
                                      else {}),
            flow_budget=(raw.get("flow_budget")
                         if isinstance(raw.get("flow_budget"), dict) else {}),
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError):
        return State()


def save(state: State, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "handled": sorted(state.handled),
        "day": state.day,
        "wakes": state.wakes,
        "cap_notified": state.cap_notified,
        "cpu": state.cpu,
        "wake_bucket": state.wake_bucket,
        "bucket_at": state.bucket_at,
        "rate_factor": state.rate_factor,
        "fail_streak": state.fail_streak,
        "cooldown_until": state.cooldown_until,
        "pace_notified": state.pace_notified,
        "limit_mark": state.limit_mark,
        "observed_capacity": state.observed_capacity,
        "observed_capacity_claude": state.observed_capacity_claude,
        "flow_budget": state.flow_budget,
    }
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
    os.replace(tmp, path)


def roll_day(state: State, now: datetime) -> None:
    today = now.strftime("%Y-%m-%d")
    if state.day != today:
        state.day, state.wakes, state.cap_notified = today, 0, False
        # A new day starts at full AIMD speed with a closed breaker. The bucket
        # itself and the observed_capacity records carry over: bursts are allowed
        # at 00:01, and a measured capacity decays on its own week-long clock.
        state.rate_factor, state.fail_streak = 1.0, 0
        state.cooldown_until, state.pace_notified = "", False


def notify_ok(now: datetime) -> bool:
    """Messages to Robert only between 07:00 and 22:00 local time."""
    return 7 <= now.hour < 22


def _self_started() -> float | None:
    """This process's start epoch, for the lock's pid-plus-start-time identity."""
    try:
        from directive_queue_mcp.runner import _proc_started
        return _proc_started(os.getpid())
    except Exception:                                       # noqa: BLE001
        return None


def _read_lock(path: Path) -> tuple[int | None, float | None]:
    """(pid, holder_start_epoch) the lock records. The pre-2026-09 format is a bare
    pid (no start time); unreadable content is (None, None)."""
    raw = path.read_text(encoding="utf-8").strip()          # OSError propagates
    if not raw:
        return None, None
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict):
        try:
            pid = int(data.get("pid"))
        except (TypeError, ValueError):
            pid = None
        try:
            started = float(data.get("started"))
        except (TypeError, ValueError):
            started = None
        return pid, started
    try:
        return int(raw), None
    except ValueError:
        return None, None


def _pid_alive(pid: int, started: float | None, check=None) -> bool:
    """Is the lock's holder still the same process? pid alive AND - when the lock
    recorded the holder's start time - still running since then (a recycled pid
    is a different process). The same pid+start check runs/watch use.

    Never os.kill(pid, 0) here: on Windows signal 0 is CTRL_C_EVENT, sent to a
    process group, and os.kill with other values calls TerminateProcess. On
    2026-09-21 this check let a second tick run beside a live one (two ticks
    raced on one inbox trigger) once the pulse started testing the lock every
    few minutes. The queue's pid_alive asks Windows read-only
    (OpenProcess + GetExitCodeProcess + start-time compare).
    """
    if check is None:
        try:
            from directive_queue_mcp.runner import pid_alive as check
        except Exception:                                   # noqa: BLE001
            return True       # cannot ask: treat as alive rather than steal a live lock
    try:
        if started is None:
            return bool(check(pid))
        return bool(check(pid, started))
    except TypeError:
        try:
            return bool(check(pid))  # a one-argument seam cannot verify start times
        except Exception:                                   # noqa: BLE001
            return False
    except Exception:                                       # noqa: BLE001
        return False


def _holder_fresh(path: Path, stale_after_s: float, check, clock) -> bool:
    """True while the recorded holder still owns the lock: its pid is alive and
    unmatched-recycled, and the lock file itself is younger than stale_after_s
    (a live holder held this long is the hung tick the pulse must not wait on)."""
    pid, started = _read_lock(path)
    mtime_old = clock() - path.stat().st_mtime >= stale_after_s
    if pid is None:
        return not mtime_old     # unreadable content: the file's age is all we have
    if not _pid_alive(pid, started, check):
        return False             # gone, or the pid was recycled under it
    return not mtime_old


def acquire_lock(path: Path, stale_after_s: int = 45 * 60, *, pid_alive=None,
                 clock=time.time) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if _holder_fresh(path, stale_after_s, pid_alive, clock):
                    return False
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        os.write(fd, json.dumps({"pid": os.getpid(),
                                 "started": _self_started()}).encode())
        os.close(fd)
        return True
    return False


def take_stale_lock(path: Path, stale_after_s: float, *, pid_alive=None,
                    clock=time.time) -> str | None:
    """Drop the lock when its holder can no longer own it; return the takeover
    reason for the caller's log, or None. A fresh lock keeps its owner - taking
    a live holder's lock is the failure this exists to prevent."""
    try:
        pid, started = _read_lock(path)
        mtime_age = clock() - path.stat().st_mtime
    except OSError:
        return None
    if pid is None:
        if mtime_age < stale_after_s:
            return None
        reason = f"unreadable lock {int(mtime_age)}s old"
    elif not _pid_alive(pid, started, pid_alive):
        reason = f"holder pid {pid} is gone or was recycled"
    elif mtime_age >= stale_after_s:
        reason = f"holder pid {pid} has held the lock {int(mtime_age)}s"
    else:
        return None
    try:
        path.unlink()
    except OSError:
        return None
    return reason


def release_lock(path: Path) -> None:
    path.unlink(missing_ok=True)
