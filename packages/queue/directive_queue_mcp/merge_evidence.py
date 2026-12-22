"""One recorded-head-verified answer to "did this row's work land on `into`?".

On 2026-10-03 22:36 `agentflow-tick` moved Merge_Evidence_Ancestry_Verified
from Blocked to Review as "already merged at dd0d3018" - an unrelated lint
commit on main whose message matched the row's branch name, while the row's
recorded Head commit 00dfa855 was never an ancestor of main. Two root causes
this module exists to kill:

- `store.is_merged` used to answer "merged" for a deleted branch when any
  merge commit on the target named it (`git log --merges -F --grep=<branch>`).
  Message matching is not evidence; that fallback is gone.
- `service.landed_sha` returned `head_resolve.ensure_head`'s refusal text as
  if it were a proving sha, and the tick wrote that text into the Review
  note. An unfetched head is "cannot tell", never "merged".

MergeVerdict + evidence() are the judge the tick's probes delegate to. This
module is a thin layer over already_on_main - the proofs live there
(work_commit, effective_tip, contained, verdict, the same reductions
mark_done uses), the ref plumbing in store, the recorded-head fetch in
head_resolve. Nothing here re-derives them, and nothing here writes: pure
in, pure out - no queue writes, no status changes, no Head-commit writes
from inside evidence().

The contract:

- The recorded `Head commit` row is the measured object, reduced through
  work_commit exactly the way mark_done reduces it, so the two agree. A row
  with no recorded head is measured by its branch's effective_tip - a
  trailing queue-only commit can never speak for the work under it. A
  branch name, a ref's mere existence, or a commit message is never a
  measured head.
- `merged` means real ancestry (is_commit_merged on the target's remote-
  tracking refs), or the one remaining non-ancestry proofs: already_on_main's
  exact merge-tree containment for squash merges (`squash_contained`), and
  its scope-file proof for work that landed under another branch (`landed`).
- Anything that cannot be proven answers `unknown`, never a guess either
  way: an unfetchable recorded head, a recorded head with no work of its
  own, an unmeasurable merge target, a recorded ref that yields nothing to
  measure. Callers must not turn unknown into a transition - the tick logs
  one line and skips the row.
- Fetching is bounded so a queue sweep cannot storm: the target's tracking
  ref is refreshed once, the branch ref is fetched at most once per
  configured remote, and the recorded sha goes through ensure_head's own
  bounded fetch. No `git fetch --all`, no retry loops.

`evidence()` never raises: a proof that itself fails answers kind="unknown"
with the exception in `reason`.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from directive_queue_mcp import already_on_main, config, head_resolve, store
from directive_queue_mcp import queue_block as qb


@dataclass(frozen=True)
class MergeVerdict:
    """One row's merge state, decided once.

    `kind` is "merged" (the proving commit is on - or already inside - the
    target), "unmerged" (measured and not there), or "unknown" (the evidence
    itself could not be gathered; a caller that moves a row on unmerged must
    not move on unknown). `sha` is the proving commit for merged, the
    measured head otherwise. `how` names the proof: "ancestor" (the measured
    commit is in the target's history), "squash_contained" (already_on_main's
    exact merge-tree containment - a squash merge leaves no ancestry), or
    "landed" (the scope-file proof: the work reached the target under another
    branch). `reason` is the human line callers may surface verbatim.
    """

    kind: str
    sha: str = ""
    how: str = ""
    reason: str = ""


# --- the bounded fetch policy --------------------------------------------------


def _fetch_remotes(repo_root: Path, canonical: str | None) -> list[str]:
    """The configured remotes, canonical first - the order the bounded fetches
    try, so the copy of record answers first."""
    remotes = config.remotes_to_check(repo_root)
    if canonical:
        remotes = [canonical, *(r for r in remotes if r != canonical)]
    return remotes


def _refresh_target(repo_root: Path, into: str, canonical: str | None) -> None:
    """The one target-side refresh evidence() allows itself - exactly the
    helpers the probes used before it: canonical's named copy alone when set,
    else newest_main_ref's pass over the configured remotes. These run on
    store.git rather than the injected seam: a test seam fakes the measured
    reads, the refresh itself stays the real plumbing. A dead remote is not a
    verdict - the measurement below reads whatever refs exist."""
    try:
        if canonical:
            store.canonical_main_ref(repo_root, canonical, into)
        else:
            store.newest_main_ref(repo_root, config.remotes_to_check(repo_root),
                                  into)
    except Exception:                                                    # noqa: BLE001
        pass


def _fetch_branch(repo_root: Path, branch: str, remotes: list[str], git) -> None:
    """`git fetch <remote> refs/heads/<branch>`, once per remote until one
    takes it - a branch can be deleted on one remote and live on another.
    Bounded: each remote tried at most once, no `fetch --all`, no retries."""
    for remote in remotes:
        try:
            got = git(repo_root, "fetch", remote, f"refs/heads/{branch}",
                      timeout=store.FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if got.returncode == 0:
            return


# --- ref plumbing, all through store's own resolvers ----------------------------


def _branch_ref(repo_root: Path, canonical: str | None, branch: str,
                git) -> str | None:
    """The branch's resolved ref when it names a commit in this object store,
    else None: canonical's own tracking copy when named and carried, then
    resolved_branch_ref's remote-first pick - the same resolution
    already_on_main judges the row's Branch row by."""
    ref = (canonical and store.canonical_ref(repo_root, canonical, branch)) \
        or store.resolved_branch_ref(repo_root, branch)
    if git(repo_root, "rev-parse", "--verify", "--quiet", ref).returncode == 0:
        return ref
    return None


