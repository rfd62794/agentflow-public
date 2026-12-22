"""Read-only health checks the pulse folds into its one debounced report.

Three checks, all look-don't-touch:

    doctor_findings(settings)   the non-ok lines from `agentflow doctor`'s checks
    stale_worktrees(repo)       registered worktrees merged into main AND clean
    queue_divergence(repo)      directive queue-block status: working tree vs origin/main

Plain functions with injected dependencies (`git=` mirrors pulse.py's `_git` seam,
`run_checks=` mirrors doctor's) so the levels scheduler can carry them unchanged.
Nothing here writes, deletes or notifies - pulse.py owns debounce and the send.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from agentflow_loop import doctor
from directive_queue_mcp import queue_block as qb

DIVERGENCE_CAP = 5

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _git(repo: Path, *args: str, timeout: float = 120) -> tuple[int, str]:
    """One read-only git call; (-1, "") when git itself cannot run.
    `timeout` bounds the subprocess: the janitor's GatedSeam passes the
    pass budget's remaining seconds so a row's git call cannot outlive it."""
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, r.stdout.strip()


def doctor_findings(settings, *, run_checks=None, scan=None) -> list[str]:
    """The non-ok lines from `doctor.checks` - a stale install or a duplicate registration.

    pulse=True marks this as the pulse's own pass: collective peer probes honor
    the peer_health backoff so one dead peer cannot eat the beat's budget. A
    hand-run `agentflow doctor` keeps the default and probes for real. The flag
    reaches only the real doctor.checks - an injected run_checks keeps its
    plain (settings) contract, which predates pulse mode."""
    rows = (doctor.checks(settings, pulse=True, scan=scan) if run_checks is None
            else run_checks(settings))
    return [msg for ok, msg in rows if not ok]


def _worktree_list(repo: Path, git) -> list[tuple[str, str | None, str | None]]:
    """(path, head, branch|None) per registered worktree after the primary checkout."""
    code, out = git(repo, "worktree", "list", "--porcelain")
    if code != 0:
        return []
    entries = []
    for block in out.split("\n\n"):
        path = head = branch = None
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = line[9:]
            elif line.startswith("HEAD "):
                head = line[5:]
            elif line.startswith("branch "):
                branch = line[7:].removeprefix("refs/heads/")
        if path:
            entries.append((path, head, branch))
    return entries[1:]  # the primary checkout is listed first and is never a candidate


def _merged(repo: Path, head: str, git) -> bool:
    """True when `head` is reachable from local `main` or `origin/main`."""
    return (git(repo, "merge-base", "--is-ancestor", head, "main")[0] == 0
            or git(repo, "merge-base", "--is-ancestor", head, "origin/main")[0] == 0)


def _clean(path: str, git) -> bool:
    code, out = git(Path(path), "status", "--porcelain")
    return code == 0 and out == ""


def stale_worktrees(repo: Path, *, git=_git, state_dir: Path | None = None,
                    budget_s: float | None = None,
                    stats: dict | None = None) -> list[tuple[str, str | None]]:
    """(path, branch) per worktree whose tip is merged into main and whose tree is clean.

    Dirty worktrees and unmerged branches are never reported - a dead run's uncommitted
    work is evidence, not trash (the `.worktrees` junction-husk cleanup was by hand).

    The scan itself lives in stale_worktree_sweep: one rev-list per base ref instead of
    a merge-base per worktree, and with `state_dir` a per-worktree clean-verdict cache
    (path + HEAD, short TTL); `budget_s` bounds the status leg by wall clock and a
    partial pass says so through `stats` (see stale_worktree_sweep.partial_text)."""
    from agentflow_loop import stale_worktree_sweep
    return stale_worktree_sweep.sweep(repo, _worktree_list(repo, git), git=git,
                                      state_dir=state_dir, budget_s=budget_s, stats=stats)


def _qb_status(text: str | None) -> str | None:
    if text is None:
        return None
    state = qb.parse(text)
    return state.status if state is not None else None


def _differ_candidates(repo: Path, local_paths: set[str], origin_paths: set[str],
                       git) -> set[str] | None:
    """The docs/directives paths that MAY differ between worktree and origin/main.

    A path absent from this set has identical content on both sides, so its parsed
    queue status cannot differ and `git show` can be skipped - the difference
    between three subprocesses per pulse and one per directive file.

    Candidates are: paths present on only one side (always differ), paths
    `git diff origin/main` reports (worktree-vs-commit covers staged and unstaged
    tracked edits and local deletions), and untracked files from
    `git ls-files --others` (untracked files never appear in a diff). Returns
    None when the diff itself cannot run - the caller then checks every path,
    the pre-optimization behavior.
    """
    candidates = local_paths ^ origin_paths
    code, out = git(repo, "diff", "--name-only", "origin/main", "--", "docs/directives")
    if code != 0:
        return None
    candidates |= {line for line in out.splitlines() if line}
    code, out = git(repo, "ls-files", "--others", "--", "docs/directives")
    if code != 0:
        # Untracked files are undetectable: every local path stays a candidate.
        candidates |= local_paths
    else:
        # No --exclude-standard: an ignored-but-present file must still be checked.
        candidates |= {line for line in out.splitlines() if line.endswith(".md")}
    return candidates


def queue_divergence(repo: Path, *, git=_git) -> list[tuple[str, str | None, str | None]]:
    """(stem, local status, origin/main status) per `docs/directives/*.md` whose parsed
    queue-block status differs between the working tree and `origin/main` - the actionable
    part of "main is behind": which directives' queue blocks the two sides disagree on."""
    directives = repo / "docs" / "directives"
    local_paths = ({p.relative_to(repo).as_posix() for p in directives.rglob("*.md")}
                   if directives.is_dir() else set())
    code, out = git(repo, "ls-tree", "-r", "--name-only", "origin/main", "--", "docs/directives")
    origin_paths = ({line for line in out.splitlines() if line.endswith(".md")}
                    if code == 0 else set())
    paths = local_paths | origin_paths
    candidates = _differ_candidates(repo, local_paths, origin_paths, git)
    result = []
    for rel in sorted(paths):
        if candidates is not None and rel not in candidates:
            continue  # identical on both sides: statuses cannot differ
        local = repo / rel
        local_text = local.read_text(encoding="utf-8", errors="replace") if local.is_file() else None
        code, origin_text = git(repo, "show", f"origin/main:{rel}")
        local_status, origin_status = _qb_status(local_text), _qb_status(origin_text if code == 0 else None)
        if local_status != origin_status:
            # Name beneath docs/directives/ - 'Foo' top-level, 'rebuild/Foo'
            # under a subdir - so same-named twins diverge under their own names.
            result.append((Path(rel).relative_to("docs/directives")
                           .with_suffix("").as_posix(),
                           local_status, origin_status))
    return result
