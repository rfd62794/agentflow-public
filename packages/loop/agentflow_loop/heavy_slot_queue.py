"""First-come order for heavy_test_slot waiters (a ticket file per waiter).

Without an order, waiters polling a freed slot every few seconds let a stream
of gate runs starve the verify lane. A waiter drops one ticket file in the
state dir - `agentflow-heavy-test.wait.<ns>.<pid>.<id>.json` holding its pid,
its process start time and its verb - and only the OLDEST LIVE ticket may take
a freed slot. A ticket whose process is dead (or whose pid was reused, by the
recorded start time) is skipped and deleted when seen, so a crashed waiter can
never hold the line; the slot lock itself stays the OS file lock. Everything
here is advisory and fail-open: an unreadable ticket dir means no queue.
"""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from pathlib import Path

PREFIX = "agentflow-heavy-test.wait."
UNREADABLE_GRACE_S = 30.0       # a ticket that will not parse is skipped, and only
                                # deleted once it has been unreadable this long
DEFAULT_MAX_AGE_S = 3 * 3600.0  # a ticket older than this is dropped, live pid or not


def proc_started_now() -> float | None:
    """This process's start time (epoch), or None when unreadable."""
    try:
        from directive_queue_mcp import runner
        return runner._proc_started(os.getpid())
    except Exception:                                            # noqa: BLE001
        return None


def alive(pid: int, started=None, pid_alive=None, started_reader=None) -> bool:
    """True when `pid` is a live process - and, when `started` was recorded, the
    SAME process (a reused pid is not). `pid_alive` is a one-argument seam;
    `started_reader(pid)` is the seam for the live process's start time (epoch, or
    None when unreadable - which, with a recorded start, reads as not the same
    process, as runner.pid_alive does). Otherwise unprovable reads as alive."""
    try:
        if started_reader is not None and pid_alive is None:
            if started is None:
                return True
            live = started_reader(pid)
            return live is not None and abs(float(live) - float(started)) <= 5
        if pid_alive is not None:
            return bool(pid_alive(pid))
        from directive_queue_mcp import runner
        return bool(runner.pid_alive(
            pid, float(started) if started is not None else None))
    except Exception:                                            # noqa: BLE001
        return True


def enqueue(state_dir, verb: str) -> Path | None:
    """Take a ticket (written atomically: temp file, then replace); None when it
    cannot be written (fail-open: no queue)."""
    path = Path(state_dir) / (f"{PREFIX}{time.time_ns():020d}."
                              f"{os.getpid()}.{uuid.uuid4().hex[:6]}.json")
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps({"pid": os.getpid(), "verb": verb,
                                   "proc_started": proc_started_now()}),
                       encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError:
        leave(tmp)
        return None


def _enqueued_s(path: Path) -> float | None:
    """When the ticket was taken (epoch seconds, from its name), or None."""
    try:
        return int(path.name[len(PREFIX):].split(".", 1)[0]) / 1e9
    except ValueError:
        return None


def live_tickets(state_dir, pid_alive=None,
                 max_age_s: float = DEFAULT_MAX_AGE_S) -> list[Path]:
    """Tickets of live waiters, oldest first. A dead or pid-reused waiter's
    ticket is deleted, and so is one older than `max_age_s` (a wedged waiter
    must not block the line forever; a ticket with no recorded start time only
    gets the pid check plus this age ceiling). A ticket that merely fails to
    read or parse is skipped this round and deleted only once it has stayed
    unreadable for UNREADABLE_GRACE_S."""
    out, now = [], time.time()
    try:
        names = sorted(Path(state_dir).glob(PREFIX + "*.json"))
    except OSError:
        return out
    for path in names:
        born = _enqueued_s(path)
        if born is not None and math.isfinite(max_age_s) and now - born > max_age_s:
            leave(path)
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pid = int(data["pid"])
        except (OSError, ValueError, TypeError, KeyError):
            try:
                if now - path.stat().st_mtime > UNREADABLE_GRACE_S:
                    leave(path)
            except OSError:
                pass
            continue
        if alive(pid, data.get("proc_started"), pid_alive):
            out.append(path)
        else:
            leave(path)
    return out


def my_turn(state_dir, ticket: Path | None, pid_alive=None,
            max_age_s: float = DEFAULT_MAX_AGE_S) -> bool:
    """True when no live waiter is ahead of `ticket` (or there is no ticket and
    nobody is waiting)."""
    line = live_tickets(state_dir, pid_alive, max_age_s)
    if ticket is None:
        return not line
    return not line or line[0] == ticket or ticket not in line


def leave(ticket: Path | None) -> None:
    if ticket is not None:
        try:
            ticket.unlink()
        except OSError:
            pass