def _target_exists(repo_root: Path, into: str, canonical: str | None,
                   git) -> bool:
    """Some ref `into` is measured against names a commit in this object
    store - the same target resolution is_commit_merged and contained use."""
    if canonical:
        targets = [store.canonical_ref(repo_root, canonical, into) or into]
    else:
        targets = store.remote_tracking_refs(repo_root, into) or [into]
    return any(git(repo_root, "rev-parse", "--verify", "--quiet",
                   f"{target}^{{commit}}").returncode == 0
               for target in targets)


# --- the measurement -----------------------------------------------------------


def _measure(repo_root: Path, state, head: str, into: str,
             canonical: str | None, git) -> MergeVerdict:
    """The verdict for one measured commit - the recorded head's work commit
    or the branch's effective tip.

    Ancestor first, then already_on_main's squash containment; anything else
    is unmerged. A branch ref that is gone everywhere names the lost-work
    shape rather than answering quietly - the recorded head not being on the
    target is possible force-push or lost work, and a human should see it."""
    if not _target_exists(repo_root, into, canonical, git):
        return MergeVerdict("unknown", sha=head,
                            reason=f"merge target {into} resolves to no commit "
                                   "here - cannot measure")
    if store.is_commit_merged(repo_root, head, into, canonical=canonical):
        return MergeVerdict("merged", sha=head, how="ancestor",
                            reason=f"{head[:12]} is an ancestor of {into}")
    tip = already_on_main.contained(repo_root, head, into, canonical)
    if tip:
        return MergeVerdict(
            "merged", sha=tip, how="squash_contained",
            reason=f"{into}'s tip {tip[:12]} already contains {head[:12]} - "
                   "a squash merge leaves no ancestry")
    branch = getattr(state, "branch", None)
    if branch and not store.branch_exists(repo_root, branch):
        return MergeVerdict(
            "unmerged", sha=head,
            reason=f"branch {branch} deleted; recorded head {head[:12]} is "
                   f"not on {into} - possible force-push or lost work, "
                   "surface to a human")
    return MergeVerdict("unmerged", sha=head,
                        reason=f"{head[:12]} is not an ancestor of {into} and "
                               "not contained by it")


def _measured_head(repo_root: Path, state, head: str, into: str,
                   canonical: str | None, text: str, git) -> MergeVerdict:
    """The recorded-head path: the object must exist here (ensure_head's
    refusal is the unknown reason verbatim - an unfetched commit is never a
    verdict either way), then work_commit reduces it to the row's own work
    commit exactly the way mark_done reduces it, so the two agree. A recorded
    head carrying no work of its own (a docs/coverage-only commit, queue
    bookkeeping) is unmeasurable - unknown, never merged."""
    refused = head_resolve.ensure_head(repo_root, state)
    if refused:
        return MergeVerdict("unknown", sha=head, reason=refused)
    measured = already_on_main.work_commit(
        repo_root, head, getattr(state, "base_commit", None), text,
        into=into, canonical=canonical, tip_on_target_ok=True)
    if measured is None:
        return MergeVerdict(
            "unknown", sha=head,
            reason=f"recorded Head commit {head[:12]} carries no work of its "
                   "own past Base - a docs-only or bookkeeping commit cannot "
                   "prove a landing")
    return _measure(repo_root, state, measured, into, canonical, git)


def _judge(repo_root: Path, state, into: str, canonical: str | None,
           text: str, git, refresh: bool = True) -> MergeVerdict:
    branch = getattr(state, "branch", None)
    if refresh:
        _refresh_target(repo_root, into, canonical)
    if branch and refresh:
        _fetch_branch(repo_root, branch, _fetch_remotes(repo_root, canonical),
                      git)

    head = getattr(state, "head_commit", None)
    if head:
        return _measured_head(repo_root, state, head, into, canonical, text,
                              git)

    ref = branch and _branch_ref(repo_root, canonical, branch, git)
    if ref:
        # No recorded head: the branch's effective tip is the measured head.
        measured = already_on_main.effective_tip(
            repo_root, ref, getattr(state, "base_commit", None), text,
            into=into, canonical=canonical)
        if measured is not None:
            return _measure(repo_root, state, measured, into, canonical, git)

    # Nothing left to measure - the file's own scope-diff proof is the only
    # evidence left (a landing that reached the target under another branch).
    landed = already_on_main.verdict(repo_root, state, into, canonical, text)
    if landed.kind in already_on_main.PROVING:
        return MergeVerdict("merged", sha=landed.sha, how="landed",
                            reason=landed.reason)
    if ref:
        return MergeVerdict("unknown",
                            reason=landed.reason or
                            f"branch {branch} resolved but carried no "
                            "measurable work past Base")
    return MergeVerdict("unmerged",
                        reason=landed.reason or
                        "no Head commit and no resolvable branch ref - "
                        "nothing was recorded and nothing landed")


