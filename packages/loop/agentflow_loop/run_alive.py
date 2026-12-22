"""The one place a run record's liveness is judged.

Windows recycles pids, so a bare pid number cannot prove "the run this record
describes is still up" - the 2026-10-10 sweep found fourteen dead runs whose
recorded pids now belong to unrelated live processes (the ghost-5252 class).
The disambiguator is the process start time `record_run` stamps: a live pid
whose creation time matches the record is the run, and a record that cannot
say when its process started cannot prove the pid is still its own - it reads
dead, never "alive on the pid alone". The process probe itself is injected
(`pid_check`, runner.pid_alive's `(pid, proc_started)` shape) so the policy
and the syscall stay separate.
"""

from __future__ import annotations

import math


def _started_at(value) -> float | None:
    """The record's `proc_started` as a finite float, or None when unusable.
    Numeric strings parse; booleans, NaN and infinities do not count."""
    if isinstance(value, bool):
        return None
    try:
        started = float(value)
    except (TypeError, ValueError):
        return None
    return started if math.isfinite(started) else None


def run_alive(record, *, pid_check=None) -> bool:
    """True when the run `record` describes provably still holds its pid.

    False for a missing or non-dict record, a missing, non-integer or
    non-positive pid, and - the point of the seam - any record without a
    usable `proc_started`: an unverifiable pid is not evidence of life. For a
    well-formed record the answer is `pid_check(pid, proc_started)`; a checker
    that raises reads dead rather than risk a false-alive.
    """
    if not isinstance(record, dict):
        return False
    pid = record.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    proc_started = _started_at(record.get("proc_started"))
    if proc_started is None:
        return False
    if pid_check is None:
        from directive_queue_mcp import runner
        pid_check = runner.pid_alive
    try:
        return bool(pid_check(pid, proc_started))
    except Exception:                                                # noqa: BLE001
        return False
