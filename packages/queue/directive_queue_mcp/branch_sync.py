"""
Resyncing a reused dispatch branch: merging its base in instead of Blocking it.

The pre-dispatch stale gate (agentflow_loop.stale) only Blocks a branch whose
base merge conflicts on real code; distance and queue-file conflicts no longer
hold a dispatch. This module is the other half: before the agent starts, the
harness merges the base into the reused branch's worktree under its own inline
identity, resolving the one harmless conflict kind itself - a file under
docs/directives/ whose branch side differs from the merge-base only inside the
<!-- queue:start --> ... <!-- queue:end --> block (every status write rewrites
that block on main, so a carried-older-copy conflict is bookkeeping churn and
the base's copy wins). Any other conflict - a code file, or a directive whose
prose the branch actually edited - aborts the merge and answers ok=False so
_dispatch Blocks the row rather than running on a branch that cannot merge.
Never is a half-merged worktree left behind.

The -rN carry-over: overseers cut revision branches by hand (a too-stale
`directive/foo` becomes `directive/foo-r2`), and nothing checked that the new
branch carries the old one's real commits - Decision_Telemetry's -r2 held only
queue bookkeeping while its real work sat on the un-suffixed branch. When the
reused branch name ends in `-r<N>` and the un-suffixed sibling still holds
commits touching non-queue paths that are reachable from neither the -rN tip
nor the base, that sibling is merged first, under the same rules.

`worktree._resync_branch` is a thin wrapper translating the result: ok=False
raises worktree.MergeConflictError, which service._dispatch turns into the
pushed Approved -> Blocked write.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from directive_queue_mcp import config, queue_block
from directive_queue_mcp.store import git, resolved_branch_ref

#: Queue bookkeeping lives here; a conflict set entirely inside it is
#: auto-resolvable, and a commit touching only these paths is not real work.
QUEUE_DIR = "docs/directives/"

#: The identity the harness merges a reused branch's base (or -rN sibling) in
#: under — the same `-c user.name=... -c user.email=...` inline config
#: verify.py's own throwaway-worktree merges use, so the commit never borrows
#: a repo's user config. worktree._MERGE_IDENT aliases this.
_MERGE_IDENT = ("-c", "user.name=agentflow-verify",
                "-c", "user.email=verify@agentflow.invalid")

#: An `-r<N>` revision suffix on the branch name (`directive/foo-r2`).
_RN_RE = re.compile(r"-r\d+$")


@dataclass
class SyncResult:
    """The resync outcome: `ok` False means the branch could not be merged and
    _dispatch must Block the row (`note` is the Blocked reason); ok=True with a
    note means the dispatch proceeds and the note records what happened -
    merged, carried over, or why nothing was touched."""
    ok: bool = True
    note: str = ""


def _resolve(repo_root: Path, ref: str) -> str | None:
    r = git(repo_root, "rev-parse", "--verify", "--quiet", ref)
    return r.stdout.strip() if r.returncode == 0 else None


def _touches_non_queue(repo_root: Path, sha: str) -> bool:
    """True when commit `sha` changes any path outside docs/directives/."""
    out = git(repo_root, "diff-tree", "--no-commit-id", "--name-only", "-r", sha)
    return any(p.strip() and not p.startswith(QUEUE_DIR)
               for p in out.stdout.splitlines())


def _outside_queue_block(text: str) -> str:
    """The text with the <!-- queue:start -->...<!-- queue:end --> span dropped.

    Comparing this on two versions of a directive answers "did the branch touch
    anything but the machine-managed queue block" without a second regex -
    queue_block._BLOCK_RE is the anchored pattern every queue-block caller shares.
    """
    match = queue_block._BLOCK_RE.search(text or "")
    return (text[:match.start()] + text[match.end():]) if match else (text or "")


def _queue_block_only(wt_path: Path, path: str) -> bool:
    """True when the branch's side of the conflict differs from the merge-base
    version of `path` only inside the queue block - i.e. the branch carried an
    older status write, never real edits, so taking the base's copy loses
    nothing. Stage 2 is ours, stage 1 the merge-base."""
    ours = git(wt_path, "show", f":2:{path}")
    if ours.returncode != 0:
        return False
    ancestor = git(wt_path, "show", f":1:{path}")
    base_text = ancestor.stdout if ancestor.returncode == 0 else ""
    return _outside_queue_block(ours.stdout) == _outside_queue_block(base_text)


def _merge(wt_path: Path, ref: str) -> SyncResult:
    """`git merge --no-ff --no-edit <ref>` in the worktree under the harness
    identity, with the queue-file-only auto-resolution. On any other conflict
    the merge is aborted - the worktree is left exactly as it was - and the
    result is ok=False with the full unmerged path list in the note."""
    r = git(wt_path, *_MERGE_IDENT, "merge", "--no-ff", "--no-edit", ref)
    if r.returncode == 0:
        return SyncResult()
    unmerged = [p for p in git(wt_path, "diff", "--name-only",
                             "--diff-filter=U").stdout.split() if p]
    if unmerged and all(p.startswith(QUEUE_DIR) and _queue_block_only(wt_path, p)
                        for p in unmerged):
        resolved = all(
            git(wt_path, "checkout", "--theirs", "--", p).returncode == 0
            and git(wt_path, "add", "--", p).returncode == 0
            for p in unmerged)
        if resolved and git(wt_path, *_MERGE_IDENT, "commit",
                            "--no-edit").returncode == 0:
            return SyncResult(note="; queue-file conflicts auto-resolved: "
                                   + ", ".join(unmerged))
    git(wt_path, "merge", "--abort")
    if unmerged:
        return SyncResult(ok=False, note="stale branch: code conflicts with "
                                         f"{ref}: {', '.join(unmerged)}")
    detail = (r.stderr or r.stdout or "").strip() or f"exit {r.returncode}"
    return SyncResult(ok=False,
                      note=f"not resynced: merge of {ref} failed ({detail[:120]})")


def _carry_over_ref(repo_root: Path, branch: str, base_ref: str):
    """(sibling_ref, shas) for an `-r<N>` branch's un-suffixed sibling, when the
    sibling still holds commits touching non-queue paths that are reachable
    from neither the -rN branch nor the base - the stranded-work shape. None
    for a non-revision name, a missing sibling, or a sibling whose remaining
    commits are all queue bookkeeping (a queue-only commit changes only paths
    under docs/directives/)."""
    m = _RN_RE.search(branch)
    if not m:
        return None
    sibling = branch[:m.start()]
    sib_ref = resolved_branch_ref(repo_root, sibling)
    if _resolve(repo_root, sib_ref) is None:
        return None
    out = git(repo_root, "rev-list", sib_ref, f"^{branch}", f"^{base_ref}")
    if out.returncode != 0:
        return None
    shas = out.stdout.split()
    return (sib_ref, shas) if any(_touches_non_queue(repo_root, s) for s in shas) else None


def resync(repo_root: Path, wt_path: Path | None, branch: str, base: str,
           verdict) -> SyncResult:
    """Merge `base` (and a stranded -rN sibling) into a reused dispatch branch.

    The pre-dispatch stale gate's verdict is threaded in so the merge-tree
    check runs once per dispatch; it is re-run only when the branch tip just
    moved under catch-up, or no verdict was computed at all. A verdict that is
    not ok, and any merge the harness cannot finish, answers ok=False -
    _dispatch Blocks the row on it; merges only, never a rebase, run under the
    harness's own identity before the agent starts.
    """
    if wt_path is None or not wt_path.is_dir():
        return SyncResult()
    try:
        from agentflow_loop import stale
    except ImportError:
        return SyncResult()                     # a standalone queue has no stale gate
    tip = _resolve(repo_root, branch)
    if verdict is None or getattr(verdict, "tip", "") != tip:
        verdict = stale.behind_and_conflicts(repo_root, branch, base,
                                             max_behind=config.max_behind())
    if not verdict.ok:
        return SyncResult(ok=False, note=verdict.reason)
    base_ref = getattr(verdict, "base_ref", "") or base
    sibling = _carry_over_ref(repo_root, branch, base_ref)
    if verdict.behind <= 0 and sibling is None:
        return SyncResult()                     # already even with the base: nothing to merge
    checked = git(wt_path, "branch", "--show-current").stdout.strip()
    if checked != branch:
        return SyncResult(note=f"not resynced: {wt_path.name} has "
                               f"{checked or 'a detached HEAD'} checked out")
    if git(wt_path, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return SyncResult(note="not resynced: the reused worktree has uncommitted tracked changes")
    notes: list[str] = []
    if sibling is not None:
        merged = _merge(wt_path, sibling[0])
        if not merged.ok:
            return merged
        notes.append(f"carried over {sibling[0]} into {branch} "
                     f"({len(sibling[1])} commit(s){merged.note})")
    if verdict.behind > 0:
        merged = _merge(wt_path, base_ref)
        if not merged.ok:
            return merged
        notes.append(f"resynced: merged {base_ref} into {branch} "
                     f"({verdict.behind} commits{merged.note})"
                     if merged.note else
                     f"resynced: merged {base_ref} into {branch} "
                     f"({verdict.behind} commit(s), clean)")
    return SyncResult(note="; ".join(notes))
