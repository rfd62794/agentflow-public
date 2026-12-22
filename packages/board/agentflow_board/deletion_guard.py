"""The mass-deletion guard: flag a branch or PR that deletes most of a repo.

Twice in two days (2026-09-22/23) RFDGameStudio branches carried commits deleting
~3,800 of the repo's files - fixture commits named `first`/`second` leaking from
pre-push tests - and PR #10 merged one, wiping GitHub main. The test-isolation
fix stopped the cause; this module flags the result. Two surfaces consume it:
the review pre-check (`agentflow_loop.precheck`) blocks a mass-deletion branch
before it reaches Review, and the board's open-PR pass (`agentflow_board.prs`)
annotates each PR so a mass-deletion one lands under "Needs attention".
Detection only - nothing here deletes, resets or pushes.
"""

from __future__ import annotations

import json

MIN_DELETED = 200    # below this a high ratio is a small repo being reshaped
MIN_RATIO = 0.5      # below this a high count is ordinary refactoring


def deletion_ratio(base_files: int, deleted: int) -> float:
    """The share of the base tree a branch deletes; 0 for an empty base."""
    return deleted / base_files if base_files > 0 else 0.0


def is_mass_deletion(base_files: int, deleted: int) -> bool:
    """Both floors at once: enough files to be a wipe, and most of the tree."""
    return deleted >= MIN_DELETED and deletion_ratio(base_files, deleted) > MIN_RATIO


def note(base_files: int, deleted: int) -> str:
    """The one-line reason both surfaces show: `mass deletion: 3812 of 3823 files (99.7%)`."""
    return (f"mass deletion: {deleted} of {base_files} files "
            f"({deletion_ratio(base_files, deleted) * 100:.1f}%)")


def name_only_count(out: str) -> int:
    """Lines of `git diff --name-only` / `git ls-tree --name-only` output."""
    return sum(1 for line in out.splitlines() if line.strip())


def deleted_in_patch(patch: str) -> int:
    """Deleted files in a full unified diff (`gh pr diff`): one `deleted file mode`
    header per removal - `--name-only` output carries no status to filter on."""
    return sum(1 for line in patch.splitlines() if line.startswith("deleted file mode"))


def tree_size(raw: str) -> int | None:
    """File count in `gh api repos/<slug>/git/trees/<ref>?recursive=1` output: every
    entry but the directories, matching `git ls-tree -r` (blobs and gitlinks)."""
    try:
        tree = json.loads(raw).get("tree")
    except (ValueError, AttributeError):
        return None
    if not isinstance(tree, list):
        return None
    return sum(1 for e in tree if isinstance(e, dict) and e.get("type") != "tree")


def branch_counts(repo_path, base: str, branch: str, git) -> tuple[int, int] | None:
    """(base_files, deleted) for `base...branch` through a
    `git(repo_path, *args) -> (code, out)` seam; None when either call fails."""
    code, out = git(repo_path, "diff", "--name-only", "--diff-filter=D", f"{base}...{branch}")
    if code != 0:
        return None
    deleted = name_only_count(out)
    code, out = git(repo_path, "ls-tree", "-r", "--name-only", base)
    if code != 0:
        return None
    return name_only_count(out), deleted
