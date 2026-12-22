"""The repo's own default branch, not a literal "main".

Five laptop repos keep `master` as their default branch; hard-coding "main"
held every PR on them. This module is the merge/verify side of the dispatch
seam - `resolve_base` wraps directive_queue_mcp.store.default_branch (the one
source, already used by gates.py and queued.py) so merge_ready, safe_merge and
verify all agree, and `default_branch_checks` prints the doctor row.
"""

from __future__ import annotations

from pathlib import Path


def resolve_base(repo_root, base: str | None = None) -> str:
    """The merge/verify target: an explicit `base` always wins; else the repo's
    default branch per the queue store (origin/HEAD, then main, master, then
    the checked-out branch). Any failure or empty answer is "main" - a base
    that cannot be proven must never refuse the run."""
    if base:
        return base
    try:
        from directive_queue_mcp import store
        return store.default_branch(Path(repo_root)) or "main"
    except Exception:                                                    # noqa: BLE001
        return "main"


def non_main_repos(workspace) -> list[tuple[str, str]]:
    """(repo-name, default-branch) for every git repo under `workspace` whose
    default branch is not main, sorted by name."""
    if not workspace:
        return []
    try:
        from directive_queue_mcp import scanner
        repos = scanner.discover_repos(Path(workspace))
    except Exception:                                                    # noqa: BLE001
        return []
    return sorted((repo.name, branch) for repo in repos
                  if (branch := resolve_base(repo)) != "main")


def default_branch_checks(settings) -> list[tuple[bool, str]]:
    """The informational doctor row: every workspace repo on main, or the
    name=branch list of the ones that are not. Always ok=True - a master
    default is a fact to print, never a fault."""
    workspace = getattr(settings, "workspace", None)
    try:
        from directive_queue_mcp import scanner
        total = len(scanner.discover_repos(Path(workspace))) if workspace else 0
    except Exception:                                                    # noqa: BLE001
        total = 0
    others = non_main_repos(workspace)
    if not others:
        return [(True, f"default branch: all {total} repos on main")]
    pairs = ", ".join(f"{name}={branch}" for name, branch in others)
    return [(True, f"default branch: not main - {pairs}")]
