"""Did this directive's work land on the merge target without this branch?

worktree.merged's plain ancestor read cannot answer two shapes that left four
directives Blocked for a day on 2026-09-30 (ImportFixer_Patterns3and4,
VerificationAuditor, BreakStreamer_Stage2Test, Demo_Importer_T5):

- **merged**: the branch carries real work that reached the target even when a
  trailing queue-block bookkeeping commit (paths only under docs/directives/)
  sits on top of it unmerged - the effective tip is the newest commit on the
  branch's own first-parent history past the dispatch's Base commit that
  touched a declared scope path. First-parent only, branch-owned only,
  scope-strict: a commit the merge target already owned (a ref parked at a
  main commit, main's side of a merged-in main) and a commit touching only
  docs/ - notes, coverage reports, queue bookkeeping - are never work.
- **squash_merged**: the branch's real work is NOT an ancestor of the target
  - a squash merge rewrote it as one new commit - but merging the effective
  tip into the target is clean and changes nothing: `git merge-tree
  --write-tree <target> <tip>` yields the target's own tree, so every change
  the branch carries is already there (2026-10-01: five squash-merged Review
  rows could not be closed). A later revert on the target makes that merge
  re-add the work, the trees differ, and the answer is `none` again.
- **already_on_main**: the branch has no scope work of its own past Base (or
  no branch at all), but the directive's declared scope landed on the target
  since Base and the proof ties the change to this row - a scope path created
  since Base, or a scope-touching target commit the recorded Head commit's
  own first-parent history accounts for. A shared file merely changed by
  other work proves nothing.

Both fail closed: no Base commit, no scope paths, an untouched scope file, or
any git error all answer `none`. Ancestry alone is never proof - a branch still
sitting at its Base commit is trivially an ancestor of main, which is exactly
the false positive worktree.merged was written to stop (Queue_Dependencies
went Done with zero work on 2026-09-22), so the scope proof below re-checks
the files the directive named.

Pure git reads, no queue writes (merge-tree only stores unreferenced objects). Everything resolves refs through store's own
helpers (done_target's `into`, canonical_ref/resolved_branch_ref on the branch
side, the same remote-tracking targets is_commit_merged measures), so this
module never invents a second ref-resolution scheme.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import store
from directive_queue_mcp.scope_match import (  # noqa: F401  re-exported
    ScopeMatch, _classified_hit, _present, _scope_hit, _scope_matcher, classify_scope)

#: Queue bookkeeping lives here; a commit touching nothing else is not work.
QUEUE_DIR = "docs/directives/"

#: Every Verdict kind that proves a landing; callers test membership here
#: instead of spelling the list, so a new proving shape reaches all of them.
PROVING = ("merged", "squash_merged", "already_on_main")


@dataclass(frozen=True)
class Verdict:
    """What the merge target proves about this row's work.

    `kind` is "merged" (the branch's real work is an ancestor of `into`),
    "squash_merged" (not an ancestor, but merging it into `into` adds
    nothing), "already_on_main" (the branch carried no work of its own but the
    scope files landed on `into` since Base), or "none". `sha` is the proving
    commit - the effective tip for merged, the target tip containment was
    measured at for squash_merged, the newest scope-touching commit on the
    target for already_on_main. `reason` is a human-readable why. `tip` is
    the branch commit containment was proven for (squash_merged only)."""
    kind: str
    sha: str = ""
    reason: str = ""
    tip: str = ""


def squash_covers(repo_root: Path, out: Verdict, sha: str, into: str,
                  canonical: str | None) -> bool:
    """True when a squash_merged verdict also accounts for recorded commit
    `sha` (mark_done's Head-commit gate): `sha` is an ancestor of the branch
    tip whose containment was proven - the squash analogue of an older head
    being an ancestor of a merged tip (2026-10-01: TUI_PR_Pane's recorded
    Head predates a merge-main-into-branch conflict resolution and cannot be
    contained by itself) - or `sha` is itself contained. Any other kind, or
    any git error, is False."""
    if out.kind != "squash_merged":
        return False
    if out.tip and store.git(repo_root, "merge-base", "--is-ancestor",
                             sha, out.tip).returncode == 0:
        return True
    return contained(repo_root, sha, into, canonical) is not None


def commit_present(repo_root: Path, sha: str) -> bool:
    """True when `sha` names a commit this clone actually holds."""
    return store.git(repo_root, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def _diff_names(repo_root: Path, sha: str) -> list[str]:
    """diff-tree's changed paths for commit `sha` - a merge's is empty, so
    merge commits never count, and a commit git cannot diff yields none
    (fail closed)."""
    out = store.git(repo_root, "diff-tree", "--no-commit-id", "--name-only", "-r", sha)
    if out.returncode != 0:
        return []
    return [p for p in out.stdout.splitlines() if p]


def _work_diff(repo_root: Path, sha: str, paths: list[str]) -> bool:
    """True when commit `sha` is this directive's work by its own diff.

    With scope declared, some changed path must match a scope path - a docs/
    path counts when the scope names it (docs-only directives are real work),
    but docs/directives/ never does: queue bookkeeping is not work even when
    a scope glob would match it. Without scope, any change outside docs/
    counts. A merge's diff-tree is empty, so merge commits never count; a
    commit git cannot diff answers False (fail closed)."""
    changed = _diff_names(repo_root, sha)
    if not paths:
        return any(not p.startswith("docs/") for p in changed)
    return any(_scope_hit(p, paths) for p in changed
               if not p.startswith("docs/directives/"))


def _first_parent_chain(repo_root: Path, refs: list[str]) -> set[str] | None:
    """Union of each ref's first-parent commits (the target's own history,
    which a branch can never claim). None when any rev-list fails; empty
    `refs` -> empty set."""
    chain: set[str] = set()
    for ref in refs:
        out = store.git(repo_root, "rev-list", "--first-parent", ref)
        if out.returncode != 0:
            return None
        chain.update(out.stdout.split())
    return chain


def _branch_walk(repo_root: Path, ref: str, base_commit: str | None,
                 mains: set[str],
                 tip_on_target_ok: bool) -> list | None:
    """_work_commit's first-parent walk, kept: [(sha, changed, on_chain)]
    for each commit it examines - `changed` the diff-tree names, `on_chain`
    whether the sha sits on the target's own first-parent chain (the tip
    alone may, when `tip_on_target_ok`). None when rev-list fails."""
    out = store.git(repo_root, "rev-list", "--first-parent", ref)
    if out.returncode != 0:
        return None
    walk = []
    first = True
    for sha in out.stdout.split():
        on_chain = sha in mains
        if sha == base_commit or (on_chain and not (first and tip_on_target_ok)):
            break
        first = False
        walk.append((sha, _diff_names(repo_root, sha), on_chain))
    return walk


def _walk_touched(walk: list) -> set[str]:
    """The files a walk touched, minus queue bookkeeping (docs/directives/
    never counts, scope or not) - the set scope entries classify against."""
    return {p for _, changed, _ in walk for p in changed
            if not p.startswith("docs/directives/")}


def _work_commit(repo_root: Path, ref: str, base_commit: str | None,
                 paths: list[str], mains: set[str],
                 tip_on_target_ok: bool) -> str | None:
    """Newest commit on `ref`'s own first-parent history that is this
    directive's work.

    The walk stops at `base_commit` or at the first commit already on the
    target's first-parent chain, so a ref that is just a main commit yields
    nothing. Only the tip itself may sit on the chain when `tip_on_target_ok`
    (a fast-forwarded work tip)."""
    walk = _branch_walk(repo_root, ref, base_commit, mains, tip_on_target_ok)
    if walk is None:
        return None
    if not paths:
        return next((sha for sha, changed, _ in walk
                     if any(not p.startswith("docs/") for p in changed)),
                    None)
    classified = classify_scope(paths, _walk_touched(walk))
    return next((sha for sha, changed, _ in walk
                 if any(_classified_hit(p, classified) for p in changed
                        if not p.startswith("docs/directives/"))),
                None)


def work_commit(repo_root: Path, ref: str, base_commit: str | None, text: str, *,
                into: str | None = None, canonical: str | None = None,
                tip_on_target_ok: bool = False) -> str | None:
    """_work_commit against the directive's declared scope and the merge
    target's own refs."""
    targets = _targets(repo_root, into, canonical) if into else []
    mains = _first_parent_chain(repo_root, targets)
    if mains is None:
        return None
    return _work_commit(repo_root, ref, base_commit, scope_paths(text), mains,
                        tip_on_target_ok)


