"""The supervisor: one detached process per run, polling until the run is done.

This is what moves supervision off an interactive Claude session. It must survive
that session ending, so it holds no reference to it and keeps all its state in run
records.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from devin_cli_mcp import config, detect, launch, process, recover, registry, runs, verify

LAST_MESSAGE_CHARS = 500


def _log_diagnosis(log_path: str | None) -> str | None:
    """directive_queue_mcp.runner.diagnose_log's verdict on this run's own dispatch
    log, read through an optional cross-package import — the queue package may not
    be installed, and a missing/unreadable log is not an error, just "nothing known".
    Same lazy-import pattern as recover._resume_config's queue_runner fallback."""
    if not log_path:
        return None
    try:
        from directive_queue_mcp import runner as queue_runner
    except ImportError:
        return None
    try:
        return queue_runner.diagnose_log(Path(log_path))
    except Exception:                                                    # noqa: BLE001
        return None


def _sleep(seconds: float) -> None:
    """The reap grace wait, in its own function so tests can replace it without
    faking time.sleep for the whole module."""
    time.sleep(seconds)


def _salvage_wip_at_reap(record: "runs.RunRecord") -> str:
    """Commit uncommitted changes before reaping: 'committed', 'clean',
    'no-worktree', 'failed', or 'pushed'. Uses plain git calls, excluding
    'nul' and '.devin-scratch/' to match Dispatch_Hygiene patterns."""
    worktree = Path(record.worktree)
    if not worktree.is_dir():
        return "no-worktree"

    # Check if there are uncommitted changes
    result = launch.run_blocking(
        ["git", "status", "--porcelain"], worktree, timeout=60
    )
    if result.exit_code != 0 or not result.stdout.strip():
        return "clean"

    # Stage changes, excluding nul and .devin-scratch
    directive_name = getattr(record, "directive", None) or "unknown"
    result = launch.run_blocking(
        ["git", "add", "-A", "--", ".", ":!nul", ":!.devin-scratch/"],
        worktree, timeout=60
    )
    if result.exit_code != 0:
        return "failed"

    # Commit the WIP
    message = f"WIP (salvaged at reap, suite not run): {directive_name}"
    result = launch.run_blocking(
        ["git", "commit", "-m", message], worktree, timeout=60
    )
    if result.exit_code != 0:
        return "failed"

    # Try to push if the remote already has the branch
    branch = getattr(record, "branch", None)
    if branch:
        result = launch.run_blocking(
            ["git", "push", "origin", f"{branch}:{branch}"], worktree, timeout=60
        )
        if result.exit_code == 0:
            return "pushed"

    return "committed"


def _reap_after_report(record: "runs.RunRecord") -> None:
    """A directive that reported is finished from the queue's point of view, but
    its process may still be running - unwatched, still holding the worktree
    (Small_Fixes_5 hung 20+ minutes after reporting). Keep supervising the session's
    last_activity at short intervals; reap only once there has been no activity
    for REPORT_GRACE_SECONDS, or when REPORT_MAX_SECONDS is exceeded, whichever
    comes first. Salvage uncommitted work before any kill."""
    if not record.pid or not process.pid_alive(record.pid, record.proc_started):
        return

    session = registry.session(record.session_id)
    if session is None:
        # No session data - fall back to old grace-window behavior
        _sleep(config.REPORT_GRACE_SECONDS)
        if process.pid_alive(record.pid, record.proc_started):
            process.kill_tree(record.pid)
            note = "killed after report (grace exceeded)"
            record.note = f"{record.note}; {note}" if record.note else note
        return

    # Poll for idle state up to REPORT_MAX_SECONDS
    start_time = time.time()
    last_activity_time = session.last_activity
    idle_since = None  # time.time() when idle started, or None if still active

    while time.time() - start_time < config.REPORT_MAX_SECONDS:
        # Check if the process is still alive
        if not process.pid_alive(record.pid, record.proc_started):
            note = "process exited during grace period"
            record.note = f"{record.note}; {note}" if record.note else note
            return

        # Refresh session data to check activity
        session = registry.session(record.session_id)
        if session is None:
            break

        current_activity_time = session.last_activity

        # Check if activity has changed
        if current_activity_time > last_activity_time:
            # Activity detected - reset the idle timer
            last_activity_time = current_activity_time
            idle_since = None
            note = "reported but still working"
            record.note = f"{record.note}; {note}" if record.note else note
        elif idle_since is None:
            # Start tracking idle time
            idle_since = time.time()

        # Check if we've been idle long enough
        if idle_since is not None and (time.time() - idle_since) >= config.REPORT_GRACE_SECONDS:
            note = "killed after report (session idle)"
            record.note = f"{record.note}; {note}" if record.note else note
            # Salvage before killing
            save = _salvage_wip_at_reap(record)
            if save not in ("clean", "no-worktree"):
                record.note += f"; salvage {save}"
            if process.pid_alive(record.pid, record.proc_started):
                process.kill_tree(record.pid)
                record.note += "; killed"
            return

        # Sleep before the next check
        _sleep(config.POLL_SECONDS)

    # Reached REPORT_MAX_SECONDS without becoming idle
    elapsed = time.time() - start_time
    note = f"reached max wait ({int(elapsed)}s); salvaging and killing"
    record.note = f"{record.note}; {note}" if record.note else note
    # Salvage before killing
    save = _salvage_wip_at_reap(record)
    if save not in ("clean", "no-worktree"):
        record.note += f"; salvage {save}"
    if process.pid_alive(record.pid, record.proc_started):
        process.kill_tree(record.pid)
        record.note += "; killed"


