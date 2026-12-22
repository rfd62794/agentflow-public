"""
The refs `git worktree add` must resolve, fetched first.

`git worktree add` resolves its commit-ish against local state only - a
directive branch (or a declared base) pushed to canonical after this clone's
last fetch dies at creation on `fatal: invalid reference` (2026-10-12: two
dispatches to personal-laptop, RepoMan_Output_Gates and
Tiered_Dispatch_Escalation, blocked the same way within an hour), or worse,
reads the missing branch as absent and silently cuts a fresh same-named
branch at base that shadows the earlier attempt's real work.

branch_resolved/resolve_base run the fetch round only when the ref the add
is about to need resolves nowhere: `git fetch <remote> <ref>` per remote,
canonical first and remotes_to_check after, bounded at 30s each - never the
unconditional fetch fresh_base pays nor _catch_up_branch's all-remote pull.
A remote-only branch gets a deterministic local head (`git branch --track`)
because worktree add's own remote-guessing is the version/config-dependent
step that failed tonight; a base still resolving nowhere raises a named,
actionable WorktreeError, never the raw git stderr, while a branch every
reachable remote reports absent falls through to the ordinary fresh cut -
only a fetch round no remote answered is worth blocking the retry on.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from directive_queue_mcp import config
from directive_queue_mcp.store import branch_exists, canonical_ref, git

#: Bound on one `git fetch <remote> <ref>` - deliberately tighter than
#: store.FETCH_TIMEOUT's 60: this runs on the dispatch critical path, after
#: the claim has been won, and a hung remote must not hold the queue hostage
#: twice over.
REF_FETCH_TIMEOUT = 30


def _canonical(repo_root: Path, canonical: str | None) -> str | None:
    """The caller's canonical remote name when given, else this checkout's
    own resolution - the directive's alternative to threading _dispatch's
    `canon` through create_worktree, so service.py stays untouched."""
    return canonical if canonical is not None else \
        config.canonical_remote_name(repo_root, repo_root.name)


def _remote_order(repo_root: Path, canon: str | None) -> list[str]:
    """canonical first, then every remaining remotes_to_check name - the
    forkcopy/mirror is the fallback, never the first pick."""
    rest = [r for r in config.remotes_to_check(repo_root) if r != canon]
    return ([canon] if canon else []) + rest


#: What a fetch ref must never carry: a refspec's `:`, the leading `-` that
#: turns the argument into an option, and the characters git's own ref rules
#: already forbid (whitespace, control chars, `..`, `@{`, `~^*?[\`). The
#: declared Base branch is free text on a queue row reaching `git fetch`, so
#: the cheap checks run before any subprocess exists to inject into.
_REF_NEVER = re.compile(r"\.\.|@\{|[\x00-\x20\x7f:~^*?\[\\]")


def valid_fetch_ref(repo_root: Path, ref: str | None) -> bool:
    """Is `ref` safe to hand `git fetch <remote> -- <ref>`?

    A hostile refspec is command execution (`--upload-pack=<cmd>`) or a local
    ref write (`x:refs/heads/y`, `+x:refs/heads/y` forces it): the `--`
    separator stops option parsing but not a real refspec, so anything
    carrying a colon or leading dash is rejected outright, along with the
    characters `check-ref-format` forbids - no subprocess needed for the
    obviously-hostile shapes. `git check-ref-format --branch` is the final
    gate, the same rule `worktree add -b` applies (is_valid_branch_name)."""
    if not ref or ref.startswith("-") or _REF_NEVER.search(ref):
        return False
    return git(repo_root, "check-ref-format", "--branch", ref).returncode == 0


def _invalid_ref(ref: str) -> Exception:
    """A ref that failed valid_fetch_ref never reaches a fetch argv."""
    from directive_queue_mcp.worktree import WorktreeError
    return WorktreeError(f"refusing to fetch {ref!r}: not a valid ref")


def _fetch_ref(repo_root: Path, ref: str, canonical: str | None = None
               ) -> tuple[str | None, str | None, list[str], bool]:
    """`git fetch <remote> -- <ref>` per remote in order until the tracking
    ref resolves. Returns (<remote>/<ref>, canon, tried, reached);
    (None, canon, tried, reached) when no remote produced it, where `reached`
    says whether any remote answered at all - a reachable remote's "no such
    ref" is authoritative absence, while every remote failing is the outage
    worth raising on. `git fetch <remote> -- <branch>` lands
    refs/remotes/<remote>/<branch> under the default refspec; the tracking
    ref is re-checked whatever the return code - a concurrent fetch's lock
    can fail the command while the ref it carried still landed."""
    if not valid_fetch_ref(repo_root, ref):
        raise _invalid_ref(ref)
    canon = _canonical(repo_root, canonical)
    tried: list[str] = []
    reached = False
    for remote in _remote_order(repo_root, canon):
        tried.append(remote)
        try:
            fetched = git(repo_root, "fetch", remote, "--", ref,
                          timeout=REF_FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if git(repo_root, "rev-parse", "--verify", "--quiet",
               f"refs/remotes/{remote}/{ref}").returncode == 0:
            return f"{remote}/{ref}", canon, tried, True
        stderr = (fetched.stderr or "").lower()
        if fetched.returncode == 0 or "couldn't find remote ref" in stderr \
                or "could not find remote ref" in stderr:
            reached = True
    return None, canon, tried, reached


def _unresolvable(ref: str, kind: str, canon: str | None,
                  tried: list[str]) -> Exception:
    """The actionable error a still-missing ref earns - the ref, the remotes
    tried and the remedy, never a bare `fatal: invalid reference`
    pass-through. (Deferred import: worktree imports this module, so the
    WorktreeError name is only bound once the caller's module is up.)"""
    from directive_queue_mcp.worktree import WorktreeError
    remedy = ("fix the directive's Base branch" if kind == "base"
              else f"push the branch to {canon or 'the canonical remote'} "
                   "or clear the directive's Branch row")
    return WorktreeError(f"cannot resolve '{ref}' locally or on remotes "
                         f"({', '.join(tried) or 'none configured'}); {remedy}")


def _materialize_head(repo_root: Path, branch: str,
                      canonical: str | None = None) -> None:
    """A deterministic local head for a remote-only branch: `git branch
    --track <branch> <remote>/<branch>` on canonical's tracking ref when it
    exists, else the first remotes_to_check hit. `worktree add`'s own
    remote-guessing is the git-version/config-dependent behavior that
    produced tonight's failure, so the attach path never hands it the bare
    name again. A branch with a local head already is untouched."""
    if git(repo_root, "rev-parse", "--verify", "--quiet",
           f"refs/heads/{branch}").returncode == 0:
        return
    canon = _canonical(repo_root, canonical)
    source = canon and canonical_ref(repo_root, canon, branch)
    if not source:
        for remote in config.remotes_to_check(repo_root):
            candidate = f"{remote}/{branch}"
            if git(repo_root, "rev-parse", "--verify", "--quiet",
                   f"refs/remotes/{candidate}").returncode == 0:
                source = candidate
                break
    if source:
        git(repo_root, "branch", "--track", branch, source)


def branch_resolved(repo_root: Path, branch: str, reuse: bool,
                    canonical: str | None = None) -> bool:
    """The create_worktree gate: is `branch` there for the attach/add?

    reuse=False is exactly branch_exists - the remote-only shape counts, so
    a same-named remote branch keeps the 'already exists' refusal (it is the
    earlier attempt's real work, never silently adopted). reuse=True means
    the recorded branch is expected to exist: fetch it per remote when it
    resolves nowhere (a genuinely-new worktree's fresh branch never pays
    this fetch - absence is the expectation there), then give a remote-only
    resolution a deterministic local head before the bare name reaches
    `worktree add`. Still resolving nowhere after every reachable remote
    answered means the branch is genuinely absent - a rolled-back attempt
    (`remove_worktree` ran `git branch -D`, nothing was pushed) whose queue
    row keeps its Branch row - so the caller falls through to cutting it
    fresh at base, the pre-fetch behavior. The named WorktreeError is kept
    for the outage shape only: no remote could be asked at all."""
    if not branch_exists(repo_root, branch):
        if not reuse:
            return False
        fetched, canon, tried, reached = _fetch_ref(repo_root, branch, canonical)
        if fetched is None:
            if not reached:
                raise _unresolvable(branch, "branch", canon, tried)
            return False
        canonical = canon
    if reuse:
        _materialize_head(repo_root, branch, canonical)
    return True


def resolve_base(repo_root: Path, base: str,
                 canonical: str | None = None) -> str:
    """The commit-ish the `-b` add cuts the new branch from.

    A `main`/`origin/main` base already resolves and passes through
    unchanged - no fetch. A declared base only a remote carries (a stacked
    directive's `directive/<parent>` pushed after the clone's last fetch, or
    a remote-qualified name the clone lacks) is fetched and handed to the
    add as `<remote>/<base>` - a remote-tracking ref is a valid commit-ish
    on every git version, the fresh_base `origin/<base>` precedent. Still
    nowhere -> the named WorktreeError."""
    if branch_exists(repo_root, base):
        return base
    fetched, canon, tried, _reached = _fetch_ref(repo_root, base, canonical)
    if fetched is not None:
        return fetched
    raise _unresolvable(base, "base", canon, tried)