def no_work_reason(repo_root: Path, branch: str, ref: str,
                   base_commit: str | None, text: str, *,
                   into: str | None = None, canonical: str | None = None,
                   tip_on_target_ok: bool = True) -> str:
    """mark_done's 'no work to mark Done' refusal for a branch tip that is a
    main commit.

    The plain 'never diverged' wording stands only where it is true: the
    branch touched nothing of its own past Base (a ref parked at a main
    commit touches nothing - the tip commit is the target's own, never the
    branch's). When the branch did touch files the scope matched nothing
    against, the refusal says so instead - the 2026-11-07 PokeAgent refusals
    hid a shorthand-scope miss behind 'never diverged': it names each scope
    entry that matched nothing (an `ambiguous` literal with the touched
    files that tied) and the files the branch touched (first ten, then
    'and N more'). Any git failure falls back to the plain wording."""
    diverged = (f"branch {branch} never diverged from main (its tip is a "
                "main commit) - no work to mark Done")
    if not base_commit:
        return diverged
    targets = _targets(repo_root, into, canonical) if into else []
    mains = _first_parent_chain(repo_root, targets)
    if mains is None:
        return diverged
    walk = _branch_walk(repo_root, ref, base_commit, mains, tip_on_target_ok)
    if walk is None:
        return diverged
    touched = {p for _, changed, on_chain in walk if not on_chain
               for p in changed if not p.startswith("docs/directives/")}
    if not touched:
        return diverged
    classified = classify_scope(scope_paths(text), _walk_touched(walk))
    unmatched = [f"`{entry}`" + (f" (ambiguous: {', '.join(match.files)})"
                                if match.kind == "ambiguous" else "")
                 for entry, match in classified.items()
                 if match.kind in ("none", "ambiguous")]
    shown = sorted(touched)
    listing = ", ".join(shown[:10]) + (
        f" and {len(shown) - 10} more" if len(shown) > 10 else "")
    why = f"scope matched nothing: {', '.join(unmatched)}; " if unmatched else ""
    return (f"branch {branch} carried work the scope proof did not match "
            f"({why}branch touched: {listing}) - no work to mark Done")


