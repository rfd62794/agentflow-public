"""The interactive-claim edge (Interactive_Claim_Edge_Directive): an install
Claude or install-scoped Devin building a Queued or Approved directive by hand
records the row In progress itself. The gap this closes: on 2026-10-01
claude-cloud shipped two Queued directives to PRs while their rows never left
Queued, because no edge let an install Claude say "I am working this" — and on
2026-10-06 the same hole was found for interactive Devin sessions, so
devin-<install> (and its -overseer persona) joined the allowed actor set.

The claim is fail-closed and thin: every existing check runs first (stale
file, this install's advisory lease, the peers' live views, Depends-on gates,
host scope), the branch must already sit on a configured remote, and the write
goes through store.update_status so the queue_block stamp and optimistic
concurrency apply unchanged - inside service._claim_cas, the dispatcher's
compare-and-swap, so two sessions claiming one row leave it In progress once
and the loser is refused with the holder's name
(OSS_Queue_Ready_View_And_Atomic_Claim). A claim never
creates a worktree, never spawns a run and never writes runs.jsonl - which is
why the tick reads the `interactive claim:` marker on the newest In progress
entry and leaves the row alone (qb.interactive_claimed).
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

from directive_queue_mcp import (
    claim_retry,
    config,
    gates,
    queue_block,
    repo_guard,
    service,
    store,
    worktree,
)


def claim(repo: str, filename: str, branch: str, note: str, *,
          actor: str | None = None, session_id: str | None = None) -> dict[str, Any]:
    """Move a Queued or Approved row to In progress for a session building it
    by hand. Refuses on the first failed check, in this order:

    1. an install Claude or install-scoped Devin only (`robert-claude-*` or
       queue_block.INTERACTIVE_CLAIM_DEVIN, resolved by
       service.current_actor()); a dispatched process (AGENTFLOW_DISPATCHED)
       can never claim - a run's work is recorded by its dispatch, not here.
    2. a protected repo (config.protected_repos()) or an install-excluded repo
       ([install] exclude_repos, repo_guard) refuses.
    3. the row must be Queued or Approved; a Draft was never promoted.
    4. service._stale_directive_error, _local_claim_error and
       _peer_claim_conflict must all pass.
    5. gates.unmet (Depends on) must be empty.
    6. a host-scoped assignee naming another install (qb.HOST_SCOPED via
       service._host_scope_error) refuses.
    7. `branch` must be a valid name, and after a fetch,
       store.remote_tracking_refs must show it on at least one
       config.remotes_to_check remote. It may still sit at the base - a claim
       says work started, not that it finished.
    8. an unrecorded Base commit is filled with the merge-base of the branch
       ref and the merge target (store.done_target); a recorded one is never
       overwritten.

    The write then carries `interactive claim: <note>; no dispatch` - the
    stamp queue_block.check_transition requires of this edge - plus
    `; session <id>` when a session id is known (the argument, else
    AGENTFLOW_SESSION_ID / CLAUDE_SESSION_ID), so a later `session recover`
    can tell whose claim it is (Mailbox_Session_Recovery_Directive).
    """
    if os.getenv(service.DISPATCHED_ENV):
        return {"error": "a dispatched run cannot make an interactive claim; "
                         "the edge is an install Claude's own write"}
    who = actor or service.current_actor()
    if not (who.startswith("robert-claude-")
            or who in queue_block.INTERACTIVE_CLAIM_DEVIN):
        return {"error": "interactive claim is an install Claude/Devin's edge; "
                         f"actor {who!r} cannot make it"}
    if not (note or "").strip():
        return {"error": "an interactive claim needs a note saying what is being built"}
    if repo in config.protected_repos():
        return {"error": service._protected_error(repo)}
    try: repo_guard.check(repo, action="claim", actor=who)
    except repo_guard.RepoExcluded as exc: return repo_guard.refusal_dict(exc)
    info = service._find(repo, filename)
    if info is None:
        return service._not_found(repo, filename)
    try:
        state = store.read_state(info.path)
    except (OSError, store.StoreError) as exc:
        return {"error": str(exc)}
    if state.status == "Draft":
        return {"error": f"{filename} is Draft - it was never promoted; "
                         "an interactive claim needs a Queued or Approved row"}
    if state.status not in ("Queued", "Approved"):
        return {"error": f"{filename} is {state.status or 'not queued'}; "
                         "an interactive claim needs a Queued or Approved row"}
    stale = service._stale_directive_error(info)
    if stale:
        return {"error": stale}
    held = service._local_claim_error(info, who)
    if held:
        return {"error": held}
    conflict = service._peer_claim_conflict(info)
    if conflict:
        return {"error": conflict}
    unmet = gates.unmet(info.repo, state, config.WORKSPACE_ROOT,
                        gates.default_seams(), file=info.queue_name)
    if unmet:
        return {"error": "interactive claim held for unmet dependencies: "
                         + "; ".join(str(x) for x in unmet),
                "held": unmet}
    scoped = service._host_scope_error(state.assigned_to)
    if scoped:
        return {"error": scoped}
    repo_root = config.WORKSPACE_ROOT / info.repo
    if not worktree.is_valid_branch_name(repo_root, branch):
        return {"error": f"branch {branch!r} is not a valid branch name"}
    remotes = config.remotes_to_check(repo_root)
    for remote in remotes:
        try:
            store.git(repo_root, "fetch", remote, timeout=store.FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            continue
    carrying = [ref for ref in store.remote_tracking_refs(repo_root, branch)
                if ref.split("/", 1)[0] in remotes]
    if not carrying:
        return {"error": f"branch {branch!r} is on none of the configured remotes "
                         f"({', '.join(remotes)}); push it before claiming"}
    base_commit = state.base_commit
    if not base_commit:
        into = store.done_target(repo_root, state.base_branch)
        mb = store.git(repo_root, "merge-base",
                       store.resolved_branch_ref(repo_root, branch),
                       store.resolved_branch_ref(repo_root, into))
        if mb.returncode != 0 or not mb.stdout.strip():
            return {"error": f"cannot compute a base commit for {branch!r} "
                             f"against {into!r}; refusing to claim unmeasured"}
        base_commit = mb.stdout.strip()
    sid = session_id if session_id is not None else \
        (os.getenv("AGENTFLOW_SESSION_ID") or os.getenv("CLAUDE_SESSION_ID") or "")
    stamp = f"interactive claim: {note}; no dispatch" + (f"; session {sid}" if sid else "")
    new_state, err = _claim_write(info, repo_root, state.status, who, branch,
                                  base_commit, stamp)
    if new_state is None:
        return {"error": err}
    return service._result(info, new_state)


def _claim_write(info, repo_root, expected: str, who: str, branch: str,
                 base_commit: str, stamp: str):
    """The status write as a compare-and-swap (OSS_Queue_Ready_View_And_Atomic_Claim).

    Measured before this existed: two clones claiming one Queued row both got
    In progress back, and the status push's fetch-integrate step merged both
    claim entries into the remote block; two threads on one checkout could
    both pass update_status's re-read and both report a win. The write now
    goes through service._claim_cas - the dispatcher's own CAS: the write and
    its push run under this checkout's QueueLock, and the claim commit must
    reach the canonical remote fast-forward-only on top of the block it read.
    A push refused only because the remote tip moved (no claim on the row) is
    retried through claim_retry (fetch, ff-only, re-check the row is still
    Queued/Approved); every other loss unwinds the local commit and refuses
    with the holder's name. Returns (state, None) or (None, reason)."""
    canon = config.canonical_remote_name(repo_root, info.repo)
    status = {"expected": expected}

    def attempt():
        return service._claim_cas(info, repo_root, branch, base_commit, who, stamp,
                                  canon, expected=status["expected"], actor=who)

    def catch_up() -> bool:
        remote = canon or "origin"
        with store.QueueLock(repo_root, timeout=store._lock_timeout(repo_root)):
            store.git(repo_root, "fetch", remote, timeout=store.FETCH_TIMEOUT)
            merged = store.git(repo_root, "merge", "--ff-only",
                               f"{remote}/{store.queue_branch(repo_root)}")
            if merged.returncode != 0:
                return False
            now = store.read_state(info.path).status
            if now not in ("Queued", "Approved"):
                return False
            status["expected"] = now
            return True

    new_state, err = claim_retry.claim_with_retry(
        attempt, catch_up, log=lambda line: print(f"queue: {line}", file=sys.stderr))
    if new_state is not None:
        return new_state, None
    holder = _holder(info, repo_root, canon)
    if holder and holder != who:
        claim_retry.release_lease(info.queue_name, who)
        return None, (f"{info.queue_name} was claimed first by {holder}; "
                      f"refusing a second claim ({err})")
    return None, err


