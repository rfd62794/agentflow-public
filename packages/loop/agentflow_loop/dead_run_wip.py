"""Checkpoint a dead run's worktree to wip/<slug> on origin before it Blocks.

A dispatched run that dies can leave the only copy of its work on one machine:
uncommitted files, or commits that were never pushed (2026-09-30 - salvage
commit ffd3047e sat in a tower worktree with nothing off that machine holding
it, because the guarded push only fires when origin already carries the
directive branch).

Before the tick marks such a run Blocked it checkpoints the worktree here:

- uncommitted changes land through handoff._commit_wip - the same commit the
  old _salvage_dead_worktree and smart-kill's autosave make, never a second
  implementation;
- the directive branch itself keeps kill._push_existing's push - since the
  2026-10-26 rollback-hardening directive that MAY create a `directive/`
  ref on the canonical remote when the remote never saw the branch;
- and the worktree HEAD is pushed to refs/heads/wip/<slug>, a namespace
  dispatch never writes, so the saved work survives the machine and any
  overseer can see where it is.

Never a force-push, never a ref outside wip/, and strictly best-effort: the
caller swallows any failure so the Block always lands. Pruning the wip
branches is a human's batch `git push origin --delete`, by design.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime
from types import SimpleNamespace

#: The junk a dead run's worktree can hold that the salvage commit must never
#: stage: a literal Windows-reserved `nul` file a stray redirect can create,
#: this repo's own `.devin-scratch/` convention, and half-written temp files.
SALVAGE_EXCLUDE = ("nul", ".devin-scratch", "*.tmp")


@dataclasses.dataclass(frozen=True)
class Checkpoint:
    """What one dead run's worktree checkpoint produced."""
    wip_branch: str | None   # 'wip/<slug>' the push targeted; None when refused/absent
    sha: str | None          # the worktree HEAD after the commit step; None when unknown
    pushed: bool             # True only when origin accepted refs/heads/wip/<slug>
    note: str                # the short Blocked-note segment; '' when nothing was done


def _wip_ref(slug: str) -> str | None:
    """'refs/heads/wip/<slug>' when the slug is a safe refname tail, else None.

    The refspec is built by hand, so refuse anything that could resolve outside
    the wip/ namespace: '..' traversal, a ':' that would split the refspec a
    second time, and the rest of git's refname punctuation."""
    if (not slug or slug.startswith(("/", "-", ".")) or slug.endswith(("/", "."))
            or slug.endswith(".lock") or ".." in slug or "//" in slug or "@{" in slug
            or any(c in slug for c in " ~^:?*[\\")
            or any(ord(c) < 32 or ord(c) == 127 for c in slug)):
        return None
    return f"refs/heads/wip/{slug}"


def _ahead_of_origin(worktree, branch: str, seams) -> bool:
    """True when the worktree's HEAD holds commits origin/<branch> lacks - the
    ffd3047e case: committed locally, never pushed. A missing or unreadable
    remote-tracking ref counts as unpushed (origin may not carry the branch)."""
    code, _ = seams.git(worktree, "merge-base", "--is-ancestor", "HEAD",
                        f"origin/{branch}")
    return code != 0


def checkpoint(settings, repo: str, file: str, branch, now: datetime,
               seams=None) -> Checkpoint:
    """Commit the dead run's worktree WIP and push its HEAD to wip/<slug>.

    `seams` follows the _salvage_dead_worktree convention - worktrees_root(),
    git(path, *args) -> (code, out) and push(repo, url, refspec, gh_user) ->
    (ok, detail) - so tests inject fakes and nothing touches a real remote.
    """
    from agentflow_loop import handoff, kill, pushing
    branch = str(branch or "")
    if not branch:
        return Checkpoint(None, None, False, "")
    if seams is None:
        seams = SimpleNamespace(
            worktrees_root=lambda: kill._worktrees_root(settings),
            git=kill._git, push=pushing.push)
    slug = branch.split("/", 1)[-1]
    wip = f"wip/{slug}"
    worktree = seams.worktrees_root() / f"{repo}--{slug}"
    if not worktree.is_dir():
        return Checkpoint(wip, None, False, "no worktree to checkpoint")
    save = handoff._commit_wip(
        repo, branch, now, seams,
        message=f"WIP (salvaged, suite not run): {file}",
        exclude=SALVAGE_EXCLUDE)
    code, out = seams.git(worktree, "rev-parse", "HEAD")
    sha = out.strip() if code == 0 else ""
    if save == "committed":
        # The directive branch keeps kill._push_existing's push: canonical's
        # copy is updated when it already carries the branch, and a
        # directive/ branch the remote never saw is created there - the
        # autosave must never be commit-only (2026-10-26 directive).
        kill._push_existing(settings, repo, branch, seams)
    bits = ["wip commit failed"] if save == "failed" else []
    if save != "committed" and not _ahead_of_origin(worktree, branch, seams):
        return Checkpoint(wip, sha or None, False, "; ".join(bits))
    ref = _wip_ref(slug)
    if ref is None:
        bits.append(f"{wip} NOT pushed: branch name escapes wip/")
        return Checkpoint(None, sha or None, False, "; ".join(bits))
    ok, detail = seams.push(worktree, "origin", f"HEAD:{ref}", None)
    if ok:
        bits.append(f"{wip}@{sha[:7]} pushed")
    else:
        bits.append(f"wip committed {sha[:7]}, NOT pushed: {str(detail)[:80]}")
    return Checkpoint(wip, sha or None, ok, "; ".join(bits))
