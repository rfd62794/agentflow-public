"""Base commit derivation for queue rows that have none recorded.

A directive's `Base commit` row is the ruler already_on_main and mark_done
measure a landing against: without it `verdict` answers "none" outright, so a
row with real work can never prove it landed. Fresh dispatches record the
commit the worktree was cut from, but rows reached In progress, Review or
Blocked by other roads - a self-claiming assignee, a retry on a branch cut
before the row existed, a human's own write - carry nothing to measure.

The derivations here are deliberately conservative: a shape git cannot prove
is a refusal, never a guess. `derive_base` is the pure answer - (sha, how) or
(None, reason), and it never raises. `guarded` carries the one invariant every
write path shares - never overwrite a recorded Base commit - as an assertion a
later caller cannot forget. `target_ref` and `branch_tip` resolve the refs a
derivation measures by, with the same canonical-first narrowing is_merged and
remote_review_tip already make.
"""

from __future__ import annotations

from pathlib import Path

from directive_queue_mcp import config
from directive_queue_mcp import queue_block as qb


def derive_base(repo_root: Path, tip: str, into_ref: str) -> tuple[str | None, str]:
    """The commit `tip`'s work started from, measured against `into_ref`.

    Returns (sha, how) on a derivation, (None, reason) on a refusal - never
    raises, so a caller can offer the result straight to a log line or a probe
    report. `tip` and `into_ref` may be any rev git resolves (a sha, a branch,
    a remote-tracking ref).

    When `tip` is not an ancestor of `into_ref`, the base is the fork point:
    `git merge-base tip into_ref`. When `tip` is already an ancestor the plain
    merge-base is `tip` itself and measures nothing - the work entered through
    a merge, so the base is `git merge-base tip M^1` where M is the oldest
    merge on `into_ref`'s first-parent chain whose ancestry contains `tip`
    (the last line of `git rev-list --ancestry-path --first-parent --merges
    tip..into_ref`). No such merge - a fast-forwarded tip, or `tip` on the
    first-parent chain itself - is a refusal: there is no boundary to record.
    A derivation equal to `tip` is refused outright: it would measure zero.
    """
    from directive_queue_mcp import store
    try:
        resolved = store.git(repo_root, "rev-parse", "--verify", "--quiet",
                             f"{tip}^{{commit}}")
        tip_sha = resolved.stdout.strip() if resolved.returncode == 0 else ""
        if not tip_sha:
            return None, f"{tip} does not resolve to a commit"
        resolved = store.git(repo_root, "rev-parse", "--verify", "--quiet",
                             f"{into_ref}^{{commit}}")
        if resolved.returncode != 0 or not resolved.stdout.strip():
            return None, f"{into_ref} does not resolve to a commit"
        merged = store.git(repo_root, "merge-base", "--is-ancestor", tip, into_ref)
        if merged.returncode != 0:
            base = store.git(repo_root, "merge-base", tip, into_ref)
            how = f"merge-base of {tip} and {into_ref}"
        else:
            merges = store.git(repo_root, "rev-list", "--ancestry-path",
                               "--first-parent", "--merges", f"{tip}..{into_ref}")
            chain = merges.stdout.strip().splitlines() if merges.returncode == 0 else []
            if not chain:
                return None, (f"{tip} is already on {into_ref} with no merge commit "
                              "to measure against (a fast-forward, or tip on its "
                              "first-parent chain)")
            oldest = chain[-1]
            base = store.git(repo_root, "merge-base", tip, f"{oldest}^1")
            how = f"merge-base of {tip} and {oldest}^1"
        sha = base.stdout.strip().splitlines()[0] \
            if base.returncode == 0 and base.stdout.strip() else ""
        if not sha:
            return None, f"{how} did not resolve"
        if sha == tip_sha:
            return None, f"{how} is the tip itself - nothing to measure"
        return sha, how
    except Exception as exc:                                        # noqa: BLE001
        return None, f"base derivation failed: {exc}"


def guarded(repo_root: Path, current: qb.QueueState, tip: str, into_ref: str
            ) -> tuple[str | None, str]:
    """derive_base for the write paths that may only fill an EMPTY Base commit.

    "Never overwrite a recorded base" is the one invariant every caller
    shares; keeping it here as an assertion means a call site that forgot to
    check `current.base_commit` trips loudly instead of writing over the
    ruler. The early return behind it keeps a -O-stripped assert honest too -
    a recorded base always answers (None, ...) and nothing is overwritten
    either way.
    """
    assert not current.base_commit, \
        f"derive only when no Base commit is recorded (have {current.base_commit})"
    if current.base_commit:
        return None, f"Base commit already recorded ({current.base_commit})"
    return derive_base(repo_root, tip, into_ref)


def target_ref(repo_root: Path, into: str, canon: str | None = None) -> str:
    """The ref a derivation measures `into` by - the merge target's own ref.

    The copy of record's tracking ref when this checkout names one (the same
    narrowing is_merged's `canonical=` makes), else the first remote-tracking
    ref carrying `into`, else the bare name - the same fallback shape
    is_merged's measured-ref pick ends on.
    """
    from directive_queue_mcp import store
    canon = canon or config.canonical_remote_name(repo_root, repo_root.name)
    if canon:
        ref = store.canonical_ref(repo_root, canon, into)
        if ref:
            return ref
    refs = store.remote_tracking_refs(repo_root, into)
    return refs[0] if refs else into


def branch_tip(repo_root: Path, branch: str, canon: str | None = None) -> str:
    """The ref a derivation measures `branch` by - the copy of record's
    tracking ref when this checkout names one, else resolved_branch_ref's own
    pick (the multi-remote order commits_beyond already measures by)."""
    from directive_queue_mcp import store
    canon = canon or config.canonical_remote_name(repo_root, repo_root.name)
    return (canon and store.canonical_ref(repo_root, canon, branch)) \
        or store.resolved_branch_ref(repo_root, branch)
