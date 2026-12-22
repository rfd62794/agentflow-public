"""The janitor kind metadata registry used by the readiness report.

One row per name in ``janitor.KINDS`` and ``janitor.NOT_YET_BUILT``.  The
cost class is resolved through ``janitor_pace.cost_class`` - the pace module
remains the single owner of that table, and an unlisted future kind still
fails safe to ``heavy``.
"""

from __future__ import annotations

from agentflow_loop import janitor, janitor_pace

ENABLE_REMAINING = "Janitors_Enable_Remaining_Kinds_Directive.md"
PACE_DIRECTIVE = "Janitor_Rework__3_adaptive_pace_Directive.md"


def _row(action: str, reversible: bool, owner_directive: str, wave: int, *,
         needs_merged=(), apply_key: str | None = None, built: bool = True,
         why: str = "") -> dict:
    """One metadata row; cost is filled in by ``_build`` from the pace table."""
    return {"action": action, "reversible": bool(reversible),
            "cost": "", "owner_directive": owner_directive,
            "needs_merged": list(needs_merged), "apply_key": apply_key,
            "built": bool(built), "why": why, "wave": int(wave)}


# Actions name the kind's most consequential capability; ``wave`` is the safe
# first-enable wave, and ``apply_key`` marks an escalation treated separately.
_ROWS = {
    "ledgers": _row(
        "quarantine", True, "Ledgers_Janitor_Kind_Directive.md", 2),
    "verify_dirs": _row(
        "quarantine", True, "Janitor_1_Verify_Dirs_Orphans_Directive.md", 2),
    "orphan_processes": _row(
        "report-only", True, "Janitor_1_Verify_Dirs_Orphans_Directive.md", 1),
    "session_worktrees": _row(
        "quarantine", True, "Janitor_1_Verify_Dirs_Orphans_Directive.md", 2),
    "dispatch_worktrees": _row(
        "quarantine", True, "Janitor_Helper_Cleanup_Directive.md", 3,
        needs_merged=(ENABLE_REMAINING,)),
    "git_locks": _row(
        "git-state", False, "Stale_Git_Lock_Reaper_Directive.md", 2),
    "done_worktrees": _row(
        "git-state", False, "Janitor_Reaps_Done_Worktrees_Directive.md", 2),
    "disk_pressure": _row(
        "quarantine", False, "Disk_Pressure_Tiers_Janitor_Directive.md", 3,
        needs_merged=(PACE_DIRECTIVE,)),
    "review_worktrees": _row(
        "git-state", False, "Review_Worktree_Reaper_Directive.md", 2,
        needs_merged=(ENABLE_REMAINING,)),
    "main_red": _row(
        "queue-write", False, "Main_Red_Fast_Lane_Directive.md", 1,
        apply_key="apply"),
    "resurface": _row(
        "report-only", True, "Resurface_Lost_Work_Janitor_Directive.md", 1,
        apply_key="apply"),
    "queue_unclog": _row(
        "queue-write", False, "Queue_Unclog_Janitor_Directive.md", 1,
        apply_key="apply"),
    "queue_pickup": _row(
        "report-only", True, "Queue_Pickup_Janitor_Directive.md", 1),
    "ghostbuster": _row(
        "record-only", True, "Ghost_Buster_Janitor_Directive.md", 1,
        apply_key="apply"),
    "publish_temp": _row(
        "quarantine", True, "Publish_Scratch_Dir_Cleanup_Directive.md", 2),
    "junction_shells": _row(
        "quarantine", True, "Janitor_Junction_Shell_Reaper_Directive.md", 2),
    "devin_store": _row(
        "store-swap", False, "AgentFlow_Devin_Store_Janitor_Directive.md", 4),
    "review_clones": _row(
        "quarantine", True, "Review_Clone_Directive.md", 0, built=False,
        why="review-clone --gc is planned but review_clone.py is not built"),
    "leases": _row(
        "record-only", True, "Janitor_Rework_Directive.md", 0, built=False,
        why="leases self-clean on read; nothing to reap"),
    "logs": _row(
        "quarantine", True, "Log_Janitor_Directive.md", 0, built=False,
        why="the D3 log-rotation kind is not implemented"),
    "queue_writes": _row(
        "queue-write", False, "Janitor_Rework_Directive.md", 0, built=False,
        why="the queue-owned commit path for uncommitted status writes is not built"),
}


def _build() -> dict:
    """The registry-complete table, keyed exactly like the janitor registry."""
    out = {}
    for kind in tuple(janitor.KINDS) + tuple(janitor.NOT_YET_BUILT):
        row = dict(_ROWS[kind])
        row["cost"] = janitor_pace.cost_class(kind)
        out[kind] = row
    return out


META = _build()