def effective_tip(repo_root: Path, ref: str, base_commit: str | None,
                  text: str, *, into: str | None = None,
                  canonical: str | None = None) -> str | None:
    """Newest commit in `base_commit..ref` that is this directive's own work.

    First-parent only; a candidate counts only when diff-tree shows it
    changing a declared scope path (never a path only under docs/); a
    candidate on the target's own first-parent chain was the target's commit
    and ends the walk. None for no Base commit, no declared scope, or any git
    failure."""
    if not base_commit:
        return None
    paths = scope_paths(text)
    if not paths:
        return None
    targets = _targets(repo_root, into, canonical) if into else []
    mains = _first_parent_chain(repo_root, targets)
    if mains is None:
        return None
    out = store.git(repo_root, "rev-list", "--first-parent", f"{base_commit}..{ref}")
    if out.returncode != 0:
        return None
    walk = []
    for sha in out.stdout.split():
        if sha in mains:
            break
        walk.append((sha, _diff_names(repo_root, sha), False))
    classified = classify_scope(paths, _walk_touched(walk))
    for sha, changed, _ in walk:
        if any(_classified_hit(p, classified) for p in changed
               if not p.startswith("docs/directives/")):
            return sha
    return None


def _targets(repo_root: Path, into: str, canonical: str | None) -> list[str]:
    """The refs `into` is measured by - canonical's tracking ref when named,
    else every remote's tracking ref, the bare local name as last fallback.
    The same shape is_commit_merged resolves, so the two proofs never disagree
    about what "on main" means."""
    if canonical:
        ref = store.canonical_ref(repo_root, canonical, into)
        return [ref] if ref else [into]
    return store.remote_tracking_refs(repo_root, into) or [into]


def contained(repo_root: Path, sha: str, into: str, canonical: str | None) -> str | None:
    """The target tip sha that already carries every change `sha` makes, else
    None - the squash-merge proof, measured on the same targets as ancestry.

    Containment means `git merge-tree --write-tree <target> <sha>` exits 0
    (clean) AND its tree is the target's own tree: merging `sha` in would add
    nothing. A conflict, a differing tree (partial landing, or a later revert
    the merge would undo) or any git error fails closed."""
    for target in _targets(repo_root, into, canonical):
        tip = store.git(repo_root, "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}")
        tree = store.git(repo_root, "rev-parse", "--verify", "--quiet", f"{target}^{{tree}}")
        if tip.returncode != 0 or tree.returncode != 0:
            continue
        merged = store.git(repo_root, "merge-tree", "--write-tree", target, sha)
        lines = merged.stdout.split()
        if merged.returncode == 0 and lines and lines[0] == tree.stdout.strip():
            return tip.stdout.strip()
    return None


