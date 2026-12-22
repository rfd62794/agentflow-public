"""outcome_events.jsonl: one append-only, schema-versioned event per finished
dispatch attempt - the source reports today re-derive by joining runs.jsonl,
costs.jsonl, run records and free-text status-log lines
(Outcome_Event_Ledger_Directive, 2026-10-18).

An `end` row lands when an attempt leaves "In progress" (run_id
"<pid>@<started>" from runner.last_runs(), "none@<ended>" when none exists -
never invented); a `followup` lands when a directive leaves "Review", keyed
by its latest `end`. Both are best-effort writes off the one hook in
costs.record_end; the queue package never imports agentflow_loop, so `v`/`ts`
are stamped here.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import config

SCHEMA_VERSION = 1
EVENTS_FILENAME = "outcome_events.jsonl"

_FOLLOWUPS = {"Done": ("merged", False), "In progress": ("bounced", True),
              "Blocked": ("bounced", True)}


def events_path(log_dir: Path | None = None) -> Path:
    return Path(log_dir or config.DISPATCH_LOG_DIR) / EVENTS_FILENAME


def classify(cost_outcome, actor, note, run_state=None) -> tuple[str, str, str]:
    """(outcome, cause_class, cause) for one attempt ending - ONE fixed
    precedence, first match wins. Unclassifiable is ("blocked", "other",
    "other"), never a guess."""
    text = str(note or "").lower()
    if cost_outcome == "review":
        return "reached_review", "other", "other"
    if run_state == "refused" or re.search(r"refus", text):
        return "refused", "harness", "refused"
    if re.search(r"preflight", text):
        return "blocked", "harness", "preflight"
    if re.search(r"quota|rate.?limit|usage limit", text):
        return "blocked", "harness", "quota"
    if cost_outcome in ("killed", "died"):
        return "died", "harness", "process_died"
    if re.search(r"resync", text):
        return "blocked", "coordination", "resync"
    if re.search(r"conflict|lane", text):
        return "blocked", "coordination", "conflict"
    if re.search(r"tests? fail|pytest", text):
        return "blocked", "builder", "tests_failed"
    if text.startswith("requeue"):
        return "requeued", "coordination", "other"
    if text.startswith("supersed"):
        return "superseded", "coordination", "other"
    return "blocked", "other", "other"


def read(log_dir: Path | None = None) -> list[dict]:
    """Every event, oldest first. Missing/unreadable -> []; malformed skipped."""
    try:
        lines = events_path(log_dir).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _append(kind: str, log_dir: Path | None, **fields) -> dict:
    row = {"v": SCHEMA_VERSION,
           "ts": datetime.now().isoformat(timespec="seconds"),
           "kind": kind, **fields}
    path = events_path(log_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return row


def record(cost_record: dict, note, run_state=None,
           log_dir: Path | None = None) -> dict | None:
    """Append the `end` event for the attempt a costs.record_end row describes;
    None on any failure - this hook can never change record_end's return."""
    try:
        from directive_queue_mcp import runner
        repo = str(cost_record.get("repo") or "")
        directive = str(cost_record.get("file") or "")
        run = runner.last_runs().get((repo.lower(), directive.lower())) or {}
        run_id = (f"{run['pid']}@{run['started']}" if run.get("pid")
                  else f"none@{cost_record.get('ended')}")
        outcome, cause_class, cause = classify(
            cost_record.get("outcome"), cost_record.get("actor"), note, run_state)
        return _append("end", log_dir, run_id=run_id, repo=repo,
                       directive=directive, agent=cost_record.get("agent"),
                       model=cost_record.get("model"),
                       install=config.install_name(),
                       started=cost_record.get("started"),
                       ended=cost_record.get("ended"), outcome=outcome,
                       cause_class=cause_class, cause=cause)
    except Exception:                                                    # noqa: BLE001
        return None


def followup(repo, filename, status, log_dir: Path | None = None) -> dict | None:
    """Append the `followup` for a directive leaving Review, keyed by its latest
    `end` row's run_id; None when not a verdict, no `end` exists, or it fails."""
    try:
        verdict = _FOLLOWUPS.get(status)
        if verdict is None:
            return None
        repo_l, file_l = str(repo).lower(), str(filename).lower()
        ends = [e for e in read(log_dir)
                if e.get("kind") == "end"
                and str(e.get("repo") or "").lower() == repo_l
                and str(e.get("directive") or "").lower() == file_l]
        if not ends:
            return None
        return _append("followup", log_dir, run_id=ends[-1]["run_id"],
                       review_verdict=verdict[0], bounced=verdict[1])
    except Exception:                                                    # noqa: BLE001
        return None


def fold(events) -> list[dict]:
    """One dict per run_id: `end` event + latest `followup` merged in
    (`review_verdict`/`bounced` None until one exists); malformed dropped."""
    ends, followups = {}, {}
    for event in events or []:
        if not isinstance(event, dict) or event.get("run_id") is None:
            continue
        key = str(event["run_id"])
        if event.get("kind") == "end":
            ends[key] = event
        elif event.get("kind") == "followup":
            followups[key] = event
    return [{**end,
             "review_verdict": (followups.get(run_id) or {}).get("review_verdict"),
             "bounced": (followups.get(run_id) or {}).get("bounced")}
            for run_id, end in ends.items()]