class AlreadySupervised(Exception):
    """Another supervisor already holds this session."""


class SessionLock:
    """One supervisor per session. A stale lock (older than 15 minutes) is reclaimed."""

    STALE_SECONDS = 900

    def __init__(self, session_id: str) -> None:
        self.path = Path(config.STATE_DIR) / "locks" / f"{session_id}.lock"

    def __enter__(self) -> "SessionLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            age = time.time() - self.path.stat().st_mtime
            if age < self.STALE_SECONDS:
                raise AlreadySupervised(f"{self.path} held {int(age)}s ago")
            self.path.unlink(missing_ok=True)
        self.path.write_text(str(os.getpid()), encoding="utf-8")
        return self

    def __exit__(self, *exc) -> None:
        self.path.unlink(missing_ok=True)


def _uncommitted(worktree: Path) -> list[str]:
    """File paths `git status --porcelain` reports, or [] if git cannot say."""
    result = launch.run_blocking(["git", "status", "--porcelain"], worktree, timeout=60)
    if result.exit_code != 0:
        return []
    paths = []
    for line in result.stdout.splitlines():
        if len(line) < 4:
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        paths.append(path.strip().strip('"'))
    return paths


def _read_sustained_cpu_pct() -> float | None:
    """Read the sustained CPU load percentage from the state file if available.
    The loop side writes this under state.json's "cpu" key with fields {"pct", "at", "over_since"}.
    The path is provided via DH_CPU_STATE_FILE environment variable; without it, returns None.
    Returns None if the file does not exist, is unreadable, or contains no valid sample."""
    if not config.CPU_STATE_FILE:
        return None
    try:
        state_file = Path(config.CPU_STATE_FILE)
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        sample = raw.get("cpu")
        if isinstance(sample, dict):
            pct = sample.get("pct")
            if isinstance(pct, (int, float)):
                return float(pct)
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return None