def _has_net_work(repo_root: Path, base: str, tip: str) -> bool:
    """True when `base..tip` changes anything outside docs/directives/ - a
    branch whose commits cancel out is trivially "contained" and proves
    nothing. Any git error is False (fail closed)."""
    out = store.git(repo_root, "diff", "--quiet", base, tip, "--", ".",
                    f":(exclude){QUEUE_DIR}")
    return out.returncode == 1


# --- scope extraction ----------------------------------------------------------
#
# Copied, not imported: directive_queue_mcp must not import agentflow_loop at
# module level, so the marker/fence/path-token machinery this needs is small
# enough to duplicate from precheck.scope_paths and
# directive_lint_checks._path_tokens verbatim.

_SCOPE_MARKER_RE = re.compile(r"<!--\s*scope:\s*(.+?)\s*-->", re.DOTALL)
_FENCE_RE = re.compile(r"^\s*```")
# Loose heading match on purpose: the convention numbers its sections
# ("## 2. Scope") and criteria.py matches the same way.
_SCOPE_HEADING_RE = re.compile(r"^#{1,6}\s+.*?scope\b", re.IGNORECASE)
# The section ends at the next h1/h2 heading; ### subsections stay inside it.
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")

# Repo-relative path citations: `a/b/file.py`, `a/b/file.py:120`,
# `a/b/file.py:120-125`. Needs a path separator (bare `service.py:905` stays a
# module reference, not a path) and a known source extension - _PATH_EXTS.
_PATH_TOKEN_RE = re.compile(
    r"(?<![\w./\\-])"
    r"([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)+)"
    r"(?::\d+(?:-\d+)?)?"
    r"(?![\w/\\-])",
)
_PATH_EXTS = frozenset({
    "py", "pyi", "md", "toml", "json", "jsonl", "yaml", "yml", "ts", "tsx",
    "js", "jsx", "ps1", "cmd", "bat", "sh", "txt", "csv", "cfg", "ini",
    "html", "css",
})
_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|[/\\~]|\\\\)")


def _outside_fences(text: str) -> str:
    """`text` with every fenced code block's interior blanked (precheck's own
    helper, copied): a marker inside an example fence declares nothing."""
    out, in_fence = [], False
    for line in (text or "").splitlines(keepends=True):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        out.append("" if in_fence else line)
    return "".join(out)


def scope_paths(text: str) -> list[str]:
    """The repo-relative paths the work must have touched.

    The `<!-- scope: a/**; b.py -->` marker's globs win when declared; else the
    repo-relative file paths the `## Scope` section names (path tokens need a
    separator and a known extension - the same extraction the directive linter
    uses, so "the scope section" means the same thing here as there). Empty
    when the directive declares neither - no scope, no proof."""
    match = _SCOPE_MARKER_RE.search(_outside_fences(text))
    if match:
        globs = [p.strip().replace("\\", "/")
                 for p in re.split(r"[;,]", match.group(1)) if p.strip()]
        return list(dict.fromkeys(globs))
    return _scope_section_paths(text)


def _scope_section_paths(text: str) -> list[str]:
    """_path_tokens' extraction limited to the `## Scope` section's own lines -
    fenced code inside it is example text and never parsed."""
    in_section = in_fence = False
    out: list[str] = []
    for line in (text or "").splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not in_section:
            if _SCOPE_HEADING_RE.match(line):
                in_section = True
            continue
        if _SECTION_END_RE.match(line):
            break
        for m in _PATH_TOKEN_RE.finditer(line):
            token = m.group(1).replace("\\", "/")
            if _ABSOLUTE_RE.match(token):
                continue
            if token.rsplit(".", 1)[-1].lower() not in _PATH_EXTS:
                continue
            out.append(token)
    return list(dict.fromkeys(out))


