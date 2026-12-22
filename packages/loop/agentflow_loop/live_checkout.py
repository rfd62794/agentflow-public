"""Untracked files in the live checkout: tolerated by the fast-forward, never invisible.

An overseer session or the alert-triage autofix loop can leave UNTRACKED files
in the live checkout (2026-12-03: 26 `Auto_*.md` drafts on the laptop, 14 notes
under docs/notes on the Tower). `git merge --ff-only` only refuses on tracked
modifications, or on an untracked file the incoming commits would add, so the
update path must not stop on untracked files alone - it did, and dispatch
starved for hours behind "checkout is dirty".

    tracked_dirty(git, repo)        tracked modifications or staged changes only
    untracked_paths(git, repo)      the untracked, non-ignored files
    collisions(git, repo, target)   untracked paths `HEAD..target` would add
    summary(paths)                  "live checkout: 14 untracked (docs/notes 14)"
    doctor_rows(git, repo)          the doctor/digest row, [] when none

`git` is the usual seam: git(repo, *args) -> (returncode, stdout).
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

#: Folders named in the summary line before a "+N more" tail.
TOP_FOLDERS = 3


def tracked_dirty(git, repo: Path) -> tuple[bool, str]:
    """(dirty, detail): True on a tracked modification or staged change - the one
    kind of dirt a fast-forward can lose work to - or when git cannot say."""
    code, out = git(repo, "status", "--porcelain", "--untracked-files=no")
    if code != 0:
        return True, f"git status failed: {out.strip() or f'exit {code}'}"
    return bool(out.strip()), out


def untracked_paths(git, repo: Path) -> list[str]:
    """Untracked, non-ignored files (one per line, '/'-separated); [] when git cannot say."""
    code, out = git(repo, "ls-files", "--others", "--exclude-standard")
    if code != 0:
        return []
    return [line.strip().replace("\\", "/") for line in out.splitlines() if line.strip()]


def collisions(git, repo: Path, target: str, untracked: list[str] | None = None) -> list[str]:
    """Untracked paths that the commits in HEAD..target add: the only untracked
    files a fast-forward would overwrite. Sorted; [] when none or git cannot say."""
    paths = untracked_paths(git, repo) if untracked is None else untracked
    if not paths:
        return []
    code, out = git(repo, "diff", "--name-only", "--diff-filter=A", f"HEAD..{target}")
    if code != 0:
        return []
    added = {line.strip().replace("\\", "/") for line in out.splitlines() if line.strip()}
    return sorted(set(paths) & added)


def summary(paths: list[str]) -> str | None:
    """`live checkout: 14 untracked (docs/notes 14)` - count plus the top folders."""
    if not paths:
        return None
    folders = Counter(p.rsplit("/", 1)[0] if "/" in p else "." for p in paths)
    ranked = sorted(folders.items(), key=lambda kv: (-kv[1], kv[0]))
    shown = ", ".join(f"{name} {n}" for name, n in ranked[:TOP_FOLDERS])
    if len(ranked) > TOP_FOLDERS:
        shown += f", +{len(ranked) - TOP_FOLDERS} more folders"
    return f"live checkout: {len(paths)} untracked ({shown})"


def doctor_rows(git, repo: Path) -> list[tuple[bool, str]]:
    """The doctor/digest row. Informational (ok): untracked files no longer stop
    the update, the row only keeps them from piling up unseen."""
    line = summary(untracked_paths(git, repo))
    return [(True, line + " - clean them up; they do not block the fast-forward")] if line else []
