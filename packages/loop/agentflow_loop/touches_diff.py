"""The verify-time `## Touches` audit (Touches_And_Size_Lint_Directive).

Wired into verify's report the way commit_signing's unsigned-commit audit is:
`rows_for` gathers the rows (a per-call directive-file lookup plus one branch
name-diff — all fail-open, never a refusal) and `render` emits the `touches:`
warning lines. A directive that declares no `## Touches` yields [] — the
section stays opt-in, and the audit is a warn on the report, never a verify
reason.
"""

from __future__ import annotations

from pathlib import Path


def outside(touches, changed_files) -> list[str]:
    """Sorted diff paths no declared `## Touches` entry covers; [] when the
    directive declares nothing — absent means unconstrained, never "everything
    is outside"."""
    if touches is None:
        return []
    from directive_queue_mcp import touches as _t
    return sorted(p.replace("\\", "/") for p in changed_files
                  if not _t.covers(touches, p))


def render(rows: list[str]) -> list[str]:
    """The verify-render lines: one warning per out-of-declaration diff file,
    [] when there is nothing to say."""
    return [f"  touches: {p} is outside the directive's ## Touches" for p in rows]


def rows_for(repo_root, branch: str, base_sha: str, head: str, git) -> list[str]:
    """The out-of-Touches rows for a verify run.

    `git` is verify's (repo, *args) -> (code, out) seam. The directive file is
    found the way merge_ready._directive_state finds it — the queue text lives
    on this checkout's docs/directives, and the branch it serves is the one
    worktree.branch_name maps to. [] on any failure: like unsigned_commits,
    the audit informs, it never decides.
    """
    if not branch.startswith("directive/"):
        return []
    try:
        from directive_queue_mcp import scanner, touches
        from directive_queue_mcp import worktree as dq_worktree
    except ImportError:
        return []
    text = None
    directives = Path(repo_root) / "docs" / "directives"
    if directives.is_dir():
        for path in sorted(directives.rglob("*.md")):
            if dq_worktree.branch_name(
                    Path(repo_root).name, scanner.queue_name(path)) != branch:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = None
            break
    declared = touches.parse(text) if text is not None else None
    if declared is None:
        return []
    code, out = git(repo_root, "diff", "--name-only", f"{base_sha}...{head}")
    if code != 0:
        return []
    return outside(declared, out.split())
