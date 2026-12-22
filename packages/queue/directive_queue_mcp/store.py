"""
File and git I/O for the queue.

Every status change re-reads the directive, checks the status the caller
expected (optimistic concurrency — Claude, Devin and Tobor each run their
own server instance over the same files), applies one transition, and
replaces the file atomically. Line endings are preserved so a status
change never shows up as a whole-file diff.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import base_backfill
from directive_queue_mcp import config
from directive_queue_mcp import git_memo
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import relay
from directive_queue_mcp import runner
from directive_queue_mcp import scan_memo
from directive_queue_mcp import scanner
from directive_queue_mcp import spent

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _announce(kind: str, payload: dict) -> None:
    """Best-effort fast-path event beside every queue write - a peer that cannot
    be told changes nothing, and a raise here must never outlive the write."""
    try:
        relay.announce(kind, payload)
    except Exception:
        pass
    if kind == "status_changed":
        try:
            _signal(payload)
        except Exception:                                    # noqa: BLE001
            pass


def _signal(payload: dict) -> None:
    """The human-signal ledger row for a landed status write (sendback /
    accept / nudge - the loop module's classifier decides). Lazy import like
    every agentflow_loop call in this package: a standalone queue install
    has no loop, and an unconfigured state_dir writes nothing."""
    from agentflow_loop import human_signal
    human_signal.queue_write(
        config._state_dir(), repo=payload.get("repo"),
        file=payload.get("directive"), actor=payload.get("actor"),
        old=payload.get("from"), new=payload.get("to"))


# Bound on every remote call a queue decision makes — the dispatch claim check's
# fetch, a dispatch's best-effort fresh-base fetch (worktree.fresh_base), and the
# Review write's branch verification. A hung remote or a credential prompt must
# not hold the queue hostage, but a real fetch on this workspace takes seconds.
# Same ceiling the board gives its one other network call (gh repo list).
FETCH_TIMEOUT = 60


class StoreError(Exception):
    """A status update that was refused; the file was not changed."""


# Never let git wait for a human. `rebase --continue` runs `git commit -e`, which
# opens an editor and blocks forever under pythonw (2026-09-28: the live AgentFlow
# checkout wedged mid-rebase holding the queue lock). The store is never interactive.
_NONINTERACTIVE = {"GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true",
                   "GIT_MERGE_AUTOEDIT": "no", "GIT_TERMINAL_PROMPT": "0"}


#: Local git operations (add, commit, rebase, merge, abort, read-only lookups) never
#: legitimately take a minute; a call past this is a hang, not slow work. Network
#: calls keep their own FETCH_TIMEOUT / PUSH_TIMEOUT, passed explicitly by their callers.
LOCAL_GIT_TIMEOUT = 60.0


def _repo_child_env(repo_root: Path) -> dict:
    """os.environ minus the caller's venv, for git children of a lane run under
    `uv run agentflow`: commit/rebase/push fire the repo's hooks, and a hook's
    bare `pytest`/`python` must not resolve AgentFlow's .venv in a non-uv repo
    (the 2026-10-12 Svc_Dashboard leak). Falls back to the raw environment when
    agentflow_loop is absent - scrubbing is an improvement, never a new way to
    fail."""
    try:
        from agentflow_loop.repo_env import clean_env
        return clean_env(repo_root)
    except Exception:                                                    # noqa: BLE001
        return dict(os.environ)


#: A caller-set wall-clock ceiling (time.monotonic seconds) every git() call in
#: the current context honours: a call's own timeout is clamped to what is left,
#: so a bounded pass (the tick's queue bookkeeping sweep) never overruns its
#: budget by a whole 60s fetch. Unset (the default) changes nothing.
_CALL_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "queue_git_call_deadline", default=None)
#: The shortest a clamped call may be given - a local rev-parse needs ~0.1s, and
#: a zero timeout would kill every call the moment the deadline passed.
MIN_CLAMPED_TIMEOUT = 2.0


@contextlib.contextmanager
def call_deadline(seconds: float | None):
    """Within the block, every git() call's timeout is at most the time left
    until `seconds` from now (never below MIN_CLAMPED_TIMEOUT). None = no
    ceiling. Thread-local like any contextvar: a worker thread needs
    contextvars.copy_context() to inherit it."""
    token = _CALL_DEADLINE.set(None if seconds is None
                               else time.monotonic() + max(0.0, float(seconds)))
    try:
        yield
    finally:
        _CALL_DEADLINE.reset(token)


def git(repo_root: Path, *args: str, timeout: float | None = None,
        env: dict | None = None) -> subprocess.CompletedProcess[str]:
    # UTF-8, not the locale codec: `git show <ref>:<file>` hands back the blob
    # verbatim and queue blocks carry "·" and "→" — cp1252 mangles them and the
    # claim check's log parse silently misses (found 2026-09-22 on Windows).
    memo = git_memo.active()
    if memo is not None and args and args[0] in git_memo.READ_ONLY and not env:
        key = ("git", str(repo_root), args)
        if key not in memo:
            memo[key] = _git_run(repo_root, args, timeout, env)
        return memo[key]
    return _git_run(repo_root, args, timeout, env)


def _git_run(repo_root: Path, args: tuple, timeout: float | None,
             env: dict | None) -> subprocess.CompletedProcess[str]:
    limit = LOCAL_GIT_TIMEOUT if timeout is None else timeout
    ceiling = _CALL_DEADLINE.get()
    if ceiling is not None:
        limit = min(limit, max(MIN_CLAMPED_TIMEOUT, ceiling - time.monotonic()))
    proc = subprocess.Popen(["git", "-C", str(repo_root), *args], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            creationflags=_NO_WINDOW, encoding="utf-8", errors="replace",
                            env={**_repo_child_env(repo_root), **_NONINTERACTIVE,
                                 **(env or {})},
                            start_new_session=os.name != "nt")
    try:
        out, err = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        proc.wait(timeout=10)
        print(f"queue: git {' '.join(args)} in {repo_root.name} hung past {limit:g}s - "
              f"killed its process tree", file=sys.stderr)
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _kill_tree(pid: int) -> None:
    """Kill a git process AND its children - `rebase --continue` spawns `git commit`,
    which is what actually hangs; subprocess.run's own timeout kill would orphan it
    and it would keep .git/index.lock. Best-effort, never raises."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                           timeout=15, creationflags=_NO_WINDOW)
        else:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception:                                                   # noqa: BLE001
        pass


def resolved_branch_ref(repo_root: Path, branch: str) -> str:
    """The ref to measure `branch` by: the first configured remote's
    `refs/remotes/<remote>/<branch>` that exists, else `branch` itself (git's
    own local-namespace resolution, refs/heads/<branch> when that exists).

    The remote wins when it and the local ref disagree — 2026-09-25: a
    directive's Review/Done check measured a stale LOCAL branch ref (an
    ancestor of main) while the remote already held a newer tip well past it,
    so `commits_beyond` reported zero and "no commits beyond main". Every
    caller that measures a directive's own Branch row against a base
    (commits_beyond, branch_exists, is_merged) resolves through this one
    helper so they can never disagree about which tip they mean.
    """
    for remote in config.remotes_to_check(repo_root):
        ref = f"refs/remotes/{remote}/{branch}"
        if git(repo_root, "rev-parse", "--verify", "--quiet", ref).returncode == 0:
            return ref
    return branch


def branch_exists(repo_root: Path, branch: str) -> bool:
    return git(repo_root, "rev-parse", "--verify", "--quiet",
              resolved_branch_ref(repo_root, branch)).returncode == 0


def commits_beyond(repo_root: Path, branch: str, base: str) -> int:
    ref = resolved_branch_ref(repo_root, branch)
    result = git(repo_root, "rev-list", "--count", f"{base}..{ref}")
    return int(result.stdout.strip() or 0) if result.returncode == 0 else 0


def default_branch(repo_root: Path) -> str:
    result = git(repo_root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if result.returncode == 0 and "/" in result.stdout:
        return result.stdout.strip().split("/", 1)[1]
    # Prefer local main or master if they exist
    if branch_exists(repo_root, "main"):
        return "main"
    if branch_exists(repo_root, "master"):
        return "master"
    current = git(repo_root, "branch", "--show-current").stdout.strip()
    return current or "main"


def queue_branch(repo_root: Path) -> str:
    """The branch this checkout's queue bookkeeping lives on — the remote ref a
    claim check or claim push must read.

    Status writes commit on the live checkout's HEAD (commit_status) and publish
    with `push <remote> HEAD`, so a queue block is authoritative on whatever
    branch the live checkout sits on: `dev` for a dev-convention repo
    (ExampleMCP), `main` for the default convention. default_branch is only a
    proxy for that answer — refs/remotes/origin/HEAD says `main` for ExampleMCP
    while every queue block lives on `dev`, so probing
    `origin/main:docs/directives/<file>` refused every Approved row there. The
    row's own `Base branch` is not the answer either: a stacked directive bases
    its worktree on a feature branch that carries a stale copy of the block,
    while the bookkeeping still lives on this checkout's branch (the 2026-09-26
    stacked-directive fix). A detached HEAD falls back to default_branch —
    there is no checked-out branch to name.
    """
    return _current_branch(repo_root) or default_branch(repo_root)


def done_target(repo_root: Path, base_branch: str | None) -> str:
    default = default_branch(repo_root)
    if not base_branch:
        return default
    canon = config.canonical_remote_name(repo_root, repo_root.name)
    merged = is_merged(repo_root, base_branch, default, canonical=canon) \
        if branch_exists(repo_root, base_branch) \
        else is_commit_merged(repo_root, base_branch, default, canonical=canon)
    return default if merged else base_branch


def remote_tracking_refs(repo_root: Path, branch: str) -> list[str]:
    """The remote-tracking refs carrying `branch` — `origin/<branch>`,
    `upstream/<branch>`, ... — in `git remote` order; empty when none does.

    The installs push to different forks, so every configured remote is asked —
    the same enumeration the dispatch claim check uses. Local `rev-parse` only,
    no fetch: the answer is whatever the last fetch left, and a remote that was
    never fetched simply contributes nothing.
    """
    remotes = git(repo_root, "remote")
    if remotes.returncode != 0:
        return []
    refs = []
    for name in remotes.stdout.split():
        if name and git(repo_root, "rev-parse", "--verify", "--quiet",
                        f"refs/remotes/{name}/{branch}").returncode == 0:
            refs.append(f"{name}/{branch}")
    return refs


def canonical_ref(repo_root: Path, canonical: str, branch: str) -> str | None:
    """`<canonical>/<branch>` when that remote-tracking ref exists, else None.

    The narrowing primitive every canonical-mode merge check shares: the copy
    of record's tracking ref, or nothing - never a vote across all remotes
    (Canonical_Remote_Directive item c).
    """
    ref = f"{canonical}/{branch}"
    if git(repo_root, "rev-parse", "--verify", "--quiet",
           f"refs/remotes/{ref}").returncode == 0:
        return ref
    return None


def is_merged(repo_root: Path, branch: str, into: str,
              canonical: str | None = None) -> bool:
    """Is `branch` merged into `into`?

    `into` is measured by its remote-tracking refs; the local ref is the
    fallback only when no remote carries the target. A checkout behind its
    remote used to read upstream-merged work as unmerged — on 2026-09-23 that
    refused every mark_done on tower-b, whose checkout sat 126 commits
    behind upstream/main.

    With `canonical` set, only that remote's refs count: targets narrow to
    `canonical/into` (the bare local `into` when canonical carries no such
    ref), and the branch side resolves to `canonical/branch` (the bare local
    `branch` when canonical carries no such ref either) instead of
    resolved_branch_ref's remote-first pick. A stale mirror's agreement can no
    longer pass a branch canonical has not merged - the 2026-09-25
    Merge_Sweep_Pulse false-Done was exactly that shape. `canonical=None`
    keeps the multi-remote vote and resolved_branch_ref's remote-first
    resolution every existing caller had.

    One proof per target: the resolved ref is an ancestor of it. A deleted
    branch has no ref to measure — a merge commit whose message merely names
    the branch is text, not evidence (the 2026-10-03 false Review flip: an
    unrelated commit's message matched the branch name while its recorded
    Head commit was never an ancestor). The recorded `Head commit` is the
    proof a merged-then-deleted branch leaves, and callers measure it through
    is_commit_merged.

    `branch` itself is measured through resolved_branch_ref — a remote's
    tracking ref wins over a stale local one, the shape a cross-remote merge
    leaves (laptop merges its branch into upstream/main, Tower syncs it to
    origin/main, and the merge commit names upstream/main, never the
    directive branch) and the shape 2026-09-25 found (local sat on an
    ancestor of main while the remote already held a tip well past it).
    """
    if canonical:
        ref = canonical_ref(repo_root, canonical, into)
        targets = [ref] if ref else [into]
        branch_ref = canonical_ref(repo_root, canonical, branch) or branch
    else:
        targets = remote_tracking_refs(repo_root, into) or [into]
        branch_ref = resolved_branch_ref(repo_root, branch)
    for target in targets:
        if git(repo_root, "merge-base", "--is-ancestor", branch_ref, target).returncode == 0:
            return True
    return False


def is_commit_merged(repo_root: Path, commit: str, into: str,
                     canonical: str | None = None) -> bool:
    """Is `commit` itself an ancestor of `into`?

    The proof a directive's deleted Branch ref leaves: a merge commit with an
    unrelated message (a custom PR title) never named the branch for a
    message grep to find - and message matching was never evidence anyway.
    The recorded Head commit (store.py's -> Review write) is measured
    directly instead of a name.

    `into` is measured the same way is_merged measures it: by its
    remote-tracking refs, the local ref only when no remote carries it. With
    `canonical` set the same narrowing applies - `canonical/into` or the bare
    local ref, never the multi-remote vote.
    """
    if canonical:
        ref = canonical_ref(repo_root, canonical, into)
        targets = [ref] if ref else [into]
    else:
        targets = remote_tracking_refs(repo_root, into) or [into]
    for target in targets:
        if git(repo_root, "merge-base", "--is-ancestor", commit, target).returncode == 0:
            return True
    return False


def is_on_first_parent_chain(repo_root: Path, commit: str, into: str) -> bool:
    """Is `commit` on the first-parent chain of `into`?

    Used to discriminate between: (1) a branch whose work landed through a
    merge commit (tip is an ancestor but NOT on first-parent chain), and (2)
    a branch that never diverged from main (tip IS on first-parent chain).

    Measures `into` using its remote-tracking refs, same as is_merged.
    """
    targets = remote_tracking_refs(repo_root, into) or [into]
    for target in targets:
        # Check if commit is on the first-parent chain of target using rev-list
        result = git(repo_root, "rev-list", "--first-parent", target)
        if result.returncode == 0:
            for sha in result.stdout.strip().split('\n'):
                if sha.strip() == commit:
                    return True
    return False


def merge_divergence(repo_root: Path, branch: str, into: str) -> tuple[str, str] | None:
    """(remote, short sha) for the first configured remote whose tracking ref of `branch`
    exists and is NOT an ancestor of any of `into`'s targets, while `is_merged` would
    otherwise say True from a different remote's (or the local) ref - i.e. the branch has
    diverged across remotes and only the weaker copy looks merged. None when every
    remote's copy of `branch` that exists agrees, or when the branch is not merged at all
    (that is is_merged's ordinary False, not a divergence)."""
    if not is_merged(repo_root, branch, into):
        return None
    targets = remote_tracking_refs(repo_root, into) or [into]
    remotes = git(repo_root, "remote")
    if remotes.returncode != 0:
        return None
    for remote in remotes.stdout.split():
        ref = f"refs/remotes/{remote}/{branch}"
        if git(repo_root, "rev-parse", "--verify", "--quiet", ref).returncode != 0:
            continue
        if all(git(repo_root, "merge-base", "--is-ancestor", ref, t).returncode != 0
               for t in targets):
            sha = git(repo_root, "rev-parse", "--short", ref).stdout.strip()
            return remote, sha
    return None


def remote_review_tip(repo_root: Path, branch: str,
                      remotes: list[str] | None = None) -> tuple[str, str]:
    """(tip, remote) - the remote-tracking tip a `-> Review` write must find, or StoreError.

    `Review` is a claim that work exists to look at - and work only survives a
    cleaned-up dispatch worktree when it was pushed. Three 2026-09-22 runs wrote
    In progress -> Review and ended with their commits never pushed; two lost
    the work entirely. Same posture as the dispatch claim check
    (service._remote_queue_state): fetch first, and a branch no remote can be
    shown to carry refuses the write. An unverifiable Review claim does not get
    written; the directive stays In progress, where supervision can still see the run.

    Every remote in `remotes` (config.remotes_to_check; default origin) is tried in
    order and the first that carries the branch answers: the installs push to
    different remotes, and a branch published only to a peer's remote was invisible
    here (2026-09-23 split-visibility note, Multi_Remote_Checks_Directive.md).
    """
    remotes = remotes or ["origin"]
    reasons, fetch_failed = [], False
    for remote in remotes:
        try:
            fetch = git(repo_root, "fetch", remote, timeout=FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            fetch_failed = True
            reasons.append(f"{remote}: git fetch failed: {exc}")
            continue
        if fetch.returncode != 0:
            fetch_failed = True
            detail = (fetch.stderr or fetch.stdout).strip().splitlines() or ["unknown error"]
            reasons.append(f"{remote}: git fetch failed: {detail[-1]}")
            continue
        tip = git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}")
        if tip.returncode == 0 and tip.stdout.strip():
            return tip.stdout.strip(), remote
        reasons.append(f"{remote}: no {branch}")
    if len(remotes) == 1:                       # the single-remote wording, unchanged
        if fetch_failed:
            detail = reasons[0].split("git fetch failed: ", 1)[-1]
            raise StoreError(f"cannot verify branch {branch} on {remotes[0]} "
                             f"(git fetch failed: {detail}); refusing Review")
        raise StoreError(f"Review refused: branch {branch} has no commits "
                         "on the remote — push it first")
    tried = "; ".join(reasons)
    if fetch_failed:
        raise StoreError(f"cannot verify branch {branch} on {', '.join(remotes)} "
                         f"(git fetch failed - {tried}); refusing Review")
    raise StoreError(f"Review refused: branch {branch} has no commits "
                     f"on any remote — push it first (tried {tried})")


def newest_main_ref(repo_root: Path, remotes: list[str], base: str) -> str:
    """The most advanced of the remotes' `base` refs (e.g. "upstream/main"), fetching each.

    "main is the newest of the remotes' mains": a checkout that only ever fetched
    origin judged merges against a stale peer mirror (2026-09-23 stale-mirror note).
    A remote that cannot be fetched is skipped; with no remote ref at all this falls
    back to the local `base` name. Fetching refreshes every remote-tracking ref, so
    is_merged(), which votes across all of them, measures current state afterwards.
    """
    best, best_count = None, -1
    for remote in remotes:
        try:
            git(repo_root, "fetch", remote, timeout=FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            continue
        ref = f"{remote}/{base}"
        if git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{ref}").returncode != 0:
            continue
        count = git(repo_root, "rev-list", "--count", ref)
        n = int(count.stdout.strip() or 0) if count.returncode == 0 else 0
        if n > best_count:
            best, best_count = ref, n
    return best or base


def canonical_main_ref(repo_root: Path, canonical: str, into: str) -> str:
    """The canonical remote's `into` ref — `upstream/main` — fetching it first.

    Canonical is correct by definition, not by "most commits", so callers with
    a canonical remote fetch and measure it alone rather than newest_main_ref's
    vote. A failed fetch or a canonical remote that does not carry `into` falls
    back to the bare local `into` — the same fallback shape newest_main_ref
    ends on.
    """
    try:
        git(repo_root, "fetch", canonical, timeout=FETCH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return canonical_ref(repo_root, canonical, into) or into


def now_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


#: A push that outlives this is a stalled remote; the write must not wait on it.
#: A repo whose pre-push hook runs a real suite declares a longer budget via
#: [queue.push_timeout_s].<repo> in the install's agentflow.toml - the global
#: default stays 15s so a fast repo's stall detection never degrades.
PUSH_TIMEOUT = 15

#: The dispatch claim's push is not deferrable bookkeeping like the pushes above:
#: it is the claim CAS's arbiter - the launch must not start until the remote has
#: either taken or refused the claim commit - so it has to wait out a repo's
#: pre-push hook, however heavy (a ~3-minute suite on Svc_Dashboard, 2026-10-12:
#: the 15s kill left the row In progress with no run). A timeout is still
#: survivable: _claim_cas asks the remote whether the commit landed before the
#: client died, and unwinds when it cannot prove the claim.
#:
#: Lock budget (PR #840 review): the claim holds the QueueLock for ONE attempt =
#: fetch (FETCH_TIMEOUT 60) + push (75) + verify-fetch (60) = 195s worst case,
#: plus fast local git. Waiters give up after _lock_timeout = 180s (one remote),
#: so the all-three-stall worst case exceeds a waiter's budget by ~15s; typical
#: and push-only-stall holds (~75s + local) sit well inside it. The retries
#: (claim_retry.RACE_RETRIES = 2, so 3 attempts) each take and RELEASE the lock,
#: so waiters get a window between attempts and timeout x attempts is never one
#: hold. At 300s a single hold (~420s) was over twice a waiter's budget.
#: LOCK_MAX_HOLD is derived from this value (2 x 195 = 390s).
CLAIM_PUSH_TIMEOUT = 75


def push_timeout(repo_root: Path) -> float:
    """The ``git push`` budget for this checkout: PUSH_TIMEOUT normally, the
    install's [queue.push_timeout_s] override when the repo declares one
    (config.push_timeout_s). One resolution shared by the status/claim pushes
    and the lock budgets that bound a hold built on it - the three must agree
    or a legitimately long push reads as a hung holder."""
    return config.push_timeout_s(repo_root) or PUSH_TIMEOUT


#: Transitions a peer must see at once: a claim (a stale peer could double-dispatch it) and
#: Done (a stale peer's auto-update, or a second approve, should not act on work that already
#: closed). Every other status commit waits for the next push (the claim's, Done's, or the
#: pulse's flow beat via flush_pending) - a repo whose pre-push hook runs its full suite paid
#: that per write (laptop 2026-09-24: 4+ minutes per approve).
PUSH_AT_ONCE = ("In progress", "Done")
PENDING_FILE = "queue-push-pending.json"

#: A status push at or past this wall time is hook-slow: the flow lane defers
#: it to the full level rather than paying a repo's pre-push suite inside the
#: flow's hard stop. The hook itself is never skipped or weakened.
HOOK_SLOW_S = 15.0
PUSH_COST_FILE = "queue-push-cost.json"
PUSH_FULL_STATE_FILE = "queue-push-full.json"

#: Wall-clock budget for ONE pending repo's whole flush attempt - the lock
#: wait, the fetch, the integrate, the pushes - so a wedged checkout never
#: holds the step hostage (2026-11-17: RFD_Memory_MCP sat mid-rebase for hours
#: while every flush pass paid fetch/integrate/push retries against it, and
#: the queue-push step hard-stopped three runs in a row). The install's
#: [queue] push_flush_repo_timeout_s overrides; a missing or non-positive
#: value falls back here, like push_timeout_s's bad values.
PUSH_FLUSH_REPO_TIMEOUT_S = 120.0

#: git-dir markers proving a checkout sits mid-rebase, -merge or -cherry-pick.
#: Any one of them means push_status's integrate would fight live operation
#: state it cannot win against - the flush defers the repo instead.
_IN_PROGRESS_MARKERS = ("rebase-merge", "rebase-apply", "MERGE_HEAD",
                        "CHERRY_PICK_HEAD")


def _pending_path() -> Path | None:
    state_dir = config._state_dir()
    return state_dir / PENDING_FILE if state_dir else None


def pending_repos() -> list[str]:
    path = _pending_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path else []
    except (OSError, ValueError):
        data = []
    return [str(r) for r in data if isinstance(r, str)] if isinstance(data, list) else []


def _set_pending(repos: list[str]) -> None:
    path = _pending_path()
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # A repo whose path is gone can never push again - dispatch worktrees and
    # pytest tmp dirs get deleted under their entries (2026-11-17: 56 of 61
    # live entries were dead tmp dirs, retried every beat). Every write site
    # drops them here so one is never carried forward to the next beat.
    path.write_text(json.dumps(sorted(set(r for r in repos if Path(r).is_dir()))),
                    encoding="utf-8")


def _cost_path() -> Path | None:
    state_dir = config._state_dir()
    return state_dir / PUSH_COST_FILE if state_dir else None


def _read_json_dict(path: Path | None) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _push_cost(repo) -> float | None:
    """The last measured status-push wall time for `repo`, or None (unknown or unreadable)."""
    value = _read_json_dict(_cost_path()).get(str(repo))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _record_push_cost(repo, seconds: float) -> None:
    path = _cost_path()
    if path is None:
        return
    try:
        data = _read_json_dict(path)
        data[str(repo)] = round(float(seconds), 2)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    except OSError:
        pass                                  # a cost record is advisory, never a push failure


def hook_slow(repo_root: Path) -> bool:
    """True when this repo's status push is known to pay a slow pre-push hook:
    it declares a [queue.push_timeout_s] override, or its last measured push
    took at least HOOK_SLOW_S. An unreadable cost record reads as not slow."""
    try:
        if config.push_timeout_s(Path(repo_root)) is not None:
            return True
    except Exception:                                                  # noqa: BLE001
        pass
    cost = _push_cost(Path(repo_root))
    return cost is not None and cost >= HOOK_SLOW_S


def _timed_push(repo: str, clock, cap_s: float | None = None) -> bool:
    """push_status with its wall time recorded (the hook-slow measurement), then this
    repo - and only this repo - unmarked from the pending list on success. The hook
    runs exactly as it always did; this only reads the clock around it.

    cap_s bounds the whole attempt: the lock wait shrinks to what is left of
    the cap, and call_deadline clamps every git() call inside push_status to
    the same horizon, so a wedged checkout's git children die at the cap the
    same way PUSH_TIMEOUT kills a push - the repo stays pending and the step
    moves on instead of being held hostage by it.

    The unmark re-reads the pending file fresh and runs under the repo's queue lock,
    so a status write that lands during a long push (it waits on that lock, then adds
    its mark) is serialised after the unmark and never overwritten by a stale
    snapshot. A checkout the lock cannot be taken on pushes unlocked, as push_status
    itself does for a repo with no git dir."""
    started = clock()
    lock = None
    try:
        wait = _lock_timeout(Path(repo))
        if cap_s is not None:
            wait = min(wait, max(1.0, cap_s - (clock() - started)))
        lock = QueueLock(Path(repo), timeout=wait)
        lock.acquire()
    except TimeoutError:
        return False                          # a wedged peer: stays pending for the next beat
    except Exception:                                                  # noqa: BLE001
        lock = None
    try:
        with call_deadline(None if cap_s is None else cap_s - (clock() - started)):
            ok = push_status(Path(repo))
        if ok:
            _set_pending([r for r in pending_repos() if r != repo])
    finally:
        if lock is not None:
            lock.release()
    seconds = clock() - started
    if ok or seconds >= HOOK_SLOW_S:         # a fast failure must not mask a slow hook
        _record_push_cost(repo, seconds)
    return ok


def _lane_cost(repo: str) -> float:
    """Full-lane ordering key: the measured push cost, else the repo's declared
    [queue.push_timeout_s] as a proxy (a declared repo is known-heavy), else 0."""
    cost = _push_cost(repo)
    if cost is not None:
        return cost
    try:
        return config.push_timeout_s(Path(repo)) or 0.0
    except Exception:                                                  # noqa: BLE001
        return 0.0


def _full_lane_order(repos: list[str]) -> list[str]:
    """Cheapest known cost first, rotated to resume at the repo the last
    budget-truncated pass reached, so no repo starves behind a dearer one."""
    ordered = sorted(repos, key=_lane_cost)
    start = _read_json_dict(_state_file(PUSH_FULL_STATE_FILE)).get("start")
    if start in ordered:
        i = ordered.index(start)
        ordered = ordered[i:] + ordered[:i]
    return ordered


def _state_file(name: str) -> Path | None:
    state_dir = config._state_dir()
    return state_dir / name if state_dir else None


def _save_full_start(repo: str | None) -> None:
    path = _state_file(PUSH_FULL_STATE_FILE)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"start": repo}), encoding="utf-8")
    except OSError:
        pass


def _porcelain_dirty_paths(repo_root: Path) -> set[str] | None:
    """Tracked paths carrying staged or unstaged changes; None when `git
    status` itself cannot answer (no repo, no .git). Untracked files never
    count - a live checkout always has some, the same rule _tracked_dirty
    applies inside _integrate_remote."""
    status = git(repo_root, "status", "--porcelain", "-z",
                 "--untracked-files=no")
    if status.returncode != 0:
        return None
    out: set[str] = set()
    fields = status.stdout.split("\0")
    i = 0
    while i < len(fields):
        entry, i = fields[i], i + 1
        if len(entry) < 4 or entry[2] != " ":
            continue
        out.add(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            # a rename/copy record's source path follows as its own NUL field
            if i < len(fields) and fields[i]:
                out.add(fields[i])
            i += 1
    return out


def _integration_tracking_ref(repo_root: Path) -> str | None:
    """`<remote>/<branch>` push_status integrates with, when this checkout has
    fetched it; None for a detached HEAD, no remotes, or a remote branch never
    fetched - the divergence question then has no local answer."""
    remotes = git(repo_root, "remote")
    names = remotes.stdout.split() if remotes.returncode == 0 else []
    remote = _integration_remote(repo_root, names)
    branch = _current_branch(repo_root)
    if not remote or not branch:
        return None
    ref = f"{remote}/{branch}"
    if git(repo_root, "rev-parse", "--verify", "--quiet",
           f"refs/remotes/{ref}").returncode != 0:
        return None
    return ref


def pending_defer_state(repo_root: Path) -> str | None:
    """The dirt-watch tag naming WHY a pending-push repo cannot converge this
    pass - None when nothing cheap stands in the way, and the repo then gets
    the usual fetch/integrate/push attempt, unchanged. Recomputed from live
    git state on every call; never stored.

      "mid-rebase"  - rebase/merge/cherry-pick state in this checkout's git dir
      "diverged"    - ahead AND behind the integration remote with a dirty
                      tree: the rebase the push needs is exactly what the dirt
                      refuses (the 2026-11-17 wedge shape)
      "dirty"       - tracked dirt on the paths the pending commits touch;
                      when those paths cannot be told, any tracked dirt
      "unreachable" - the checkout cannot answer a local `git status` at all
    """
    try:
        git_dir = _git_dir(repo_root)
        if any((git_dir / marker).exists() for marker in _IN_PROGRESS_MARKERS):
            return "mid-rebase"
        dirty = _porcelain_dirty_paths(repo_root)
        if dirty is None:
            return "unreachable"
        if not dirty:
            return None
        ref = _integration_tracking_ref(repo_root)
        if ref is not None:
            counts = git(repo_root, "rev-list", "--count", "--left-right",
                         f"HEAD...{ref}")
            parts = counts.stdout.split()
            if counts.returncode == 0 and len(parts) == 2 \
                    and int(parts[0]) > 0 and int(parts[1]) > 0:
                return "diverged"
            diff = git(repo_root, "diff", "--name-only", f"{ref}...HEAD")
            if diff.returncode == 0 and not dirty & {
                    line.strip() for line in diff.stdout.splitlines()
                    if line.strip()}:
                # dirt the pending commits never touch, on a tree no rebase
                # needs: a plain push never touches the working tree
                return None
        return "dirty"
    except Exception:                                                   # noqa: BLE001
        return "unreachable"


def _repo_flush_cap() -> float:
    """The per-repo wall-clock cap for one flush attempt."""
    try:
        value = config.push_flush_repo_timeout_s()
    except Exception:                                                   # noqa: BLE001
        value = 0
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and value > 0:
        return float(value)
    return PUSH_FLUSH_REPO_TIMEOUT_S


def _log_flush_attempt(repo: str, elapsed: float, result: str) -> None:
    print(f"queue: push flush repo={Path(repo).name} elapsed={elapsed:.1f}s "
          f"result={result}", file=sys.stderr)


def flush_pending(*, lane: str = "flow", budget_s: float | None = None,
                  clock=time.monotonic) -> dict:
    """Push every repo with unpushed status commits, once each. A repo whose push fails
    stays pending for the next beat; a repo whose path is gone can never push again, so
    the entry is dropped, not retried forever.

    Before any attempt, each repo gets a cheap local pre-flight (pending_defer_state):
    a checkout mid-rebase, diverged-with-dirt, dirty on the pending commits' own
    paths, or unreachable is DEFERRED - kept pending and named in "deferred" with its
    state tag - instead of paying fetch/integrate/push retries against a tree that
    cannot converge. Every attempt is capped at [queue] push_flush_repo_timeout_s
    wall-clock (default PUSH_FLUSH_REPO_TIMEOUT_S): past it that repo's git calls die
    at the deadline exactly like PUSH_TIMEOUT kills a push, it stays pending, and the
    next repo still runs - one wedged repo never holds the step hostage. Each repo's
    outcome logs `repo=<name> elapsed=<s> result=<ok|fail|deferred:<state>>`.

    lane="flow" (the pulse's flow beat) leaves a hook_slow repo pending and lists it
    under "deferred" - the full level pays its pre-push hook instead. lane="full" pushes
    every pending repo, cheapest known cost first, stopping between repos once budget_s
    is spent (a push in flight always finishes). A hook is never skipped on any lane."""
    done, left, deferred, dropped = [], [], [], 0
    repos = [r for r in pending_repos()]
    if lane == "full":
        repos = _full_lane_order(repos)
        began = clock()
    stopped_at = None
    cap = _repo_flush_cap()
    for repo in repos:
        started = clock()
        if not Path(repo).is_dir():
            dropped += 1
            continue
        if lane == "flow" and hook_slow(Path(repo)):
            left.append(repo)
            deferred.append({"repo": repo, "reason": "push deferred: hook"})
            _log_flush_attempt(repo, clock() - started, "deferred:hook")
            continue
        if (lane == "full" and budget_s is not None and (done or left)
                and clock() - began >= budget_s):
            left.append(repo)
            stopped_at = stopped_at or repo
            continue
        state = pending_defer_state(Path(repo))
        if state is not None:
            left.append(repo)
            deferred.append({"repo": repo, "reason": f"push deferred: {state}",
                             "state": state})
            _log_flush_attempt(repo, clock() - started, f"deferred:{state}")
            continue
        try:
            ok = _timed_push(repo, clock, cap)
        except Exception as exc:                                        # noqa: BLE001
            # a raising attempt must not cost every repo after it - same rule
            # _push_status_locked applies per remote
            print(f"queue: push flush repo={Path(repo).name} raised: {exc}",
                  file=sys.stderr)
            ok = False
        elapsed = clock() - started
        if ok:
            done.append(repo)
            _log_flush_attempt(repo, elapsed, "ok")
        else:
            left.append(repo)
            if cap is not None and elapsed >= cap:
                deferred.append({"repo": repo, "reason":
                                 f"push attempt exceeded {cap:g}s - killed"})
            _log_flush_attempt(repo, elapsed, "fail")
    # Pushed repos were unmarked one by one (_timed_push) and failed or deferred ones
    # were never touched, so the pending file already holds exactly them plus any mark
    # a status write added meanwhile; only dead entries need a rewrite, read fresh.
    if dropped:
        _set_pending(pending_repos())
    if lane == "full":
        _save_full_start(stopped_at)
    out = {"pushed": done, "pending": pending_repos(), "dropped": dropped}
    if deferred:
        out["deferred"] = deferred
    return out


def clear_pending(repo_root: Path) -> None:
    """Drop `repo_root` from the pending-push list.

    A caller that pushed a transition itself, right after commit_status queued
    it for the next flow beat (a write consequential enough that it must not
    sit unpublished — the dispatch stale-check's own Blocked write is one),
    must also clear the pending mark it left: otherwise the next beat's
    flush_pending redundantly re-pushes a commit that already reached every
    remote. Best-effort, like every other pending-list write.
    """
    try:
        key = str(Path(repo_root).resolve())
        _set_pending([r for r in pending_repos() if r != key])
    except Exception:                                                  # noqa: BLE001
        pass


#: How many times push_status retries its own fetch -> integrate -> push cycle
#: against one remote when the push itself loses a race that a fetch moments
#: earlier did not see - a peer (the Tower's tick, cleanroom, a dispatcher)
#: pushing between our fetch and our push. A genuine race settles in one or
#: two retries; a remote still rejecting past this many is stalled, not
#: racing, and push_status gives up and returns False for that remote so it
#: rejoins the pending list for the next beat, exactly as a dead remote does.
PUSH_RACE_RETRIES = 3

#: How long a caller waits for a peer holding this checkout's queue lock
#: before giving up - generous enough to cover push_status's own worst case
#: (PUSH_RACE_RETRIES+1 attempts, each up to a FETCH_TIMEOUT fetch plus a
#: PUSH_TIMEOUT push) so two legitimate writers on the same checkout never
#: trip each other's timeout, short enough that a genuinely wedged peer does
#: not stall a status write forever.
LOCK_TIMEOUT = 180.0
LOCK_TIMEOUT_PER_REMOTE = 120.0   # one fetch+push worst case per remote (the
                                  # LOCK_TIMEOUT comment's own math, per remote)
LOCK_TIMEOUT_MAX = 900.0         # hard ceiling regardless of remote count
LOCK_POLL_INTERVAL = 0.05
LOCK_FILE_NAME = "agentflow-queue.lock"


def _lock_timeout(repo_root: Path) -> float:
    n = max(1, len(config.remotes_to_check(repo_root)))
    # One fetch+push worst case per remote - a repo with a [queue.push_timeout_s]
    # budget past PUSH_TIMEOUT's can legitimately hold the lock that long per
    # remote, so a waiter's budget grows to match rather than give up on a
    # holder that is working.
    per_remote = max(LOCK_TIMEOUT_PER_REMOTE, FETCH_TIMEOUT + push_timeout(repo_root))
    return min(LOCK_TIMEOUT_MAX, max(LOCK_TIMEOUT, per_remote * n))


#: A holder still alive past this has hung, not worked: the claim CAS is the
#: longest single hold the queue ever takes - fetch, commit, a push that may
#: wait out a repo's whole pre-push suite (CLAIM_PUSH_TIMEOUT), and the
#: refusal's verify-fetch - so twice that bound, not push_status's, is the
#: hang line. A legitimate hold can never reach it.
LOCK_MAX_HOLD = 2 * (2 * FETCH_TIMEOUT + CLAIM_PUSH_TIMEOUT)


def _lock_max_hold(repo_root: Path) -> float:
    """The hang line for a live holder on THIS repo: LOCK_MAX_HOLD when pushes
    run on the default budgets; when [queue.push_timeout_s] grants a budget
    past CLAIM_PUSH_TIMEOUT, twice the hold that budget makes legitimate
    (fetch + push + verify-fetch at the resolved limit). A checkout waiting
    out a heavy pre-push suite is working, not hung - stealing its lock
    mid-push is how two writers end up racing rebase state on one checkout."""
    budget = max(CLAIM_PUSH_TIMEOUT, push_timeout(repo_root))
    return 2 * (2 * FETCH_TIMEOUT + budget)


def _lock_path(repo_root: Path) -> Path:
    return _git_common_dir(repo_root) / LOCK_FILE_NAME


# Same-thread hold depth per lock path: the dispatch claim CAS
# (service._claim_cas) holds the queue lock across update_status, whose
# commit_status takes the identical lock itself - without a counted same-owner
# fast path that inner acquire would wait out LOCK_TIMEOUT on a lock its own
# call already holds. Keyed on (pid, thread ident): a DIFFERENT thread of this
# process is not the same holder - it still serializes on the lock file exactly
# like a foreign pid, so this weakens nothing the file ever excluded.
_HELD: dict[Path, tuple[int, int, int]] = {}


class QueueLock:
    """A cross-process, cross-worktree file lock serializing this checkout's
    own queue git mutations - commit, fetch, rebase/merge, push.

    Before this existed there was nothing stopping two processes sharing one
    checkout (a scheduled flush_pending beat and an interactive status write,
    or two service workers) from running commit_status/push_status at the
    same moment: one's `git add`/`git commit` interleaving with the other's
    rebase, or two rebases fighting over the same rebase-merge state. That is
    a different race from the one _integrate_remote handles - fetch/rebase/
    push already copes with a PEER CHECKOUT (a clone, another install)
    pushing to the same remote between our fetch and our push. This lock is
    about two callers sharing the SAME checkout.

    The lock file (`<git-common-dir>/agentflow-queue.lock`, so every worktree
    of this repo contends for the identical file) records the holder's pid.
    A holder that dies without releasing (killed, crashed, machine reboot)
    leaves a stale lock nothing would otherwise ever clear - the next
    contender finds the pid dead (runner.pid_alive, the same liveness check
    admission and the runner use) and takes the lock over rather than waiting
    out the full timeout.

    Reentrant for the thread already holding it, counted by depth in _HELD:
    the claim CAS (service._claim_cas) wraps update_status in this lock, and
    update_status's commit_status takes the same lock again on the way to its
    commit. Nesting by a different thread or process still serializes on the
    file - only the holder's own nested acquire takes the fast path.
    """

    def __init__(self, repo_root: Path, timeout: float = LOCK_TIMEOUT, *,
                 name: str = LOCK_FILE_NAME):
        # `name` selects a sibling lock file under the same git common dir, so a
        # different critical section (the entity-token registry, the verify lane)
        # gets its own exclusion without contending with queue writes.
        self._path = _git_common_dir(repo_root) / name if name != LOCK_FILE_NAME \
            else _lock_path(repo_root)
        self._repo_root = repo_root
        self._timeout = timeout
        self._max_hold = _lock_max_hold(repo_root)
        self._held = False

    def acquire(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        held = _HELD.get(self._path)
        if held and held[:2] == (os.getpid(), threading.get_ident()):
            _HELD[self._path] = (held[0], held[1], held[2] + 1)
            self._held = True
            return
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                fd = os.open(str(self._path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if self._steal_if_stale():
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"queue lock {self._path} still held past {self._timeout}s")
                time.sleep(LOCK_POLL_INTERVAL)
                continue
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(str(os.getpid()))
            self._held = True
            _HELD[self._path] = (os.getpid(), threading.get_ident(), 1)
            return

    def try_acquire(self) -> bool:
        """One attempt, no waiting: True and held, or False because a LIVE
        holder has it. A stale holder (dead pid) is taken over exactly as
        acquire() does - try_acquire is acquire()'s loop body run once with
        the stale-steal, returning False instead of sleeping."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self._path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if not self._steal_if_stale():
                return False
            try:
                fd = os.open(str(self._path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return False      # a live peer won the race for the stolen slot
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(str(os.getpid()))
        self._held = True
        _HELD[self._path] = (os.getpid(), threading.get_ident(), 1)
        return True

    def _steal_if_stale(self) -> bool:
        """True (and the stale lock removed) when the pid the lock file names
        is no longer alive. False - never fight a lock we cannot prove is
        dead - when the file is missing (a peer just released it, the normal
        race), unreadable, or mid-write (a peer between os.open and writing
        its pid); the caller simply waits out its own timeout in that case."""
        try:
            text = self._path.read_text(encoding="ascii").strip()
            pid = int(text)
        except (OSError, ValueError):
            return False
        if runner.pid_alive(pid):
            # A live holder is trusted until the hold itself has outlived
            # this repo's max-hold line (the lock file's mtime IS the hold's
            # start - it is created once per hold at os.open O_EXCL; the line
            # scales with a [queue.push_timeout_s] budget so a heavy pre-push
            # suite is work, not a wedge). Past that the holder is hung, not
            # working, and waiting out it is what stalled every tick and write
            # on the laptop and the Tower for hours (2026-09-28).
            try:
                age = time.time() - self._path.stat().st_mtime
            except OSError:
                return False
            if age <= self._max_hold:
                return False
            print(f"queue: lock {self._path} held {age:.0f}s by live pid {pid} "
                  f"(limit {self._max_hold:g}s) - treating the holder as hung, "
                  "aborting any stray rebase/merge and taking over", file=sys.stderr)
            _abort_stray_rebase_or_merge(self._repo_root)
        try:
            self._path.unlink()
        except OSError:
            return False
        return True

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        held = _HELD.get(self._path)
        if held and held[:2] == (os.getpid(), threading.get_ident()):
            if held[2] > 1:
                _HELD[self._path] = (held[0], held[1], held[2] - 1)
                return
            _HELD.pop(self._path, None)
        try:
            self._path.unlink()
        except OSError:
            pass

    def __enter__(self) -> "QueueLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def _current_branch(repo_root: Path) -> str | None:
    branch = git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    name = branch.stdout.strip() if branch.returncode == 0 else ""
    # --abbrev-ref prints the literal 'HEAD' on a detached checkout, not an
    # empty string - treat it the same as no branch so queue_branch falls back
    # to default_branch, as its docstring promises.
    return name if name and name != "HEAD" else None


def _tracked_dirty(repo_root: Path) -> bool:
    """True if any TRACKED file is modified or staged. Untracked files are not
    this function's business — a live checkout always has some, integration
    must never touch them, and they must never be a reason to refuse."""
    status = git(repo_root, "status", "--porcelain", "--untracked-files=no")
    return status.returncode != 0 or bool(status.stdout.strip())


def _unmerged_paths(repo_root: Path) -> list[str]:
    diff = git(repo_root, "diff", "--name-only", "--diff-filter=U")
    return [line for line in diff.stdout.splitlines() if line.strip()] if diff.returncode == 0 else []


def _conflict_blob(repo_root: Path, stage: int, rel: str) -> str | None:
    show = git(repo_root, "show", f":{stage}:{rel}")
    return show.stdout if show.returncode == 0 else None


def _resolve_queue_conflicts(repo_root: Path) -> bool:
    """Resolve every currently-conflicted path as a queue-block union, `git add`ing
    each one that resolves cleanly. Returns False, leaving every path exactly as
    the conflict left it, the moment one path is not a clean queue-block-only
    conflict — the caller aborts the rebase/merge instead of committing a guess.

    The union rule: both sides' status logs merged and de-duplicated, and the
    table fields taken from whichever side logged the later entry — "newest
    write wins, nothing is dropped", the same rule commit_status's own
    optimistic expected-status check enforces for one writer at a time,
    extended to two writers who each passed that check against a base the
    other had already moved past.
    """
    paths = _unmerged_paths(repo_root)
    if not paths:
        return False
    blank = qb.QueueState()
    for rel in paths:
        ours_text = _conflict_blob(repo_root, 2, rel)
        theirs_text = _conflict_blob(repo_root, 3, rel)
        if ours_text is None or theirs_text is None:
            return False
        ours_state, theirs_state = qb.parse(ours_text), qb.parse(theirs_text)
        if ours_state is None or theirs_state is None:
            return False
        try:
            # A conflict outside the block (two writers editing the directive's
            # own body, not the machine-managed block) is not this rule's job —
            # nothing here has any business guessing how to merge prose.
            if qb.splice(ours_text, blank) != qb.splice(theirs_text, blank):
                return False
        except qb.TransitionError:
            return False
        merged_log = tuple(sorted(set(ours_state.log) | set(theirs_state.log)))
        theirs_is_later = bool(theirs_state.log) and (
            not ours_state.log or theirs_state.log[-1] > ours_state.log[-1]
        )
        winner = theirs_state if theirs_is_later else ours_state
        merged = dataclasses.replace(winner, log=merged_log)
        try:
            # splice refuses a Status outside STATUSES too: a side carrying an
            # annotated cell is not a clean queue-block resolution - bail and
            # let a human normalize the row rather than write the wedge back.
            resolved = qb.splice(ours_text, merged)
        except qb.TransitionError:
            return False
        try:
            (repo_root / rel).write_bytes(resolved.encode("utf-8"))
        except OSError:
            return False
        if git(repo_root, "add", "--", rel).returncode != 0:
            return False
    return True


def _resolved_git_path(repo_root: Path, which: str) -> Path:
    """`git rev-parse --git-dir` (which="--git-dir") or --git-common-dir,
    resolved to an absolute path. Both can come back relative to `repo_root`
    (the ordinary case) - never assume `repo_root / ".git"` directly, since a
    linked worktree's own git-dir lives under the main checkout's
    `.git/worktrees/<name>` instead."""
    result = git(repo_root, "rev-parse", which)
    raw = result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else ".git"
    path = Path(raw)
    return path if path.is_absolute() else (repo_root / path).resolve()


def _git_dir(repo_root: Path) -> Path:
    """This checkout's own git-dir - where ITS rebase-merge/rebase-apply/
    MERGE_HEAD markers live. A linked worktree has its own (`.git/worktrees/
    <name>/`), distinct from the shared common dir the queue lock uses."""
    return _resolved_git_path(repo_root, "--git-dir")


def _git_common_dir(repo_root: Path) -> Path:
    """The git dir every worktree of this repo shares - where the
    cross-process queue lock file lives, so two worktrees (or two processes
    in the same checkout) contend for the same lock."""
    return _resolved_git_path(repo_root, "--git-common-dir")


def _abort_stray_rebase_or_merge(repo_root: Path) -> None:
    """Best-effort cleanup for a checkout left mid-rebase or mid-merge -
    called from a `finally`, so it must never itself raise (a failure here
    must not mask whatever exception is already propagating).

    Before this existed, _rebase_onto and _merge_fallback only cleaned up
    when git itself returned a nonzero code: an exception raised by git()
    (OSError, a timeout) or by _resolve_queue_conflicts left the checkout mid
    -rebase, and both callers' `except Exception` handlers swallowed it
    without ever running `rebase --abort` - the next status write on that
    checkout then found an unrelated rebase in progress. Checking the actual
    markers (rather than a boolean flag threaded through) also makes this
    correct after a partial success (e.g. `rebase --continue` itself raised
    after already clearing rebase-merge - nothing left to abort)."""
    git_dir = _git_dir(repo_root)
    try:
        if (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists():
            git(repo_root, "rebase", "--abort")
        elif (git_dir / "MERGE_HEAD").exists():
            git(repo_root, "merge", "--abort")
    except Exception:                                                   # noqa: BLE001
        pass


def _rebase_onto(repo_root: Path, remote_ref: str) -> bool:
    """Rebase the local commits ahead of `remote_ref` onto it — these are only
    ever this checkout's own unpushed queue commits (single-file queue-block
    edits), so a rebase here rewrites nothing any remote has ever carried.

    The `finally` guarantees the checkout never leaves this function mid
    -rebase, whether the rebase's own conflict resolution failed normally or
    something along the way (git() itself, or _resolve_queue_conflicts)
    raised instead of returning.
    """
    try:
        rebase = git(repo_root, "rebase", remote_ref)
        if rebase.returncode == 0:
            return True
        if _resolve_queue_conflicts(repo_root) and git(repo_root, "rebase", "--continue").returncode == 0:
            return True
        return False
    finally:
        _abort_stray_rebase_or_merge(repo_root)


def _merge_fallback(repo_root: Path, remote_ref: str) -> bool:
    """A rebase that could not be resolved as a clean queue-block union falls
    back to an ordinary merge commit — slower to read, but it never rewrites
    a commit, local or remote, and a merge conflict gets the identical
    union-resolve chance a rebase conflict gets.

    Same `finally` guarantee as _rebase_onto: whatever left the merge
    unresolved (a normal conflict, or an exception mid-resolve), the checkout
    never comes out of this function mid-merge.
    """
    try:
        merge = git(repo_root, "merge", "--no-edit", "-m",
                    f"Merge {remote_ref} into queue writes", remote_ref)
        if merge.returncode == 0:
            return True
        if _resolve_queue_conflicts(repo_root) and git(repo_root, "commit", "--no-edit").returncode == 0:
            return True
        return False
    finally:
        _abort_stray_rebase_or_merge(repo_root)


class DivergedRemote(Exception):
    """The canonical remote's branch moved somewhere that does not descend from
    its last-known head: never integrated, never pushed to."""


def _integration_remote(repo_root: Path, names: list[str]) -> str | None:
    """The ONE remote push_status may integrate (rebase/merge) with: this
    checkout's canonical remote (config.canonical_remote_name - the same
    by-account resolution reconcile and merge use). Only when no remote names
    the canonical account at all (a team repo; nothing to tell a mirror
    from the copy of record) does it fall back to the sole remote, or `origin`.

    2026-12-03 12:00: push_status integrated with EVERY remote, so on the Tower
    it rebased the live checkout onto origin/main - the diverged fork -
    and fell back to a merge commit ("Merge origin/main into queue writes")
    pushed to both remotes. A non-canonical mirror is never merged into main.
    """
    try:
        canon = config.canonical_remote_name(repo_root, repo_root.name)
    except Exception:                                                   # noqa: BLE001
        canon = None
    if canon:
        return canon if canon in names else None
    if len(names) == 1:
        return names[0]
    return "origin" if "origin" in names else None


def _integrate_remote(repo_root: Path, remote: str, branch: str) -> bool:
    """Fetch `remote` and rebase `branch`'s own unpushed commits onto it, so
    the push right after this call is not rejected non-fast-forward by a peer
    that pushed since this checkout last synced (2026-09-27: every queue
    write's push failed non-fast-forward against a remote other writers push
    to every minute; nothing here ever fetched first).

    Only ever touches the working tree when this checkout has its own commits
    to publish (`branch` strictly ahead of `remote`'s tip) — a checkout with
    nothing of its own ahead is left exactly as it was, never fast-forwarded
    onto a peer's newer commit: push_status is "publish my write", not "sync
    my checkout", and a caller that calls it opportunistically with nothing to
    publish (service.py's pre-claim-check flush) must still read back its own
    last write afterwards, not a peer's.

    Returns whether HEAD is now safe to push (already at, or rebased/merged
    ahead of, the remote's tip). False leaves the checkout exactly as it was —
    any rebase or merge this call started is aborted before returning — so the
    caller's own push attempt is left to fail and rejoin the pending list
    exactly as it did before this existed.
    """
    remote_ref = f"{remote}/{branch}"
    # The last-known canonical head: the tracking ref as it stood BEFORE this
    # fetch. A fetch that moves it anywhere but forward (a force-push, a
    # rewound or wrong remote) is refused below - never a rebase/merge base.
    prior = git(repo_root, "rev-parse", "--verify", "-q", remote_ref)
    last_known = prior.stdout.strip() if prior.returncode == 0 else ""
    try:
        # No branch argument: `git fetch <remote> <branch>` only updates
        # FETCH_HEAD, not refs/remotes/<remote>/<branch> - every rev-list and
        # rev-parse below reads that tracking ref, and a fetch that left it
        # stale would integrate (or skip integrating) against the wrong base.
        fetch = git(repo_root, "fetch", remote, timeout=FETCH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"queue: integrate fetch from {remote} failed: {exc}", file=sys.stderr)
        return False
    if fetch.returncode != 0:
        detail = (fetch.stderr or fetch.stdout).strip().splitlines() or ["unknown error"]
        print(f"queue: integrate fetch from {remote} failed: {detail[-1]}", file=sys.stderr)
        return False
    now_ref = git(repo_root, "rev-parse", "--verify", "-q", remote_ref)
    if now_ref.returncode != 0:
        return True  # the remote has no such branch yet - the plain push creates it
    head = now_ref.stdout.strip()
    if last_known and head != last_known and git(
            repo_root, "merge-base", "--is-ancestor", last_known, head).returncode != 0:
        raise DivergedRemote(
            f"{remote_ref} moved to {head[:10]}, which does not descend from the "
            f"last-known head {last_known[:10]} - refusing to integrate or push")
    behind = git(repo_root, "rev-list", "--count", f"HEAD..{remote_ref}")
    if behind.returncode != 0:
        return False
    if behind.stdout.strip() == "0":
        return True  # already at or ahead of the remote's tip - nothing to integrate
    ahead = git(repo_root, "rev-list", "--count", f"{remote_ref}..HEAD")
    if ahead.returncode != 0:
        return False
    if ahead.stdout.strip() == "0":
        # Nothing of OURS to publish here - the remote already carries at least
        # everything this checkout has. Fast-forwarding the working tree onto a
        # peer's newer commit is not push_status's job: some callers flush
        # pending pushes opportunistically with nothing new of their own to
        # publish (service.py's pre-claim-check flush, before it reads the
        # remote to see whether a peer already claimed the row) - the file on
        # disk must stay exactly as this checkout's own last write left it, so
        # a caller reading it right after sees its own state, not a peer's.
        return False
    if _tracked_dirty(repo_root):
        # The live checkout may have untracked files (never touched, never a
        # reason to refuse) but a TRACKED non-queue change means this is not a
        # clean queue-only checkout right now - integrating over it risks a
        # rebase/merge losing or misattributing someone's in-progress edit.
        print(f"queue: {repo_root.name} has uncommitted tracked changes outside "
              "the queue write - leaving the push pending rather than integrating "
              "over them", file=sys.stderr)
        return False
    return _rebase_onto(repo_root, remote_ref) or _merge_fallback(repo_root, remote_ref)


def push_status(repo_root: Path) -> bool:
    """Publish the just-committed queue transition to every remote.

    A claim the sibling install cannot see is no claim at all: status writes
    used to sit local until some unrelated push carried them — the ~10-minute
    window in which both installs approved and dispatched the same directive
    on 2026-09-23 (Bookkeeping_Push_Sweep, Mass_Deletion_Guard). Pushing HEAD
    to each configured remote right after the commit shrinks the window to
    the peer's fetch cadence — seconds, not minutes.

    Before pushing to the CANONICAL remote (_integration_remote), fetches it
    and integrates via _integrate_remote (rebase, or a merge-commit fallback,
    of this checkout's own unpushed queue commits) so a peer's push in the
    meantime does not reject ours outright — every other remote (a mirror)
    only ever gets a plain fast-forward push, never an integration, so a
    diverged mirror's commits can never enter main —
    the non-fast-forward loop that left 8 repos stuck pending and needed two
    manual reconciles in a day (2026-09-27). PUSH_RACE_RETRIES bounds retrying
    that fetch -> integrate -> push cycle when the push itself still loses a
    race against a peer who pushed between our fetch and our push.

    Best-effort like the commit itself: every failure is a stderr line, never
    an exception — a queue write is never blocked by a network blip, and a
    failed push is exactly what the bookkeeping sweep retries. Returns whether
    every remote took it.

    Runs under this checkout's QueueLock (a peer sharing the same checkout,
    not the multi-remote race _integrate_remote already handles) so a
    concurrent commit_status/push_status on the same repo_root cannot
    interleave a `git add`/`git commit` with this call's own fetch/rebase/
    push. A lock this call cannot get within LOCK_TIMEOUT is treated exactly
    like any other failure - the push stays pending for the next beat.
    """
    try:
        with QueueLock(repo_root, timeout=_lock_timeout(repo_root)):
            return _push_status_locked(repo_root)
    except TimeoutError as exc:
        print(f"queue: status push to {repo_root.name} skipped: {exc}", file=sys.stderr)
        return False


def _push_status_locked(repo_root: Path) -> bool:
    """push_status's body, run with this checkout's QueueLock already held."""
    try:
        remotes = git(repo_root, "remote")
        if remotes.returncode != 0:
            return False
        branch = _current_branch(repo_root)
    except Exception as exc:
        print(f"queue: status push failed: {exc}", file=sys.stderr)
        return False
    ok = True
    # The repo's resolved push budget, once: PUSH_TIMEOUT, or the install's
    # [queue.push_timeout_s] override for a repo whose pre-push hook legitimately
    # runs that long (Svc_Dashboard's ~130s suite, 2026-11-15).
    budget = push_timeout(repo_root)
    names = remotes.stdout.split()
    integrate_with = _integration_remote(repo_root, names)
    # The canonical remote goes first: it is the one integrated with, and a
    # mirror only ever takes HEAD as a plain fast-forward after it.
    ordered = sorted(names, key=lambda name: name != integrate_with)
    for remote in ordered:
        try:
            pushed = False
            detail = "unknown error"
            canonical = remote == integrate_with
            # Only the canonical remote is fetched-and-integrated and retried; a
            # mirror that has diverged just rejects the push (non-fast-forward)
            # and stays a stderr line - its commits never enter main.
            for attempt in range(PUSH_RACE_RETRIES + 1 if canonical else 1):
                try:
                    if branch and canonical:
                        _integrate_remote(repo_root, remote, branch)
                    push = git(repo_root, "push", remote, "HEAD", timeout=budget)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    detail = str(exc)
                    break
                if push.returncode == 0:
                    pushed = True
                    break
                lines = (push.stderr or push.stdout).strip().splitlines()
                detail = lines[-1] if lines else "unknown error"
                # Any attempt short of the last retries via _integrate_remote's next
                # fetch, which is exactly what turns a losing race into a win.
            if not pushed:
                print(f"queue: status push to {remote} failed: {detail}", file=sys.stderr)
                ok = False
                continue
            head = git(repo_root, "rev-parse", "HEAD")
            sha = head.stdout.strip() if head.returncode == 0 else ""
            if sha:
                # A status push IS main advancing on that remote - telling the
                # peer shrinks the stale-mirror window to seconds.
                _announce("main_advanced", {"repo": repo_root.name, "remote": remote,
                                            "sha": sha, "suite": None})
        except Exception as exc:
            # A remote whose fetch/rebase/push raised something unexpected
            # (rather than returning a nonzero code, already handled above)
            # must not cost every OTHER remote its push - this used to be one
            # `except Exception` around the whole loop that returned False for
            # the entire function, leaving remotes after the failing one never
            # even attempted.
            print(f"queue: status push to {remote} failed: {exc}", file=sys.stderr)
            ok = False
            continue
    return ok


#: git-dir entries that mean a sequence or merge is genuinely in flight - any
#: one of them beside CHERRY_PICK_HEAD keeps the marker untouched.
_PICK_KEEP_MARKERS = ("sequencer", "rebase-merge", "rebase-apply",
                      "MERGE_HEAD", "REVERT_HEAD")


def _git_paths(repo_root: Path, names: tuple[str, ...]) -> list[Path] | None:
    """Where git itself keeps each of `names` for this checkout, or None.

    Asks `git rev-parse --git-path` rather than reading `.git` by hand: a
    `.git` FILE may hold a relative `gitdir:` (submodules,
    worktree.useRelativePaths) that only git resolves correctly - resolved
    against the process cwd it pointed nowhere (PR #895 review, 2026-10-15).
    A relative answer is relative to repo_root (git runs with -C repo_root).
    """
    args = [a for name in names for a in ("--git-path", name)]
    out = git(repo_root, "rev-parse", *args)
    lines = out.stdout.splitlines() if out.returncode == 0 else []
    if len(lines) != len(names) or not all(line.strip() for line in lines):
        return None
    return [p if p.is_absolute() else Path(repo_root) / p
            for p in (Path(line.strip()) for line in lines)]


#: A full git object id (SHA-1 or SHA-256) - the only thing git itself writes
#: into CHERRY_PICK_HEAD. Anything else is not provably a finished pick.
_FULL_OID = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


def _index_clean_but(repo_root: Path, allowed: str | None) -> bool:
    """True only when the index holds no unmerged entries and nothing staged
    except `allowed` (repo-relative posix path). Any git failure -> False."""
    unmerged = git(repo_root, "ls-files", "-u", "-z")
    if unmerged.returncode != 0 or unmerged.stdout.strip("\0\n"):
        return False
    staged = git(repo_root, "diff", "--cached", "--name-only", "-z")
    if staged.returncode != 0:
        return False
    names = [n for n in staged.stdout.split("\0") if n.strip()]
    return all(n == allowed for n in names)


def _clear_stale_pick_marker(repo_root: Path, allowed: str | None = None) -> bool:
    """Remove CHERRY_PICK_HEAD when it is provably leftover; True if removed.

    An interrupted `git pull --rebase` (each pick IS a cherry-pick) or a killed
    bookkeeping pick leaves the marker behind, and `git commit --only -- <paths>`
    then refuses outright ("cannot do a partial commit during a cherry-pick"):
    every commit_status write lands on disk but never in git (2026-10-15, the
    live checkout: cycles of queue writes sat uncommitted behind a stale marker).

    Stale means BOTH: the marker names a commit already an ancestor of HEAD (the
    pick's content landed), and none of _PICK_KEEP_MARKERS exists (nothing is
    genuinely mid-pick, mid-rebase, mid-merge or mid-revert). Ancestry alone
    proves nothing: a single `git cherry-pick <ancestor>` that conflicts
    leaves no sequencer dir, and clearing its marker let `commit --only` land
    on top of the unresolved conflict and lose the pick (PR #895 review,
    2026-12-13). So the index must also be clean - no unmerged entries and
    nothing staged but `allowed`, the one path the caller is committing - and
    the marker must hold a full hex object id. An empty marker is meaningless
    by definition and is also cleared (the index checks still apply). A pick
    whose net effect is empty (its change already in HEAD, nothing left staged
    or unmerged) is indistinguishable from a finished one and is treated as
    stale. Callers that stage first must check for unmerged entries BEFORE
    staging (commit_file does): `git add` resolves a conflict on the path it
    adds, hiding it from this check. Every path comes from
    git itself (_git_paths), so linked worktrees and relative gitdir pointers
    work. Any doubt - sha not in history, sequence state present, git or
    filesystem error - keeps the marker and lets the commit fail loudly, same
    as before this helper existed. A git process starting a new pick between
    the check and the unlink is a race this cannot close; the queue lock keeps
    the queue's own git calls out of it.
    """
    try:
        paths = _git_paths(repo_root, ("CHERRY_PICK_HEAD",) + _PICK_KEEP_MARKERS)
        if paths is None:
            return False
        marker, keep = paths[0], paths[1:]
        if not marker.is_file() or any(p.exists() for p in keep):
            return False
        sha = marker.read_text(encoding="utf-8", errors="replace").strip()
        if sha and not _FULL_OID.fullmatch(sha):
            return False                            # not an object id git wrote: not provably stale
        if sha and git(repo_root, "merge-base", "--is-ancestor", sha,
                       "HEAD").returncode != 0:
            return False                            # pick not in history: could be real pending work
        if not _index_clean_but(repo_root, allowed):
            return False                            # conflict or other staged work: a live pick
        marker.unlink()
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return True


def commit_file(repo_root: Path, path: Path, message: str) -> str | None:
    """Commit exactly `path` under `message`; return the short sha or None.

    The guards are commit_status's own: the [queue] commit_status flag, a checkout
    on the queue's home branch only (main/master, or the file's declared Base
    branch), and never a raise or a block - the write already happened,
    so every failure ends as a line on stderr and None. Used by callers whose
    commit is not a queue transition (docs/FOLLOWUPS.md writes) and so carries a
    caller-chosen message and does none of the status push bookkeeping.
    """
    try:
        if not config.commit_status_enabled():
            print(f"queue: status write for {path.name} left uncommitted - "
                  f"{repo_root.name}'s [queue] commit_status is off", file=sys.stderr)
            return None
        branch = git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
        branch_name = branch.stdout.strip() if branch.returncode == 0 else ""
        # The queue's home branch: main/master covers the default convention;
        # a directive whose block declares `Base branch` names it for the rest
        # (ExampleMCP's queue lives on `dev` - refusing the commit there meant
        # the claim CAS's own write could never land on a commit_status
        # install, 2026-10-11).
        try:
            home_branch = read_state(path).base_branch
        except (OSError, StoreError):
            home_branch = None
        if branch.returncode != 0 or (branch_name not in ("main", "master")
                                    and branch_name != home_branch):
            # [queue] commit_status = true means this install promised to keep
            # docs/directives/ commits from piling up uncommitted - silently
            # skipping here defeats that promise with zero trace (2026-09-25:
            # WhisperUI on the Tower sat on branch `whisperx`; three status
            # writes landed on disk and never in git, and nothing said so).
            # Loud, not blocking: the write already happened and must never
            # be rolled back for this.
            print(f"queue: status write for {path.name} left uncommitted - "
                  f"{repo_root.name} is checked out on "
                  f"{branch_name or 'a detached HEAD'}, not main/master or the "
                  "row's declared base", file=sys.stderr)
            return None
        rel = path.relative_to(repo_root).as_posix()
        # Read the unmerged state BEFORE staging: `git add` resolves an
        # unmerged entry on rel itself, so a pick that conflicts on the very
        # file being committed (UU rel) would look clean afterwards and its
        # marker would be cleared under a live pick (PR #895 review,
        # 2026-12-13). Anything unmerged - or a failed check - keeps it.
        unmerged = git(repo_root, "ls-files", "-u", "-z")
        clean_before_add = (unmerged.returncode == 0
                            and not unmerged.stdout.strip("\0\n"))
        if git(repo_root, "add", "--", rel).returncode != 0:
            print(f"queue: could not stage {rel} for a status commit", file=sys.stderr)
            return None
        committed = git(repo_root, "commit", "--only", "-m", message, "--", rel)
        if (committed.returncode != 0 and clean_before_add
                and _clear_stale_pick_marker(repo_root, rel)):
            # Only the stale marker blocked the partial commit - retry it once.
            committed = git(repo_root, "commit", "--only", "-m", message,
                            "--", rel)
        if committed.returncode != 0:
            print(f"queue: status commit failed: {committed.stderr.strip()}", file=sys.stderr)
            return None
        sha = git(repo_root, "rev-parse", "--short", "HEAD")
        return sha.stdout.strip() if sha.returncode == 0 else None
    except Exception as exc:
        print(f"queue: status commit failed: {exc}", file=sys.stderr)
        return None


def commit_status(repo_root: Path, path: Path, old: str | None, new: str, actor: str,
                  *, defer_push: bool = False) -> str | None:
    """Commit exactly the directive file a status write touched; return the short sha or None.

    The write already happened, so this must never raise and never block it: the
    [queue] commit_status flag off, a checkout on anything but the queue's home
    branch, and every git failure all end the same way - a line on stderr and None.

    Holds this checkout's QueueLock across the commit AND (for PUSH_AT_ONCE
    statuses) the push that follows it - the same lock push_status takes on
    its own for a deferred push - so a peer sharing this checkout can never
    interleave its own `git add`/`git commit`/rebase with this call's. Calls
    _push_status_locked directly rather than the public push_status, which
    would otherwise try to re-take a lock this call already holds.

    defer_push=True (the dispatch claim CAS) commits but marks the repo pending
    instead of pushing: _push_status_locked's fetch-integrate-push would happily
    union-merge a peer's competing claim commit, which is exactly the race the
    CAS's own ff-only push must lose to, not absorb.
    """
    # Every queue write funnels through here, so this is the one place this
    # process drops its memoized scans (scan_memo): the write already landed
    # on disk, and a skipped/failed commit must never leave the memo lying.
    scan_memo.invalidate()
    try:
        with QueueLock(repo_root, timeout=_lock_timeout(repo_root)):
            sha = commit_file(repo_root, path,
                              f"Queue: {path.name} {old or 'none'} -> {new} ({actor})")
            if sha is None:
                return None
            key = str(Path(repo_root).resolve())
            if defer_push:
                _set_pending(pending_repos() + [key])
            elif new in PUSH_AT_ONCE or _pending_path() is None:
                # A claim goes out now, carrying any batched commits in the same push.
                if _push_status_locked(repo_root):
                    _set_pending([r for r in pending_repos() if r != key])
                else:
                    _set_pending(pending_repos() + [key])
            else:
                _set_pending(pending_repos() + [key])   # the next claim or flow beat pushes it
            return sha
    except TimeoutError as exc:
        print(f"queue: status commit for {path.name} skipped: {exc}", file=sys.stderr)
        return None
    except Exception as exc:
        print(f"queue: status commit failed: {exc}", file=sys.stderr)
        return None


def _read(path: Path) -> tuple[str, str]:
    raw_bytes = path.read_bytes()
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A bare codec error names a byte position, not a file - and used to
        # crash mark_done for every directive in a repo the moment
        # _open_children's scan reached one bad file (2026-09-25). Naming the
        # path here is what lets a caller report (or skip) it clearly.
        raise StoreError(f"cannot read {path}: not valid UTF-8 ({exc})") from exc
    newline = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n"), newline


def read_state(path: Path) -> qb.QueueState:
    text, _ = _read(path)
    return qb.parse(text) or qb.QueueState()


def update_status(
    path: Path,
    repo_root: Path,
    new_status: str,
    expected_status: str | None,
    actor: str,
    *,
    assigned_to: str | None = None,
    branch: str | None = None,
    base_branch: str | None = None,
    note: str | None = None,
    now: str | None = None,
    delegated: bool = False,
    cloud_reattach: bool = False,
    base_commit: str | None = None,
    depends_on: list[str] | None = None,
    defer_push: bool = False,
) -> qb.QueueState:
    text, newline = _read(path)
    current = qb.parse(text) or qb.QueueState()
    if current.status != expected_status:
        raise StoreError(
            f"status changed since you read it: now {current.status or 'none'}, "
            f"expected {expected_status or 'none'}"
        )

    # Check transition legality BEFORE git checks, so rule violations are reported first
    try:
        # `policy` comes from the block we just parsed, exactly as qb.apply does it - this
        # pre-flight duplicates apply's validation to report rule violations before the
        # git checks, so it has to be given the same inputs or it refuses what apply
        # would allow. Omitting it made every policy-approved dispatch fail with
        # "Queued -> Approved is Robert's call", from a check that ran two frames early.
        qb.check_fields(current)
        qb.check_transition(current.status, new_status, actor, branch=branch or current.branch,
                            note=note, policy=current.policy, delegated=delegated,
                            log=current.log, assigned_to=current.assigned_to,
                            new_assigned_to=assigned_to,
                            # the delegate's requeue window is measured against the
                            # same stamp apply() will write, not a second clock read
                            now=now or now_stamp(), current_branch=current.branch,
                            cloud_reattach=cloud_reattach)
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc

    target_branch = branch or current.branch
    # The copy of record, when this checkout can name one (Canonical_Remote):
    # Review asks it first and the Done gate measures it alone. None on a repo
    # with no canonical remote at all keeps today's multi-remote behavior
    # byte-for-byte - the team-repo no-op is this value doing nothing.
    canon = config.canonical_remote_name(repo_root, repo_root.name)
    # Imported lazily: head_resolve calls back into this module (store.git,
    # resolved_branch_ref), so a top-level import would be circular.
    from directive_queue_mcp import head_resolve
    head_commit = None
    head_remote = None
    remote_tip, answered_by = None, None
    # A row may move only its Branch row on a same-status write
    # (check_transition's same-status branch-move gate is what lets the edge
    # reach here). Review/Blocked keep the original bookkeeping shape - the
    # branch must already be MERGED, the way a rebuilt/renamed branch's work
    # was recorded before this generalised. Every other status is a plain
    # correction of a wrong Branch row (2026-09-25: a directive's Branch
    # pointed at an empty branch while the real work sat on a differently
    # named one) - it only needs to exist on a remote, never merged.
    branch_move = (new_status == current.status
                   and branch is not None and branch != current.branch)
    if branch_move and new_status in ("Review", "Blocked"):
        into = base_branch or current.base_branch or default_branch(repo_root)
        newest_main_ref(repo_root, config.remotes_to_check(repo_root), into)
        if not is_merged(repo_root, branch, into):
            measured = remote_tracking_refs(repo_root, into)
            detail = ", ".join(measured) if measured \
                else f"local {into} (no remote-tracking ref)"
            raise StoreError(f"branch {branch!r} is not merged into {into} "
                             f"(measured against {detail}); a same-status Branch "
                             "move only records merged work")
        note = f"{note} branch -> {branch} (merged)" if note \
            else f"branch -> {branch} (merged)"
    elif branch_move:
        remotes = config.remotes_to_check(repo_root)
        for remote in remotes:
            try:
                git(repo_root, "fetch", remote, timeout=FETCH_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                continue
        if not remote_tracking_refs(repo_root, branch):
            raise StoreError(f"branch {branch!r} does not exist on any remote "
                             f"({', '.join(remotes)}); a same-status Branch "
                             "correction needs a pushed branch")
        note = f"{note} branch -> {branch} (corrected)" if note \
            else f"branch -> {branch} (corrected)"
    if new_status == "Review" and not branch_move:
        if not target_branch or not branch_exists(repo_root, target_branch):
            raise StoreError(f"branch {target_branch!r} does not exist in {repo_root.name}")
        # A row that finished outside a dispatch (a branch pushed by hand,
        # Queued or Draft with no dispatch ever recording it) has no In
        # progress step to have written this note - record it here so the
        # log still says why the row skipped straight to Review.
        if current.status in ("Queued", "Draft"):
            note = f"{note} finished outside a dispatch" if note \
                else "finished outside a dispatch"
        base = base_branch or current.base_branch or default_branch(repo_root)
        if base == target_branch:
            # A requeue onto the same branch records that branch as its own base
            # (the WIP stays and the run builds on it) - measuring commits against
            # it is zero by construction. The dispatch's Base commit, else the
            # default branch, is the real mark.
            base = current.base_commit or default_branch(repo_root)
        # Measure the copy of record's ref when it exists: a mirror's tracking
        # ref can still sit at the branch's base commit while canonical already
        # holds the published tip (2026-09-26 Tower: resolved_branch_ref's
        # origin-first pick read origin/<branch> - the fork's
        # ref - and this write refused "no commits beyond main" on work
        # upstream already carried). Same narrowing canonical= gives the
        # merge checks; the multi-remote pick stays for a checkout with no
        # canonical remote at all.
        measured = (canon and canonical_ref(repo_root, canon, target_branch)) \
            or resolved_branch_ref(repo_root, target_branch)
        if commits_beyond(repo_root, measured, base) == 0:
            raise StoreError(f"branch {target_branch} has no commits beyond {base}")
        # Review is a claim that work exists to review — and work only survives a
        # cleaned-up worktree when it was pushed. The remote must carry the
        # branch, and (when the dispatch recorded a Base commit) carry commits
        # past it. Every failure refuses the write; the run stays In progress.
        remotes = config.remotes_to_check(repo_root)
        if canon and remotes[:1] != [canon]:
            # The copy of record is asked first: a branch published only to
            # canonical must vouch, and its answer must not hide behind a
            # mirror's. remotes_to_check starts with "origin" always, which is
            # canonical only on installs whose origin is rfd62794's.
            remotes = [canon, *(r for r in remotes if r != canon)]
        remote_tip, answered_by = remote_review_tip(repo_root, target_branch, remotes)
        # The remote tip this write just verified is the one durable proof that
        # survives the branch being deleted later - record it as Head commit so
        # mark_done has something to measure against once the ref itself is gone
        # (2026-09-25: ExampleMCP ExampleCleanup Phases 1-4, merged then deleted).
        head_commit = remote_tip
        # The remote NAME that answered means a different account on every
        # install; the row records its URL's account/repo path instead
        # (`rfd62794/agentflow`), so a sibling checkout knows which remote's
        # commit Head commit names (2026-10-01).
        head_remote = head_resolve.remote_account(repo_root, answered_by)
        # Which remote vouched for the branch goes in the status log (qb.apply writes
        # the note verbatim), so a reader knows where to fetch it from.
        note = f"{note} [{answered_by}]" if note else f"[{answered_by}]"
        if current.base_commit \
                and commits_beyond(repo_root, remote_tip, current.base_commit) == 0:
            raise StoreError(f"Review refused: branch {target_branch} has no commits "
                             "on the remote — push it first")
        # Rows that reached here without a dispatch recording the ruler (a
        # self-claim, a review written before the Base commit row existed)
        # would land in Review with nothing mark_done can measure against -
        # derive it from the remote tip this write just verified, against the
        # merge target's ref. The never-overwrite check lives in guarded().
        if base_commit is None and not current.base_commit:
            derived, how = base_backfill.guarded(
                repo_root, current, remote_tip,
                base_backfill.target_ref(repo_root, base, canon))
            if derived:
                base_commit = derived
                note = f"{note} base commit derived: {how}" if note \
                    else f"base commit derived: {how}"
        # Agent totals T6: what the whole tree cost, computed here because the run cannot
        # see spend it incurs after exiting. Best effort - never refuses the write.
        spent_text = spent.line(repo_root, scanner.queue_name(path))
        if spent_text:
            note = f"{note} {spent_text}"
    # The legacy close (None -> Done) has no branch, and neither does a row on
    # a later edge — work Robert's session merged directly (In progress ->
    # Done; check_transition already requires its evidence note), or a
    # branchless row whose deliverable lives on the base branch (a direction
    # questionnaire's answered DIRECTION.md, an audit's committed report). The
    # merge check has nothing to measure on a branchless row, so the note is
    # the evidence on every such edge. A branch that IS named must still be
    # merged.
    branchless_done = (new_status == "Done" and current.status is not None
                       and not target_branch)
    if branchless_done and not (note and note.strip()):
        raise StoreError("a branchless row needs a note citing the evidence - "
                         "there is no branch for the merge check to measure")
    if new_status == "Done" and current.status is not None and target_branch:
        # The merge target is the directive's own Base branch row when it names
        # one — a repo whose real line is not origin/HEAD (ExampleMCP's is dev)
        # otherwise refuses verifiably-merged work forever.
        into = done_target(repo_root, base_branch or current.base_branch)
        # The verdict can measure a row only when it carries evidence it can
        # reduce: a recorded Head commit (work_commit counts any change
        # outside docs/ with no scope needed), or a Base commit plus a
        # declared Scope section (effective_tip's own inputs). A row without
        # one of those is one the verdict can only answer `unknown` for -
        # it keeps the branch-tip measure it always had.
        from directive_queue_mcp import already_on_main, merge_evidence
        if current.head_commit or (current.base_commit
                                   and already_on_main.scope_paths(text)):
            # The one judge (merge_evidence, the verdict directive): it refreshes
            # the merge target's tracking ref itself (canonical's alone when one is
            # named, else the newest-main pass over every configured remote -
            # 2026-09-23 stale-mirror note), fetches the branch ref once per
            # configured remote, and runs a recorded Head commit through
            # head_resolve.ensure_head - an unfetched head answers `unknown`,
            # never `unmerged` (2026-10-01 split-remote shape), and the
            # deleted-branch / stale-ref-at-Base shapes are its own reductions of
            # the same recorded evidence, so the old ref_at_base special-case is
            # covered by measuring the recorded head directly. `merged` is the
            # only pass; `unmerged` keeps today's refusal text; `unknown` refuses
            # with its reason so an unverifiable write never reads as unmerged
            # work. Imported lazily for the same reason as head_resolve above.
            measured_state = current if target_branch == current.branch \
                else dataclasses.replace(current, branch=target_branch)
            verdict = merge_evidence.evidence(repo_root, measured_state, into,
                                              canon, directive_text=text)
            if verdict.kind == "unknown":
                raise StoreError(f"cannot verify merge state: {verdict.reason}")
            if verdict.kind != "merged":
                measured = remote_tracking_refs(repo_root, into)
                if canon:
                    ref = canonical_ref(repo_root, canon, into)
                    measured = [ref] if ref else []
                detail = ", ".join(measured) if measured \
                    else f"local {into} (no remote-tracking ref)"
                raise StoreError(f"branch {target_branch!r} is not merged into {into} "
                                 f"(measured against {detail}); merge it before marking Done")
        else:
            # A row carrying nothing the verdict can reduce - no recorded
            # Head commit, and no Base commit plus declared Scope for
            # effective_tip to walk - is one it can only answer `unknown`
            # for. These rows (Queued/Draft/Blocked writes that never saw a
            # dispatch's Review bookkeeping, or a base-only row with no
            # Scope section) keep the branch-tip measure they always had.
            if canon:
                canonical_main_ref(repo_root, canon, into)
            else:
                newest_main_ref(repo_root, config.remotes_to_check(repo_root), into)
            if not target_branch or not is_merged(repo_root, target_branch, into,
                                                  canonical=canon):
                measured = remote_tracking_refs(repo_root, into)
                if canon:
                    ref = canonical_ref(repo_root, canon, into)
                    measured = [ref] if ref else []
                detail = ", ".join(measured) if measured \
                    else f"local {into} (no remote-tracking ref)"
                raise StoreError(f"branch {target_branch!r} is not merged into {into} "
                                 f"(measured against {detail}); merge it before marking Done")

    try:
        new_text = qb.apply(
            text,
            new_status,
            actor,
            now or now_stamp(),
            assigned_to=assigned_to,
            branch=branch,
            base_branch=base_branch,
            note=note,
            delegated=delegated,
            cloud_reattach=cloud_reattach,
            base_commit=base_commit,
            head_commit=head_commit,
            head_remote=head_remote,
            depends_on=depends_on,
            source=str(path),
        )
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc

    fresh_text, _ = _read(path)
    if fresh_text != text:
        fresh = qb.parse(fresh_text) or qb.QueueState()
        raise StoreError(
            f"status changed since you read it: now {fresh.status or 'none'}, "
            f"expected {expected_status or 'none'}"
        )
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.replace("\n", newline).encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise StoreError(f"could not write {path.name}: {exc}") from exc
    commit_status(repo_root, path, current.status, new_status, actor,
                  defer_push=defer_push)
    _announce("status_changed", {"repo": repo_root.name, "directive": path.name,
                                 "from": current.status, "to": new_status,
                                 "actor": actor})
    if new_status == "Review" and remote_tip:
        # The Review write verified the branch lives on a remote; that push is
        # exactly what a sibling install needs to hear about at once.
        _announce("branch_published", {"repo": repo_root.name, "branch": target_branch,
                                       "sha": remote_tip, "remote": answered_by})
    return qb.parse(new_text)


def create_file(path: Path, repo_root: Path, text: str, status: str, actor: str) -> None:
    """Write a brand-new file atomically, then commit it like a status write.

    The spawn verb (service.create) is the one write that creates a directive:
    the body is already final, so the temp file goes in with os.link rather
    than os.replace — a create must never clobber a file another spawn won in
    the same second. Commits through the same self-committing path
    (commit_status: [queue] commit_status flag, main/master only, never raises).
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
        try:
            os.link(tmp, path)
        except FileExistsError:
            raise StoreError(f"{path.name} already exists") from None
    except OSError as exc:
        raise StoreError(f"could not write {path.name}: {exc}") from exc
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    commit_status(repo_root, path, None, status, actor)


def append_log(path: Path, repo_root: Path, note: str, actor: str) -> qb.QueueState:
    """Append one line to a directive's status log without a status transition.

    The parent's half of a spawn — `spawned <child> by <actor>` — is a
    queue-block write like any other (ADR-003): same block-only render, same
    atomic replace, same optimistic recheck, same self-commit. The only thing
    missing is the transition edge, which is exactly why update_status cannot
    do it: every entry it writes must move the status.
    """
    note = " ".join(note.split())
    if "<!--" in note or "-->" in note:
        raise StoreError("log note must not contain HTML comment markers")
    text, newline = _read(path)
    current = qb.parse(text)
    if current is None:
        raise StoreError(f"{path.name} has no queue block")
    try:
        qb.check_fields(current)
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    entry = f"{now_stamp()} · {actor} · {note}"
    try:
        new_text = qb.splice(text, dataclasses.replace(current, log=current.log + (entry,)),
                             source=str(path))
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    fresh_text, _ = _read(path)
    if fresh_text != text:
        raise StoreError(f"{path.name} changed since you read it; retry the log append")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.replace("\n", newline).encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise StoreError(f"could not write {path.name}: {exc}") from exc
    commit_status(repo_root, path, current.status, current.status, actor)
    return qb.parse(new_text)


def set_base_commit(path: Path, repo_root: Path, sha: str, note: str,
                    actor: str) -> qb.QueueState:
    """Record a derived Base commit on a row that has none - a block-only splice
    plus one log line, modelled on append_log.

    The write refuses when the row already carries a base: never-overwrite is
    the invariant every caller of this function shares, so it is enforced at
    the last place it can be rather than trusted to each call site. Same
    block-only render, atomic replace, optimistic recheck and self-commit as
    every other queue write (ADR-003).
    """
    note = " ".join(note.split())
    if "<!--" in note or "-->" in note:
        raise StoreError("log note must not contain HTML comment markers")
    text, newline = _read(path)
    current = qb.parse(text)
    if current is None:
        raise StoreError(f"{path.name} has no queue block")
    if current.base_commit:
        raise StoreError(f"{path.name} already has a Base commit - never overwritten")
    try:
        qb.check_fields(current)
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    entry = f"{now_stamp()} · {actor} · {note}"
    try:
        new_text = qb.splice(text, dataclasses.replace(
            current, base_commit=sha, log=current.log + (entry,)), source=str(path))
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    fresh_text, _ = _read(path)
    if fresh_text != text:
        raise StoreError(f"{path.name} changed since you read it; retry the backfill")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.replace("\n", newline).encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise StoreError(f"could not write {path.name}: {exc}") from exc
    commit_status(repo_root, path, current.status, current.status, actor)
    return qb.parse(new_text)


def restamp_head(path: Path, repo_root: Path, actor: str, *,
                 expected_status: str = "Review",
                 remotes: list[str] | None = None, shown: str | None = None,
                 tag: str = "") -> tuple[qb.QueueState, str, str]:
    """Move a Review row's `Head commit` to its branch's current remote tip
    (Restamp_Head_After_Post_Review_Push_Directive) - (state, old, new).

    A Review row whose branch moved after review (a conflict-resync merge, a
    review-driven rework push) carries a stale Head commit, so verify refuses
    and merge defers. The tip is resolved exactly as the -> Review write does
    (remote_review_tip over the given remotes, canonical first by the caller),
    and it must be the recorded Head commit or a descendant of it: a
    force-push or history rewrite refuses. The splice is block-only - no
    status moves - with one log line, under the same optimistic recheck,
    atomic replace and self-commit as every other queue write (ADR-003).
    Prior verify evidence stays keyed to the old sha; the new head still
    needs its own verify before merge.
    """
    text, newline = _read(path)
    current = qb.parse(text)
    if current is None:
        raise StoreError(f"{path.name} has no queue block")
    if current.status != expected_status:
        raise StoreError(f"status changed since you read it: now "
                         f"{current.status or 'none'}, expected {expected_status or 'none'}")
    if current.status != "Review":
        raise StoreError(f"restamp-head is for Review rows; {path.name} is "
                         f"{current.status or 'none'}")
    if not current.branch:
        raise StoreError(f"{path.name} records no Branch to restamp from")
    old = current.head_commit
    if not old:
        raise StoreError(f"{path.name} records no Head commit; the -> Review write "
                         "records one - there is nothing to restamp")
    if not re.fullmatch(r"[0-9a-f]{7,40}", old):
        raise StoreError(f"{path.name}'s Head commit {old!r} is not a commit sha; "
                         "restamp refused")
    try:
        qb.check_fields(current)
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    try:
        tip, answered_by = remote_review_tip(repo_root, current.branch, remotes)
    except StoreError as exc:
        raise StoreError(str(exc).replace("refusing Review", "restamp refused")
                         .replace("Review refused", "restamp refused")) from exc
    from directive_queue_mcp import head_resolve
    missing = head_resolve.ensure_head(repo_root, current)
    if missing:
        raise StoreError(f"restamp refused: {missing}")
    resolved = git(repo_root, "rev-parse", "--verify", "--quiet", f"{old}^{{commit}}")
    old_full = resolved.stdout.strip()
    if resolved.returncode != 0 or not old_full:
        raise StoreError(f"recorded Head commit {old} does not name one commit in "
                         "this checkout (missing or ambiguous); restamp refused")
    if old_full == tip:
        return current, old, tip
    if git(repo_root, "merge-base", "--is-ancestor", old_full, tip).returncode != 0:
        raise StoreError(f"branch {current.branch} tip {tip[:7]} is not a descendant "
                         f"of the recorded Head commit {old[:7]} (force-push or "
                         "history rewrite); restamp refused")
    head_remote = head_resolve.remote_account(repo_root, answered_by) or current.head_remote
    entry = (f"{now_stamp()} · {shown or actor} · restamped {old[:7]} -> {tip[:7]} "
             f"by {actor} [{answered_by}]" + (f"; {tag}" if tag else ""))
    try:
        new_text = qb.splice(text, dataclasses.replace(
            current, head_commit=tip, head_remote=head_remote,
            log=current.log + (entry,)), source=str(path))
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    fresh_text, _ = _read(path)
    if fresh_text != text:
        fresh = qb.parse(fresh_text) or qb.QueueState()
        raise StoreError(f"status changed since you read it: now "
                         f"{fresh.status or 'none'}, expected {expected_status}")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.replace("\n", newline).encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise StoreError(f"could not write {path.name}: {exc}") from exc
    commit_status(repo_root, path, current.status, current.status, actor)
    # Same news the -> Review write announces: a sibling install should hear
    # about the tip it will now be asked to verify.
    _announce("branch_published", {"repo": repo_root.name, "branch": current.branch,
                                   "sha": tip, "remote": answered_by})
    return qb.parse(new_text), old, tip


def update_priority(path: Path, repo_root: Path, band: str,
                    expected_status: str | None, actor: str,
                    *, note: str | None = None) -> qb.QueueState:
    """Rewrite only the `| Priority |` row, appending its status-log line.

    The death-class sweep's stamp — a queue-block write like any other
    (ADR-003): the same block-only splice, atomic replace, optimistic recheck
    and self-commit append_log carries; the Priority field simply moves
    beside the log line. `expected_status=None` means no expectation (the
    sweep stamps whatever status it found); a named status must match, the
    same guard update_status takes. Stamping the band a row already carries
    is a no-op — no write, no log line — so a repeated sweep never
    double-stamps.
    """
    text, newline = _read(path)
    current = qb.parse(text)
    if current is None:
        raise StoreError(f"{path.name} has no queue block")
    if expected_status is not None and current.status != expected_status:
        raise StoreError(
            f"status changed since you read it: now {current.status or 'none'}, "
            f"expected {expected_status or 'none'}"
        )
    try:
        qb.check_fields(current)
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    if current.priority == band:
        return current                                   # already stamped: idempotent
    entry = f"{now_stamp()} · {actor} · Priority → {band}"
    if note:
        entry += f" — {' '.join(note.split())}"
    if "<!--" in entry or "-->" in entry:
        raise StoreError("priority note must not contain HTML comment markers")
    try:
        new_text = qb.splice(
            text, dataclasses.replace(current, priority=band,
                                      log=current.log + (entry,)),
            source=str(path))
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    fresh_text, _ = _read(path)
    if fresh_text != text:
        raise StoreError(f"{path.name} changed since you read it; retry the priority write")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.replace("\n", newline).encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise StoreError(f"could not write {path.name}: {exc}") from exc
    commit_status(repo_root, path, current.status, current.status, actor)
    return qb.parse(new_text)


def splice_write(path: Path, repo_root: Path, new_state: qb.QueueState,
                 actor: str, *, body_fn=None) -> None:
    """The block-only write for a row whose edge the transition table cannot
    express — a branchless row's -> Review (an answered Judgment row,
    Judgment_Rows_Ask_Claude_Directive).

    `new_state` replaces the parsed state wholesale — check_transition is
    deliberately not run; the caller owns the edge. `body_fn(text)` rewrites
    the prose first (a None return refuses the write); the queue block is
    still spliced, never re-rendered freehand. The read, field check,
    optimistic recheck, atomic replace and self-commit are append_log's own
    (ADR-003).
    """
    original, newline = _read(path)
    text = body_fn(original) if body_fn is not None else original
    if text is None:
        raise StoreError(f"{path.name}: prose transform refused the write")
    current = qb.parse(text)
    if current is None:
        raise StoreError(f"{path.name} has no queue block")
    try:
        qb.check_fields(current)
        new_text = qb.splice(text, new_state, source=str(path))
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    fresh_text, _ = _read(path)
    if fresh_text != original:
        raise StoreError(f"{path.name} changed since you read it; retry the write")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.replace("\n", newline).encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise StoreError(f"could not write {path.name}: {exc}") from exc
    commit_status(repo_root, path, current.status, new_state.status, actor)


def set_parent(path: Path, repo_root: Path, parent: str,
               actor: str, *, note: str | None = None) -> qb.QueueState:
    """Rewrite only the `| Parent |` row, appending its status-log line.

    The Monday order-supersede carry-forward stamp (work-prioritization spec
    §8) — a queue-block write like any other (ADR-003): the same block-only
    splice, atomic replace, optimistic recheck and self-commit update_priority
    carries. Repointing a live child's Parent is normally impossible, so this
    primitive exists for the supersede pass alone; nothing else should call
    it. Re-pointing to the parent the row already carries is a no-op: no
    write, no log line.
    """
    text, newline = _read(path)
    current = qb.parse(text)
    if current is None:
        raise StoreError(f"{path.name} has no queue block")
    try:
        qb.check_fields(current)
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    if current.parent == parent:
        return current                                   # already pointed: idempotent
    entry = f"{now_stamp()} · {actor} · Parent → {parent}"
    if note:
        entry += f" — {' '.join(note.split())}"
    if "<!--" in entry or "-->" in entry:
        raise StoreError("parent note must not contain HTML comment markers")
    try:
        new_text = qb.splice(
            text, dataclasses.replace(current, parent=parent,
                                      log=current.log + (entry,)),
            source=str(path))
    except qb.TransitionError as exc:
        raise StoreError(str(exc)) from exc
    fresh_text, _ = _read(path)
    if fresh_text != text:
        raise StoreError(f"{path.name} changed since you read it; retry the parent write")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.replace("\n", newline).encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise StoreError(f"could not write {path.name}: {exc}") from exc
    commit_status(repo_root, path, current.status, current.status, actor)
    return qb.parse(new_text)
