"""GitHub's lazy mergeable flag, settled: brief backoff retries, then a local
merge-tree answer when gh stays UNKNOWN - measured against the base the
REMOTE reports right now, never the local ref by name.

gh computes mergeability asynchronously - a fresh `gh pr view` can report
UNKNOWN for tens of seconds (AgentFlow #705, 2026-10-10: three re-checks over
30 s never left UNKNOWN, while a local `git merge-tree --write-tree` produced
a clean tree). settle() re-queries with 3/6/12 s backoff through
`seams.sleep`, and when gh still cannot say, asks the same merge-tree
plumbing pr_conflicts, stale and rfd_publish already use - but only against a
base resolved fresh from the remote (the remote_head seam's ls-remote
answer): a local `main` can lag the mirror and the mirror can lag the
canonical remote, so a clean tree against a stale local base says nothing
about the base the merge actually hits. When no fresh base can be obtained
the gh answer stands - UNKNOWN is a defer, never a merge. CONFLICTING is a
real answer - never retried, never overridden.
"""

from __future__ import annotations

import json
import time

_BACKOFF_S = (3, 6, 12)
# A remote read on the merge-gate path answers inside ~30 s or counts as a
# failed lookup: a hung ls-remote/fetch/merge-tree must never hang the gate,
# and a failed lookup is a defer, never a merge.
_GIT_TIMEOUT_S = 30


def _requery(seams, n, slug: str) -> str:
    """One `gh pr view` re-read of the mergeable field; "" on any failure."""
    args = ("pr", "view", str(n), "--json",
            "mergeable,mergeStateStatus,headRefOid")
    raw = seams.gh(*args, "--repo", slug) if slug else seams.gh(*args)
    try:
        return str((json.loads(raw) if raw else {}).get("mergeable") or "")
    except ValueError:
        return ""


def _has_commit(git, repo_root, sha) -> bool:
    """<sha> resolves to a commit object in the local object store."""
    code, out = git(repo_root, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
    return code == 0 and bool(out.split())


def _fresh_base_sha(seams, repo_root, base, git) -> str | None:
    """The sha `base` heads at on the remote right now - asked of the remote
    through the remote_head seam (ls-remote), never read off the local ref.
    The sha must be a commit object present locally - fetched through the git
    seam when absent. None whenever no fresh base can be obtained: a missing
    remote_head seam, a failed or empty lookup, an unfetchable sha."""
    remote_head = getattr(seams, "remote_head", None)
    if remote_head is None:
        return None
    try:
        sha = str(remote_head(base) or "")
    except Exception:                                            # noqa: BLE001
        return None
    if not sha:
        return None
    if _has_commit(git, repo_root, sha):
        return sha
    remotes = ["origin"]
    canon = getattr(seams, "canonical_remote", None)
    if canon is not None:
        try:
            name = str(canon() or "")
        except Exception:                                        # noqa: BLE001
            name = ""
        if name:
            remotes.insert(0, name)
    for remote in dict.fromkeys(remotes):
        try:
            git(repo_root, "fetch", "-q", remote, timeout=_GIT_TIMEOUT_S)
        except Exception:                                            # noqa: BLE001
            continue                # a remote that cannot answer in time is skipped
        if _has_commit(git, repo_root, sha):
            return sha
    return None


def _local_mergeable(seams, repo_root, base, head):
    """(base_sha, clean): the remote-fresh base sha `git merge-tree
    --write-tree` was measured against - None when no fresh base could be
    obtained - and whether the tree merged clean. Read-only plumbing; the
    working tree is never touched."""
    if repo_root is None or not base or not head:
        return None, False
    git = getattr(seams, "git", None)
    if git is None:
        return None, False
    sha = _fresh_base_sha(seams, repo_root, base, git)
    if sha is None:
        return None, False
    try:
        code, out = git(repo_root, "merge-tree", "--write-tree", sha, str(head),
                        timeout=_GIT_TIMEOUT_S)
    except Exception:                                            # noqa: BLE001
        return sha, False        # a timed-out tree is no answer - the gh value stands
    return sha, code == 0 and "CONFLICT" not in out and "<<<<<<<" not in out


def settle(view: dict, *, n, head, seams, base: str = "", slug: str = "",
           repo_root=None, attempts: int = 4, sleep=None) -> str:
    """The mergeable value to decide on.

    UNKNOWN (or empty) is re-queried up to `attempts - 1` times with the
    _BACKOFF_S delays - so attempts=4 means three re-queries after 3, 6 and
    12 s. Still unanswered: a clean merge-tree against the remote's CURRENT
    tip of `base` settles it as MERGEABLE, marks
    view["mergeable_source"] = "local-merge-tree" and records the measured
    base on view["mergeable_base_sha"] for the facts trail. No obtainable
    fresh base means no answer - gh's last value stands, an UNKNOWN a defer
    never a merge. Every other outcome is gh's own answer, returned
    unchanged. The view's mergeable field is updated to the settled value.
    """
    sleep = sleep or getattr(seams, "sleep", None) or time.sleep
    value = str(view.get("mergeable") or "")
    if value in ("", "UNKNOWN"):
        for i in range(max(0, attempts - 1)):
            delay = _BACKOFF_S[i] if i < len(_BACKOFF_S) else _BACKOFF_S[-1] * 2
            sleep(delay)
            value = _requery(seams, n, slug)
            if value not in ("", "UNKNOWN"):
                break
        if value in ("", "UNKNOWN"):
            base_sha, clean = _local_mergeable(seams, repo_root, base, head)
            if base_sha:
                view["mergeable_base_sha"] = base_sha
            if clean:
                view["mergeable"] = "MERGEABLE"
                view["mergeable_source"] = "local-merge-tree"
                return "MERGEABLE"
    if value:
        view["mergeable"] = value
    return value
