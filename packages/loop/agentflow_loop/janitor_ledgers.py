"""The `ledgers` janitor kind: quarantine registered ledgers past retention_days.

Whole-file quarantine move only; helpers come from janitor (lazy import avoids the cycle).
"""

from __future__ import annotations

from pathlib import Path

KIND = "ledgers"


def ledgers_kind(settings, now, seams, out, ctx) -> None:
    """Registered ledgers whose oldest line is past their configured retention_days
    or whose file is over its max_bytes cap: the whole file moves to quarantine
    (the next append recreates it) - never a partial trim, which is surgery on a
    file a writer may hold open. One ledgers.status() pass finds every `overdue`
    row; retention_days=None ledgers, ledgers their writer trims (trimmed_by)
    and files not in LEDGERS can never appear on that list. The status read is
    tail-bounded (STATUS_TAIL_BYTES): a 200 MB ledger is sampled, never scanned
    whole inside the tick, and its first line still supplies the oldest_ts the
    age rule needs."""
    from agentflow_loop import janitor, janitor_budget, ledgers
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        out["errors"].append("ledgers: no state_dir configured")
        return
    try:
        rows = ledgers.status(state_dir, now,
                              tail_bytes=ledgers.STATUS_TAIL_BYTES)
    except Exception as exc:                                         # noqa: BLE001
        out["errors"].append(f"ledgers: status failed: {exc}")
        return
    caps, cfg, dry_run = ctx["caps"], ctx["cfg"], ctx["dry_run"]
    for row in janitor_budget.budgeted_rows(ctx, KIND, rows, out):
        if not row["overdue"]:
            continue        # every retention_days=None and trimmed_by ledger
        path = Path(state_dir) / row["relpath"]
        if caps["count"] >= cfg["max_per_pass"]:
            out["skipped"].append(f"ledgers: {path} - max_per_pass reached")
            continue
        if caps["bytes"] + row["bytes"] > cfg["max_bytes_per_pass"]:
            out["skipped"].append(f"ledgers: {path} - max_bytes_per_pass reached")
            continue
        from agentflow_loop import janitor_quarantine, janitor_selfhygiene
        dest, error = janitor_quarantine.quarantine_result(
            settings, path, now, dry_run=dry_run)
        rotated = None
        if not dry_run and path.exists():
            if janitor_selfhygiene.sharing_or_access(error):
                rotated = janitor_selfhygiene.rotate_held(settings, path, now)
            if rotated is None:
                why = str(error) if error is not None else "unknown error"
                out["errors"].append(
                    f"ledgers: {path}: quarantine move failed: {why}")
                if ctx["log"]:
                    janitor._log(settings, {"kind": "ledgers", "name": row["name"],
                                    "path": str(path), "error": why,
                                    "dry_run": dry_run})
                continue
            dest = rotated
        caps["count"] += 1
        caps["bytes"] += row["bytes"]
        causes = []
        if row["age_overdue"]:
            causes.append(f"past {row['retention_days']}d retention")
        if row["over_cap"]:
            causes.append(f"over the {row['max_bytes'] // (1024 * 1024)} MB cap")
        proof = (f"{row['lines']}{'+' if row['sampled'] else ''} lines, "
                 f"oldest_ts {row['oldest_ts']}, {'; '.join(causes)}")
        out["reaped"].append(f"ledgers: {path} -> {dest} ({proof})")
        if ctx["log"]:
            record = {"kind": "ledgers", "name": row["name"],
                      "path": str(path), "proof": proof,
                      "quarantined_to": dest, "bytes": row["bytes"],
                      "lines": row["lines"], "oldest_ts": row["oldest_ts"],
                      "dry_run": dry_run}
            if rotated is not None:
                record["rotated"] = "copy+truncate"
            janitor._log(settings, record)