def _holder(info, repo_root, canon) -> str | None:
    """Who holds the row In progress now: the actor on the newest
    '-> In progress' entry of the remote's copy (fetched by the CAS that just
    lost), else of this checkout's own copy. None when neither is claimed."""
    rel = info.path.relative_to(repo_root).as_posix()
    show = store.git(repo_root, "show",
                     f"{canon or 'origin'}/{store.queue_branch(repo_root)}:{rel}")
    candidates = []
    if show.returncode == 0:
        candidates.append(queue_block.parse(show.stdout))
    try:
        candidates.append(store.read_state(info.path))
    except (OSError, store.StoreError):
        pass
    for state in candidates:
        if state is None or state.status != "In progress":
            continue
        for entry in reversed(tuple(state.log or ())):
            if "→ In progress" in str(entry):
                parts = str(entry).split(" · ")
                return parts[1].strip() if len(parts) > 2 else "another session"
    return None


def claim_next(repo: str, branch: str, note: str, *, actor: str | None = None,
               session_id: str | None = None) -> dict[str, Any]:
    """`queue claim <repo> --next <branch>`: claim the first row of the
    read-only `queue ready` view (ready.ready_rows) through claim() itself, so
    every one of claim()'s checks still runs on it. Behind ``[queue]
    ready_claim = true`` (config.ready_claim_enabled); with the key off this
    refuses before reading anything. Plain claim() is unchanged either way."""
    if not config.ready_claim_enabled():
        return {"error": "--next is off on this install: set [queue] ready_claim = true "
                         "in agentflow.toml to claim the first ready row"}
    from directive_queue_mcp import ready
    rows = ready.ready_rows(repo)
    if not rows:
        return {"error": f"no ready row in {repo}: `agentflow queue ready {repo} --json` "
                         "lists every held row with its first hold"}
    pick = rows[0]
    out = claim(repo, f"docs/directives/{pick.file}", branch, note,
                actor=actor, session_id=session_id)
    return {**out, "picked": pick.file}