def tick(
    record: runs.RunRecord,
    directive_status: str,
    now: datetime,
    directive_path: Path | None = None,
) -> runs.RunRecord:
    """One supervision pass. Returns the updated, saved record."""
    # Devin writes its session row after launch returns, so a run whose record
    # is still keyed by its slug has not bound yet. Rebind to the newest
    # session that postdates the launch; until one appears the record stays
    # under the slug and the next tick tries again.
    if record.slug and record.session_id == record.slug:
        fresh = [
            s for s in registry.sessions_for(Path(record.worktree))
            if s.id not in record.pre_launch_sessions
        ]
        if fresh:
            old_id = record.session_id
            record.session_id = fresh[0].id
            runs.rename(old_id, record)

    session = registry.session(record.session_id)
    all_refusals = registry.refusals(record.session_id)
    new_refusals = all_refusals[record.refusals_seen:]
    alive = process.pid_alive(record.pid, record.proc_started)
    # Only a live run past the stall window pays for a process-table read.
    in_git = None
    if alive and session is not None and (
            now - datetime.fromtimestamp(session.last_activity)).total_seconds() \
            > config.STALL_MINUTES * 60:
        in_git = process.git_descendant(record.pid)

    # Under sustained CPU load, a starved run is not stalled. Read the sustained sample
    # from state.json if available (written by the loop's resource gate).
    cpu_load_pct = _read_sustained_cpu_pct()

    verdict = detect.classify(
        record, session, new_refusals, alive, directive_status, now, in_git=in_git,
        log_diagnosis=_log_diagnosis(record.log),
        cpu_load_pct=cpu_load_pct,
    )

    if session is not None:
        record.turns = registry.turn_count(record.session_id)
        record.last_activity = datetime.fromtimestamp(session.last_activity).isoformat(
            timespec="seconds"
        )
        record.cost = {"credits": session.credits, "acu": session.acu}
        record.model = session.model or record.model

    last = registry.last_assistant_message(record.session_id)
    if last:
        record.last_message = last[:LAST_MESSAGE_CHARS]

    # A dead run holding uncommitted work is not merely "exited_unreported" —
    # the files exist on disk and the record must name them. Committing them is
    # a human's judgement; making them visible is the harness's job.
    if verdict.state == "exited_unreported":
        dirty = _uncommitted(Path(record.worktree))
        if dirty:
            record.uncommitted = dirty
            verdict = detect.Verdict(
                state="work_uncommitted",
                reason=f"{verdict.reason}; the worktree holds uncommitted files",
                refused_command=verdict.refused_command,
            )

    record.state = verdict.state
    record.note = verdict.reason
    if verdict.refused_command:
        record.refused_command = verdict.refused_command

    if verdict.state == "refused" and alive:
        # A headless refusal ends the run, so a refusal surfacing while the
        # process still lives belongs to an earlier leg. The command is already
        # in the note; resuming would start a second process beside a working
        # one. Mark it seen and keep watching.
        record.state = "running"
        record.refusals_seen = len(all_refusals)
    elif verdict.state in (
        "refused", "stalled", "exited_unreported", "work_uncommitted"
    ):
        if verdict.state == "stalled" and alive:
            # A resume starts a new process on the same session; the stalled one must end
            # first, or two agents share one worktree and the old one's half-done git
            # command keeps running under a record that no longer names it.
            process.kill_tree(record.pid or 0)
        outcome = recover.attempt(record)
        # new_refusals is what drove this verdict whether it landed as "refused" or
        # as the SSE-transport reclassification to "stalled" below - either way the
        # history behind it must not be re-acted on next tick.
        if verdict.state == "refused" or new_refusals:
            record.refusals_seen = len(all_refusals)
        if not outcome.resumed:
            record.note = f"{verdict.reason}; {outcome.reason}"
            record.state = verdict.state

    if record.state == "reported":
        return _verify(record, directive_path)

    runs.save(record)
    return record


def _verify(
    record: runs.RunRecord, directive_path: Path | None
) -> runs.RunRecord:
    result = verify.verify_directive(directive_path, Path(record.worktree))
    if result is None:
        record.state = "reported"
        record.verification = None
        record.note = "reported; no check marker in the directive"
    else:
        record.verification = {
            "command": result.command,
            "exit_code": result.exit_code,
            "output_tail": result.output_tail,
            "timed_out": result.timed_out,
        }
        record.state = "verified" if result.exit_code == 0 else "failed_verification"
        record.note = f"check exited {result.exit_code}"
    _reap_after_report(record)
    runs.save(record)
    return record


def supervise(
    session_id: str,
    directive_path: Path,
    poll_seconds: int | None = None,
    max_ticks: int | None = None,
) -> runs.RunRecord:
    """Poll until the run reaches a terminal state. max_ticks bounds it for tests."""
    from devin_cli_mcp import directive_status as status_reader

    interval = poll_seconds or config.POLL_SECONDS
    record = runs.load(session_id)
    if record is None:
        raise ValueError(f"no run record for session {session_id!r}")

    ticks = 0
    with SessionLock(session_id):
        while True:
            status = status_reader.read(directive_path)
            record = tick(record, status, datetime.now(), directive_path)
            if record.state in ("verified", "failed_verification", "reported"):
                return record
            if record.state in (
                "refused", "stalled", "exited_unreported", "work_uncommitted"
            ) and recover.exhausted(record):
                return record
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                return record
            time.sleep(interval)
