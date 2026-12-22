"""The `Depends on` gate: which of a directive's prerequisites are still unmet.

Ordering used to live in prose ("HOLD until X merges") that only a human read, so
an approval dispatched immediately. `unmet` is the check every dispatch path and
the tick share: a dependency is satisfied when its queue status is Done, or when
it is in Review with a branch that has genuinely merged (worktree.merged — an
ancestor tip alone is not enough; the branch must carry a commit of its own).

A dependency is a filename in the same repo's docs/directives/, or
`OtherRepo:file.md` for a cross-repo gate. A missing file is reported, never
silently satisfied — a typo'd dependency must not quietly open the gate.

The rules (held, _dep_cycle, unmet) are pure and live in
agentflow_core.domain.gates since Core_Extract (layered migration step 1). This
module keeps the real seams - store/worktree/config reads - and an unmet() that
defaults to them, so every caller's `gates.unmet(...)` call is unchanged.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agentflow_core.domain import gates as _core
from agentflow_core.domain.gates import _dep_cycle, held  # noqa: F401
from directive_queue_mcp import config, merge_evidence, store, worktree


def _canonical_merged(repo_root, branch: str, into: str, base_commit=None) -> bool:
    """worktree.merged narrowed to the dep repo's canonical remote when it has
    one - the gate's merged? question obeys the same copy of record mark_done
    does (Canonical_Remote_Directive item c)."""
    root = Path(repo_root)
    return worktree.merged(root, branch, into, base_commit,
                           canonical=config.canonical_remote_name(root, root.name))


def _canonical_verdict(repo_root, state, text: str, into: str):
    """merge_evidence.evidence narrowed to the dep repo's canonical remote -
    the Review-dep gate's merged? question measured on the dep's recorded
    Head commit, the only evidence that survives a deleted-after-merge
    branch (the worktree.merged live-ref check read it as unmerged forever)."""
    root = Path(repo_root)
    return merge_evidence.evidence(
        root, state, into,
        canonical=config.canonical_remote_name(root, root.name),
        directive_text=text)


def _canonical_commit_merged(repo_root, commit: str, into: str) -> bool:
    """store.is_commit_merged under the same canonical narrowing - the sha a
    Superseded dep's evidence names is measured against the dep repo's copy
    of record, the same ref the supersede gate verified it against."""
    root = Path(repo_root)
    return store.is_commit_merged(root, commit, into,
                                  canonical=config.canonical_remote_name(root, root.name))


def default_seams() -> SimpleNamespace:
    """The real filesystem/git operations, injectable so tests never touch a live queue."""
    return SimpleNamespace(
        read_state=lambda path: store.read_state(path) if Path(path).is_file() else None,
        read_text=lambda path: Path(path).read_text(encoding="utf-8")
        if Path(path).is_file() else "",
        default_branch=store.default_branch,
        merged=_canonical_merged,
        verdict=_canonical_verdict,
        commit_merged=_canonical_commit_merged,
    )


def offline_seams() -> SimpleNamespace:
    """The advisory-read seams: no fetches, a Review-dep verdict reads unknown.

    default_seams' verdict runs bounded `git fetch`es per dependency
    (merge_evidence.evidence's once-per-remote policy plus ensure_head's
    recorded-sha fetch) - correct for mark_done and dispatch gating, wrong
    for a read-only digest that evaluates every Approved row's `Depends on`
    in one pass. Measured 2026-11-16: `agentflow decisions` spent 173s
    inside pending() on workspace fetches. An advisory read that cannot
    prove a dep merged simply keeps it held - the digest lists "waiting on
    X" either way. merged and commit_merged are local-refs only already
    (worktree.merged / store.is_commit_merged never fetch), so the offline
    gate answers everything a local clone can prove and reads verdict
    "unknown" - never "merged" - for the rest."""
    def merged(repo_root, branch: str, into: str, base_commit=None) -> bool:
        # worktree.merged is local-refs only (is_merged + the carries-own-work
        # check) - identical to _canonical_merged, kept so the offline gate
        # never downgrades a queue-bookkeeping-only branch to "met".
        root = Path(repo_root)
        return worktree.merged(root, branch, into, base_commit,
                               canonical=config.canonical_remote_name(root, root.name))

    def commit_merged(repo_root, commit: str, into: str) -> bool:
        root = Path(repo_root)
        return store.is_commit_merged(root, commit, into,
                                      canonical=config.canonical_remote_name(root, root.name))

    def verdict(repo_root, state, text: str, into: str):
        return merge_evidence.MergeVerdict(
            "unknown", reason="offline read - no fetch for an advisory gate")

    return SimpleNamespace(
        read_state=lambda path: store.read_state(path) if Path(path).is_file() else None,
        read_text=lambda path: Path(path).read_text(encoding="utf-8")
        if Path(path).is_file() else "",
        default_branch=store.default_branch,
        merged=merged,
        verdict=verdict,
        commit_merged=commit_merged,
    )


def unmet(repo: str, state, workspace, seams=None, *, file: str | None = None) -> list[str]:
    """agentflow_core.domain.gates.unmet, with the real seams when none are given."""
    return _core.unmet(repo, state, workspace, seams or default_seams(), file=file)


def illegal_status(repo: str, state, workspace, seams=None) -> list[str]:
    """agentflow_core.domain.gates.illegal_status, with the real seams when none are given."""
    return _core.illegal_status(repo, state, workspace, seams or default_seams())
