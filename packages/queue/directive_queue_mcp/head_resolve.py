"""Resolving a queue row's recorded Head commit in this checkout.

The `-> Review` write records `Head remote` beside `Head commit`: the remote
that answered for the tip, as an account/repo path (`rfd62794/agentflow`,
account_path() of its URL), never the local remote NAME - the `[origin]` note
in the log means a different remote on every install. ensure_head() is the
merge checks' fail-closed gate: a Head commit this checkout's object store
cannot see is fetched from the remote the row names (or every remotes_to_check
remote when it names none), and a sha still absent afterwards is a refusal
naming the account to fetch from - never a "not merged" verdict. An unfetched
commit is not an unmerged one (2026-10-01: org-copy `directive/*` refs sat at
main commits while the real head lived only on rfd62794, so a ref-at-main
answer told mark_done "never diverged" over work that was simply unfetched).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from directive_queue_mcp import config, store
from directive_queue_mcp.queue_state import QueueState


def account_path(url: str) -> str:
    """The `account/repo` form of a remote URL: the normalised URL's last two
    path segments, lowercased - `https://github.com/RFD/AgentFlow.git`,
    `git@github.com-personal:rfd62794/agentflow` and the matching ssh URL all
    become `rfd62794/agentflow`. A filesystem remote (a bare test repo) keeps
    its last two components - meaningless as an account, but still the same
    comparable value on every install."""
    norm = config._norm_remote_url(url).replace(":", "/")
    parts = [p for p in norm.split("/") if p]
    return "/".join(parts[-2:])


def remote_account(repo_root: Path, remote: str) -> str | None:
    """account_path() of the URL `remote` resolves to; None when git cannot
    resolve the remote (never raises)."""
    out = store.git(repo_root, "remote", "get-url", remote)
    if out.returncode != 0 or not out.stdout.splitlines():
        return None
    return account_path(out.stdout.splitlines()[0])


def _has_commit(repo_root: Path, sha: str) -> bool:
    return store.git(repo_root, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def _matching_remotes(repo_root: Path, head_remote: str) -> list[str]:
    """Local remote names whose URL's account path is `head_remote`."""
    out = store.git(repo_root, "remote")
    if out.returncode != 0:
        return []
    return [name for name in out.stdout.split()
            if remote_account(repo_root, name) == head_remote]


def ensure_head(repo_root: Path, state: QueueState) -> str | None:
    """None when `state.head_commit` is in this checkout's object store
    (fetched here when it was missing); the refusal text otherwise.

    Never raises, and never yields a verdict: every git failure lands on the
    refusal path, because an unfetched sha is not evidence the work is merged
    or unmerged - it is evidence the remote that vouched for it at the
    `-> Review` write has not been fetched on this install.
    """
    sha = state.head_commit
    if not sha or _has_commit(repo_root, sha):
        return None
    if state.head_remote:
        remotes = _matching_remotes(repo_root, state.head_remote)
    else:
        remotes = config.remotes_to_check(repo_root)
    for remote in remotes:
        try:
            store.git(repo_root, "fetch", remote, timeout=store.FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            continue
    if _has_commit(repo_root, sha):
        return None
    where = state.head_remote or "a remote this checkout does not carry"
    return (f"Head commit {sha} is only on {where} (no local remote reaches it); "
            f"fetch it before judging this row")


def ref_at_base(repo_root: Path, branch: str, base_commit: str | None,
                canonical: str | None = None) -> str | None:
    """The branch ref's tip when the ref resolves but holds nothing past
    `base_commit`; None otherwise (no ref, work of its own, or no base to
    measure against).

    The org-copy-at-main shape: a publish path fast-forwarded the remote twin
    to the bookkeeping Base commit while the real head went only to the
    canonical remote. That tip must never speak for the recorded Head commit -
    it is a mirror's stale pointer, not the work.
    """
    if not base_commit:
        return None
    ref = (canonical and store.canonical_ref(repo_root, canonical, branch)) \
        or store.resolved_branch_ref(repo_root, branch)
    tip = store.git(repo_root, "rev-parse", "--verify", "--quiet", ref)
    if tip.returncode != 0 or not tip.stdout.strip():
        return None
    count = store.git(repo_root, "rev-list", "--count",
                      f"{base_commit}..{tip.stdout.strip()}")
    if count.returncode != 0 or count.stdout.strip() != "0":
        return None
    return tip.stdout.strip()
