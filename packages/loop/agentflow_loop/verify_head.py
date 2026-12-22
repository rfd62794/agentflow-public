"""Which remote's tip `agentflow verify <branch>` actually tests.

`--remote origin` defaults to the fork on installs that carry one (the
Tower), and the mirror's `directive/*` refs can sit at the base commit while
the real head lives on the canonical remote - the 2026-10-11 overseer note:
the first verify run silently tested plain main. Resolution is canonical-
first - the queue's own canonical_remote_name, then the caller's --remote
preference, then origin - measured live with `git ls-remote`, so a stale
local tracking ref never speaks for the remote. expected_for() reads the
Head commit a queue row recorded for the branch: when the resolved sha is
not that sha the run refuses (or stamps head_mismatch under
--allow-stale-head) - a stored verify report must describe the commit the
PR will merge.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Resolution:
    remote: str                     # the remote that carries the branch; "" when none does
    sha: str                        # its tip sha there; "" when unresolved
    matches_expected: bool | None   # None when no expected sha was supplied
    note: str                       # the refusal text naming both shas, when it mismatched


def order(repo_root, preferred: str) -> list[str]:
    """Canonical-first remote order: the checkout's canonical remote name when
    one resolves, then the caller's --remote preference, then origin, deduped."""
    try:
        from directive_queue_mcp import config as qconfig
        canon = qconfig.canonical_remote_name(Path(repo_root),
                                              Path(repo_root).resolve().name)
    except Exception:                                                # noqa: BLE001
        canon = None
    out = []
    for name in (canon, preferred, "origin"):
        if name and name not in out:
            out.append(name)
    return out


def resolve(repo_root, branch: str, *, remotes: list[str],
            expected_sha: str | None, git) -> Resolution:
    """The first remote in `remotes` whose `git ls-remote --heads` answers for
    `branch` wins; a remote that cannot answer is skipped, never fatal."""
    for remote in remotes:
        code, out = git(repo_root, "ls-remote", "--heads", remote, branch)
        if code != 0:
            continue
        sha = next((p[0] for p in (line.split() for line in out.splitlines())
                    if len(p) == 2 and p[1] == f"refs/heads/{branch}"), "")
        if not sha:
            continue
        if expected_sha is None:
            return Resolution(remote, sha, None, "")
        if sha.startswith(expected_sha):
            return Resolution(remote, sha, True, "")
        return Resolution(remote, sha, False, f"branch {branch} on {remote} "
                          f"is {sha[:7]}, PR/row head is {expected_sha[:7]}")
    return Resolution("", "", None, "")


def expected_for(repo_root, branch: str, *, scan=None) -> str | None:
    """The Head commit a queue row in this checkout's workspace recorded for
    `branch`, or None - a plain CLI verify of a branch no row tracks has
    nothing to check against."""
    try:
        from directive_queue_mcp import queue_block as qb, scanner
        scan = scan or scanner.scan_workspace
        for d in scan(Path(repo_root).parent):
            if not (d.has_queue_block and d.repo == Path(repo_root).resolve().name
                    and d.branch == branch):
                continue
            state = qb.parse(d.path.read_text(encoding="utf-8", errors="replace"))
            if state and state.head_commit:
                return state.head_commit
    except Exception:                                                # noqa: BLE001
        pass
    return None
