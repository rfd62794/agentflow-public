"""The pre-dispatch staleness/conflict gate for a reused directive branch.

Self_Propel_Defaults (2026-09-25) was redispatched onto a branch 423 commits
behind main that also conflicted with it in three files, and the run spent its
whole budget fighting a merge it could never cleanly finish - nothing checked
before dispatch. `behind_and_conflicts` is that check: how far behind its base
a reused branch is (`git rev-list --count`), and whether merging the base into
it conflicts (`git merge-tree --write-tree`, the same plumbing
rfd_publish._merge_tree uses - the working tree is never touched, and the tree
objects land in a scratch GIT_OBJECT_DIRECTORY, not the repo's store).

The gate never raises: a git failure of any kind is `ok=False` with a reason
naming the failure - a gate that cannot answer holds, it does not guess
"no conflict".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from agentflow_loop import rfd_publish, rfd_scratch

DEFAULT_MAX_BEHIND = 200


@dataclass
class StaleVerdict:
    ok: bool                            # False = do not dispatch
    behind: int
    conflicts: list[str] = field(default_factory=list)
    reason: str = ""                    # set when ok is False
    base_ref: str = ""                  # the ref the comparison ran against (post §4.4 substitution)
    tip: str = ""                       # the branch sha the verdict was computed on
    # The conflicted paths that sit under docs/directives/ when they are the
    # WHOLE conflict set (ok stays True): the resync merge auto-resolves those
    # by taking the base's copy - the queue block is rewritten on every status
    # write, so its conflicts are bookkeeping churn, never real work.
    queue_only_conflicts: list[str] = field(default_factory=list)


def _sha(repo_root, ref: str, git) -> str | None:
    code, out = git(repo_root, "rev-parse", "--verify", "--quiet", ref)
    return out.split()[0] if code == 0 and out.split() else None


def _resolved_branch(repo_root: Path, branch: str) -> str:
    """The ref to measure `branch` by: canonical's copy of record when this repo
    has one, else the first remote-tracking ref that carries it, else `branch`
    itself (git's own local-namespace resolution) - reusing
    directive_queue_mcp.store's canonical_ref / resolved_branch_ref /
    canonical_remote_name instead of a second implementation of the same
    lookup.

    A bare branch NAME must never be trusted here: a worktree that was removed
    without deleting its branch (or one an old dispatch left behind) leaves
    `refs/heads/<branch>` pointing at whatever commit it last saw, and a peer
    install can push far past it in the meantime. Measuring that stale local
    ref is exactly what let the 2026-09-27 dispatch stale-check auto-Block a
    directive whose real, remote-held branch was not stale at all - and, since
    that Blocked write never got pushed either (service._dispatch), the next
    install to look only ever saw its own disagreement with itself.
    """
    from directive_queue_mcp import config, store
    canon = config.canonical_remote_name(repo_root, Path(repo_root).name)
    if canon:
        ref = store.canonical_ref(repo_root, canon, branch)
        if ref:
            return ref
    return store.resolved_branch_ref(repo_root, branch)


def _resolve_base(repo_root, branch: str, base: str, git, default_branch,
                  branch_ref: str | None = None) -> tuple[str | None, str | None]:
    """(base_ref, measure_ref) the gate compares `branch` against, or (None, None).

    Normally `base` is used as given and the behind-count is measured from the
    branch tip: `rev-list --count <branch_ref>..<base>`.

    The degenerate case (the Base==Branch false positive) comes in three
    shapes. A blank `Base branch` is an omission: the comparison substitutes
    the repo's real default branch (`origin/<default>` when it resolves),
    because a self-diff would read 0-behind and clean on a branch in fact
    hundreds of commits behind main. A `base` that resolves to the branch's
    own commit under a DIFFERENT name is the same false positive by another
    road and keeps that substitution: a differently-named ref at the branch
    tip is what a stray alias looks like, not a landing branch.

    A non-blank `Base branch` equal to `Branch` BY NAME is different - it
    declares the branch IS its own landing branch (the work-lands-on-dev
    convention: ExampleMCP's `dev`/`dev` rows, whose `dev` legitimately
    diverged hundreds of commits from `main` and whose every dispatch died
    `code conflicts with origin/main`, including the row meant to converge
    them). A declaration is honored, not overridden: the comparison runs
    against `origin/<base>` (the bare `base` name when that remote ref does
    not resolve), so the gate measures the ref the row actually named. The
    accepted trade-off: a row that mistakenly self-declares now self-diffs
    clean where the old substitution would have caught it - a declared `Base
    branch` is trusted as meaningful metadata, and a wrong declaration is a
    data error the lint's `branch-behind` warning still surfaces (it keeps
    the default-branch view).

    `branch_ref` is the caller's already-resolved (canonical/remote-first) ref
    for `branch` (`_resolved_branch`) - shas are measured through it, but the
    Base==Branch name check still compares the bare `branch` name a queue row
    actually carries.
    """
    base = str(base or "").strip()
    branch_ref = branch_ref or branch
    declared_self = bool(base) and base == branch
    degenerate = not base or declared_self
    if not degenerate:
        base_sha = _sha(repo_root, base, git)
        # A differently-named ref at the branch's own commit self-diffs the
        # same way (0 behind, trivially clean) - treat it as degenerate too.
        degenerate = base_sha is not None and base_sha == _sha(repo_root, branch_ref, git)
    if not degenerate:
        return base, branch_ref
    if declared_self:
        # The declared base IS the branch's own landing branch (ExampleMCP's
        # dev/dev rows): measure against origin/<base>, not origin/<default> -
        # a self-name is a declaration, not an omission.
        remote = f"origin/{base}"
        ref = remote if _sha(repo_root, remote, git) is not None else base
    else:
        default = str(default_branch(repo_root) or "").strip() or "main"
        remote = f"origin/{default}"
        ref = remote if _sha(repo_root, remote, git) is not None else default
    code, out = git(repo_root, "merge-base", branch_ref, ref)
    mb = out.splitlines()[0].strip() if code == 0 and out.splitlines() else ""
    if not mb:
        return None, None
    return ref, mb


def _conflicted_paths(merge_tree_out: str) -> list[str]:
    """The conflicted paths `git merge-tree --write-tree` reports.

    On a conflicted merge its output is: the written tree's oid, a blank line,
    a "Conflicted file info" section of `ls-files -u`-style records
    (`<mode> SP <oid> SP <stage> TAB <path>`, one per stage entry per file),
    a blank line, then the human-readable "CONFLICT (...)" messages. The
    structured section is parsed (names survive 'CONFLICT' phrasing changes);
    the message lines are the fallback when a git version emits none.
    """
    paths: list[str] = []
    seen: set[str] = set()
    for line in merge_tree_out.splitlines():
        if "\t" in line:
            left, _, name = line.partition("\t")
            fields = left.split()
            if len(fields) == 3 and fields[0].isdigit() and fields[2].isdigit() and name:
                if name not in seen:
                    seen.add(name)
                    paths.append(name)
    if paths:
        return paths
    for line in merge_tree_out.splitlines():
        marker = "Merge conflict in "
        if marker in line:
            name = line.split(marker, 1)[1].strip()
            if name and name not in seen:
                seen.add(name)
                paths.append(name)
    return paths


def behind_and_conflicts(repo_root, branch: str, base: str, *, max_behind: int = DEFAULT_MAX_BEHIND,
                         seams=None) -> StaleVerdict:
    """The pre-dispatch verdict for a reused branch.

    `ok` is False only when merging the base into the branch conflicts on a
    path OUTSIDE docs/directives/ - the reason is the string the Blocked note
    carries ("stale branch: code conflicts with <base>: <file list>"). Distance
    alone never blocks (`max_behind` survives as the lint warning's threshold;
    the harness merges a clean branch no matter how far behind - approved
    branches rotting while dispatch waited on slots was the 2026-09-30 bounce
    pattern). A conflict set made entirely of docs/directives/ paths is ok=True
    with `queue_only_conflicts` naming them, so the merge step knows to resolve
    them by taking the base's copy. `seams.git(repo, *args, env=None) ->
    (code, output)` is the one thing tests fake; `seams.default_branch`
    optionally overrides the default-branch resolution (store.default_branch).
    """
    from directive_queue_mcp import store
    git = getattr(seams, "git", None) or rfd_publish._git
    default_branch = getattr(seams, "default_branch", None) or store.default_branch
    repo_root = Path(repo_root)
    try:
        # Canonical/remote-first, never the bare name: a stale local
        # `refs/heads/<branch>` (an old worktree's leftover, or simply never
        # fetched) must not be what this gate measures behind-count or
        # conflicts against (see _resolved_branch).
        resolved = _resolved_branch(repo_root, branch)
        base_ref, measure = _resolve_base(repo_root, branch, base, git, default_branch,
                                          branch_ref=resolved)
        if base_ref is None:
            return StaleVerdict(ok=False, behind=0,
                                reason="stale check failed: no common history between "
                                       f"{branch} and the default branch")
        tip = _sha(repo_root, resolved, git) or ""
        code, out = git(repo_root, "rev-list", "--count", f"{measure}..{base_ref}")
        if code != 0:
            return StaleVerdict(ok=False, behind=0, base_ref=base_ref, tip=tip,
                                reason=f"stale check failed: rev-list {measure}..{base_ref}: "
                                       f"{out or f'exit {code}'}")
        try:
            behind = int(out.split()[0])
        except (IndexError, ValueError):
            return StaleVerdict(ok=False, behind=0, base_ref=base_ref, tip=tip,
                                reason=f"stale check failed: rev-list gave {out!r}")
        with rfd_scratch.scratch_objects_env(repo_root, git) as env:
            code, out = rfd_publish._merge_tree(repo_root, base_ref, resolved, git,
                                                env=env)
        if code == 0:
            conflicts, conflicted = [], False
        elif code == 1:
            conflicts, conflicted = _conflicted_paths(out), True
        else:
            return StaleVerdict(ok=False, behind=behind, base_ref=base_ref, tip=tip,
                                reason=f"stale check failed: merge-tree {base_ref} {resolved}: "
                                       f"{out or f'exit {code}'}")
        if conflicted:
            queue_only = [p for p in conflicts if p.startswith("docs/directives/")]
            if conflicts and len(queue_only) == len(conflicts):
                return StaleVerdict(ok=True, behind=behind, conflicts=conflicts,
                                    queue_only_conflicts=queue_only,
                                    base_ref=base_ref, tip=tip)
            return StaleVerdict(ok=False, behind=behind, conflicts=conflicts,
                                base_ref=base_ref, tip=tip,
                                reason=f"stale branch: code conflicts with {base_ref}: "
                                       + (", ".join(conflicts) if conflicts else "?"))
        return StaleVerdict(ok=True, behind=behind, base_ref=base_ref, tip=tip)
    except Exception as exc:                                            # noqa: BLE001
        return StaleVerdict(ok=False, behind=0,
                            reason=f"stale check failed: {exc}")
