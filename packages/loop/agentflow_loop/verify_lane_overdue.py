"""The verify lane's overdue-marker watchdog: kill suite runs that are still
alive past their marker's deadline.

The suite's own timeout kill can fail to surface (2026-10-23 -
communicate(timeout) starved by grandchildren holding the pipes on Windows),
and then the marker stands past at + limit_s + grace with the pid STILL
LIVE, so it is never stale. sweep_overdue is the outside watchdog for that
gap: each lane pass scans every marker and kills the whole tree of one whose
deadline passed while its pid is still the recorded process - the same
(pid, proc_started) pair the `died` conversion checks, so a live-but-reused
pid is never touched and a marker without a usable start time is never
killed on a guess. The marker itself stays: the pass's own conversion writes
`died` once the pid is gone.

Split out of verify_lane_started.py to keep that module under the
architecture size ratchet (docs/architecture/violations-baseline.txt's
600-line guard) - a pure move, no behaviour change. verify_lane_started
re-imports every name so verify_lane_started.sweep_overdue/_kill_overdue/
_kill_tree keep working for callers and monkeypatching tests; this module
reads verify_lane_started's own names through the module object so a patch
there lands exactly where it always did (the verify_lane_cli.py convention).
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from agentflow_loop.verify_reports import DIR_NAME


def _kill_tree(pid: int) -> None:
    """The whole tree under `pid`, the same pair procs._kill_tree runs on
    its Popen: taskkill /T /F on Windows; on POSIX the process's own group
    (procs.run_killing_tree launches the suite start_new_session, so the
    group is the tree)."""
    if os.name == "nt":
        import subprocess
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        import signal
        try:
            os.killpg(os.getpgid(pid),
                      getattr(signal, "SIGKILL", signal.SIGTERM))
        except (ProcessLookupError, OSError):
            pass


def _kill_overdue(path: Path, now_ts: float, grace_s: float,
                  kill, alive, log) -> int:
    """One marker's verdict: 1 when its live, verified run's tree was
    killed, else 0 - a one-line reason for every skip, never an exception."""
    from agentflow_loop import verify_lane_started as _started
    data = _started._read(path)
    if data is None:
        _started._say(log, f"overdue-sweep: {path.name} skipped - unreadable marker")
        return 0
    try:
        overdue = now_ts - float(data["at"]) \
            > float(data.get("limit_s") or 0) + grace_s
        pid = int(data.get("pid") or 0)
    except (KeyError, TypeError, ValueError):
        _started._say(log, f"overdue-sweep: {path.name} skipped - malformed marker")
        return 0
    if not overdue or pid <= 0:
        return 0                            # inside its deadline, or no pid
    if pid == os.getpid():
        _started._say(log, f"overdue-sweep: {path.name} pid {pid} skipped - it is this "
                      "process, so the run it names is not in flight")
        return 0                            # a leftover marker, never a suicide
    raw_started = data.get("proc_started")
    try:
        proc_started = float(raw_started)
        if isinstance(raw_started, bool) or proc_started != proc_started:
            raise ValueError("not a start time")
    except (TypeError, ValueError):
        _started._say(log, f"overdue-sweep: {path.name} pid {pid} skipped - no usable "
                      "proc_started (cannot prove it is still the run's process)")
        return 0
    try:
        live = bool(alive(pid))
    except Exception as exc:                                # noqa: BLE001
        _started._say(log, f"overdue-sweep: {path.name} pid {pid} skipped - liveness "
                      f"unreadable ({type(exc).__name__})")
        return 0                            # doubt: never kill what we cannot see
    if not live:
        return 0                            # dead - the marker's own staleness
                                            # path writes `died` this same pass
    try:
        ours = bool(alive(pid, proc_started))
    except TypeError:
        ours = False                        # a pid-only seam cannot prove identity
    except Exception:                                       # noqa: BLE001
        ours = False                        # cannot prove it is the run's - never kill
    if not ours:
        _started._say(log, f"overdue-sweep: {path.name} pid {pid} skipped - live but "
                      "proc_started no longer matches (a reused pid is never killed)")
        return 0
    try:
        kill(pid)
    except Exception as exc:                                # noqa: BLE001
        _started._say(log, f"overdue-sweep: {path.name} pid {pid} kill failed "
                      f"({type(exc).__name__}); marker stands, retry next pass")
        return 0
    _started._say(log, f"overdue-sweep: {path.name} pid {pid} past limit + grace - "
                  "process tree killed")
    return 1


def sweep_overdue(state_dir, seams=None, settings=None, *, now=None,
                  grace_s=None, kill=None, alive=None, log=None) -> int:
    """Kill every suite run still alive past its marker's deadline - the
    watchdog for a timeout kill that never surfaces inside the runner
    (2026-10-23: communicate(timeout) starved by grandchildren holding the
    pipes, so a wedged run overran limit_s by an hour with its pid live and
    conversion never engaged). Every *.started.json under
    <state_dir>/verify/ is scanned; a marker past at + limit_s + grace whose
    pid is still the recorded process (pid_alive's own start-time check - a
    live but reused pid is never touched) has its whole tree killed, and the
    marker stands for the pass's normal `died` conversion.

    Returns the count of trees killed; unreadable or malformed markers,
    unproven pids and failed kills are logged one line each and skipped -
    never raised. `now` may be a datetime (the lane's `now` seam), an epoch
    number or None for wall time; `kill`/`alive`/`log` are the test seams
    (the lane's kill_tree/pid_alive seam fields when `seams` is passed, else
    _kill_tree/runner.pid_alive and silence). `grace_s` defaults to
    verify_lane_started.STARTED_GRACE_S (read through the module so a patch
    lands where it always did).
    """
    from agentflow_loop import verify_lane_started as _started
    if state_dir is None:
        return 0
    if seams is not None:
        try:
            if log is None:
                from agentflow_loop.verify_lane import _lane_log

                def log(line):
                    _lane_log(seams, settings, line)
            if now is None:
                clock = getattr(seams, "now", None)
                now = clock() if callable(clock) else clock
            if alive is None:
                alive = getattr(seams, "pid_alive", None)
            if kill is None:
                kill = getattr(seams, "kill_tree", None)
        except Exception:                                       # noqa: BLE001
            pass                            # seam fields are best effort; the
                                            # defaults below stay fail-closed
    try:
        stamp = now.timestamp() if hasattr(now, "timestamp") else now
        now_ts = time.time() if stamp is None else float(stamp)
    except (TypeError, ValueError, OverflowError):
        now_ts = time.time()                # a bad clock must not stop the watchdog
    try:
        grace = float(grace_s)
    except (TypeError, ValueError):
        grace = float(_started.STARTED_GRACE_S)
    kill_fn = kill if kill is not None else _kill_tree
    try:
        alive_fn = alive if alive is not None else _started._pid_alive()
    except Exception:                                       # noqa: BLE001
        return 0                            # no liveness oracle: nothing is provable
    try:
        markers = sorted(Path(state_dir).joinpath(DIR_NAME)
                         .rglob(f"*{_started.STARTED_SUFFIX}"))
    except OSError:
        return 0
    swept = 0
    for marker in markers:
        try:
            swept += _kill_overdue(marker, now_ts, grace, kill_fn, alive_fn, log)
        except Exception as exc:                            # noqa: BLE001
            _started._say(log, f"overdue-sweep: {marker.name} skipped "
                          f"({type(exc).__name__})")
    return swept