def _scope_proof(repo_root: Path, paths: list[str], base: str, target: str,
                 head_commit: str | None = None) -> tuple[str | None, str | None]:
    """(proving sha, why-not) for one merge target. A scope file merely
    changing since Base proves nothing. The proof needs either a CREATED file
    (every scope path exists on the target and at least one did not exist at
    Base) or ATTRIBUTION (the proving commit is an ancestor of the recorded
    Head commit, which is present locally, carries this scope's work on its
    own first-parent history, and is not on the target's own chain)."""
    mains = _first_parent_chain(repo_root, [target])
    if mains is None:
        return None, None
    listing = store.git(repo_root, "ls-tree", "-r", "--name-only", target)
    if listing.returncode != 0:
        return None, None
    tree = listing.stdout.splitlines()
    for path in paths:
        if not _present(path, tree):
            return None, None
    newest = store.git(repo_root, "log", "--format=%H", "-1", f"{base}..{target}",
                       "--", *paths)
    if newest.returncode != 0 or not newest.stdout.strip():
        return None, None
    sha = newest.stdout.split()[0]
    base_listing = store.git(repo_root, "ls-tree", "-r", "--name-only", base)
    if base_listing.returncode == 0:
        base_tree = base_listing.stdout.splitlines()
        if any(not _present(path, base_tree) for path in paths):
            return sha, None                     # a scope path was created since Base
    if head_commit and head_commit not in mains \
            and commit_present(repo_root, head_commit) \
            and _work_commit(repo_root, head_commit, base, paths, mains,
                             tip_on_target_ok=False) is not None \
            and store.git(repo_root, "merge-base", "--is-ancestor",
                          sha, head_commit).returncode == 0:
        return sha, None
    return None, ("scope files changed on the target, but nothing ties the "
                  "change to this row")


def verdict(repo_root: Path, state: qb.QueueState, into: str,
            canonical: str | None, directive_text: str) -> Verdict:
    """The proof a landed row needs, as one answer.

    (repo_root, the parsed queue state, the merge target `into`, the canonical
    remote name or None, the directive text) -> Verdict. Never raises: every
    git or read failure is `none`, because a probe that cannot prove must never
    move a row.
    """
    try:
        return _judge(repo_root, state, into, canonical, directive_text)
    except Exception as exc:                                        # noqa: BLE001
        return Verdict("none", reason=f"the proof itself failed ({exc})")


def _judge(repo_root: Path, state: qb.QueueState, into: str,
           canonical: str | None, text: str) -> Verdict:
    base = state.base_commit
    if not base:
        return Verdict("none", reason="no Base commit recorded - nothing to "
                                      "measure a landing against")
    if state.branch:
        ref = (canonical and store.canonical_ref(repo_root, canonical, state.branch)) \
            or store.resolved_branch_ref(repo_root, state.branch)
        exists = store.git(repo_root, "rev-parse", "--verify", "--quiet", ref)
        if exists.returncode == 0:
            tip = effective_tip(repo_root, ref, base, text, into=into,
                                canonical=canonical)
            if tip is not None:
                # Real work sits on the branch past Base: this row is only done
                # when the work itself is on the target - a queue-only commit
                # trailing it (Demo_Importer_T5's ee8cbe05) is bookkeeping and
                # stops mattering.
                if store.is_commit_merged(repo_root, tip, into, canonical=canonical):
                    return Verdict("merged", sha=tip,
                                   reason=f"the branch's scope work {tip} is on {into}")
                # Not an ancestor: a squash merge rewrites the branch into a
                # new commit. Its work landed only if merging it adds nothing.
                landed = _has_net_work(repo_root, base, tip) and \
                    contained(repo_root, tip, into, canonical)
                if landed:
                    return Verdict("squash_merged", sha=landed, tip=tip,
                                   reason=f"the branch's scope work {tip} is not an "
                                          f"ancestor of {into}, but {into} at "
                                          f"{landed[:12]} already contains its changes "
                                          "(squash merge)")
                return Verdict("none",
                               reason=f"the branch's scope work {tip} is not an "
                                      f"ancestor of {into} - real work is unmerged")
        # The ref is gone, or carries no scope work of its own past Base - the
        # branch proves nothing either way, so the scope files answer instead.
    paths = scope_paths(text)
    if not paths:
        return Verdict("none", reason="the directive names no scope paths to "
                                      "prove the work landed")
    untied = None
    for target in _targets(repo_root, into, canonical):
        sha, reason = _scope_proof(repo_root, paths, base, target,
                                   state.head_commit)
        if sha:
            return Verdict("already_on_main", sha=sha,
                           reason=f"scope files landed on {target} since "
                                  f"{base[:12]} (newest touching commit {sha[:12]})")
        untied = untied or reason
    return Verdict("none", reason=untied or "the scope files show no landing "
                                            "on the merge target since Base")
