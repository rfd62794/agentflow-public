"""costs.jsonl: one record per dispatched run's ending, written best-effort beside
runs.jsonl. Per_Directive_Cost_Directive.md (2026-09-26): the 7-day benchmark
(docs/notes/2026-09-26-dispatch-benchmark-7d.md) found cost unmeasurable - only 26% of
directives carried a `spent: devin N min est.` tag, devin-usage.jsonl had 2 points all week,
and Claude time spent supervising a run was not recorded at all. This is v1: a small,
additive record of what wall-clock time a run actually cost, written the moment its
directive leaves "In progress" for any reason.

Why a SIBLING file, not a new line in runs.jsonl: runner.last_runs() folds runs.jsonl down
to the LAST record per (repo, file) - it is a "what's dispatched right now" index that pid
liveness checks, admission counts and the dead-run reaper all read. An "end" line appended
to that same file would become the new last record for a directive that gets redispatched
later, hiding the NEXT dispatch's pid/log from every one of those readers until it, in turn,
gets overwritten. costs.jsonl is append-only history instead - exactly like agents.jsonl and
devin-usage.jsonl are already siblings of runs.jsonl for their own purposes.

Outcome is inferred from the (status, actor, note) of the transition service.set_status just
wrote - no new bookkeeping, only what a queue write already carries:

  status == "Review"                                -> "review"  (the run itself succeeded)
  status == "Blocked", note starts "smart-kill"      -> "killed"  (kill.py's deliberate sweep)
  status == "Blocked", actor == "agentflow-tick"     -> "died"    (wip.py's silent dead-pid
                                                                    reap - kill.py's sweep also
                                                                    carries this actor, hence
                                                                    the smart-kill note check
                                                                    runs first)
  status == "Blocked", any other actor               -> "blocked" (the dispatched agent's own
                                                                    self-report, or a human's
                                                                    manual Block)

Everything here is best-effort, in the same spirit as spent.py: a write that can't happen
(unreadable runs.jsonl, an unresolvable timestamp, a locked file) never raises and never
blocks the status write it rides along with - it just means one fewer row on the ledger.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import config

COSTS_FILENAME = "costs.jsonl"

#: agentflow_loop.deps.ACTOR, kept as a literal: the queue package never depends on the
#: loop package (AGENTS.md layering), so it cannot import the constant.
_TICK_ACTOR = "agentflow-tick"
#: agentflow_loop.kill._kill_one's own evidence string ("smart-kill tier X: ...").
_KILL_NOTE_PREFIX = "smart-kill"

OUTCOMES = ("review", "blocked", "died", "killed")


def costs_path(log_dir: Path | None = None) -> Path:
    return Path(log_dir or config.DISPATCH_LOG_DIR) / COSTS_FILENAME


def classify_outcome(status: str, actor: str, note: str | None) -> str | None:
    """One of OUTCOMES, or None when this (status, actor) pair is not a run ending at all
    (every status write that is not leaving "In progress" for Review/Blocked)."""
    if status == "Review":
        return "review"
    if status != "Blocked":
        return None
    text = str(note or "")
    if text.startswith(_KILL_NOTE_PREFIX):
        return "killed"
    if actor == _TICK_ACTOR:
        return "died"
    return "blocked"


def _records(path: Path) -> list[dict]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def read(log_dir: Path | None = None) -> list[dict]:
    """Every recorded run ending, oldest first. Missing/unreadable file -> []."""
    return _records(costs_path(log_dir))


def _requeue_ordinal(prior: list[dict], repo: str, filename: str) -> int:
    """1 for this directive's first recorded ending, 2 for the next, and so on - counted
    from what is already on the ledger, so it can only ever grow forward."""
    repo_l, file_l = repo.lower(), filename.lower()
    n = sum(1 for r in prior
            if str(r.get("repo") or "").lower() == repo_l
            and str(r.get("file") or "").lower() == file_l)
    return n + 1


def record_end(repo: str, filename: str, status: str, expected_status: str | None,
              actor: str, note: str | None, run: dict | None, now: datetime, *,
              log_dir: Path | None = None) -> dict | None:
    """Append one ending record when this write ends a dispatched run ("In progress" ->
    Review/Blocked, any cause). `run` is the matching runner.last_runs() record (or None
    when the ledger has nothing for this directive - a directive that reached Review/Blocked
    without ever being dispatched, e.g. by hand, gets a record with null agent/started/
    wall_minutes rather than none at all, so its requeue_ordinal still counts).

    Returns the record written, or None when this write was not a run ending, or on any
    failure - a bad ledger write must never surface past a status write that already
    succeeded (the caller does not need to guard this call itself, though it does anyway,
    belt-and-braces)."""
    try:
        from directive_queue_mcp import outcome_events
        if expected_status == "Review": outcome_events.followup(repo, filename, status, log_dir)  # noqa: E701
        if expected_status != "In progress":
            return None
        outcome = classify_outcome(status, actor, note)
        if outcome is None:
            return None
        run = run or {}
        started = run.get("started")
        wall_minutes = None
        if started:
            try:
                start_dt = datetime.fromisoformat(str(started))
                wall_minutes = max(0.0, (now - start_dt).total_seconds() / 60)
            except (TypeError, ValueError):
                wall_minutes = None
        path = costs_path(log_dir)
        prior = _records(path)
        record = {
            "repo": repo,
            "file": filename,
            "agent": run.get("agent"),
            "model": run.get("model") or None,
            "lane": run.get("lane") or None,
            "started": started,
            "ended": now.isoformat(timespec="seconds"),
            "wall_minutes": wall_minutes,
            "outcome": outcome,
            "requeue_ordinal": _requeue_ordinal(prior, repo, filename),
            "actor": actor,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        from directive_queue_mcp import outcome_events
        outcome_events.record(record, note, (run or {}).get("state"), log_dir)
        return record
    except Exception:                                                    # noqa: BLE001
        return None


# ---- supervision touches (read-only, computed at report time, never stored) --------------

#: Same status-log line shape lineage._LOG_RE parses (a local copy: agentflow_budget is
#: dependency-free by design and must not import directive_queue_mcp).
_LOG_RE = re.compile(r"^-?\s*(?P<when>\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*·\s*(?P<actor>[^·]+?)\s*·"
                     r"\s*(?P<frm>[^→·]*?)\s*→\s*(?P<to>[A-Za-z ]+?)\s*(?:—|$)")


def supervision_touches(status_log: list[str] | tuple[str, ...]) -> int:
    """Mid-run human/overseer status-log entries between the directive's FIRST Approved
    arrival and its Done mark - the benchmark's "hands-off" reading
    (docs/notes/2026-09-26-dispatch-benchmark-7d.md): the routine Approve-click and Done-mark
    themselves are excluded, only entries strictly between them written by a
    queue_block.DISPATCH_ACTORS actor (robert-claude*, tobor-chat, robert-slack,
    devin-overseer, agentflow-tick - never the dispatched agent itself, nor the bare
    "dispatcher" actor a launch's own In-progress line carries) count.

    The FIRST Approved (not the last) is deliberate: a requeue cycle's own Blocked-> Queued
    note and its re-Approval are themselves the supervision the benchmark is counting - using
    the latest Approved would silently exclude every one of them from a directive that needed
    several retries, undercounting exactly the directives least "hands-off".

    No Approved arrival -> 0 (nothing to measure between). No Done yet -> counts to the end
    of the log (an in-flight directive's touches so far). Computed fresh from the log every
    call - nothing here is stored."""
    from directive_queue_mcp import queue_block as qb
    start = end = None
    for i, line in enumerate(status_log):
        m = _LOG_RE.match(line.strip())
        if not m:
            continue
        to = m.group("to").strip()
        if to == "Approved" and start is None:
            start = i
        elif to == "Done" and start is not None and end is None:
            end = i
    if start is None:
        return 0
    window = status_log[start + 1: end if end is not None else len(status_log)]
    count = 0
    for line in window:
        m = _LOG_RE.match(line.strip())
        if not m:
            continue
        actor = m.group("actor").replace("(delegated)", "").strip()
        if actor in qb.DISPATCH_ACTORS:
            count += 1
    return count
