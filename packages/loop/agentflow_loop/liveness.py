"""Is a dispatched run still alive? One verdict for tick, pulse and overseer.

2026-09-23: a Devin run refused a command, the supervisor resumed it under a
new pid, and every watcher kept checking the ORIGINAL recorded pid. Pulse and
the overseer beat declared the directive dead while the resumed process was
writing its first deliverable - the Copier_Golden_Paths incident in
docs/directives/Resume_Aware_Liveness_Directive.md.

The rule, shared by every caller:

- A supervisor-owned run that is still running - or recoverable with resumes
  left - is alive even when the recorded pid is gone: a resume relaunches on
  a new pid.
- A terminal record (reported, verified, cap reached, launch failed) is dead.
- No record -> fall back to the pid+log check. "Recently active" then means
  the dispatch log OR any resume log (``<session>-resume*.log``) under the
  harness's logs dir - a resumed run's output never lands in the original log.

Everything here is best-effort: a missing harness, an unreadable record or an
unreachable logs dir means "can't tell", never "dead".
"""

from __future__ import annotations

import datetime
from pathlib import Path

#: Harness states the watcher may still resume a run from (watch.py hands them
#: to recover.attempt); the rest are terminal. Same set the tick used.
RECOVERABLE_STATES = ("refused", "stalled", "exited_unreported", "work_uncommitted")


def _records(repo: str, file: str):
    """The supervisor's run records for this directive. Empty when the harness
    is not installed or its state dir is unreadable."""
    try:
        from devin_cli_mcp import runs

        return [r for r in runs.all_records()
                if r.repo.lower() == repo.lower()
                and r.directive.lower() == file.lower()]
    except Exception:
        return []


def devin_record_verdict(repo: str, file: str, now=None,
                        log_path=None) -> tuple[bool, str | None] | None:
    """What the devin supervisor's run record says about this directive.

    None          -> no harness record (old run, or supervision never
                     attached): the caller falls back to the pid+log check.
    (True, why)   -> the supervisor still owns the run: it is running with a
                     live matching pid or fresh logs, or recoverable with
                     resumes left - a resume relaunch is a new pid, so the
                     recorded one being dead means nothing. `why` describes
                     the state for callers that report it; the tick ignores it.
    (False, note) -> a terminal record, or a `running` one gone stale (pid
                     gone, logs silent): `note` is the record's own note when
                     it has one, else a state description - the text the tick
                     writes as the Blocked reason.

    Reading the harness is strictly best-effort: any failure looks like "no
    record", so a missing or broken devin_cli_mcp can never break a tick.
    """
    try:
        from devin_cli_mcp import config as devin_config, runs as devin_runs
        record = devin_runs.for_directive(repo, file)
    except Exception:
        return None
    if record is None:
        return None
    if record.state == "running":
        from agentflow_loop import liveness_running, tick
        try:
            from directive_queue_mcp import runner
        except Exception:
            return True, f"supervisor-owned {record.session_id} is running"
        moment = now or datetime.datetime.now()
        return liveness_running.running_record_alive(
            record, now=moment, minutes=tick.RUN_SILENT_MIN,
            pid_check=runner.pid_alive, proc_started_of=runner._proc_started,
            log_fresh=lambda: recently_active(log_path, repo, file, moment,
                                              tick.RUN_SILENT_MIN))
    if record.state in RECOVERABLE_STATES and record.resumes < devin_config.MAX_RESUMES:
        return True, (f"supervisor-owned {record.session_id} is {record.state} "
                      f"with resumes left ({record.resumes}/{devin_config.MAX_RESUMES})")
    return False, record.note or f"supervisor's run record ended in state {record.state!r}"


def _session_ids(repo: str, file: str) -> list[str]:
    """Every session id resume logs could be named for: each record's bound
    session id and its slug, plus the slug dispatch would mint for this
    directive today (``<repo>-<stem>``). The slug matters before a record's
    session binds, and when the records file itself cannot be read."""
    flat = file.replace("\\", "/").replace("/", "-")
    ids = {f"{repo}-{flat.rsplit('.', 1)[0]}".lower()}
    for record in _records(repo, file):
        ids.add(record.session_id)
        if record.slug:
            ids.add(record.slug)
    return sorted(ids)


def resume_logs(repo: str, file: str) -> list[Path]:
    """``<LOGS_DIR>/<session>-resume*.log`` for every session id known for the
    directive. Empty when the harness is absent - resume logs only exist when
    a supervisor wrote them."""
    try:
        from devin_cli_mcp import config

        logs_dir = Path(config.LOGS_DIR)
    except Exception:
        return []
    out = []
    for session_id in _session_ids(repo, file):
        out.extend(logs_dir.glob(f"{session_id}-resume*.log"))
    return out


def _fresh(path: Path | None, now: datetime.datetime, minutes: int) -> bool:
    if path is None:
        return False
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return False
    return (now - datetime.datetime.fromtimestamp(mtime)).total_seconds() < minutes * 60


def recently_active(log_path: str | None, repo: str, file: str,
                    now: datetime.datetime, minutes: int) -> bool:
    """Is the run still writing? The recorded dispatch log first, then every
    resume log the supervisor may be writing instead. Additive: matching extra
    logs can only keep a live run from being declared dead, never the other
    way."""
    if _fresh(Path(log_path) if log_path else None, now, minutes):
        return True
    return any(_fresh(path, now, minutes) for path in resume_logs(repo, file))
