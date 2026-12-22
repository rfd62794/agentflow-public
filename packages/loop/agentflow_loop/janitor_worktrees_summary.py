"""The `dispatch_worktrees` janitor kind's --report view and doctor line.

Split out of janitor_worktrees (which re-exports every name here, so
`janitor_worktrees.report_text` etc. keep working) to keep that module under
the 600-line size ratchet. Read-only: reads <state_dir>/janitor.jsonl, runs
nothing, touches nothing."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

KIND = "dispatch_worktrees"


# --- the --report view and doctor line ----------------------------------------------


def last_pass_summary(state_dir) -> dict | None:
    """The most recent pass's per-kind tally from <state_dir>/janitor.jsonl:
    {"ts", "reaped", "skipped", "reported", "errors", "busy",
    "trash_failed"}. None when no pass has been logged. Reads the log only -
    runs nothing, touches nothing."""
    path = Path(state_dir) / "janitor.jsonl"
    try:
        lines = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()
                 if ln.strip()]
    except (OSError, ValueError):
        return None
    last_pass = None
    busy = []
    # Latest row per trash day wins: a purge that failed under the day's
    # original name but succeeded under its <day>.deleting-<ts> aside leaves a
    # stale failure row unless the two are keyed together - and a cleared day
    # must not keep --report saying "needs attention".
    trash_failed: dict[str, dict] = {}
    for row in lines:
        if row.get("kind") == "pass":
            last_pass = row
        elif row.get("kind") == KIND and row.get("blocked_by"):
            busy.append(row)
        elif row.get("kind") == "trash_purge":
            key = _trash_purge_key(row)
            if row.get("removed") is False:
                trash_failed[key] = row
            else:
                trash_failed.pop(key, None)
    if last_pass is None:
        return None
    out = {"ts": last_pass.get("ts"), "dry_run": last_pass.get("dry_run"),
           "reaped": last_pass.get("reaped", 0), "skipped": last_pass.get("skipped", 0),
           "reported": last_pass.get("reported", 0), "errors": last_pass.get("errors", 0),
           "error_texts": last_pass.get("error_texts") or [],
           "unchanged_rows": last_pass.get("unchanged_rows", 0),
           "deferred": last_pass.get("deferred") or [], "elapsed_s": last_pass.get("elapsed_s"),
           "over_budget": last_pass.get("over_budget") or [],
           "kind_s": last_pass.get("kind_s") or {},
           "busy": busy[-5:], "trash_failed": list(trash_failed.values())[-5:]}
    if last_pass.get("pace") is not None:
        out["pace"] = last_pass.get("pace")
    if last_pass.get("pace_line"):
        out["pace_line"] = last_pass.get("pace_line")
    return out


def _trash_purge_key(row: dict) -> str:
    """The day a trash_purge row belongs to - the basename with any
    .deleting-<ts> aside suffix stripped, matching janitor_trash._trash_day's
    day key."""
    return Path(str(row.get("path") or "")).name.split(".deleting-", 1)[0]


def report_text(state_dir, janitor_cfg: dict | None = None) -> str:
    """The --report body: last pass tallies, the busy list, and the dry_run
    closing line when config still simulates."""
    summary = last_pass_summary(state_dir)
    if summary is None:
        return "janitor: no pass recorded yet"
    out = [f"janitor last pass {summary['ts']} (dry_run={summary['dry_run']}): "
           f"reaped {summary['reaped']}, reported {summary['reported']}, "
           f"skipped {summary['skipped']}, errors {summary['errors']}"]
    out += [f"  error: {e}" for e in summary.get("error_texts") or []]
    if summary.get("pace_line"):
        out.append(str(summary["pace_line"]))
    out += [f"  deferred: {d}" for d in summary.get("deferred") or []]
    kind_s = summary.get("kind_s") or {}
    if kind_s:
        out.append("  kind_s: " + ", ".join(
            f"{k}={v:g}s" for k, v in kind_s.items()))
    out += [f"  over budget: {d}" for d in summary.get("over_budget") or []]
    for row in summary["busy"]:
        out.append(f"  busy: {row.get('path')} blocked_by {row.get('blocked_by')}")
    for row in summary.get("trash_failed", []):
        tag = "stuck" if row.get("stuck") else f"attempt {row.get('attempts', '?')}"
        out.append(f"  trash needs attention: {row.get('path')} "
                   f"({tag}, errors {row.get('errors', '?')})")
    cfg = janitor_cfg or {}
    if cfg.get("dry_run", True):
        out.append("dry_run is true; review the would-reap lines, then set dry_run = false")
    return "\n".join(out)


def doctor_line(settings, now: datetime | None = None) -> tuple[bool, str]:
    """(healthy, text) for the doctor checks list: the last pass summary, or
    `janitor off`; a warning when the janitor is enabled but stale >24h."""
    from agentflow_loop import janitor
    cfg = janitor._cfg(settings)
    if not cfg["enabled"]:
        return True, "janitor off"
    summary = last_pass_summary(getattr(settings, "state_dir", ""))
    if summary is None:
        return False, "janitor: enabled but no pass recorded yet"
    try:
        ts = datetime.fromisoformat(str(summary["ts"]).replace("Z", "+00:00"))
        age_h = (((now or datetime.now(timezone.utc)) - ts).total_seconds()) / 3600
    except (TypeError, ValueError):
        age_h = None
    text = (f"janitor: last pass {age_h:.1f}h ago, reaped {summary['reaped']}, "
            f"would-reap {summary['reported']}, skipped {summary['skipped']}"
            if age_h is not None
            else f"janitor: last pass at {summary['ts']}")
    return (age_h is None or age_h <= 24), text