def merged_tip(repo_root: Path, state, branch_tip: str, work_sha: str | None,
               into: str, canonical: str | None = None,
               text: str = "") -> bool:
    """The merge-commit shape mark_done's "never diverged" refusals could not
    see: the row's branch ref sits on a commit that IS on `into` ("the branch
    tip is a main commit"). True only when that tip is itself merge evidence
    for this row's work:

    - off `into`'s first-parent chain, the tip reached the target under a
      merge commit's second parent - but only while the tip carries this
      row's measured work (a bookkeeping-only tip merged --no-ff, like a
      queue status commit, is still never-diverged);
    - ON the first-parent chain the tip reads as an ordinary main commit -
      "never diverged" - unless the tip is itself a merge commit whose
      merged-in side carries work past Base. A remote branch ref can
      legitimately sit on the row's own merge commit (safe_merge publishes
      the verified merged head onto the branch for gh --match-head-commit),
      and a recorded Head commit must sit inside that merged-in side - a
      merge whose second parent does not contain the recorded head is
      another row's merge, never this row's evidence.

    Only Review/Blocked rows may use either path - any other status keeps the
    refusal byte-for-byte, as does a tip that is merely an old main commit
    (not a merge, no measured work). Both paths need the directive's declared
    scope: without one "work" is unattributable - any non-docs commit on an
    unrelated merge would read as this row's, so a ref parked on another
    PR's merge or synced to main's tip would close a row that never landed.
    Every git failure answers False - never a close on doubt. Pure in, pure
    out: no queue writes."""
    if getattr(state, "status", "") not in ("Review", "Blocked"):
        return False
    base = getattr(state, "base_commit", None)
    if not branch_tip or branch_tip == base:
        return False                          # parked at Base: nothing merged
    if not already_on_main.scope_paths(text):
        return False                          # unscoped: the tip's "work" is
                                              # unattributable to this row
    try:
        if not store.is_commit_merged(repo_root, branch_tip, into,
                                      canonical=canonical):
            return False                      # the tip is not a main commit at all
        if not store.is_on_first_parent_chain(repo_root, branch_tip, into):
            return work_sha is not None       # under a merge's second parent + work
        if store.git(repo_root, "rev-parse", "--verify", "--quiet",
                     f"{branch_tip}^2").returncode != 0:
            return False                      # a plain main commit is never diverged
        head = getattr(state, "head_commit", None)
        if head and store.git(repo_root, "merge-base", "--is-ancestor",
                              head, f"{branch_tip}^2").returncode != 0:
            return False                      # the merged-in side never carried
                                              # the recorded head: not this merge
        return already_on_main.work_commit(
            repo_root, f"{branch_tip}^2", base, text, into=into,
            canonical=canonical) is not None
    except Exception:                                           # noqa: BLE001
        return False


def evidence(repo_root: Path, state: qb.QueueState, into: str,
             canonical: str | None = None, *,
             directive_text: str = "", git=None,
             refresh: bool = True) -> MergeVerdict:
    """Did this row's work land on `into`? The one question, answered once.

    `repo_root` is any checkout of the repo the row's objects live in (a
    worktree's main checkout). `state` is the parsed queue block - a
    queue_block.QueueState or anything shaped like one; the fields read are
    `branch`, `head_commit`, `base_commit` and `head_remote` - the recorded
    Head commit itself is authoritative and is never re-pointed at a tip
    discovered later. `into` is the merge target's branch name ("main");
    `canonical` narrows measurement to the repo's copy of record when it
    names one. `directive_text` is the full file for the scope-file proof -
    only reachable when the recorded evidence proves nothing. `git` is a
    store.git-shaped seam for tests.

    Returns MergeVerdict, never raises. Fetching per call is bounded: the
    target's tracking ref once, the recorded branch ref at most once per
    configured remote, and the recorded sha through head_resolve.ensure_head.

    `refresh=False` skips the target refresh and the branch fetch: the caller
    (a batch sweep that already fetched every remote of this repo once) owns
    freshness, so N rows cost one fetch round instead of N. The measurement
    itself - which refs are read, which proofs run - is unchanged.
    """
    git = git or store.git
    try:
        return _judge(Path(repo_root), state, into, canonical,
                      directive_text, git, refresh)
    except Exception as exc:                                            # noqa: BLE001
        return MergeVerdict("unknown",
                            reason=f"the merge evidence itself failed ({exc})")
