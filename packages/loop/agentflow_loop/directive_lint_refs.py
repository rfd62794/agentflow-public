"""Ref resolution for the lint checks: `_ref_sha` and `_resolved_ref`.

Split out of directive_lint_checks.py (2026-10-04) to keep that module under
the architecture size ratchet (docs/architecture/violations-baseline.txt's
600-line guard): `_resolved_ref` growing from local-first/origin-fallback
into a newest-of-local/every-remote pick with an optional fast-forward is
the change that would have pushed it over. directive_lint_checks imports
both names back, so `dlc._resolved_ref`, `directive_lint`'s re-export, and
every sibling checks module importing from `directive_lint_checks` keep
working unchanged. A leaf module — it must never import directive_lint, or
the deliberate late-import registration loop turns into a real cycle.
"""

from __future__ import annotations

from pathlib import Path


def _ref_sha(git, repo_root: Path, ref: str) -> str | None:
    """The sha `ref` resolves to, or None when git cannot resolve it."""
    code, out = git(repo_root, "rev-parse", "--verify", "--quiet", ref)
    return out.strip().splitlines()[0] if code == 0 and out.strip() else None


def _remotes(git, repo_root: Path) -> list[str]:
    """The remote names `git remote` lists, or the origin/upstream pair when
    the command fails or lists nothing."""
    code, out = git(repo_root, "remote")
    names = [line.strip() for line in (out or "").splitlines() if line.strip()]
    return names if code == 0 and names else ["origin", "upstream"]


def _remote_rank(remote: str, remotes: list[str]) -> int:
    """Tie-break order between diverged remote-tracking refs: origin first,
    then upstream, then the rest in `git remote` order."""
    if remote == "origin":
        return 0
    if remote == "upstream":
        return 1
    return 2 + remotes.index(remote)


def _is_ancestor(git, repo_root: Path, older: str, newer: str) -> bool:
    """`git merge-base --is-ancestor` between two shas — True only on exit 0."""
    code, _out = git(repo_root, "merge-base", "--is-ancestor", older, newer)
    return code == 0


def _resolved_ref(git, repo_root: Path, ref: str, *, ff: bool = False) -> str | None:
    """`ref` as a name git can take — the NEWEST of the local ref and every
    remote-tracking `refs/remotes/<remote>/<ref>`, or None when nothing
    resolves anywhere (a branch that was never cut is "not stale", per
    `_branch_staleness`).

    Newest: a candidate whose sha is an ancestor of another's
    (`git merge-base --is-ancestor`) drops out and the descendant stands.
    Among diverged survivors a remote-tracking ref beats the local one — the
    publisher's view; a stale `refs/heads/<ref>` left behind by an old
    dispatch worktree must never be what the lint measures. Origin beats
    upstream beats the rest in `git remote` order. A same-sha tie keeps the
    bare local name. The return is a name git can take: `ref` when the local
    ref wins, else `<remote>/<ref>`.

    `ff=True` (the directive's `Branch` ref only — never the base): when a
    remote-tracking ref won and the local ref exists behind it, one
    best-effort `git fetch . <remote>/<ref>:<ref>` fast-forwards the local
    ref. Non-forced: git itself refuses a non-fast-forward and a branch a
    worktree has checked out, and any non-zero exit is ignored — the check
    still measures the remote-tracking ref. A diverged local ref is never
    rewritten.
    """
    remotes = _remotes(git, repo_root)
    local_sha = _ref_sha(git, repo_root, ref)
    # sha -> (tie rank, remote or None, display name): equal tips are one
    # candidate and the lower rank keeps its name — the bare local name first,
    # then origin, upstream, then `git remote` order.
    candidates: dict[str, tuple[int, str | None, str]] = {}
    if local_sha is not None:
        candidates[local_sha] = (0, None, ref)
    for remote in remotes:
        sha = _ref_sha(git, repo_root, f"refs/remotes/{remote}/{ref}")
        if sha is None:
            continue
        rank = 1 + _remote_rank(remote, remotes)
        if sha not in candidates or rank < candidates[sha][0]:
            candidates[sha] = (rank, remote, f"{remote}/{ref}")
    if not candidates:
        return None
    survivors = [
        (rank, remote, name, sha)
        for sha, (rank, remote, name) in candidates.items()
        if not any(_is_ancestor(git, repo_root, sha, other)
                   for other in candidates if other != sha)
    ]
    # Diverged survivors: a remote-tracking ref wins over the local name.
    remote_left = [s for s in survivors if s[1] is not None]
    _rank, remote, name, sha = min(remote_left or survivors, key=lambda s: s[0])
    if remote is not None and ff and local_sha is not None \
            and _is_ancestor(git, repo_root, local_sha, sha):
        git(repo_root, "fetch", ".", f"{remote}/{ref}:{ref}")
    return name
