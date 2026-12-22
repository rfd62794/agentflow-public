"""What happened to a run. Pure: facts in, verdict out.

Order matters. A reported directive is finished whatever else the history
holds, so status is checked first. After that a refusal is the most actionable
fact there is — it names the exact command to fix — so it comes before
liveness. Liveness is measured by session activity, not by whether the process
exists: a wedged process and a working one are indistinguishable to a PID
check, which is why PID-watching missed every failure on 2026-09-19.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from devin_cli_mcp import config, registry, runs

REPORTED_STATUSES = ("Review", "Blocked", "Done", "Superseded")


@dataclass(frozen=True)
class Verdict:
    state: str
    reason: str
    refused_command: str | None = None


def _is_transient_transport_drop(log_diagnosis: str | None) -> bool:
    """Is this the SSE permission-stream-drop diagnosis (runner.diagnose_log's
    marker for "sse stream error"), rather than a real permission refusal?

    A dropped backend transport makes decision=None for every permission check,
    which reads exactly like a wall of rejected tool calls - but there is no rule
    to fix and no point spending the resume cap arguing with one; the run just
    needs to be killed and relaunched once the stream is back."""
    return bool(log_diagnosis) and "permission stream dropped" in log_diagnosis.lower()


def classify(
    record: runs.RunRecord,
    session: registry.Session | None,
    refusals: list[registry.ToolFailure],
    process_alive: bool,
    directive_status: str,
    now: datetime,
    in_git: str | None = None,
    log_diagnosis: str | None = None,
    cpu_load_pct: float | None = None,
) -> Verdict:
    """`refusals` is only the refusals not yet acted on; the caller slices the
    session's full history by the run record's `refusals_seen`. `in_git` names a git
    process in the run's tree (process.git_descendant): a run waiting on a git hook gets
    config.HOOK_MINUTES instead of STALL_MINUTES before it is called stalled.
    `log_diagnosis` is the run's own dispatch log read through
    directive_queue_mcp.runner.diagnose_log (watch.tick's _log_diagnosis) - the cheap
    way to see the raw log without this package owning its parsing.
    `cpu_load_pct` is a sustained CPU load reading (0-100); when >= config.LOAD_BUSY_PCT,
    the stall threshold becomes STALL_MINUTES * config.LOAD_STALL_FACTOR."""
    if directive_status in REPORTED_STATUSES:
        return Verdict(state="reported", reason=f"agent reported {directive_status}")

    if refusals:
        last = refusals[-1]
        # describe() rather than .command: a refused `write` carries a file_path and
        # no command, and recovery's nudge is useless if this is None. Better a
        # description of the refused action than nothing to quote back.
        described = last.describe()
        if _is_transient_transport_drop(log_diagnosis):
            # Not a real refusal to argue with - classify like a stall so tick()
            # kills the tree and resumes through recover's existing path (same cap)
            # instead of trusting a live process to somehow un-refuse itself.
            return Verdict(
                state="stalled",
                reason=f"{log_diagnosis} (last refusal: {described})",
                refused_command=described,
            )
        return Verdict(
            state="refused",
            reason=f"a tool call was rejected: {described}",
            refused_command=described,
        )

    if not process_alive:
        return Verdict(
            state="exited_unreported",
            reason=f"process gone while the directive still reads {directive_status}",
        )

    if session is not None:
        idle = now - datetime.fromtimestamp(session.last_activity)
        base_stall_threshold = timedelta(minutes=config.STALL_MINUTES)
        # Under high sustained load, scale the stall window to avoid false positives
        # when a run is starved rather than hung.
        if cpu_load_pct is not None and cpu_load_pct >= config.LOAD_BUSY_PCT:
            high_load_threshold = timedelta(minutes=config.STALL_MINUTES * config.LOAD_STALL_FACTOR)
            stall_threshold = max(base_stall_threshold, high_load_threshold)
        else:
            stall_threshold = base_stall_threshold

        if idle > stall_threshold:
            minutes = int(idle.total_seconds() // 60)
            if in_git and idle <= timedelta(minutes=config.HOOK_MINUTES):
                return Verdict(
                    state="running",
                    reason=f"waiting on {in_git} for {minutes} minutes (a git hook?); "
                           f"stalled only after {config.HOOK_MINUTES}",
                )
            return Verdict(
                state="stalled",
                reason=f"no activity for {minutes} minutes while alive"
                       + (f" (still inside {in_git})" if in_git else ""),
            )
        elif idle > base_stall_threshold and cpu_load_pct is not None and cpu_load_pct >= config.LOAD_BUSY_PCT:
            # Idle is between STALL_MINUTES and the high-load threshold: report as running under load.
            minutes = int(idle.total_seconds() // 60)
            scaled_threshold = int(config.STALL_MINUTES * config.LOAD_STALL_FACTOR)
            return Verdict(
                state="running",
                reason=f"slow under load (cpu {cpu_load_pct:.0f}%): idle {minutes} minutes; "
                       f"stalled only after {scaled_threshold}",
            )

    return Verdict(state="running", reason="making progress")
