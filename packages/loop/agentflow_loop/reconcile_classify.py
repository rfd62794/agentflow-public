"""Main reconcile classifier: a pure decide-what-to-do layer for local main,
the canonical remote and the ff-only mirrors.

docs/superpowers/specs/2026-10-04-main-reconcile.md sections 2-3 are the
contract. On 2026-10-04 the laptop's canonical (origin) and mirror (forkcopy)
diverged both ways (`rev-list --left-right --count` = 12 10): three writers
rebase unpublished commits per remote - a fresh hash each time - and the
mirror push is a plain non-ff `push main:main` rejected forever once the
mirror holds one commit origin lacks. Nothing in the code could answer "how
do local main, canonical and each mirror relate"; this module is that
answer, kept pure so the executor (Main_Reconcile_Step_Directive) stays thin.

Pure on the same seam as death_classifier: the caller gathers Facts from one
`git fetch --all --prune` plus rev-list/cherry/status reads; nothing here
touches git, the filesystem, the network or the clock, and plan() is
deterministic - the same Facts always yields the same Action list. No
Action.kind for force, reset or delete exists: this layer cannot even name
a history rewrite.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


@dataclass(frozen=True)
class SideCommit:            # a commit present on one side and not the other
    sha: str
    subject: str
    paths: tuple[str, ...]   # repo-relative, forward slashes
    is_merge: bool = False
    patch_in_other: bool = False   # `git cherry` marked it '-': same patch already on the other side


@dataclass(frozen=True)
class RemoteFacts:
    name: str
    ahead: int               # commits on local main not on this remote's main
    behind: int              # commits on this remote's main not on local main
    remote_only: tuple[SideCommit, ...]   # unique to the remote
    local_only: tuple[SideCommit, ...]    # unique to local main
    local_only_published_elsewhere: frozenset[str]   # shas in local_only that some remote ref contains


@dataclass(frozen=True)
class Facts:
    branch: str
    tracked_dirty: bool
    in_progress: bool
    locked: bool
    canonical: RemoteFacts | None        # None = canonical unreachable
    mirrors: tuple[RemoteFacts, ...]


class Relation(str, Enum):   # per remote
    EQUAL = "equal"
    FF = "ff"
    AHEAD_UNPUBLISHED = "ahead_unpublished"
    AHEAD_PUBLISHED = "ahead_published"
    DIVERGED_QUEUE_ONLY = "diverged_queue_only"
    DIVERGED_REAL = "diverged_real"


@dataclass(frozen=True)
class Action:
    kind: str        # one of: ff_local, rebase_local, merge_remote, push_canonical, push_mirror, report, none
    remote: str | None
    detail: str


#: Every Action.kind plan() may emit. There is deliberately no force, reset
#: or delete kind: the invariant is "never rewrite a commit any remote ref
#: contains", so this layer offers no word for it.
ACTION_KINDS: frozenset[str] = frozenset({
    "ff_local", "rebase_local", "merge_remote", "push_canonical",
    "push_mirror", "report", "none",
})

#: Queue bookkeeping paths - the same carve-out update._publish_queue_commits
#: already uses (update.py L76-78). A commit confined to these is safe to
#: rebase, merge or carry through a reconcile pass without review.
QUEUE_PATH_PREFIXES: tuple[str, ...] = ("docs/directives/", "docs/coverage/")
QUEUE_PATH_FILES: tuple[str, ...] = ("STATUS.md",)


def is_queue_path(path: str) -> bool:
    """Repo-relative forward-slash path under the queue bookkeeping set."""
    return path.startswith(QUEUE_PATH_PREFIXES) or path in QUEUE_PATH_FILES


def _queue_only(commit: SideCommit) -> bool:
    """Queue-only = not a merge and every touched path is queue bookkeeping."""
    return not commit.is_merge and all(is_queue_path(p) for p in commit.paths)


def _report(remote: str | None, detail: str) -> Action:
    return Action("report", remote, detail)


def classify(remote: RemoteFacts) -> Relation:
    """How local main relates to one remote's main.

    ahead/behind are local-vs-remote rev-list counts. A patch_in_other commit
    (`git cherry` '-') is a duplicate patch, not divergence, so it never
    counts against the queue-only check."""
    if remote.ahead == 0 and remote.behind == 0:
        return Relation.EQUAL
    if remote.ahead == 0:
        return Relation.FF                      # local can fast-forward
    if remote.behind == 0:
        published = {c.sha for c in remote.local_only} & remote.local_only_published_elsewhere
        return Relation.AHEAD_PUBLISHED if published else Relation.AHEAD_UNPUBLISHED
    commits = [c for c in remote.remote_only + remote.local_only if not c.patch_in_other]
    if all(_queue_only(c) for c in commits):
        return Relation.DIVERGED_QUEUE_ONLY
    return Relation.DIVERGED_REAL


def plan(facts: Facts) -> list[Action]:
    """The deterministic action list for one reconcile pass: preconditions
    first, then the canonical leg, then each mirror leg in order. Only a
    diverged-real canonical stops the mirror legs; every other report leaves
    them free to run (spec §5: mirror pushes move refs, not the tree)."""
    if facts.locked:
        return [_report(None, "reconcile lock held")]
    if facts.branch != "main":
        return [_report(None, f"HEAD on {facts.branch}, not main")]
    if facts.in_progress:
        return [_report(None, "merge or rebase in progress")]
    if facts.canonical is None:
        return [_report(None, "canonical unreachable")]

    actions, stop = _canonical_leg(facts.canonical, facts.tracked_dirty)
    if stop:
        return actions
    for mirror in facts.mirrors:
        actions.extend(_mirror_leg(mirror, facts.canonical.name, facts.tracked_dirty))
    return actions


def _canonical_leg(remote: RemoteFacts, tracked_dirty: bool) -> tuple[list[Action], bool]:
    """Local main vs canonical. The bool is the STOP flag: only diverged-real
    halts the whole pass (a real fork needs a human, mirror pushes included)."""
    relation = classify(remote)
    if relation is Relation.EQUAL:
        return [Action("none", remote.name, "local main == canonical")], False
    if relation is Relation.FF:
        if tracked_dirty:
            return [_report(remote.name, f"{remote.behind} behind, dirty")], False
        return [Action("ff_local", remote.name,
                       f"fast-forward local main to {remote.name}/main")], False
    if relation is Relation.AHEAD_UNPUBLISHED:
        unpublished = [c for c in remote.local_only if not c.patch_in_other]
        if all(_queue_only(c) for c in unpublished):
            return [
                Action("rebase_local", remote.name,
                       f"rebase {remote.ahead} unpublished queue commit(s) onto {remote.name}/main"),
                Action("push_canonical", remote.name,
                       "push local main to canonical"),
            ], False
        return [_report(remote.name,
                        "unpublished non-queue commits; refusing to rebase")], False
    if relation is Relation.AHEAD_PUBLISHED:
        # Some local_only sha already sits on a remote ref: never rebase. The
        # executor re-checks ancestry before pushing (spec §3 row 4).
        return [Action("push_canonical", remote.name,
                       "push local main to canonical; executor re-checks ancestry")], False
    if relation is Relation.DIVERGED_QUEUE_ONLY:
        if tracked_dirty:
            return [_report(remote.name, "diverged queue-only, dirty tree")], False
        return [
            Action("merge_remote", remote.name,
                   f"merge {remote.name}/main into local main under the conflict rule"),
            Action("push_canonical", remote.name,
                   "push merged local main to canonical"),
        ], False
    return [_report(remote.name,
                    "diverged real: non-queue commits on a side; no mirror actions")], True


def _mirror_leg(remote: RemoteFacts, canonical_name: str,
                tracked_dirty: bool) -> list[Action]:
    """One mirror vs local main, measured after the canonical leg. A mirror is
    ff-only: it is pushed canonical's sha, never rebased; when it is ahead it
    may only bring queue-only or patch-equivalent commits in by merge."""
    relation = classify(remote)
    if relation is Relation.EQUAL:
        return [Action("none", remote.name, "mirror in sync")]
    if relation in (Relation.AHEAD_UNPUBLISHED, Relation.AHEAD_PUBLISHED):
        return [Action("push_mirror", remote.name,
                       "mirror behind local; push canonical sha to it, never a rebase")]
    if relation is Relation.DIVERGED_REAL:
        return [_report(remote.name, "diverged real: non-queue commits on a side")]
    # FF or DIVERGED_QUEUE_ONLY: the mirror holds commits local lacks.
    incoming = [c for c in remote.remote_only if not c.patch_in_other]
    if not all(_queue_only(c) for c in incoming):
        return [_report(remote.name, "mirror holds real commits local lacks")]
    if tracked_dirty:
        return [_report(remote.name, "mirror ahead queue-only; merge blocked by dirty tree")]
    return [
        Action("merge_remote", remote.name,
               f"merge {remote.name}/main into local main under the conflict rule"),
        Action("push_canonical", canonical_name,
               "push merged local main to canonical"),
        Action("push_mirror", remote.name,
               "push merged local main to mirror"),
    ]
