"""
Queue rules exposed by the MCP tools. Every function returns a dict and
reports refusals as {"error": ...} so an agent sees a clear reason.

Actors: DQ_ACTOR from the client's MCP config. Robert's interactive
Claude Code is "robert-claude" on every install — current_actor() scopes it
to robert-claude-tower/-laptop via config.human_actor so the log names the
install that acted; Tobor approving from Robert's Telegram chat is "tobor" +
via_chat=True → "tobor-chat". Anything else is an agent.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from directive_queue_mcp import (admission, agent_types, already_on_main, base_backfill,
                                 budget_gate, claim_order, claim_retry, config,
                                 delegate_audit, dispatch_gates, dispatch_txn, exitwatch, gates, head_resolve,
                                 ids, lane_deaths, lane_gate, merge_evidence, preflight,
                                 prewarm, priority,
                                 relay, repo_guard, repoman_grants, runner, sandbox, scan_memo,
                                 spent, store,
                                 supersede, worktree, worktree_refs)
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import xdist_probe
from directive_queue_mcp.scanner import DirectiveInfo, discover_directive_files, discover_repos, queue_name

# The AgentFlow checkout this queue runs from: its capability catalog is what an
# `Agent type` row resolves against, whatever repo the directive lives in.
_HARNESS_ROOT = Path(__file__).resolve().parents[3]


DISPATCHED_ENV = "AGENTFLOW_DISPATCHED"


def bearer_claims() -> dict:
    """Claims of the enrolled bearer token this HTTP call authenticated with
    ({entity, actor, install, role}); {} for a stdio caller - FastMCP skips auth
    on stdio, so get_access_token() is None there and DQ_ACTOR stays the only
    identity. Never raises on a missing request context."""
    try:
        from fastmcp.server.dependencies import get_access_token
        token = get_access_token()
    except Exception:
        return {}
    return dict(getattr(token, "claims", {}) or {}) if token is not None else {}


def observer_denied() -> dict | None:
    """The refusal for an enrolled observer-role token. The spec's observer is
    read-only: its `<entity>-observer` actor is in no authority set, but three
    write tools (create_directive, mailbox_send, collective_relay) plus
    set_directive_status's dispatch edges gate on actor membership alone, so a
    caller who only ever authenticates by token needs this one claim check."""
    if bearer_claims().get("role") == "observer":
        return {"error": "observer tokens are read-only; they can read the "
                         "queue but cannot change it"}
    return None


def current_actor() -> str:
    """The client's actor. Inside a dispatched run a delegate actor is downgraded to plain
    "devin": Devin loads the same user-level MCP config for Robert's interactive session and
    for every dispatched run, so without this a run could carry Robert's stamp and approve
    work - including its own follow-ups. The runner marks every dispatch with DISPATCHED_ENV.

    stdio: DQ_ACTOR, exactly as before (an HTTP client's env never reaches this
    process's calls; it is this server's own env). HTTP: the enrolled token's
    `actor` claim, carried through the same scoping - a delegate-role token in a
    dispatched run downgrades the same way an env-carried delegate actor does."""
    # The bearer claim wins whenever a request carries one: DQ_ACTOR is THIS
    # process's identity, and the hub process serves many remote callers at once
    # - handing its own env actor to each of them would let any enrolled token
    # (an observer's included) act as whatever the hub was started as
    # (cleanroom review 2026-09-27, laptop mail #875). Stdio has no access token,
    # so DQ_ACTOR still decides there exactly as before.
    actor = bearer_claims().get("actor")
    if actor:
        return _scoped_actor(str(actor), bool(os.getenv(DISPATCHED_ENV)))
    return _scoped_actor(os.getenv("DQ_ACTOR", "unknown"), bool(os.getenv(DISPATCHED_ENV)))


def cli_actor(env: dict | None = None) -> str:
    """The actor an `agentflow` CLI command acts as when it is not given `--as`.

    DQ_ACTOR first, then AGENTFLOW_AGENT (the mailbox name every spawned agent carries), and
    the literal robert-claude only when neither is set - Robert at a keyboard. The CLI used to
    default to robert-claude outright, so an agent calling it without --as wrote
    robert-claude-<install> into the status log (2026-09-24: the Tower's Devin overseer
    requeued and approved SvcStandup 005 under Robert's name). Inside a dispatched run the
    result is downgraded exactly as current_actor downgrades it, and a run with no actor at
    all is "dispatched", never Robert. An actor named explicitly in the environment is
    otherwise taken as given, as current_actor takes DQ_ACTOR.
    """
    env = os.environ if env is None else env
    dispatched = bool(env.get(DISPATCHED_ENV))
    actor = env.get("DQ_ACTOR") or env.get("AGENTFLOW_AGENT")
    if not actor:
        if dispatched:
            return "dispatched"
        actor = "robert-claude"
    return _scoped_actor(actor, dispatched, env)


def _scoped_actor(actor: str, dispatched: bool, env: dict | None = None) -> str:
    # INTERACTIVE_CLAIM_DEVIN joins the delegates here: the shared user-level
    # MCP env carries DQ_ACTOR=devin-<install> into every dispatched run the
    # same way it carries devin-overseer, and a run presenting devin-tower
    # could take Queued/Approved -> In progress with the interactive-claim
    # stamp. Downgrade it to bare devin exactly like a delegate (found in
    # PR #590 review, claude-tower-overseer 2026-10-06).
    # The delegate set is config.delegate_actors() - the install's [queue]
    # delegates included - never the built-in frozenset alone: a configured
    # delegate's env leaks into a dispatch the same way the built-in's does
    # (2026-11-18 review). A RepoMan seat (<agent>-<device>-repoman) carries
    # grant power by name alone, so the seat pattern downgrades under dispatch
    # whether or not the install also lists it as a delegate. A malformed
    # [queue] delegates list (a human name listed - delegate_actors refuses
    # to answer) makes membership undecidable, so the built-in elevated sets
    # are the fallback: nothing provably elevated keeps its name inside a
    # dispatch, and every configured power re-checks the same source and
    # refuses on its own.
    # The deterministic core's name is an internal call argument, never an
    # identity a session can present (Core_Merge_Closes_Row WP1): "unknown"
    # is refused by merge_defer and mark_done alike.
    if actor == qb.CORE_ACTOR:
        return "unknown"
    if dispatched:
        try:
            elevated = config.delegate_actors(env) | qb.INTERACTIVE_CLAIM_DEVIN
        except ValueError:
            elevated = qb.DISPATCH_ACTORS | qb.INTERACTIVE_CLAIM_DEVIN
        if repoman_grants.is_repoman(actor) or actor in elevated:
            return "devin"
    # Both installs configure the identical DQ_ACTOR=robert-claude; the
    # install's [install].name is what tells their log entries apart. Only
    # that one literal is qualified — tobor, delegates and unknown pass through.
    if actor == "robert-claude":
        return config.human_actor(actor, env)
    return actor


def _is_delegated(who: str) -> bool:
    """Does `who` carry a delegate's stamp on this call? A built-in or configured
    delegate (config.delegate_actors) on an install with [queue] delegate = true,
    both read fresh. Humans short-circuit, so a [queue] delegates list naming a
    human (ValueError) refuses only the non-human writes it could affect."""
    if who in qb.HUMAN_ACTORS:
        return False
    return who in config.delegate_actors() and config.delegate_enabled()


def _repo_rel(info: DirectiveInfo) -> str:
    """The directive's path relative to its repo root - the unambiguous form
    status output and ambiguity refusals print ('docs/directives/rebuild/Foo.md')."""
    return info.path.relative_to(config.WORKSPACE_ROOT / info.repo).as_posix()


def _matching(repo: str, filename: str) -> list[DirectiveInfo]:
    """Every scanned row in `repo` that `filename` addresses.

    A bare basename matches on path.name and may legitimately find several
    rows now that the scan recurses into docs/directives/ subdirectories -
    'Foo.md' can name both 'Foo.md' and 'rebuild/Foo.md'. A form carrying a
    path separator is compared against the path relative to the repo root
    with the docs/directives/ prefix optional: 'rebuild/Foo.md',
    'docs/directives/rebuild/Foo.md' and the full repo-relative form all name
    the same file."""
    wanted = str(filename).replace("\\", "/").removeprefix("./").lower()
    out = []
    for info in scan_memo.scan_workspace(config.WORKSPACE_ROOT):
        if info.repo.lower() != repo.lower():
            continue
        if "/" in wanted:
            rel = _repo_rel(info).lower()
            if rel == wanted or rel == f"docs/directives/{wanted}":
                out.append(info)
        elif info.path.name.lower() == wanted:
            out.append(info)
    return out


def _find(repo: str, filename: str) -> DirectiveInfo | None:
    """The one row `filename` resolves to, else None - when it names no file
    at all or an ambiguous bare basename. Returning the first scan hit under
    ambiguity was the 2026-10-14 bug (a rebuild/ twin could never be reached):
    a multi-match is a miss here, and _not_found turns it into the refusal
    that names the candidates."""
    matches = _matching(repo, filename)
    return matches[0] if len(matches) == 1 else None


def _not_found(repo: str, filename: str) -> dict[str, Any]:
    matches = _matching(repo, filename)
    if len(matches) > 1:
        paths = ", ".join(sorted(_repo_rel(info) for info in matches))
        return {"error": f"{filename!r} matches {len(matches)} directives in "
                         f"{repo}; address one by repo-relative path: {paths}"}
    return {"error": f"No directive found matching repo={repo!r} filename={filename!r}"}


def _to_dict(info: DirectiveInfo) -> dict[str, Any]:
    """The one directive-row shaper. Server-side originally (server.py's
    _to_dict); moved here so the get_directive_status tool and the
    `agentflow queue status` CLI cannot drift apart (Queue_Write_CLI)."""
    return {
        "repo": info.repo,
        "file": info.path.name,
        "rel": info.queue_name,
        "path": str(info.path),
        "title": info.title,
        "status": info.status,
        "assigned_to": info.assigned_to,
        "checklist": f"{info.checked_count}/{info.checklist_total}" if info.checklist_total else None,
        "last_modified_days_ago": round((time.time() - info.last_modified) / 86400, 1),
        "queue": info.queue_label,
        "branch": info.branch,
        "depends_on": list(info.depends_on),
    }


def _last_run(record: dict) -> dict[str, Any]:
    """A runs.jsonl record plus how stale its log is — the human-readable "is this
    In-progress run actually alive" signal (a dead run's log_age_s just keeps growing)."""
    log = record.get("log")
    try:
        age = round(time.time() - os.path.getmtime(str(log)), 1) if log else None
    except OSError:
        age = None
    return {"pid": record.get("pid"), "agent": record.get("agent"),
            "started": record.get("started"), "log": log, "log_age_s": age}


def status(repo, filename) -> dict[str, Any]:
    """The get_directive_status answer: the scanned row plus this install's
    last_run record for it. The MCP tool and `agentflow queue status` both
    call this, so the two surfaces return one answer."""
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    out = _to_dict(info)
    close = _close_note_from_log(info.queue_log)
    if close:
        out["close_note"] = close
    record = runner.last_runs().get((info.repo.lower(), info.queue_name.lower()))
    if record is not None:
        out["last_run"] = _last_run(record)
    return out


def _protected_error(repo: str) -> str:
    return (f"{repo} is protected (DQ_PROTECTED_REPOS={sorted(config.PROTECTED_REPOS)}); "
            "work on it by hand")


def _host_scope_error(target: str | None) -> str | None:
    """The refusal string for a host-scoped assignee launching on the wrong
    install — None when the target is unscoped or the install matches. Fails
    closed: an unconfigured INSTALL_NAME ("") never matches, so a scoped
    directive can only be dispatched where the install names itself correctly.
    approve() no longer returns this error — it defers instead — but _dispatch
    still refuses with it, so the launch guard is exactly what it was."""
    required = qb.HOST_SCOPED.get(target or "")
    if required is None or config.INSTALL_NAME == required:
        return None
    return (f"{target} must be approved from that install "
            f"(this one is {config.INSTALL_NAME or 'unconfigured'})")


#: Furthest-advanced wins when remotes disagree: any claimed/closed state must
#: refuse, because the *other* install's version is the one carrying the claim.
_REMOTE_STATUS_RANK = {"Done": 6, "Superseded": 6, "Review": 5, "In progress": 4,
                       "Blocked": 3, "Approved": 2, "Queued": 1, "Draft": 0}


def _remote_queue_state(repo_root, rel: str, base: str):
    """The directive's queue block as the *remotes* hold it, after fetching each.

    Every configured remote gets a vote: the installs push to different forks
    (the laptop's writable remote is upstream/rfd62794, the Tower's is
    origin/mirror-org), so a claim that only checked `origin` was blind to
    everything the sibling install had pushed to its own fork — the ~10-minute
    window that double-dispatched Bookkeeping_Push_Sweep and
    Mass_Deletion_Guard on 2026-09-23. The furthest-advanced status across
    remotes is the effective remote state: any claimed/closed status on any
    remote must refuse the claim.

    Returns (QueueState, None) on success or (None, reason) when NO remote
    could be read — fetch error, missing remote ref, missing file, unparseable
    block. The caller treats (None, reason) as a refusal: a claim whose
    freshness can't be verified must not proceed, so every failure is
    fail-closed, never a pass."""
    remotes = store.git(repo_root, "remote")
    if remotes.returncode != 0:
        detail = (remotes.stderr or remotes.stdout).strip().splitlines() or ["unknown error"]
        return None, f"git remote failed: {detail[-1]}"
    names = [name for name in remotes.stdout.split() if name]
    if not names:
        return None, "no git remotes configured"
    best, reasons = None, []
    for name in names:
        try:
            fetch = store.git(repo_root, "fetch", name, timeout=worktree.FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            reasons.append(f"{name}: fetch failed: {exc}")
            continue
        if fetch.returncode != 0:
            detail = (fetch.stderr or fetch.stdout).strip().splitlines() or ["unknown error"]
            reasons.append(f"{name}: fetch failed: {detail[-1]}")
            continue
        show = store.git(repo_root, "show", f"{name}/{base}:{rel}")
        if show.returncode != 0:
            reasons.append(f"no {rel} on {name}/{base}")
            continue
        state = qb.parse(show.stdout)
        if state is None:
            reasons.append(f"{rel} on {name}/{base} has no queue block")
            continue
        if best is None or _REMOTE_STATUS_RANK.get(state.status, 0) > \
                _REMOTE_STATUS_RANK.get(best.status, 0):
            best = state
    if best is None:
        return None, "; ".join(reasons)
    return best, None


_CLAIM_RE = re.compile(r"\bdispatched\s+\S+\s+on\s+(\S+)")


def _claim_owner(remote: qb.QueueState) -> str | None:
    """The install the remote log says claimed this directive — the last
    '-> In progress' entry names it ('dispatched <agent> on <install> in ...').
    An older-format entry that names no install still means a peer claimed it:
    report 'a peer install' rather than nothing."""
    for entry in reversed(remote.log):
        if "→ In progress" in entry:
            match = _CLAIM_RE.search(entry)
            return match.group(1) if match else "a peer install"
    return None


def _local_queue_stamp(path: Path) -> datetime | None:
    """The newest 'YYYY-MM-DD HH:MM' stamp in the directive's own queue log -
    the moment this checkout last saw the block change. None when unreadable
    or unparseable: the comparison then yields to the event."""
    try:
        state = store.read_state(path)
    except Exception:                                          # noqa: BLE001 - best effort
        return None
    stamp = None
    for entry in state.log:
        try:
            when = datetime.strptime(str(entry)[:16], "%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            continue
        stamp = when if stamp is None or when > stamp else stamp
    return stamp


def _event_time(event: dict) -> datetime | None:
    """When the event landed on the peer (its received_at); naive, so it
    compares against queue-log stamps."""
    raw = event.get("received_at")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw)).replace(tzinfo=None)
    except ValueError:
        return None


def _peer_claim_conflict(info: DirectiveInfo) -> str | None:
    """A refusal when a live peer's /head view says it owns this directive.

    The fast-path half of the claim check: the git-remote vote only sees what a
    peer *pushed*, so a claim still sitting uncommitted on the peer (the
    2026-09-23 Copier orphan) shows up only here - as a live run, or a
    status_changed event newer than the block this checkout holds. Read-only
    and fail-open: an unreachable or unconfigured peer is one stderr line and
    exactly today's behavior, never a new refusal."""
    try: repo_guard.check(info.repo, action="claim")
    except repo_guard.RepoExcluded: return None   # _dispatch's earlier check refused
    try:
        views, down = relay.peer_views()
    except Exception as exc:                                   # noqa: BLE001 - fail open
        print(f"queue: peer fast-path check skipped ({exc})", file=sys.stderr)
        return None
    for name in down:
        print(f"queue: peer {name} unreachable on the fast path; "
              "claiming on the git vote alone", file=sys.stderr)
    return _peer_view_conflict(info, views)


def _peer_view_conflict(info: DirectiveInfo, views: dict) -> str | None:
    """The pure half of _peer_claim_conflict: the refusal text when one of the
    peers' /head views (relay.peer_views' first value) shows a live run on, or
    a newer status change of, this directive - else None. Split out so the
    read-only `queue ready` view can fetch the views once for a whole repo and
    judge every row against them without a stderr line or a repo_guard
    record (OSS_Queue_Ready_View_And_Atomic_Claim)."""
    if not views:
        return None
    local_stamp = _local_queue_stamp(info.path)
    me = config.install_name().lower()
    # Peers announce whatever their code names a row: a same-version install
    # sends the queue_name ('rebuild/Foo.md' for a subdir twin), an older one
    # the bare basename - which is ambiguous but conservatively counts as a
    # claim on both twins (fail-closed, like every check here).
    wanted = {info.path.name.lower(), info.queue_name.lower()}
    for install, doc in views.items():
        if not isinstance(doc, dict):
            continue
        runs = doc.get("runs") if isinstance(doc.get("runs"), dict) else {}
        for rec in runs.get("agentflow") or []:
            if not isinstance(rec, dict) or str(rec.get("file") or "").lower() not in wanted:
                continue
            rec_repo = str(rec.get("repo") or "")
            if rec_repo and rec_repo.lower() != info.repo.lower():
                continue
            return (f"peer {install} reports a live run on {info.queue_name} "
                    f"(pid {rec.get('pid')}); refusing to double-claim")
        for event in doc.get("recent_events") or []:
            if not isinstance(event, dict) or event.get("kind") != "status_changed":
                continue
            if str(event.get("directive") or "").lower() not in wanted:
                continue
            ev_repo = str(event.get("repo") or "")
            if ev_repo and ev_repo.lower() != info.repo.lower():
                continue
            if me and str(event.get("install") or "").lower() == me:
                continue                       # our own announcement, recorded by the peer
            when = _event_time(event)
            if when is None or (local_stamp is not None and when <= local_stamp):
                continue                       # cannot show it is newer than our block
            return (f"peer {install} recorded {info.queue_name} "
                    f"{event.get('from') or 'none'} -> {event.get('to') or '?'} "
                    f"by {event.get('actor') or '?'} at {event.get('received_at')}, "
                    "newer than this checkout's queue block - fetch and re-read "
                    "before claiming")
    return None


def _claim_cas(info: DirectiveInfo, repo_root: Path, branch: str | None,
               base_commit: str | None, agent: str, note: str,
               canon: str | None, *, expected: str = "Approved",
               actor: str = "dispatcher") -> tuple[qb.QueueState | None, str | None]:
    """The Approved -> In progress write as a compare-and-swap against the
    canonical remote's tip (config.canonical_remote_name) - pipeline-v2 D2.

    `expected` and `actor` default to the dispatcher's own edge; the
    interactive claim (interactive_claim.claim) passes its Queued/Approved
    status and its session actor so a hand claim races the remote the same
    way a dispatch does (OSS_Queue_Ready_View_And_Atomic_Claim).

    The remote vote (_remote_queue_state) is a *read*: it can only say what the
    row looked like at fetch time, and the 2026-09-27 double dispatch was two
    installs both reading Approved inside the same 36 s window. The claim
    itself is this section's push: the write is committed on HEAD with its
    push deferred (commit_status's push-to-every-remote would integrate - and
    union-merge - a peer's competing claim commit, hiding exactly the race the
    push must lose), then HEAD is offered to the canonical remote fast-forward-
    only. A refused push means the remote tip moved since our fetch: a peer's
    claim (or any other commit) landed first and this install stands down,
    unwinding its own commit so the local row reads its pre-claim state again
    rather than sitting In progress with no run behind it. A TIMED-OUT push
    (a repo whose pre-push suite outlives CLAIM_PUSH_TIMEOUT) is resolved
    against the remote itself: the claim commit on the remote tip is the win a
    returncode 0 would have reported, an unclaimed remote row is a retryable
    race, anything else unwinds the same way - never the bare exception that
    used to strand the row In progress (Svc_Dashboard, 2026-10-12).

    Returns (new_state, None) on a win or (None, reason) on a refusal. With
    [queue] commit_status off there is nothing to push, so the write stays
    local-only - an unconfigured install keeps today's behavior.

    The QueueLock wraps the write + push so nothing local can interleave a
    commit between them; it is reentrant for this thread, so commit_status's
    own acquisition nests instead of deadlocking.
    """
    remote = canon or "origin"
    # The claim push below targets this checkout's own branch
    # (<remote>/<queue_branch>) - the same ref the post-refusal `show` must
    # inspect, not origin/HEAD's answer on a dev-convention repo.
    base = store.queue_branch(repo_root)
    rel = info.path.relative_to(repo_root).as_posix()
    with store.QueueLock(repo_root, timeout=store._lock_timeout(repo_root)):
        if canon:
            store.git(repo_root, "fetch", canon, timeout=worktree.FETCH_TIMEOUT)
        head_before = store.git(repo_root, "rev-parse", "HEAD").stdout.strip()
        pre_bytes = info.path.read_bytes()
        try:
            new_state = store.update_status(
                info.path, repo_root, "In progress", expected, actor,
                branch=branch, base_commit=base_commit, note=note,
                defer_push=True)
        except store.StoreError as exc:
            return None, str(exc)
        if not config.commit_status_enabled():
            return new_state, None   # local-only write, as before the CAS existed
        head = store.git(repo_root, "rev-parse", "HEAD").stdout.strip()
        if head == head_before:
            # The flag is on but commit_status committed nothing (a checkout not
            # on main/master, or a git refusal it already logged to stderr) -
            # without the claim commit there is no claim to race the remote
            # with, and pretending otherwise dispatches on an invisible claim.
            try:
                info.path.write_bytes(pre_bytes)
            except OSError:
                pass
            return None, ("claim commit did not land (see stderr); refusing to "
                          "dispatch on a claim the remote never saw")
        # never --force: a rejected push is the mechanism working, not an
        # obstacle to route around. The timeout is the claim's own
        # CLAIM_PUSH_TIMEOUT raised to the repo's [queue.push_timeout_s] budget
        # when one is declared, not the bookkeeping PUSH_TIMEOUT: this push is
        # the CAS arbiter, so it must wait out a repo's pre-push suite rather
        # than die early and strand the row In progress with no run behind it
        # (Svc_Dashboard, 2026-10-12 and 2026-11-15). The lock budgets scale
        # with the same resolution (store._lock_max_hold/_lock_timeout), so a
        # longer budget never reads as a hung holder. A timeout is not a
        # refusal: the kill left the outcome unknown, so the remote itself is
        # asked below whether the commit landed before the client died.
        pushed = None
        timed_out = False
        try:
            pushed = store.git(repo_root, "push", remote, "HEAD",
                               timeout=max(store.CLAIM_PUSH_TIMEOUT,
                                           store.push_timeout(repo_root)))
        except subprocess.TimeoutExpired:
            timed_out = True
        if pushed is not None and pushed.returncode == 0:
            return new_state, None
        # A refusal with a remote we can still read names the winner - the
        # freshest answer to "did a peer actually claim it, or is the remote
        # just unreachable/committed-elsewhere".
        owner = None
        raced = False
        fetch = store.git(repo_root, "fetch", remote, timeout=worktree.FETCH_TIMEOUT)
        if fetch.returncode == 0:
            if timed_out and store.git(
                    repo_root, "merge-base", "--is-ancestor", head,
                    f"{remote}/{base}").returncode == 0:
                # The push landed before the client was killed: the remote tip
                # carries the claim commit, which is exactly the win a
                # returncode 0 would have reported - launch proceeds.
                return new_state, None
            show = store.git(repo_root, "show", f"{remote}/{base}:{rel}")
            remote_state = qb.parse(show.stdout) if show.returncode == 0 else None
            if remote_state is not None and remote_state.status not in \
                    (None, "Queued", "Approved", "Draft"):
                owner = _claim_owner(remote_state)
            elif remote_state is not None and remote_state.status in \
                    ("Queued", "Approved") and \
                    (timed_out or claim_retry.tip_move_refusal(pushed.stderr)):
                # Nobody claimed the row AND the refusal is the tip having
                # moved (any commit, e.g. another directive's status write).
                # A plain fetch-to-push race, retried by _dispatch; NOT a
                # peer. A refusal without the tip-move markers - a hook
                # decline, a protected branch - refuses every retry the same
                # way, and race stand-downs skip the breaker, so it falls
                # through to 'a peer' and counts toward it instead.
                raced = True
        # Unwind the claim commit: left on HEAD it would ride the next
        # flush_pending out to every remote as an In progress no run stands
        # behind, until the dead-run reaper untangled it. reset --keep moves the
        # branch back and restores only the files the commit touched; it
        # refuses rather than clobber unrelated local edits.
        store.git(repo_root, "reset", "--keep", head_before)
        try:
            if info.path.read_bytes() != pre_bytes:
                info.path.write_bytes(pre_bytes)
        except OSError:
            pass
        # The pending mark the deferred commit left still points flush_pending at
        # this repo - harmless: the push then carries whatever legitimately
        # remains, exactly the sweep's own job.
        # A refused push on a row still Approved/Queued remotely is a remote
        # race, not a lost claim - its own reason so the caller can retry -
        # but only when the refusal itself names a tip move (the stderr
        # markers claim_retry.tip_move_refusal checks). A timed-out push whose
        # commit provably did not land is the same shape - nobody claimed, the
        # local commit is unwound, the remote's answer is the arbiter again on
        # the retry. Any other refused push is a lost claim - either the remote
        # tip holds a peer's winning commit (owner names it) or we could not
        # prove otherwise (a peer). The one stderr line is the collision
        # counter (spec finding 7) until a real metric wires in.
        if raced:
            print(f"queue: {claim_retry.RACE_REASON} on "
                  f"{info.repo}/{info.queue_name}", file=sys.stderr)
            return None, (claim_retry.RACE_REASON
                          + (" (claim push timed out)" if timed_out else ""))
        if timed_out and owner is None:
            # A timeout that resolved to neither a win, a race nor a named
            # peer: the commit is unwound, so the honest answer is
            # "unclaimed" - never the phantom In progress a bare raise used to
            # strand. The row stays Approved and the next tick tries again.
            return None, ("claim push timed out and the remote could not be "
                          "verified - the row stays unclaimed")
        print(f"queue: claim lost to {owner or 'a peer'} on "
              f"{info.repo}/{info.queue_name}", file=sys.stderr)
        return None, f"claim lost to {owner or 'a peer'}"


#: The actor the balance handoff write stamps: an Approved -> Blocked queue
#: transition whose "handoff:" note is the record the receiving install's
#: handoff.takeover picks up (docs/superpowers/specs/2026-09-23-capacity-sharing.md).
BALANCE_ACTOR = "agentflow-balance"


def _balance_mod():
    """agentflow_loop.balance when the queue runs beside an AgentFlow install;
    None in standalone use - balancing then does nothing, which is the default."""
    try:
        from agentflow_loop import balance
    except ImportError:
        return None
    return balance


def _balance_context(info: DirectiveInfo, agent: str):
    """(module, settings) when this dispatch may be balanced to a peer, else None.

    Cheap gates first: balancing only ever applies to an unscoped lane (a
    host-scoped assignee names its install already; robert and self-claiming
    lanes never launch here anyway) on the AgentFlow repo - the only repo
    handoff.py may move between installs (C2) - and on an install that opted in
    with `[collective] balance = true`. Without the opt-in nothing here runs:
    no settings load, no peer read, a byte-identical dispatch.
    """
    if agent in qb.HOST_SCOPED or agent in qb.SELF_CLAIMING or agent == "robert":
        return None
    if info.repo.lower() != "agentflow":
        return None
    mod = _balance_mod()
    if mod is None:
        return None
    try:
        settings = mod.load_settings()
    except Exception:                                            # noqa: BLE001
        return None
    if not mod.enabled(settings):
        return None
    return mod, settings


def _was_handoff(state: qb.QueueState) -> bool:
    """True when this directive's log already carries a handoff write - work
    that crossed installs once is pinned where it landed, so a peer win on the
    receiving install can never send it straight back (the ping-pong would end
    with the auto-retry edge spent and the directive stranded in Blocked)."""
    return any("handoff:" in str(entry) for entry in state.log or ())


def _announce_claim(kind: str, info: DirectiveInfo, actor: str, **extra) -> None:
    """The claim_taken / claim_refused event beside a local /claim outcome -
    to the peers and to this install's own endpoint (include_self) so the
    local peer-events log shows same-install claim activity. Fire-and-forget:
    a failed emit never outlives the claim itself."""
    try:
        relay.announce(kind, {"repo": info.repo, "directive": info.queue_name,
                              "actor": actor, **extra}, include_self=True)
    except Exception:                                          # noqa: BLE001
        pass


def _local_claim_error(info: DirectiveInfo, actor: str) -> str | None:
    """The refusal for a mutating queue call while another actor on THIS
    install holds the directive's advisory lease - else None.

    Claude and Devin on the same machine both carry this MCP and only ever saw
    each other through fetch lag; the 'self' fast-path endpoint is the fix at
    localhost scale (the 2026-09-23 self-race: an overseer's own requeue
    pushed Queued while its approve read a stale remote ref). Same posture as
    every other fast-path call - fail-open: an unconfigured or unreachable
    endpoint is one log line and exactly today's behavior, and the lease
    expires on its own, so nothing here is a new single point of failure."""
    try:
        out = relay.claim(info.queue_name, actor)
    except Exception as exc:                                   # noqa: BLE001 - fail open
        print(f"queue: local claim check skipped ({exc})", file=sys.stderr)
        return None
    if out.get("unreachable") or out.get("unconfigured"):
        print(f"queue: local fast-path claim skipped "
              f"({out.get('error') or 'unreachable'}); proceeding", file=sys.stderr)
        return None
    body = out.get("body") or {}
    if out.get("status") == 409:
        _announce_claim("claim_refused", info, actor, holder=body.get("holder"))
        return (f"{info.queue_name} is claimed by {body.get('holder') or 'another actor'} "
                f"on this install ({body.get('age_s', '?')}s ago); refusing to double-act")
    if out.get("status") in (200, 201):
        _announce_claim("claim_taken", info, actor,
                        ttl_s=body.get("ttl_s"), expires_at=body.get("expires_at"))
    else:
        # A reachable endpoint answering anything else (400/500) is not a
        # claim state we can act on - proceed and leave the record to logs.
        print(f"queue: local fast-path claim answered {out.get('status')}; proceeding",
              file=sys.stderr)
    return None


def _stale_directive_error(info: DirectiveInfo) -> str | None:
    """Refusal text when this checkout's copy of the directive is older than a
    remote's - else None.

    The 2026-09-23 Copier_Golden_Paths incident: the Tower approved from a
    checkout whose directive file was 4 commits behind origin, so the queue
    block it wrote over was already stale. Only the CANONICAL remote is
    consulted (config.canonical_remote_name, else `origin`): a mirror remote
    such as `forkcopy` carries divergent-hash bookkeeping commits that look
    "newer" by count and would refuse every queue write. Fetch it (best-effort
    - an offline fetch never blocks), compare its `remote/<base>` copy of the file to the
    local one, and refuse only when the remote's copy differs AND the local
    base is behind that remote. Everything unresolved - no remote, a fetch that
    failed, a base or file the remote does not carry, a behind-count that will
    not parse - returns None, i.e. exactly today's behavior.
    """
    repo_root = config.WORKSPACE_ROOT / info.repo
    try:
        remotes = store.git(repo_root, "remote")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if remotes.returncode != 0:
        return None
    listed = [name for name in remotes.stdout.split() if name]
    canonical = config.canonical_remote_name(repo_root, info.repo) or "origin"
    names = [name for name in listed if name == canonical]
    if not names:
        return None
    try:
        base = store.queue_branch(repo_root)
        rel = info.path.relative_to(repo_root).as_posix()
        local = info.path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except Exception:                                     # noqa: BLE001 - best effort
        return None
    for name in names:
        try:
            fetch = store.git(repo_root, "fetch", "-q", name, timeout=worktree.FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if fetch.returncode != 0:
            continue
        show = store.git(repo_root, "show", f"{name}/{base}:{rel}")
        if show.returncode != 0:
            continue                        # the remote has no copy to compare
        if show.stdout.replace("\r\n", "\n") == local:
            continue                        # identical content is never stale
        # Commits on the remote's side that TOUCH THIS FILE, not the aggregate
        # ahead/behind count for the whole branch: a mirror-only commit to a
        # different directive used to freeze writes to every OTHER directive in
        # the same repo, because the old check only asked "is local behind at
        # all" - true whenever the remote has ANY commit local lacks, whatever
        # it touches (2026-09-25: a Slack_Buttons-only mirror commit froze
        # writes to Overseer_Terminal and Run_Nudge_ACP). This asks the one
        # question that matters: does the remote's history of THIS PATH hold
        # something local does not.
        file_behind = store.git(repo_root, "rev-list", "--count", f"{base}..{name}/{base}",
                                "--", rel)
        if file_behind.returncode != 0:
            continue
        try:
            behind = int(file_behind.stdout.strip() or 0)
        except ValueError:
            continue
        if behind > 0:
            return (f"{name}/{base} holds a newer {info.queue_name} and local {base} is "
                    f"{behind} commit(s) behind it on this file - fetch and re-read before "
                    "writing; a queue write from a stale checkout overwrites the newer one")
    return None


def _result(info: DirectiveInfo, state: qb.QueueState, **extra: Any) -> dict[str, Any]:
    return {"repo": info.repo, "file": info.path.name, "rel": info.queue_name,
            "status": state.status,
            "assigned_to": state.assigned_to, "branch": state.branch, **extra}


def _policy_lane_model(info: DirectiveInfo, state: qb.QueueState, agent: str) -> str:
    """The policy-lane model slug this dispatch launches with, or "" for strong.

    The lane is a property of the authorised finding in backlog_policy.yaml, never
    of text a directive file carries: the `| Policy |` row only names the kind to
    look up (and only the generator can write it - queue_block.apply offers no way
    to set it). `lane: cheap` resolves to `[dispatch] cheap_model`; `lane: <slug>`
    names a model directly and counts only when the catalog snapshot lists it.
    Every other path - no policy row, an entry that says `lane: strong` or
    nothing, an unlisted slug, an entry for a different repo, an unreadable or
    unconfigured policy file, no `[dispatch] cheap_model` - returns "" and
    dispatches exactly as before. Only devin agents have a model flag, so a
    policy directive pointed at another agent can never leave the strong lane.
    """
    if agent not in runner.DEVIN_AGENTS or not state.policy:
        return ""
    path = config.backlog_policy_path()
    if path is None:
        return ""
    try:
        import yaml
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:                                      # noqa: BLE001 - unresolvable is strong
        return ""
    if not isinstance(raw, dict):
        return ""
    for entry in raw.get("authorised") or ():
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") != state.policy:
            continue
        if info.repo not in (entry.get("repos") or ()):
            continue
        lane = entry.get("lane")
        if lane == "cheap":
            return config.cheap_model()
        if not isinstance(lane, str) or lane in ("", "strong") or not qb.MODEL_RE.match(lane):
            return ""
        return lane if lane.lower() in (config.model_slugs() or ()) else ""
    return ""


def _command_gate_error(info, target: str) -> str | None:
    """A Devin directive whose steps use a command the sandbox refuses fails here,
    still Queued, instead of dying mid-run (sandbox.refused_commands; laptop relay #45).
    The same lint covers aider*: the free lane runs the directive's commands too."""
    if target not in runner.DEVIN_AGENTS + runner.FREE_AGENTS:
        return None
    try:
        text = info.path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None                          # _dispatch reports an unreadable file itself
    refused = sandbox.refused_commands(text)
    if not refused:
        return None
    who = "Devin" if target in runner.DEVIN_AGENTS else "Aider"
    return (f"a {who} run would be refused: " + "; ".join(refused) + ". Rewrite the step with "
            "an allowed form, declare a grantable rule under `## Sandbox needs`, "
            "or assign it to a Claude")


def _aider_eligibility_error(info, target: str) -> str | None:
    """A directive explicitly marked `<!-- aider: no -->` refuses a FREE_AGENTS
    assignment here, before the Approved write - never for Devin/Claude targets."""
    if target not in runner.FREE_AGENTS:
        return None
    try:
        from agentflow_loop import precheck
    except Exception:
        return None                     # a loop-less install's aider dispatch is unaffected
    try:
        text = info.path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None                     # _dispatch reports an unreadable file itself
    reason = precheck.aider_ineligible(text)
    if not reason:
        return None
    return (f"marked aider-ineligible ({reason!r}); assign to devin or claude instead, "
            "or remove the marker if this was written before that changed")


# Assignees whose `Model` row names a claude lane rather than a devin catalog
# slug (_model_row_error, _launch_model): the local CLI launchers plus
# claude-cloud, whose lane still means something to the agent that claims it.
_CLAUDE_ROW_ASSIGNEES = runner.CLAUDE_AGENTS + ("claude-cloud",)


def _model_row_error(state: qb.QueueState, agent: str | None = None) -> str | None:
    """The refusal for a `Model` row the catalog snapshot does not list - None
    when the directive carries no row or the slug is listed. No readable
    snapshot is a refusal too: an unverifiable slug must not reach the queue.

    A claude assignee's row names a lane instead (haiku|sonnet|opus|fable) or a
    slug the lane table lists — config.CLAUDE_LANES overlaid with
    [dispatch.claude_lanes], checked against nothing external (§3.1)."""
    if not state.model:
        return None
    if not qb.MODEL_RE.match(state.model):
        return f"malformed Model {state.model!r}; fix the row or remove it"
    if (agent or state.assigned_to or "") in _CLAUDE_ROW_ASSIGNEES:
        if config.claude_lane_for(state.model) is None:
            return (f"Model {state.model!r} is not a claude lane; use one of "
                    f"{sorted(config.claude_lanes())} or a slug the lane table lists "
                    "([dispatch.claude_lanes] may add entries)")
        return None
    slugs = config.model_slugs()
    if slugs is None:
        return (f"Model {state.model!r} cannot be checked: no models catalog snapshot - "
                "run `agentflow models refresh`")
    if state.model.lower() not in slugs:
        return (f"Model {state.model!r} is not in the models catalog snapshot; "
                "fix the row (see `agentflow models list`) or remove it")
    return None


def _wip_review_hold(info: DirectiveInfo) -> str | None:
    """The per-repo Review-pile refusal (agentflow_loop.wip.review_pile_hold),
    or None when the pile is under its cap or the check cannot run. Same
    fail-soft posture as admission._load_settings: an install with no
    agentflow_loop on its path gates on nothing."""
    try:
        settings = admission._load_settings()
        if settings is None:
            return None
        from agentflow_loop import wip
        return wip.review_pile_hold(info.repo, config.WORKSPACE_ROOT, settings, datetime.now())
    except Exception:                                                # noqa: BLE001
        return None


def _wip_in_progress_hold(info: DirectiveInfo) -> str | None:
    """The per-repo in-progress refusal (agentflow_loop.wip.in_progress_hold) for
    the dispatch edge - same fail-soft posture as the Review-pile check."""
    try:
        settings = admission._load_settings()
        if settings is None:
            return None
        from agentflow_loop import wip
        return wip.in_progress_hold(info.repo, config.WORKSPACE_ROOT, settings, datetime.now())
    except Exception:                                                # noqa: BLE001
        return None


def _file_overlap_hold(info: DirectiveInfo,
                       state: qb.QueueState, *, quiet: bool = False) -> list[str] | None:
    """The hot-file overlap hold (agentflow_loop.overlap_hold,
    Dispatch_File_Overlap_Hold_Directive) beside the wip cap - same fail-soft
    posture: an unreadable directive or a broken hold is never a refusal."""
    try:
        settings = admission._load_settings()
        if settings is None:
            return None
        from agentflow_loop import overlap_hold
        try:
            text = Path(info.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

        def _log_once(msg: str) -> None:
            if quiet:                       # the pickup report never writes the row
                return
            # "overlap hold expired" lands once on the held row's own log - the
            # next dispatch reads the same queue_log and never repeats it.
            if any("overlap hold expired" in str(e)
                   for e in getattr(state, "queue_log", ()) or ()):
                return
            try:
                store.append_log(info.path, config.WORKSPACE_ROOT / info.repo,
                                 msg, "dispatcher")
            except Exception:                                        # noqa: BLE001
                pass                                     # logging never blocks

        return overlap_hold.hold(info.repo, config.WORKSPACE_ROOT,
                                 info.queue_name, text, settings=settings,
                                 now=datetime.now(), log=_log_once)
    except Exception:                                                # noqa: BLE001
        return None


def _focus_pack_for(info: DirectiveInfo) -> str:
    """The hyper-focus context pack (agentflow_loop.focus_pack.pack_for) for
    this dispatch's repo, or "" - computed only when the repo is in the focused
    family; building one for every repo just in case is pure waste (spec §2.3).

    Focus_Levels_Admission_Directive's level state (focus_state.current) has not
    merged on this base, so the gate is board.focus's project membership alone;
    the `hyper`-only level check wires in here once that directive lands - do
    not duplicate its state file. Same fail-soft posture as the wip holds: an
    install without agentflow_loop, a board file or a focus gets no pack."""
    try:
        settings = admission._load_settings()
        if settings is None:
            return ""
        from agentflow_loop import board as loop_board, focus_pack
        family = loop_board.focus_repos(settings)
        if info.repo.lower() not in {name.lower() for name in family}:
            return ""
        return focus_pack.pack_for(info.repo, config.WORKSPACE_ROOT)
    except Exception:                                                # noqa: BLE001
        return ""


def _lessons_for(info: DirectiveInfo, directive_text: str, agent: str, model: str) -> str:
    """The past-attempt lessons block (agentflow_loop.lessons) for this dispatch,
    or "". The spec scopes the feature to a free-lane or SWE-2 target: a paid
    Devin family or a Claude dispatch gets "" without paying the retrieval —
    lessons_for is not even invoked for them. Same fail-soft posture as the wip
    holds and _focus_pack_for: an install without agentflow_loop, or with no
    silver export yet, adds nothing to the prompt."""
    if agent not in runner.FREE_AGENTS and not (model or "").startswith("swe-2"):
        return ""
    try:
        from agentflow_loop import lessons as loop_lessons
        return loop_lessons.lessons_for(info.repo, directive_text, config.WORKSPACE_ROOT)
    except Exception:                                                # noqa: BLE001
        return ""


def _dispatch_suite_workers() -> int:
    """The pytest `-n` count baked into a devin run's PYTEST_ADDOPTS, resolved
    once at dispatch with the same rule the verify lane uses
    (agentflow_loop.verify.worker_count: an explicit [verify] workers, else
    min of cores and free GB, floored at 1, forced to 1 under gaming/low power
    modes). A resolved 1 means "no flag" - PYTEST_ADDOPTS stays byte-for-byte
    what it was, as it does on a standalone queue install (no agentflow_loop)
    or when the settings probe itself fails. Same fail-soft posture as the
    wip holds and _focus_pack_for.

    `AGENTFLOW_SUITE_SERIAL` truthy in the DISPATCHER's env forces 1 - the
    kill switch needs no config write."""
    if os.environ.get("AGENTFLOW_SUITE_SERIAL"):
        return 1
    try:
        settings = admission._load_settings()
        if settings is None:
            return 1
        from agentflow_loop import verify as loop_verify
        return loop_verify.worker_count(settings)
    except Exception:                                                # noqa: BLE001
        return 1


def _dispatch_test_timeout() -> int:
    """The pytest `--timeout` seconds baked into a devin run's PYTEST_ADDOPTS
    (Agent_Resource_Tracking item 8): [verify] test_timeout_s, default 300,
    0 disables. Same fail-soft posture as _dispatch_suite_workers - an
    install-less queue or a broken settings read means the default, never
    a dispatch failure."""
    try:
        settings = admission._load_settings()
        if settings is None:
            return 300
        raw = (getattr(settings, "verify", None) or {}).get("test_timeout_s", 300)
        return max(0, int(raw))
    except Exception:                                                # noqa: BLE001
        return 300


def _lint_error(info: DirectiveInfo, state: qb.QueueState) -> str | None:
    """The directive's own text as a gate: the linter's error-level findings
    refuse the approval, still Queued, instead of a malformed queue block or a
    missing Verification section breaking a later queue write (2026-09-25:
    `| Status | Draft (Robert reviews before approval) |` parsed to a non-Status
    literal and sailed through). Fail-soft — an install where agentflow_loop
    cannot be imported, or a linter that cannot answer, is never gated by a
    check it cannot run."""
    try:
        from agentflow_loop import directive_lint
        result = directive_lint.lint(info.path, workspace_root=config.WORKSPACE_ROOT,
                                     repo=info.repo, dispatch=True)
    except Exception:                                                # noqa: BLE001
        return None
    if result.ok:
        return None
    return ("directive lint failed: " + "; ".join(str(f) for f in result.errors)
            + " — fix the directive, or approve with an explicit lint override")


def _lane_row_value(token: str | None, agent: str | None) -> str | None:
    """A lane name from escalation's orders as a `Model` row value.

    Claude rows spell lane names already, so they pass through untouched; a
    devin lane name resolves to its configured slug ("cheap" -> `[dispatch]
    cheap_model`, "default" -> `default_model`, "strong" -> no row). Any other
    token is already row-shaped (a measured floor's model slug)."""
    if not token or agent not in runner.DEVIN_AGENTS:
        return token
    if token == "cheap":
        return config.cheap_model() or None
    if token == "default":
        return config.default_model() or None
    if token == "strong":
        return None
    return token


def _escalation_choice(info: DirectiveInfo, state: qb.QueueState,
                       agent: str) -> tuple[str | None, str | None]:
    """(Model-row value, floor token) under `[dispatch.escalation]`'s cheap-first
    policy - the one call the admission path makes to first_lane.

    (state.model, None) byte-identically whenever the policy is off, the loop
    package is absent, or the floor read fails - the same fail-soft posture as
    _focus_pack_for and the wip holds: escalation is advisory and is never a
    dispatch failure. The block's `Escalated` stamp rides along so first_lane
    can leave a settled row untouched: a stamped bump's own lane (the floor
    must never pull the retry back down to the lane it missed under) and an
    author-set pin alike. When the policy does choose a lane, the token comes
    back so the run records it as its lane and the report can count the
    cheap-first dispatch."""
    try:
        from agentflow_loop import escalation
        pol = escalation.policy(config._dispatch_block().get("escalation"))
        if not pol.enabled:
            return state.model, None
        token = escalation.first_lane(
            {"file": info.queue_name, "model": state.model,
             "assigned_to": agent or state.assigned_to,
             "escalated": state.escalated},
            pol, escalation.measured_floors())
        if token == state.model:
            return state.model, None
        return _lane_row_value(token, agent), token
    except Exception:                                                # noqa: BLE001
        return state.model, None


def _launch_model(info: DirectiveInfo, state: qb.QueueState, agent: str) -> tuple[str, str]:
    """(model slug, lane) for this dispatch - the one resolution every launch uses.

    Precedence: the directive's own `Model` row (lane "explicit") > the policy
    lane (lane "cheap", or "policy" for an entry naming a slug) > for devin, a
    `Kind` the install lists in `[dispatch] cheap_kinds` (lane "cheap") > the
    install's default (`[dispatch] default_model` for devin, `claude_default_lane` for
    claude; lane "default") > strong ("", the CLI's account-default model).

    A devin `Model` row counts only when the catalog snapshot still lists it; a
    claude row names a lane alias or a slug the lane table lists, and resolves
    to that lane's slug. Anything else falls back to strong, never to the
    policy lane or the install default, so an unlisted slug is never a quiet
    downgrade of what the author asked for. The claude default can only be
    sonnet or haiku: opus/fable require an explicit row (§3.1), which
    claude_default_lane() enforces.

    The one addition is the admission path's first_lane call: an enabled
    [dispatch.escalation] policy may supply the row's effective value (an
    allowlisted family's measured floor), which then resolves under exactly
    the rules above - same catalog check, same lane table, same strong
    fallback. Disabled, the resolved row is state.model byte-identically.
    One caveat on "disabled is byte-identical": the stamp check runs before
    the policy check, so a stamped no-row state returns ("", "strong") even
    with the policy disabled - the bump's own answer stands either way, or
    the policy lane below would quietly pull the requeue back down.
    """
    if state.escalated and not state.model:
        # An `Escalated` stamp beside no `Model` row is the bump's answer of
        # the no-row lane (devin's "strong"): the policy lane or the install
        # default below would quietly pull the requeue back down.
        return "", "strong"
    row, floor_lane = _escalation_choice(info, state, agent)
    eff = state if row == state.model else dataclasses.replace(state, model=row)
    if eff.model:
        if agent in runner.DEVIN_AGENTS and _model_row_error(eff, agent) is None:
            return eff.model, (floor_lane or "explicit")
        if agent in runner.CLAUDE_AGENTS:
            slug = config.claude_slug_for(eff.model)
            if slug:
                return slug, (floor_lane or "explicit")
        return "", "strong"
    model = _policy_lane_model(info, state, agent)
    if not model:
        if agent in runner.DEVIN_AGENTS:
            # A routine `Kind` the install listed in [dispatch] cheap_kinds
            # (PC-03). An `Escalated` requeue already returned strong above.
            cheap = config.cheap_model()
            if cheap and str(state.kind or "").lower() in config.cheap_kinds():
                return cheap, "cheap"
            default = config.default_model()
            if default:
                return default, "default"
        elif agent in runner.CLAUDE_AGENTS:
            # No `Model` row: a `Kind` row names its lane default first (§3.2),
            # then the install's claude_default_lane. Neither can reach
            # opus/fable — those lanes are explicit-row only.
            lane_name = config.CLAUDE_KIND_LANES.get(str(state.kind or "").lower()) \
                or config.claude_default_lane()
            slug = config.claude_slug_for(lane_name)
            if slug:
                return slug, "default"
        return "", "strong"
    return model, ("cheap" if model == config.cheap_model() else "policy")


def _escalation_chose_lane(info: DirectiveInfo, state: qb.QueueState, agent: str) -> bool:
    """True when [dispatch.escalation] picked this dispatch's lane (a measured
    floor, or the agent order's bottom) rather than the directive or the
    install - the second element of _escalation_choice, which is what
    _launch_model reports as the lane. Read only on the budget-pause path, so
    the floor read is not repeated on every dispatch. Fail-soft like
    _escalation_choice: any failure there already answers "not chosen"."""
    return _escalation_choice(info, state, agent)[1] is not None


def _free_fallback_model(current: str) -> str:
    """The ``[dispatch] free_fallback_model`` slug when it can stand in for a
    paid ``current`` on a quota pause: configured, different, and itself free
    per ``[budget] devin_free_models``. "" when any check fails - a fallback
    that cannot be proven free is no fallback, and the hold stands.

    devin_meter.is_free_model is the same read the admission budget gate and
    lane_deaths use, so the substitute can never drift off the free list.
    """
    fallback = config.free_fallback_model()
    if not fallback or fallback == current:
        return ""
    try:
        settings = admission._load_settings()
    except Exception:                                        # noqa: BLE001
        return ""
    if settings is None:
        return ""
    try:
        from agentflow_loop import devin_meter
        if devin_meter.is_free_model(settings, current):
            return ""            # already free: a pause on it is not the paid lane's
        return fallback if devin_meter.is_free_model(settings, fallback) else ""
    except Exception:                                        # noqa: BLE001
        return ""


def _fallback_lane_note(lane_note: str, lane: str, paid: str, fallback: str) -> str:
    """The dispatch note with its leading ``lane=<lane>; model=<paid>`` rebuilt
    for a free-fallback launch: ``lane=free-fallback; model=<fallback>; paid
    lane paused (was <paid>)``. The scorecard reads the first ``lane=`` /
    ``model=`` in the log line, so the substitute must lead - an appended note
    would score every fallback run as the paid model. The rest of the note
    (perm=, type=, cloud route) is kept as it was."""
    head = f"lane={lane}; model={paid}"
    rest = lane_note[len(head):] if lane_note.startswith(head) else "; " + lane_note
    return f"lane=free-fallback; model={fallback}; paid lane paused (was {paid})" + rest


def _lane_ceiling_error(info: DirectiveInfo, state: qb.QueueState, claude_lane: str
                        ) -> str | None:
    """The §3.4 ceiling applied to a dispatch: a child's resolved lane may sit
    at or below its parent's, never above; opus/fable need an opus/fable
    parent. None = no refusal (no live parent block, or inside bounds — the
    spawn-time check is the gate; an unreadable parent fails open like the
    other advisory reads)."""
    parent_path = config.WORKSPACE_ROOT / info.repo / "docs" / "directives" / str(state.parent)
    try:
        parent_state = store.read_state(parent_path)
    except (OSError, store.StoreError):
        return None
    if (parent_state.assigned_to or "") not in _CLAUDE_ROW_ASSIGNEES:
        parent_lane = None
    else:
        parent_lane = config.claude_lane_for(parent_state.model) \
            or config.claude_default_lane()
    if claude_lane in ("opus", "fable") and parent_lane not in ("opus", "fable"):
        return (f"lane ceiling: parent {state.parent} "
                + (f"runs {parent_lane}" if parent_lane else "is not a claude run")
                + f"; a child cannot run {claude_lane} "
                  "— opus/fable require an opus/fable parent")
    if parent_lane is not None and \
            config.CLAUDE_LANE_RANK.get(claude_lane, 1) > \
            config.CLAUDE_LANE_RANK.get(parent_lane, 1):
        return (f"lane ceiling: parent {state.parent} runs {parent_lane}; a child "
                f"cannot run {claude_lane} — a lane can only go down, never up")
    return None


def _prose_depends_on(path: Path) -> list[str]:
    """The `X_Directive.md` names a leading `Depends on:` prose line declares.

    A directive can say "Depends on: `Other_Directive.md` merged" in its first
    lines and nothing wrote that into the queue block - apply() only carried a
    Depends on row forward, so the gate in gates.unmet() never had anything to
    read (2026-09-25: Devin_Beat_Skill_Directive.md ran ahead of the overseer
    work it named). Read on the Queued edge only, by set_status.
    """
    try:
        head = path.read_text(encoding="utf-8").splitlines()[:10]
    except OSError:
        return []
    for line in head:
        match = re.match(r"Depends on:\s*(.+)$", line)
        if match:
            return re.findall(r"`([A-Za-z0-9_.-]+_Directive\.md)`", match.group(1))
    return []


def _merged_tip(repo_root: Path, branch: str, state: qb.QueueState,
                canon: str | None) -> str | None:
    """The resolved tip sha when `branch` already merged with work of its own,
    else None.

    mark_done's own evidence, measured the same way: the merge target is the
    row's Base branch (done_target), canonical's refs are fetched and measured
    alone when this checkout names a copy of record, and worktree.merged keeps
    the real-work discrimination - a branch whose tip is just an older base
    commit was never worked on. Git failures propagate; callers fail closed.
    """
    into = store.done_target(repo_root, state.base_branch)
    if canon:
        store.canonical_main_ref(repo_root, canon, into)
    else:
        store.newest_main_ref(repo_root, config.remotes_to_check(repo_root), into)
    if not worktree.merged(repo_root, branch, into, state.base_commit, canonical=canon):
        return None
    ref = (canon and store.canonical_ref(repo_root, canon, branch)) \
        or store.resolved_branch_ref(repo_root, branch)
    return store.git(repo_root, "rev-parse", ref).stdout.strip() or None


def merge_verdict(repo: str, filename: str):
    """The row's one merge verdict - merge_evidence.evidence() on the row's
    recorded state, else None when the row or its queue state cannot be read.

    The judge the tick's merged/landed probes now share: `kind` is "merged"
    (a verified git fact - ancestry, squash containment or a landed scope
    proof, measured on the queue block's Base branch via done_target),
    "unmerged" (measured and not there), or "unknown" (the evidence itself
    could not be gathered - an unfetchable recorded head, an unmeasurable
    target). An unverifiable merge state is never a verdict either way: no
    caller may move a row on `unknown`. Fail-soft like the probes it feeds -
    every read or git failure answers None, never raises.
    """
    info = _find(repo, filename)
    if info is None:
        return None
    return merge_verdict_for(info)


def merge_verdict_for(info: DirectiveInfo, *, refresh: bool = True):
    """merge_verdict for a row the caller already holds (no workspace re-scan:
    `_find` costs a stat walk of every directive file whenever the scan memo's
    30s TTL has lapsed, which a bookkeeping sweep's per-row cost always outlasts).
    `refresh=False` skips the per-row target/branch fetches - the caller has
    fetched this repo's remotes itself (merge_evidence.evidence). Same fail-soft
    contract: None when the row's queue state cannot be read or measured."""
    try:
        state = store.read_state(info.path)
    except (OSError, store.StoreError):
        return None
    repo_root = config.WORKSPACE_ROOT / info.repo
    canon = config.canonical_remote_name(repo_root, info.repo)
    try:
        into = store.done_target(repo_root, state.base_branch)
        extra = {} if refresh else {"refresh": False}
        return merge_evidence.evidence(repo_root, state, into, canon,
                                       directive_text=_directive_text(info),
                                       **extra)
    except Exception:                                                    # noqa: BLE001
        return None


def merged_branch_sha(repo: str, filename: str) -> str | None:
    """The sha an In progress row's branch already merged at, else None.

    The tick's queue sweep asks this before Blocking a dead run's row: a merged
    answer writes the Review edge instead, surfacing the row for a delegate's
    Done rather than hiding it in In progress (the 2026-09-28 MCP_Entities D3
    gap). The proof is merge_verdict - the one ancestry-verified judgement
    landed_sha and mark_done's recorded-head checks share; "merged" returns
    the verdict's proving sha while unmerged AND unknown both answer None (an
    unverifiable merge state is never evidence of a merge). Same fail-soft
    contract: every read or git failure answers None, never raises, so the
    sweep's Blocked path is unchanged.
    """
    info = _find(repo, filename)
    if info is None:
        return None
    try:
        state = store.read_state(info.path)
    except (OSError, store.StoreError):
        return None
    if state.status != "In progress" or not state.branch:
        return None
    verdict = merge_verdict(repo, filename)
    return verdict.sha if verdict is not None and verdict.kind == "merged" else None


def landed_sha(repo: str, filename: str) -> str | None:
    """The sha a Blocked row's work already landed at on its merge target, else None.

    The tick's Blocked probe asks this before auto-retrying: a row that reached
    Blocked by any road (a dispatcher stale-branch Block, a Review pre-check
    bounce, a human) is never re-examined today, so work that lands on main
    afterwards sits Blocked forever - on 2026-09-30 four rows needed a human to
    notice and close them by hand. The proof is merge_verdict - the same
    recorded-head verdict merged_branch_sha carries. An unfetchable recorded
    head answers unknown, which is "cannot tell" - the old code returned
    ensure_head's refusal text as if it were a sha and the tick wrote it into
    the Review note (the 2026-10-03 false flip); it now reads as None, like
    every other unproven shape. Same fail-soft contract: every read or git
    failure answers None, never raises.
    """
    info = _find(repo, filename)
    if info is None:
        return None
    try:
        state = store.read_state(info.path)
    except (OSError, store.StoreError):
        return None
    if state.status != "Blocked":
        return None
    verdict = merge_verdict(repo, filename)
    return verdict.sha if verdict is not None and verdict.kind == "merged" else None


def backfill_base_commit(repo: str, filename: str, *, actor=None) -> dict:
    """Record a derived Base commit on a row that has none, else the reason not.

    The tick calls this before its Blocked landed-probe and its dead-run
    Review pass: without a Base commit already_on_main's verdict answers
    "none" outright, so the derivation is what lets the proof run at all.
    Only In progress, Review and Blocked rows qualify - a landing could still
    matter for those; every other status, a row already carrying a base, and a
    derivation that cannot be proven answer "skipped" with the reason. The
    measured tip is the Head commit when one is recorded, else the branch's
    resolved ref; the merge target is fetched exactly the way landed_sha does
    (canonical's ref, else newest across the remotes). The write goes through
    store.set_base_commit's block-only splice - no status moves - and a
    refusal lands in the returned dict, never raised.
    """
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    who = actor or cli_actor()
    try:
        state = store.read_state(info.path)
    except (OSError, store.StoreError) as exc:
        return {"error": str(exc)}
    if state.status not in ("In progress", "Review", "Blocked"):
        return _result(info, state,
                       skipped=f"status {state.status or 'none'} is not backfillable")
    if state.base_commit:
        return _result(info, state, skipped="Base commit already recorded")
    repo_root = config.WORKSPACE_ROOT / info.repo
    canon = config.canonical_remote_name(repo_root, info.repo)
    tip = state.head_commit
    if not tip and state.branch:
        tip = base_backfill.branch_tip(repo_root, state.branch, canon)
    if not tip:
        return _result(info, state, skipped="no Branch or Head commit to derive from")
    try:
        into = store.done_target(repo_root, state.base_branch)
        if canon:
            into_ref = store.canonical_main_ref(repo_root, canon, into)
        else:
            into_ref = store.newest_main_ref(repo_root, config.remotes_to_check(repo_root), into)
        derived, how = base_backfill.derive_base(repo_root, tip, into_ref)
    except Exception as exc:                                        # noqa: BLE001
        return _result(info, state, error=f"base derivation failed: {exc}")
    if derived is None:
        return _result(info, state, skipped=how)
    try:
        new_state = store.set_base_commit(info.path, repo_root, derived,
                                          f"base commit derived: {how}", who)
    except store.StoreError as exc:
        return _result(info, state, error=str(exc))
    return _result(info, new_state, base_commit=derived, how=how)


def restamp_head(repo: str, filename: str, expected_status: str = "Review", *,
                 actor=None) -> dict:
    """Restamp a Review row's Head commit to its branch's moved remote tip
    (Restamp_Head_After_Post_Review_Push_Directive), replacing the manual
    Review -> Blocked -> Review bounce. Same actor gates as set_status's Review
    write (repo guard, RepoMan grant, observer, protected repos, stale
    checkout); the descendant check in store.restamp_head is the guard that
    keeps Head commit from being freely editable. A refusal is the returned
    dict, never raised."""
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    who = actor or current_actor()
    try: repo_guard.check(info.repo, action="status", actor=who)
    except repo_guard.RepoExcluded as exc: return repo_guard.refusal_dict(exc)
    denied = repoman_grants.refusal(who, info.repo, repoman_grants.status_action("Review"))
    if denied:
        return {"error": denied}
    denied = observer_denied()
    if denied:
        return denied
    if who not in qb.HUMAN_ACTORS and info.repo in config.PROTECTED_REPOS:
        return {"error": _protected_error(info.repo)}
    # A delegate carries this write only inside its [delegate] envelope, the
    # same check both legs of the old Review -> Blocked -> Review bounce ran.
    try:
        delegated = _is_delegated(who)
    except ValueError as exc:
        return {"error": str(exc)}
    shown, tag, delegate_tags = who, "", ()
    if delegated:
        try:
            env_state = store.read_state(info.path)
        except store.StoreError as exc:
            return {"error": str(exc)}
        verdict = _delegate_envelope_error(who, info, env_state, "other")
        if verdict.error:
            _record_delegate_action(who, info, "refused",
                                    verdict.rule or "delegate.envelope")
            return {"error": verdict.error}
        shown = f"{who} (delegated)"
        delegate_tags = verdict.tags
        tag = "; ".join(f"under {t}" for t in delegate_tags)
    stale = _stale_directive_error(info)
    if stale:
        return {"error": stale}
    repo_root = config.WORKSPACE_ROOT / info.repo
    remotes = config.remotes_to_check(repo_root)
    canon = config.canonical_remote_name(repo_root, info.repo)
    if canon and remotes[:1] != [canon]:
        remotes = [canon, *(r for r in remotes if r != canon)]
    try:
        state, old, new = store.restamp_head(info.path, repo_root, who,
                                             expected_status=expected_status,
                                             remotes=remotes, shown=shown, tag=tag)
    except store.StoreError as exc:
        return {"error": str(exc)}
    if old == new or (old and new.startswith(old)):
        return _result(info, state, restamped=False, head_commit=new,
                       note="Head commit already matches the branch tip")
    out = _result(info, state, restamped=True, old_head=old, head_commit=new)
    # The delegate audit ledger, as set_status keeps it: one line per write
    # that carried the stamp, only after it landed (a no-op wrote nothing).
    if delegated:
        audit_err = _record_delegate_action(who, info, "restamp_head",
                                            ", ".join(delegate_tags))
        if audit_err:
            out["note"] = f"audit ledger write failed: {audit_err}"
    return out


def _directive_text(info: DirectiveInfo) -> str:
    """The directive file's text for scope parsing; "" on any read failure, so
    a caller probing a landing fails closed on its own instead of raising."""
    try:
        return store._read(info.path)[0]
    except (OSError, store.StoreError):
        return ""


def _atomic_write(info: DirectiveInfo, text: str, newline: str, current: qb.QueueState,
                  new_text: str, new_status: str, who: str,
                  expected_status: str | None) -> qb.QueueState | dict:
    """The write tail the proof-bypass paths share: optimistic recheck, atomic
    replace, the self-commit and the event. `_merged_review_write`,
    `_landed_review_write` and `_verdict_close_write` all produce their new
    block through qb.apply and land it here - the same tail store.update_status
    carries, minus the git gates the caller's own evidence already replaced."""
    fresh_text, _ = store._read(info.path)
    if fresh_text != text:
        fresh = qb.parse(fresh_text) or qb.QueueState()
        return {"error": f"status changed since you read it: now {fresh.status or 'none'}, "
                         f"expected {expected_status or 'none'}"}
    fd, tmp = tempfile.mkstemp(dir=info.path.parent, prefix=".dq-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.replace("\n", newline).encode("utf-8"))
        os.replace(tmp, info.path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return {"error": f"could not write {info.queue_name}: {exc}"}
    repo_root = config.WORKSPACE_ROOT / info.repo
    store.commit_status(repo_root, info.path, current.status, new_status, who)
    store._announce("status_changed", {"repo": repo_root.name, "directive": info.queue_name,
                                       "from": current.status, "to": new_status,
                                       "actor": who})
    return qb.parse(new_text)


def _merged_review_write(info: DirectiveInfo, expected_status: str | None, who: str, *,
                         assigned_to: str | None = None, branch: str | None = None,
                         note: str | None = None,
                         delegated: bool = False) -> qb.QueueState | dict | None:
    """The one In progress -> Review write update_status's commits-beyond gate
    cannot express: a branch that already merged reads zero commits beyond base
    forever - the merge folded the tip into it - so the gate's refusal is the
    evidence, not a failure (2026-09-28: the MCP_Entities D3 row's set_status
    died exactly here while its work sat on main).

    The proof is _merged_tip (mark_done's own worktree.merged gate); the write
    then lands through qb.apply and the same optimistic atomic-replace tail
    store.update_status and append_log carry, recording the merged tip as Head
    commit so mark_done still has something to measure once the ref is deleted.

    Returns the new state on a landed write, {"error": ...} when the write
    itself refuses, and None when this is not the merged-while-In-progress
    case - so the caller reports update_status's own refusal unchanged.
    """
    text, newline = store._read(info.path)
    current = qb.parse(text) or qb.QueueState()
    if current.status != "In progress" or current.status != expected_status:
        return None
    target = branch or current.branch
    if not target:
        return None
    repo_root = config.WORKSPACE_ROOT / info.repo
    canon = config.canonical_remote_name(repo_root, info.repo)
    try:
        sha = _merged_tip(repo_root, target, current, canon)
    except Exception:                                                    # noqa: BLE001
        return None                       # the merge cannot be proven: the refusal stands
    if sha is None:
        return None
    merged_note = f"{note} review: branch already merged at {sha}" if note \
        else f"review: branch already merged at {sha}"
    spent_text = spent.line(repo_root, info.queue_name)
    if spent_text:
        merged_note = f"{merged_note} {spent_text}"
    # The proving sha is recorded as Head commit only when it is this row's
    # own work - a recorded Head is never overwritten, and a sha that carries
    # no scope work (a main-side commit the merge folded in) is never recorded.
    into = store.done_target(repo_root, current.base_branch)
    record = None
    if not current.head_commit and already_on_main.work_commit(
            repo_root, sha, current.base_commit, text, into=into,
            canonical=canon) is not None:
        record = sha
    try:
        new_text = qb.apply(text, "Review", who, store.now_stamp(), assigned_to=assigned_to,
                            branch=branch, note=merged_note, delegated=delegated,
                            head_commit=record,
                            head_remote=head_resolve.remote_account(repo_root, canon)
                            if (canon and record) else None,
                            source=str(info.path))
    except qb.TransitionError as exc:
        return {"error": str(exc)}
    return _atomic_write(info, text, newline, current, new_text, "Review", who,
                         expected_status)


def _landed_review_write(info: DirectiveInfo, expected_status: str | None, who: str, *,
                         assigned_to: str | None = None, branch: str | None = None,
                         note: str | None = None,
                         delegated: bool = False) -> qb.QueueState | dict | None:
    """The Blocked -> Review write for a row whose work provably landed on the
    merge target (the tick's landed probe). update_status's commits-beyond gate
    refuses it the same way the merged In progress row is refused - a branch
    still sitting at its Base commit has nothing beyond the base by
    construction, and an unpushed branch fails remote_review_tip the same way -
    so already_on_main.verdict is the evidence instead. Only a proving verdict
    writes; anything less returns None and the caller's original refusal
    stands. The caller's note (the tick's `already merged at <sha>`) lands as
    the log text. A recorded Head commit is never overwritten; the proving sha
    - a commit ON the merge target - is recorded only when work_commit proves
    it is this row's own work, which a main-side landing sha is not."""
    text, newline = store._read(info.path)
    current = qb.parse(text) or qb.QueueState()
    if current.status != "Blocked" or current.status != expected_status:
        return None
    if not (branch or current.branch):
        return None
    repo_root = config.WORKSPACE_ROOT / info.repo
    canon = config.canonical_remote_name(repo_root, info.repo)
    try:
        into = store.done_target(repo_root, current.base_branch)
        if canon:
            store.canonical_main_ref(repo_root, canon, into)
        else:
            store.newest_main_ref(repo_root, config.remotes_to_check(repo_root), into)
        out = already_on_main.verdict(repo_root, current, into, canon, text)
    except Exception:                                                    # noqa: BLE001
        return None
    if out.kind not in already_on_main.PROVING:
        return None
    landed_note = note or f"review: work already on {into} at {out.sha}"
    # Same Head-commit rule as _merged_review_write: never overwrite a
    # recorded Head, and the proving sha (a commit on the merge target) is
    # recorded only when it is this row's own work - the 2026-10-04 false
    # positives recorded an unrelated docs/coverage main commit as Head.
    record = None
    if not current.head_commit and already_on_main.work_commit(
            repo_root, out.sha, current.base_commit, text, into=into,
            canonical=canon) is not None:
        record = out.sha
    try:
        new_text = qb.apply(text, "Review", who, store.now_stamp(), assigned_to=assigned_to,
                            branch=branch, note=landed_note, delegated=delegated,
                            head_commit=record,
                            head_remote=head_resolve.remote_account(repo_root, canon)
                            if (canon and record) else None,
                            source=str(info.path))
    except qb.TransitionError as exc:
        return {"error": str(exc)}
    return _atomic_write(info, text, newline, current, new_text, "Review", who,
                         expected_status)


def _verdict_close_write(info: DirectiveInfo, expected_status: str | None, outcome: str,
                         who: str, *, note: str,
                         delegated: bool = False) -> qb.QueueState | dict:
    """The Done/Superseded write a proven landing earns when update_status's
    own Done gate cannot express it: that gate measures the branch tip, which
    a trailing queue-only commit or a deleted branch can never satisfy even
    though the work is on the merge target - the verdict mark_done already
    asked for is the evidence here (the same escape _merged_review_write gives
    the merged In progress -> Review write)."""
    text, newline = store._read(info.path)
    current = qb.parse(text) or qb.QueueState()
    if current.status != expected_status:
        return {"error": f"status changed since you read it: now {current.status or 'none'}, "
                         f"expected {expected_status or 'none'}"}
    try:
        new_text = qb.apply(text, outcome, who, store.now_stamp(), note=note,
                            delegated=delegated, source=str(info.path))
    except qb.TransitionError as exc:
        return {"error": str(exc)}
    return _atomic_write(info, text, newline, current, new_text, outcome, who,
                         expected_status)


#: One beat of silence before a delegate may read a run as dead — the tick's own
#: dead-run window (agentflow_loop.tick.RUN_SILENT_MIN); named here because the
#: queue package cannot import the loop.
DEAD_RUN_BEAT_MINUTES = 20
#: Whose status-log write counts as the machinery's own for the dead-run read:
#: the dispatcher's claim, the tick, the policy actor, a dispatched claude run,
#: delegates (with or without the "(delegated)" suffix), and every agent
#: assignee. "robert" stays an assignee, not an actor the queue ever logs —
#: a human, an unknown actor or an unreadable entry all fail closed.
_DEAD_RUN_ACTORS = (frozenset({"dispatcher", qb.AUTO_RETRY_ACTOR, qb.POLICY_ACTOR,
                              "claude-dispatched"})
                    | qb.DELEGATE_ACTORS | frozenset(a for a in qb.ASSIGNEES if a != "robert"))


def _delegate_done_error(log: tuple[str, ...]) -> str | None:
    """The refusal reason when a delegate's In progress -> Done lacks dead-run
    evidence, else None.

    The merged-branch half of the edge is store.update_status's own Done gate;
    this half is the dead-run read off the log, the same evidence rule
    _delegate_requeue_check applies to a requeue: the LAST entry must be the
    machinery's own write (a human touch or a fresh claim could still mean a
    live run — or fresh eyes — so both refuse) at least DEAD_RUN_BEAT_MINUTES
    old. The 2026-09-28 MCP_Entities D3 row is the shape it unblocks: the run
    died, the PR merged, and no delegate could close the row. Lives here, not
    in queue_block, because that module sits one line under the architecture
    ratchet's 600-line ceiling.
    """
    if not log:
        return ("a delegate's In progress -> Done needs the run's log evidence; "
                "this row has none")
    last = log[-1]
    parts = last.split(" · ", 2)
    actor = parts[1].removesuffix(" (delegated)") if len(parts) > 1 else ""
    if actor not in _DEAD_RUN_ACTORS:
        return ("a delegate's In progress -> Done needs the last log entry to be a "
                f"dispatcher or agent write, not {actor or 'an unreadable entry'}")
    stamp = qb._LOG_TS_RE.match(last)
    if stamp is None:
        return "cannot verify the run is dead: the last log entry has no timestamp"
    try:
        wrote = datetime.strptime(stamp.group(1), "%Y-%m-%d %H:%M")
    except ValueError:
        return "cannot verify the run is dead: no parseable timestamp"
    if datetime.now() - wrote < timedelta(minutes=DEAD_RUN_BEAT_MINUTES):
        return (f"the run's last log entry ({stamp.group(1)}) is fresher than one beat "
                f"({DEAD_RUN_BEAT_MINUTES} min) - a live run can still be writing")
    return None


# --- the [delegate] envelope: a bound on the stamp, not a second authority ----
#
# The Delegate_Policy_Envelope directive: [queue] delegate = true + the actor
# table still answer "who is a delegate" (unchanged); the [delegate] section of
# agentflow.toml answers "what a delegate may do". The envelope is one
# service-layer filter that runs where `delegated` is already computed, before
# the write - same posture as _wip_review_hold and _delegate_done_error.
# queue_block.check_transition's edge table is byte-for-byte unchanged: every
# refusal below is one a delegate gets and a human never sees.
#
# Hard ceilings, enforced by construction (the config parser fails closed):
# `urgent` can never sit in approve_bands; PROTECTED_REPOS cannot be
# config-shrunk; Done exists only through done_if_merged's merged-evidence
# chain; force/merges/pushes are not queue actions.


class _DelegateVerdict(NamedTuple):
    """The envelope seam's answer: `error` is the refusal text (None = the
    write may proceed), `rule` the delegate.* clause that refused (recorded as
    action="refused" in the audit ledger), `tags` the clauses that authorized
    the write - joined into the status-log note as `under delegate.<rule>` so
    the log names the grant that fired, not just who carried the stamp."""
    error: str | None
    rule: str | None = None
    tags: tuple[str, ...] = ()


def _delegate_ledger() -> Path:
    """delegate_actions.jsonl beside runs.jsonl - read per call so a rebound
    DISPATCH_LOG_DIR (tests, or a reconfigured install) takes effect."""
    return config.DISPATCH_LOG_DIR / "delegate_actions.jsonl"


def _record_delegate_action(who: str, info: DirectiveInfo, action: str,
                            rule: str) -> str | None:
    """One ledger line for a delegated write or refusal. Returns the append
    failure's text, never raises - same discipline as costs.record_end."""
    return delegate_audit.record_action(
        _delegate_ledger(), actor=who, action=action,
        row=f"{info.repo}/{info.queue_name}", rule=rule)


def _delegate_edge(current: str | None, new: str) -> str:
    """Which envelope rule set a delegated write answers to: the Queued ->
    Approved edge gets the full chain (bands, repos, self-drafted, review cap,
    rate limit), a Done target gets done_if_merged, the Blocked -> Queued
    requeue keeps _delegate_requeue_check and needs only the section, and every
    other delegated edge needs only the section too."""
    if (current, new) == ("Queued", "Approved"):
        return "approve"
    if new == "Done":
        return "done"
    if (current, new) == ("Blocked", "Queued"):
        return "requeue"
    return "other"


def _self_drafted(state: qb.QueueState | None, who: str) -> bool:
    """Did `who` author this row? Its first status-log entry is the creation
    stamp (none -> Draft/Queued); the entry's actor field, minus a carried
    " (delegated)" suffix, is the author."""
    if state is None or not state.log:
        return False
    parts = str(state.log[0]).split(" · ")
    return len(parts) > 1 and parts[1].removesuffix(" (delegated)") == who


def _tag_masks_requeue_refusal(log: tuple[str, ...], note: str) -> bool:
    """Would joining the `under delegate.<rule>` tag into this requeue note
    mask _delegate_requeue_check's identical-note refusal? That check refuses
    a delegate requeue whose note repeats the last Blocked entry's refusal
    verbatim - the tag would make the strings differ, flipping a refused
    write to allowed. When the equality would fire, the tag is skipped: the
    refusal stands, and a refused write earns no tag anyway."""
    blocked = [entry for entry in log if "→ Blocked" in entry]
    if not blocked:
        return False
    last = blocked[-1]
    blocked_note = last.split(" — ", 1)[1] if " — " in last else last
    if not any(marker in blocked_note for marker in qb._REFUSAL_MARKERS):
        return False
    return " ".join(note.split()) == " ".join(blocked_note.split())


def _approve_envelope(who: str, info: DirectiveInfo, state: qb.QueueState | None,
                      envelope: dict) -> _DelegateVerdict:
    """The Queued -> Approved envelope rules, in order. Every refusal names
    the clause; the tags it returns name the clauses that authorized the
    write."""
    # delegate.protected: the install's own exclusion list on top of the
    # PROTECTED_REPOS floor - the one place a non-service-protected repo stays
    # Robert's even while "all work" is delegated.
    if info.repo in config.PROTECTED_REPOS or info.repo in envelope["exclude_repos"]:
        return _DelegateVerdict(
            f"delegate.protected: {info.repo} is protected or listed in "
            "[delegate] exclude_repos; a delegate cannot approve it",
            rule="delegate.protected")
    # delegate.approve_bands: an absent list means no delegated approvals at
    # all; "urgent" can never be listed (the parser refuses it), so an
    # urgent-band row is unreachable for a delegate by construction.
    bands = envelope["approve_bands"]
    if bands is None:
        return _DelegateVerdict(
            "delegate.approve_bands: [delegate] approve_bands is not set; "
            "a delegate may approve nothing", rule="delegate.approve_bands")
    band_name, _why = priority.band(info)
    if band_name == "urgent":
        return _DelegateVerdict(
            f"delegate.approve_bands: {info.queue_name} is urgent-band; "
            "urgency is Robert's", rule="delegate.approve_bands")
    if band_name not in bands:
        return _DelegateVerdict(
            f"delegate.approve_bands: {info.queue_name} is {band_name}-band; "
            f"[delegate] approve_bands allows {bands}", rule="delegate.approve_bands")
    tags = [f"delegate.band-{band_name}"]
    # delegate.self_drafted: a delegate approving its own draft is the
    # grant reviewing itself - "deny" refuses it, "allow" tags the note.
    if _self_drafted(state, who):
        if envelope["self_drafted"] == "deny":
            return _DelegateVerdict(
                f"delegate.self_drafted: {info.queue_name} was drafted by {who} "
                'and [delegate] self_drafted = "deny"', rule="delegate.self_drafted")
        tags.append("delegate.self-drafted")
    # delegate.review_cap: the Review-pile hold stands for the delegate too,
    # unless this exact "Repo/file.md" is named in cap_exempt_rows - the
    # Robert-set escape valve, one named pile-relief row at a time, never a
    # pattern. force= stays the human override, unchanged.
    if envelope["respect_review_cap"]:
        pile = _wip_review_hold(info)
        if pile:
            if f"{info.repo}/{info.queue_name}" in envelope["cap_exempt_rows"]:
                tags.append("delegate.cap-exempt")
            else:
                return _DelegateVerdict(f"delegate.review_cap: {pile}",
                                        rule="delegate.review_cap")
    # delegate.rate_limit: the 2026-09-23 pile-up bound. The count covers every
    # delegate actor on the install - the limit is on the grant, not the name -
    # and runs before the write, so a refused approval never consumes quota.
    limit = envelope["approvals_per_hour"]
    if limit is not None:
        since = datetime.now() - timedelta(hours=1)
        used = delegate_audit.count_actions(_delegate_ledger(), "approve", since)
        if used >= limit:
            return _DelegateVerdict(
                f"delegate.rate_limit: {used} approvals in the last hour "
                f"(cap {limit})", rule="delegate.rate_limit")
        tags.append("delegate.rate-limit")
    return _DelegateVerdict(None, tags=tuple(tags))


def _delegate_envelope_error(who: str, info: DirectiveInfo,
                             state: qb.QueueState | None, edge: str) -> _DelegateVerdict:
    """The [delegate] envelope's verdict on a delegated write. Called exactly
    where `delegated` is already computed - approve(), mark_done() and
    set_status() - and only when it is true; a call reaching a non-delegate
    edge takes none of this. Absent a [delegate] section, no delegated edge
    fires at all: that is the codification of the conversational grant, not a
    regression."""
    envelope = config.delegate_envelope()
    if envelope is None:
        detail = config.delegate_envelope_problem() \
            or "no [delegate] section in agentflow.toml"
        return _DelegateVerdict(
            f"delegate.envelope: {detail}; the install's delegated power is off",
            rule="delegate.envelope")
    if edge == "approve":
        return _approve_envelope(who, info, state, envelope)
    if edge == "done":
        if not envelope["done_if_merged"]:
            return _DelegateVerdict(
                "delegate.done_if_merged: off - a delegated Done needs "
                "[delegate] done_if_merged = true and then still has to prove "
                "the merge", rule="delegate.done_if_merged")
        return _DelegateVerdict(None, tags=("delegate.done_if_merged",))
    if edge == "requeue":
        return _DelegateVerdict(None, tags=("delegate.requeue",))
    return _DelegateVerdict(None, tags=("delegate.envelope",))


def _cloud_reattach_actor(who: str) -> bool:
    """Actors allowed to reattach a row to a cloud session the ledger proves
    is already live. Bare devin is included deliberately: a dispatched cloud
    run is exactly the actor the false reap strands, and the proof below -
    not the actor name - is the authority for this narrow edge."""
    return who in qb.DISPATCH_ACTORS or who in runner.DEVIN_AGENTS \
        or who in {"dispatcher", "cloud-devin", "dispatched"}


def _open_cloud_session_proof(repo: str, filename: str):
    """The open cloud-devin ledger row for this file through the loop install's
    settings; None when the install or ledger cannot answer, which leaves the
    ordinary Queued -> In progress refusal untouched."""
    try:
        from agentflow_loop.cloud_agents import dispatch_launch
        settings = dispatch_launch._load_settings()
        return dispatch_launch.open_session_for_file(settings, repo, filename)
    except Exception:                                            # noqa: BLE001
        return None


def set_status(repo, filename, status, expected_status, *, assigned_to=None, branch=None,
               note=None, actor=None, delegated=False, trailing_note=""):
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    who = actor or current_actor()
    try: repo_guard.check(info.repo, action="status", actor=who)
    except repo_guard.RepoExcluded as exc: return repo_guard.refusal_dict(exc)
    denied = repoman_grants.refusal(
        who, info.repo, repoman_grants.status_action(status))
    if denied:
        return {"error": denied}
    denied = observer_denied()
    if denied:
        return denied
    # approve() and _dispatch() already refuse a protected repo for any
    # non-robert actor; set_status was the one road that skipped it
    # (2026-09-25: a dispatched Devin run set its own protected repo's row to
    # Review through set_directive_status, which never read PROTECTED_REPOS
    # at all). Same actor set mark_done already gates on: HUMAN_ACTORS.
    if who not in qb.HUMAN_ACTORS and info.repo in config.PROTECTED_REPOS:
        return {"error": _protected_error(info.repo)}
    # Never write a queue block from a checkout whose copy of this file is older
    # than a remote's - the status lines this write is about to append were read
    # from a stale file.
    stale = _stale_directive_error(info)
    if stale:
        return {"error": stale}
    depends_on = None
    # A `Model` row is checked on the way into the queue: an unlisted slug keeps
    # the directive where it is (Draft stays Draft) with the reason returned.
    if status in ("Queued", "Approved"):
        current = store.read_state(info.path)
        bad_model = _model_row_error(current, assigned_to or current.assigned_to)
        if bad_model:
            return {"error": bad_model}
        # The prose `Depends on:` line only gates once it reaches the row - on
        # the Queued edge, and only when the row is empty (a hand-written row
        # is authoritative and is never overwritten).
        if status == "Queued" and not current.depends_on:
            depends_on = _prose_depends_on(info.path) or None
            if depends_on:
                note = (f"{note} " if note else "") + \
                    f"backfilled Depends on from prose: {', '.join(depends_on)}"
    who = actor or current_actor()
    # Same opt-in as approve()/mark_done(): a named delegate carries Robert's
    # stamp only on installs with [queue] delegate = true, read fresh so removing
    # the line revokes it without a restart. Computed from the actor, never taken
    # on trust — a caller-passed flag alone cannot grant it (the actor must still
    # be a delegate, and a dispatched run resolves to plain "devin").
    try:
        delegated = delegated or _is_delegated(who)
    except ValueError as exc:
        return {"error": str(exc)}
    delegate_tags: tuple[str, ...] = ()
    delegate_edge = "other"
    needs_note = False
    tag_masked = False
    if delegated:
        # The [delegate] envelope binds every write that would carry the
        # "(delegated)" suffix - no section, no stamp. The edge decides which
        # rules run; the note earns the `under delegate.<rule>` tag so the log
        # names the clause that authorized the write.
        try:
            env_state = store.read_state(info.path)
        except store.StoreError as exc:
            return {"error": str(exc)}
        delegate_edge = _delegate_edge(env_state.status, status)
        verdict = _delegate_envelope_error(who, info, env_state, delegate_edge)
        if verdict.error:
            _record_delegate_action(who, info, "refused", verdict.rule or "delegate.envelope")
            return {"error": verdict.error}
        delegate_tags = verdict.tags
        # The tag rides on the caller's note - it must never BE the note on an
        # edge that requires one (any -> Blocked, the legacy close, In progress
        # -> Done), or joining it would quietly satisfy check_transition's
        # "needs a reason" rules. Those writes keep their original refusal.
        # The join itself waits until after the supersede gate below: the gate
        # parses the note's `superseded_by:` value, and a `; under delegate.*`
        # tail already appended reads as part of the evidence (PR 504: every
        # delegated Supersede refused on a file literally named
        # "<File>.md; under delegate.envelope").
        needs_note = status == "Blocked" or (status == "Done"
                                             and env_state.status in (None, "In progress"))
        tag_masked = bool(delegate_edge == "requeue" and note
                          and _tag_masks_requeue_refusal(env_state.log, note))
    if delegated and status == "Done":
        # The delegate's In progress -> Done is the bounded dead-merged close
        # (2026-09-28): check_transition only knows the edge is delegate-
        # reachable; the merged gate runs in update_status and the dead-run
        # log read runs here, once, for both mark_done and direct calls.
        try:
            current = store.read_state(info.path)
        except store.StoreError as exc:
            return {"error": str(exc)}
        if (current.status or "") == "In progress":
            bound = _delegate_done_error(current.log)
            if bound:
                return {"error": bound}
    # The evidenced supersede (Supersede_With_Evidence): a non-human actor may
    # carry Blocked/Review -> Superseded only on a `superseded_by:` proof the
    # fetched merge target confirms. The proof that held goes in the note so
    # the status log keeps it; any doubt refuses.
    if status == "Superseded" and who not in qb.HUMAN_ACTORS \
            and (note or "").startswith(supersede.PREFIX):
        err, note = supersede.gate(config.WORKSPACE_ROOT / info.repo, info, note)
        if err:
            return {"error": err}
    # The `under delegate.<rule>` tag joins only now - after the gate's
    # verified-form append, never into the evidence text the gate parses; the
    # tail position is the same one mark_done's trailing_note takes.
    if delegate_tags and (note or not needs_note) and not tag_masked:
        under = f"under {', '.join(delegate_tags)}"
        note = f"{note}; {under}" if note else under
    # mark_done's caller note rides after every service-side rewrite (the
    # superseded_by gate's verified-form append would read it as evidence
    # text and refuse) - it is always the last ` - note: ` on the entry.
    if trailing_note:
        note = f"{note} - note: {trailing_note}" if note \
            else f"note: {trailing_note}"
    base_commit = None
    if status == "In progress" and expected_status == "Approved" \
            and who in qb.SELF_CLAIMING:
        # A self-claiming assignee's claim (claude-cloud works from a GitHub
        # clone: the row was Approved with its branch already pushed, and no
        # dispatch ever ran to record the ruler) is the last write where the
        # Base commit can still be derived - the branch's resolved ref against
        # the merge target, and only when the row carries none.
        try:
            claiming = store.read_state(info.path)
        except (OSError, store.StoreError):
            claiming = None
        if claiming is not None and claiming.assigned_to == who \
                and not claiming.base_commit:
            target = branch or claiming.branch
            if target:
                repo_root = config.WORKSPACE_ROOT / info.repo
                into = claiming.base_branch or store.default_branch(repo_root)
                derived, how = base_backfill.guarded(
                    repo_root, claiming,
                    base_backfill.branch_tip(repo_root, target),
                    base_backfill.target_ref(repo_root, into))
                if derived:
                    base_commit = derived
                    note = f"{note} base commit derived: {how}" if note \
                        else f"base commit derived: {how}"
    cloud_reattach = False
    if status == "In progress" and expected_status == "Queued" \
            and _cloud_reattach_actor(who):
        open_row = _open_cloud_session_proof(info.repo, info.queue_name)
        if open_row is not None:
            if not (note or "").strip():
                return {"error": "cloud reattach needs a note naming the repair"}
            cloud_reattach = True
            session_id = str(open_row.get("provider_session_id") or "")
            if session_id and session_id not in note:
                note = f"{note}; cloud reattach: {session_id}"
    try:
        state = store.update_status(
            info.path, config.WORKSPACE_ROOT / info.repo, status, expected_status, who,
            assigned_to=assigned_to, branch=branch, note=note, delegated=delegated,
            depends_on=depends_on, base_commit=base_commit,
            cloud_reattach=cloud_reattach,
        )
    except store.StoreError as exc:
        # The one refusal a merged branch can never satisfy: update_status asks
        # for commits beyond base and the merge folded the tip into it, so the
        # count is zero by construction. When mark_done's own merged gate can
        # prove the work landed, the edge is accepted with the merge as its
        # evidence; every other refusal stands unchanged.
        retried = None
        if status == "Review" and "no commits" in str(exc):
            retried = _merged_review_write(info, expected_status, who, assigned_to=assigned_to,
                                           branch=branch, note=note, delegated=delegated)
        if retried is None and status == "Review" and expected_status == "Blocked":
            # The Blocked-forever sibling (Already_On_Main directive): the row's
            # work landed on the merge target under other work, so its branch
            # holds nothing beyond Base or was never pushed and every gate above
            # reads that as a refusal. The verdict's landed proof is the retry's
            # evidence; a non-proving verdict leaves the original refusal standing.
            retried = _landed_review_write(info, expected_status, who, assigned_to=assigned_to,
                                           branch=branch, note=note, delegated=delegated)
        if retried is None:
            return {"error": str(exc)}
        if isinstance(retried, dict):
            return retried
        state = retried
    # The delegate audit ledger: one line per write that carried the stamp,
    # recorded only after the write landed. A failed append is surfaced on the
    # result note, never allowed to corrupt the transition itself.
    audit_err = None
    if delegated:
        audit_err = _record_delegate_action(
            who, info,
            {"approve": "approve", "done": "done",
             "requeue": "requeue"}.get(delegate_edge, "status"),
            ", ".join(delegate_tags))
    # Per-directive cost ledger (costs.jsonl, a sibling of runs.jsonl): best-effort, after
    # the write already succeeded, so a bad ledger entry never blocks or corrupts the status
    # transition itself. record_end no-ops (returns None) for every transition that isn't a
    # dispatched run actually ending.
    try:
        from directive_queue_mcp import costs
        run = runner.last_runs().get((info.repo.lower(), info.queue_name.lower()))
        costs.record_end(info.repo, info.queue_name, status, expected_status, who, note,
                         run, datetime.now())
    except Exception:                                                    # noqa: BLE001
        pass
    out = _result(info, state)
    if audit_err:
        out["note"] = f"audit ledger write failed: {audit_err}"
    return out


def set_priority(repo, filename, band, expected_status=None, *, actor=None, note=None):
    """The narrow write that moves only the `| Priority |` row.

    Not a status transition and not a dispatch — the death-class sweep's
    stamp, beside set_status the way the directive specifies. `band` must be
    one of priority.BANDS; `expected_status` carries the same
    optimistic-concurrency guard set_status honours. It never approves,
    never dispatches, never touches Status/Branch/Assignee — and store's
    recheck keeps a stamp on a row whose priority already carries the band a
    no-op (idempotent: no write, no log line). No MCP tool exposes it this
    round; the sweep calls it inside the process.
    """
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    who = actor or current_actor()
    denied = observer_denied()
    if denied:
        return denied
    if who not in qb.HUMAN_ACTORS and info.repo in config.PROTECTED_REPOS:
        return {"error": _protected_error(info.repo)}
    if band not in priority.BANDS:
        return {"error": f"unknown band {band!r}; use one of {priority.BANDS}"}
    stale = _stale_directive_error(info)
    if stale:
        return {"error": stale}
    try:
        state = store.update_priority(
            info.path, config.WORKSPACE_ROOT / info.repo, band, expected_status,
            who, note=note)
    except store.StoreError as exc:
        return {"error": str(exc)}
    return _result(info, state)


def stamp_escalation(repo, filename, *, lane_from, lane_to, reason, model,
                     actor=None, note=None):
    """The narrow write that bumps the `| Model |` row one lane and stamps
    `| Escalated | <from> → <to> (<reason>) |`.

    Not a status transition and not a dispatch - the [dispatch.escalation]
    bump, beside set_priority the way the directive specifies. The lane
    decision is the caller's (agentflow_loop.escalation.next_lane, on the
    review step's graded-miss requeue); `model` is the row value it resolved
    for `lane_to` (None removes the row - the strong lane carries none). The
    stamp is the tick's own verb: parse honors the row only beside a status
    log line in this exact shape written by the escalation actor, so a stamp
    under any other actor would land orphaned - refused here instead.
    The bumped row passes _model_row_error's own check before the write, so
    the stamp can never install a model the queue would refuse; observer,
    protected-repo and stale-checkout guards are set_status's own. The write
    itself is store.splice_write's block-only splice - a field stamp, no edge
    check - and stamping the same bump twice is a no-op, like update_priority.
    """
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    who = actor or current_actor()
    denied = observer_denied()
    if denied:
        return denied
    if who != qb.ESCALATION_ACTOR:
        return {"error": f"the escalation stamp is {qb.ESCALATION_ACTOR}'s own "
                         f"verb; actor {who!r} cannot set it"}
    if who not in qb.HUMAN_ACTORS and info.repo in config.PROTECTED_REPOS:
        return {"error": _protected_error(info.repo)}
    stale = _stale_directive_error(info)
    if stale:
        return {"error": stale}
    try:
        from agentflow_loop import escalation
    except ImportError:
        return {"error": "agentflow_loop.escalation unavailable"}
    try:
        state = store.read_state(info.path)
        stamp = escalation.stamp_text(lane_from, lane_to, reason)
        if state.escalated == stamp and state.model == model:
            return _result(info, state)                      # already stamped
        bad = _model_row_error(dataclasses.replace(state, model=model),
                               state.assigned_to)
        if bad:
            return {"error": f"escalation bump refused: {bad}"}
        entry = escalation.log_line(lane_from, lane_to, reason,
                                    actor=who, now=store.now_stamp())
        if note:
            entry += f" — {' '.join(note.split())}"
        if "<!--" in entry or "-->" in entry:
            return {"error": "escalation note must not contain HTML comment markers"}
        new_state = escalation.escalated_state(state, model=model, stamp=stamp,
                                               log_entry=entry)
        store.splice_write(info.path, config.WORKSPACE_ROOT / info.repo,
                           new_state, who)
    except store.StoreError as exc:
        return {"error": str(exc)}
    return _result(info, store.read_state(info.path))


def _stale_verdict(repo_root: Path, branch: str, base: str):
    """The pre-dispatch staleness verdict for a reused branch, or None when the
    gate cannot run here: agentflow_loop absent means a standalone queue install,
    which has no stale gate — same fail-open posture as the budget and admission
    gates' unreadable sources. [dispatch] max_behind is the same permissive dict
    cheap_model lives in (config.max_behind); no schema change."""
    try:
        from agentflow_loop import stale
    except ImportError:
        return None
    return stale.behind_and_conflicts(repo_root, branch, base,
                                      max_behind=config.max_behind())


def _stale_block(info: DirectiveInfo, repo_root: Path, reason: str) -> dict:
    """The pushed Approved -> Blocked write a stale-branch refusal lands.

    "Blocked" is not in store.PUSH_AT_ONCE - the ordinary queue write waits for
    the next flow-beat push - but this one is a dispatch REFUSAL, not routine
    bookkeeping: left local-only, a peer (or this same install's next
    redispatch) reads its own on-disk copy and disagrees with what every remote
    still shows (2026-09-27, Tower: "the refusal came from my own checkout's
    stale file, not the remotes"). Push it now through the same path a claim or
    a Done write uses, best-effort like every other queue push - a failed push
    here is not a failed dispatch. On success, drop it from the pending list
    commit_status just set: the next flow beat must not redundantly re-push a
    commit every remote already has. Both refusal sites share this: the
    pre-dispatch verdict in _dispatch and a resync merge the harness could not
    finish (worktree.MergeConflictError).
    """
    try:
        store.update_status(
            info.path, repo_root, "Blocked", "Approved", "dispatcher",
            note=reason[:300])
    except store.StoreError as exc:
        return {"error": str(exc), "status": store.read_state(info.path).status}
    if store.push_status(repo_root):
        store.clear_pending(repo_root)
    return {"error": reason, "status": "Blocked"}


#: A scratch dir the cleanup has started deleting is renamed with this suffix and
#: resumed (age or not) by the next pass: removing entries bumps its mtime, so
#: without the marker a half-reaped dir would look fresh for another two days.
REAPING_SUFFIX = ".reaping"

#: Wall-clock share of ONE cleanup call. Each dispatch runs the cleanup inline, and
#: on 2026-12-04 a backlog of 618 leftover pytest basetemps (hundreds of git-repo
#: fixture dirs each) held the tick in one rmtree for 15+ minutes with no heartbeat
#: and no child process - the dispatch row step, and the tick behind it, never
#: finished. A pass now deletes what fits in its share and resumes next dispatch.
CLEANUP_BUDGET_S = 15.0

#: The deadline is read every this many removed entries, so one huge entry (a tree
#: of 100k files) still yields inside the budget.
CLEANUP_CHECK_EVERY = 25

#: A scratch dir that fails this many passes in a row (held open, locked file) goes
#: to the back of the queue and is reported once as unremovable.
CLEANUP_MAX_ATTEMPTS = 5

CLEANUP_STATE_FILE = "dispatch_scratch_cleanup.json"
CLEANUP_LOG_FILE = "dispatch_scratch_cleanup.log"
CLEANUP_LOG_MAX_BYTES = 64 * 1024
CLEANUP_LOG_KEEP_LINES = 200
#: A "budget hit" line is written at most this often: during a long backlog every
#: dispatch defers, and one line per dispatch would only grow the log.
CLEANUP_DEFER_LOG_EVERY_S = 3600.0


def _is_link(path: Path) -> bool:
    """A symlink or an NTFS junction. Anything that cannot be examined counts as
    a link: the cleanup never follows what it cannot prove is a plain directory."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if is_junction is not None:                      # Python 3.12+
            return bool(is_junction())
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
        return bool(attrs & 0x400)                       # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return True


def _unlink_link(path: Path) -> None:
    """Remove the link ITSELF, never its target (a dir symlink or junction goes by
    rmdir/unlink of the link entry; neither touches what it points at)."""
    for remover in (os.unlink, os.rmdir):
        try:
            remover(path)
            return
        except OSError:
            continue


def _unlink_file(path: Path) -> None:
    try:
        os.unlink(path)
    except PermissionError:
        try:                                    # read-only (a .git object): clear and retry
            os.chmod(path, 0o666)
            os.unlink(path)
        except OSError:
            pass
    except OSError:
        pass


def _remove_tree_bounded(root: Path, deadline: float, clock) -> bool:
    """Delete `root` bottom-up without ever descending through a link, reading
    the clock every CLEANUP_CHECK_EVERY entries. True when `root` is gone (or
    nothing more can be removed); False when the deadline stopped it first."""
    stack: list[list] = [[root, None]]
    n = 0
    while stack:
        frame = stack[-1]
        path, entries = frame
        if entries is None:
            try:
                with os.scandir(path) as it:
                    entries = frame[1] = [Path(e.path) for e in it]
            except OSError:
                stack.pop()
                continue
        if entries:
            entry = entries.pop()
            n += 1
            if n % CLEANUP_CHECK_EVERY == 0 and clock() >= deadline:
                return False
            if _is_link(entry):
                _unlink_link(entry)
            elif entry.is_dir():
                stack.append([entry, None])
            else:
                _unlink_file(entry)
        else:
            stack.pop()
            try:
                os.rmdir(path)
            except OSError:
                pass
    return True


def _remove_entry(entry: Path, deadline: float = float("inf"), clock=time.monotonic) -> bool:
    """Best-effort bounded removal of one scratch entry; True when finished."""
    try:
        if _is_link(entry):
            _unlink_link(entry)
            return True
        if entry.is_dir():
            return _remove_tree_bounded(entry, deadline, clock)
        _unlink_file(entry)
    except OSError:
        pass
    return True


def _cleanup_state(root: Path) -> dict:
    try:
        raw = json.loads((root.parent / CLEANUP_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_cleanup_state(root: Path, data: dict) -> None:
    try:
        (root.parent / CLEANUP_STATE_FILE).write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def _append_cleanup_log(root: Path, text: str, *, throttle_s: float = 0.0) -> None:
    """One advisory line beside the scratch root, size-capped (the last
    CLEANUP_LOG_KEEP_LINES lines survive a rotation) and, with `throttle_s`,
    skipped when the log was written that recently. Never raises."""
    path = root.parent / CLEANUP_LOG_FILE
    try:
        if throttle_s and path.exists() and time.time() - path.stat().st_mtime < throttle_s:
            return
        if path.exists() and path.stat().st_size > CLEANUP_LOG_MAX_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            path.write_text("\n".join(lines[-CLEANUP_LOG_KEEP_LINES:]) + "\n", encoding="utf-8")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now().isoformat(timespec='seconds')} {text}\n")
    except OSError:
        pass


def _cleanup_dispatch_scratch(root: Path, max_age_days: float = 2.0,
                              protect: set[Path] = frozenset(),
                              budget_s: float = CLEANUP_BUDGET_S,
                              clock=time.monotonic) -> bool:
    """Best-effort prune of run-scoped dirs under `root` (config.dispatch_basetemp_root(),
    or config.dispatch_scratch_root() for the old pre-2026-09-26 location's leftovers)
    older than max_age_days. Each dispatch adds one and nothing else removes them, so
    left alone they accumulate on the state_dir forever. Called on every dispatch, so it
    must never raise or slow one down over a lock or a permission error on some other
    run's leftover files.

    `protect` (from _live_dispatch_basetemps()) is checked even though age alone would
    normally be enough: a run's basetemp directory only gets a fresh mtime while pytest
    is actively writing into it, so a run that's stalled - alive, but quiet - past
    max_age_days would otherwise have its still-in-use basetemp pulled out from under
    it on the next dispatch.

    Links are never followed: a symlink or junction at the top level is left alone
    and one inside a scratch dir is unlinked, not its target.

    Bounded: it stops at `budget_s` (deadline read every CLEANUP_CHECK_EVERY entries)
    and returns False (the work left is resumed by the next dispatch, `.reaping` dirs
    first); True when nothing was left over. A dir that fails CLEANUP_MAX_ATTEMPTS
    passes in a row goes to the back and is reported once."""
    try:
        if not root.is_dir():
            return True
        deadline = clock() + budget_s
        cutoff = time.time() - max_age_days * 86400
        state = _cleanup_state(root)
        dirty = False

        def fails(name: str) -> int:
            return int((state.get(name) or {}).get("attempts", 0))

        children = list(root.iterdir())
        children.sort(key=lambda c: (
            fails(c.name.removesuffix(REAPING_SUFFIX)) >= CLEANUP_MAX_ATTEMPTS,
            not c.name.endswith(REAPING_SUFFIX)))
        for child in children:
            if clock() >= deadline:
                return False
            base = child.name.removesuffix(REAPING_SUFFIX)
            try:
                if _is_link(child) or not child.is_dir():
                    continue
                if not child.name.endswith(REAPING_SUFFIX):
                    if child.stat().st_mtime >= cutoff:
                        continue
                    if child.resolve() in protect:
                        continue
                    claimed = child.with_name(child.name + REAPING_SUFFIX)
                    if claimed.exists():
                        continue
                    child.rename(claimed)
                    child = claimed
                if not _remove_tree_bounded(child, deadline, clock):
                    return False
                if child.exists():
                    raise OSError("entries remain after removal (locked or in use)")
                if state.pop(base, None) is not None:
                    dirty = True
            except OSError as exc:
                entry = state.setdefault(base, {"attempts": 0})
                entry["attempts"] = int(entry.get("attempts", 0)) + 1
                entry["error"] = str(exc)[:200]
                dirty = True
                if entry["attempts"] >= CLEANUP_MAX_ATTEMPTS and not entry.get("reported"):
                    entry["reported"] = True
                    _append_cleanup_log(
                        root, f"unremovable scratch dir: {base} ({entry['error']})")
        if dirty:
            _save_cleanup_state(root, state)
        return True
    except OSError:
        return True


def _note_cleanup_deferred(root: Path) -> None:
    """The reason line when a cleanup pass ran out of budget (throttled to one an
    hour) - why a dispatch row step spent its share there. Never raises."""
    _append_cleanup_log(
        root, f"cleanup of {root} hit its {CLEANUP_BUDGET_S:.0f}s budget; remaining "
              "leftovers resume on the next dispatch",
        throttle_s=CLEANUP_DEFER_LOG_EVERY_S)


def _live_dispatch_basetemps() -> set[Path]:
    """Every currently-alive dispatched run's own basetemp dir (resolved), read from
    runs.jsonl - so _cleanup_dispatch_scratch never removes a directory a live run is
    still using. Best-effort like the cleanup it feeds: an unreadable runs.jsonl or a
    record with no recorded basetemp is simply skipped, never raised."""
    live: set[Path] = set()
    try:
        records = runner.last_runs()
    except OSError:
        return live
    for record in records.values():
        basetemp = record.get("basetemp")
        if not basetemp:
            continue
        try:
            if runner.record_alive(record):
                live.add(Path(basetemp).resolve())
        except OSError:
            pass
    return live


def _run_basetemp(root: Path, run_slug: str) -> Path:
    """`root / <10-hex sha1 of run_slug>` - a short, stable, "scratch"-free run dir
    under a dispatch's basetemp root, no matter how long run_slug (repo_directive_
    agent_stamp) is. Kept as its own function so it stays testable without a full
    dispatch: a long slug under the old "dispatch_scratch/<slug>/pytest" shape pushed
    the basetemp past Windows MAX_PATH (Decision_Telemetry, Smart_ID_Key,
    2026-09-26)."""
    return root / hashlib.sha1(run_slug.encode("utf-8")).hexdigest()[:10]


# ---- inbox staging (Copy()/Download() needs; safe-inbound-files spec S3) ------
#
# A directive's `## Sandbox needs` may declare inbound files the harness stages
# into <worktree>/.agentflow/inbox/ before the run starts - inbound only, copy
# only: a source is opened read-only and never written, moved or deleted, and
# nothing staged is ever executed here. Every staged item lands in the dispatch
# note as `inbox: <name> <size> sha256 <hash> from <source>` (S6 audit).


class _StagingError(Exception):
    """A declared Copy/Download need could not be staged; the dispatch refuses."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turns every 3xx into an HTTPError instead of following it: each redirect
    hop's host must be re-vetted against download_hosts first (spec S3), which
    only works if urllib does not silently follow it for us."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_INBOX_REDIRECT_LIMIT = 5


def _inbox_response(url: str, download_hosts: list[str], urlopen=None):
    """The final response for a vetted Download() URL, following redirects one
    hop at a time and re-running the same https + allow-listed-host check
    validate() applied to the declaration on each hop: an allowed origin must
    not be able to bounce the fetch to an unvetted host. `urlopen` is the seam
    tests inject (same shape as relay.request's); default follows no redirects
    itself so the loop below sees every hop."""
    open_ = urlopen or urllib.request.build_opener(_NoRedirect).open
    current = url
    for _ in range(_INBOX_REDIRECT_LIMIT + 1):
        try:
            return open_(urllib.request.Request(current), timeout=30)
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location") if exc.headers else None
            if exc.code not in (301, 302, 303, 307, 308) or not location:
                raise
            current = urllib.parse.urljoin(current, location)
            problem = sandbox._download_problem(current, download_hosts)
            if problem:
                raise _StagingError(problem)
    raise _StagingError(f"Download({url}) exceeded {_INBOX_REDIRECT_LIMIT} redirects")


def _gitignore_inbox(workdir: Path) -> None:
    """`.agentflow/inbox/` in the worktree's .gitignore (append when missing,
    create the file when absent) - a run's own `git add .` must never commit a
    staged binary."""
    marker = ".agentflow/inbox/"
    gitignore = workdir / ".gitignore"
    text = gitignore.read_text(encoding="utf-8", errors="replace") \
        if gitignore.exists() else ""
    if any(line.strip().rstrip("/*") == ".agentflow/inbox"
           for line in text.splitlines()):
        return
    sep = "" if not text or text.endswith("\n") else "\n"
    gitignore.write_text(text + sep + marker + "\n", encoding="utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stage_inbox(rules: list[str], workdir: Path, *,
                 names_out: list[str] | None = None, urlopen=None) -> list[str]:
    """Stage a directive's vetted Copy()/Download() needs into
    <workdir>/.agentflow/inbox/<basename> before the run starts (spec S3).

    Copy is shutil.copy2 - the source is opened read-only, never written to or
    deleted. Download streams over https with every redirect hop re-vetted.
    inbox_max_mb is enforced per file: over the cap refuses the file, never
    truncates. Returns one `inbox: <name> <size> sha256 <hash> from <source>`
    note line per staged item (S6) and fills names_out with the staged names
    for the run's prompt; raises _StagingError so the dispatch refuses instead
    of launching a run that would die reading a file never staged.
    """
    wanted = [(rule, sandbox.copy_target(rule), sandbox.download_url(rule))
              for rule in rules]
    wanted = [(rule, copy, url) for rule, copy, url in wanted if copy or url]
    if not wanted:
        return []
    _copy_roots, download_hosts, inbox_max_mb = config.sandbox_settings()
    max_bytes = inbox_max_mb * 1024 * 1024
    inbox = workdir / ".agentflow" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    _gitignore_inbox(workdir)
    lines: list[str] = []
    for rule, copy_path, url in wanted:
        if copy_path is not None:
            source = Path(copy_path)
            try:
                size = source.stat().st_size
            except OSError as exc:
                raise _StagingError(f"{rule} source cannot be read: {exc}")
            if not source.is_file():
                raise _StagingError(f"{rule} source is not a file")
            if size > max_bytes:
                raise _StagingError(
                    f"{rule} is {size} bytes, over inbox_max_mb ({inbox_max_mb} MB)")
            dest = inbox / source.name
            try:
                shutil.copy2(source, dest)
            except OSError as exc:
                raise _StagingError(f"{rule} could not be copied in: {exc}")
            origin = str(source)
        else:
            name = PurePosixPath(urllib.parse.urlsplit(url).path).name
            if not name or name in (".", ".."):
                raise _StagingError(f"{rule} has no filename to stage under")
            dest = inbox / name
            size = 0
            try:
                response = _inbox_response(url, download_hosts, urlopen)
            except _StagingError:
                raise
            except (urllib.error.URLError, OSError) as exc:
                raise _StagingError(f"{rule} download failed: {exc}")
            try:
                with response, open(dest, "wb") as out:
                    while chunk := response.read(1 << 20):
                        size += len(chunk)
                        if size > max_bytes:
                            raise _StagingError(
                                f"{rule} exceeds inbox_max_mb ({inbox_max_mb} MB)")
                        out.write(chunk)
            except _StagingError:
                dest.unlink(missing_ok=True)
                raise
            except (urllib.error.URLError, OSError) as exc:
                dest.unlink(missing_ok=True)
                raise _StagingError(f"{rule} download failed: {exc}")
            origin = url
        lines.append(f"inbox: {dest.name} {size} sha256 {_sha256_file(dest)} from {origin}")
        if names_out is not None:
            names_out.append(dest.name)
    return lines


def _spawn_refused_tool(info: DirectiveInfo, agent: str, workdir: Path,
                        log_path: Path, before_sessions, agent_id) -> str | None:
    """The tool a spawn-dead devin run was refused on, or None.

    Side effect: agentflow_loop.refusals writes one refused_calls.jsonl row per
    refused call the launch's fresh sessions name — Disposable_Run's blind spot
    (2026-10-18) was a refusal-terminal spawn-death no path ever recorded,
    because the RunRecord exists only after the spawn check passes. Devin-only:
    sessions.db is its store, and a non-devin agent's refusal plumbing is
    different. Best-effort — any failure is invisible, never a dispatch error.
    """
    if agent not in runner.DEVIN_AGENTS:
        return None
    try:
        from agentflow_loop import refusals
        return refusals.record_spawn(info.repo, info.queue_name, log_path,
                                     workdir, before_sessions,
                                     agent_id=agent_id)
    except Exception:                                                    # noqa: BLE001
        return None


def _dispatch(info: DirectiveInfo, state: qb.QueueState, *,
              peer_checked: bool = False, force: str | None = None,
              lease_actor: str | None = None, lane_force: str | None = None,
              lane_kind: str | None = None, lane_model: str | None = None) -> dict[str, Any]:
    """
    Ordered so the queue record and the launched process can never
    disagree about whether a dispatch happened, and so a pulse hard-stop
    mid-dispatch can never strand the row In progress with nothing running:
    resolve the CLI -> resolve branch/base -> verify the remote is
    unclaimed -> open a dispatch-pending marker -> claim the row (the
    compare-and-swap "In progress" write against the canonical remote) ->
    create the worktree (code agents only) -> provision -> build the
    command -> launch -> a second write carrying the real pid ->
    record the run.

    A failure before the "In progress" write - including losing the claim
    race to a peer install - leaves the directive Approved (nothing was
    recorded, no worktree exists, nothing was launched). A failure creating
    the worktree or launching after the claim was written moves the
    directive to Blocked (so nobody waits on a run that never started);
    a launch failure also cleans up the worktree/branch it created.
    A kill the code cannot see - the pulse level's hard-stop - is the
    marker's case (dispatch_txn): rollback_if_pending and the stale sweep
    unclaim the row back to Approved, so a bare In progress row can never
    hold a WIP slot with nothing running behind it.
    """
    agent = state.assigned_to
    # `lane_kind` is a router's pick (agentflow_loop.opencode_lane's drain): the
    # row keeps its assignee and launches under the lane's runner instead. A row
    # assigned to Robert is never rerouted.
    if lane_kind is not None:
        if lane_kind not in runner.OPENCODE_AGENTS:
            return {"error": f"unknown dispatch lane {lane_kind!r}", "status": state.status}
        if agent == "robert" or agent in qb.HUMAN_ACTORS:
            return {"error": f"assigned to {agent}: a human row is never rerouted to {lane_kind}",
                    "status": state.status}
        agent = lane_kind
    # A claim/dispatch this process makes must be visible to the very next
    # memoized read in it: the queue write's own commit_status already calls
    # scan_memo.invalidate(), and this drops anything else the launch path
    # touched. Only an optimisation - the memo's stat signature is the check
    # that catches another process's writes.
    scan_memo.invalidate()
    # The read-only gates (repo exclusion, protected, host scope, self-claiming,
    # Depends on, prose deps, budget, wip cap, hot-file overlap, claim checkout)
    # live in dispatch_gates.explain so the queue-pickup report runs the very
    # same checks (Queue_Pickup_Janitor WP1). Held is a refusal, not a failure:
    # the directive keeps its Approved status and dispatches once the gate opens;
    # approve()'s force=<reason> skips prose deps, the wip cap and the overlap.
    explained = dispatch_gates.explain(info, state, force=force, first_only=True,
                                       quiet=False, agent=agent)
    if explained.holds:
        return explained.holds[0].result
    state = explained.state
    repo_root = config.WORKSPACE_ROOT / info.repo
    # A pipeline parent (`| Pipeline | <name> |`) is not built by one run: approval moves it
    # to In progress and the pipelines pulse level (agentflow_loop.pipeline_runner) spawns
    # one child per step. Nothing launches here - no worktree, no process, no run record.
    if state.pipeline:
        try:
            new_state = store.update_status(
                info.path, config.WORKSPACE_ROOT / info.repo, "In progress", "Approved",
                "dispatcher", note=f"pipeline {state.pipeline}: the pipeline runner drives it "
                                   "(one child per step); no run launched")
        except store.StoreError as exc:
            return {"error": str(exc), "status": store.read_state(info.path).status}
        return {"status": new_state.status, "pipeline": state.pipeline}
    # The lane is resolved here, at the launch choke point, so every road to a
    # dispatch - approve, redispatch, the tick - records the same answer. The
    # model comes from the directive's Model row, else config + the live policy
    # file's entitlement (see _launch_model for the precedence).
    if agent in runner.OPENCODE_AGENTS:
        # The router picked the model ([opencode].models / the registry);
        # opencode_agent's own model + registry gates re-check it at launch.
        model, lane = lane_model or "", "opencode"
    else:
        model, lane = _launch_model(info, state, agent)
    lane_note = f"lane={lane}; model={model or 'default'}"
    # For a claude dispatch the lane NAME — not the how — is what runs, swarm
    # status and the reports carry ("claude-laptop · haiku"), and what the
    # admission allowance counts below (§3.1, §3.3).
    claude_lane = None
    if agent in runner.CLAUDE_AGENTS:
        claude_lane = config.claude_lane_for(model) if model else None
        lane = claude_lane or lane
        lane_note = f"lane={lane}" + (" (default)" if claude_lane and lane == config.claude_default_lane() and not state.model else "") \
                    + f"; model={model or 'default'}"
    if agent in runner.FREE_AGENTS:
        # The devin lanes do not describe a free run: the wrapper tries the
        # install's [free] code_models in order at run time.
        lane = "free"
        lane_note = "lane=free"
    if agent in runner.ANTIGRAVITY_AGENTS:
        # Same shape as the free lane: the wrapper resolves [antigravity] model
        # at run time; the devin/claude lanes do not describe an agy run.
        lane = "antigravity"
        lane_note = "lane=antigravity"
    if state.model and not model:
        lane_note += f" (Model {state.model} not honoured: unlisted or wrong agent)"
    # The lane ceiling is enforced at create(); it is checked here too, the
    # launch choke point, because a hand-written `Parent` + `Model` pair never
    # passed through the spawn verb (§3.4).
    if claude_lane and state.parent:
        ceiling = _lane_ceiling_error(info, state, claude_lane)
        if ceiling:
            return {"error": ceiling, "status": state.status}


    # The `## Sandbox needs` declaration is read here — the choke point every
    # launch funnels through — so redispatch and hand-edited queue blocks get it
    # free, and a malformed or ungrantable declaration fails before the "In
    # progress" write: the run never starts rather than dying mid-flight.
    try:
        directive_text = info.path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"error": f"could not read {info.queue_name} for sandbox needs: {exc}",
                "status": store.read_state(info.path).status}
    needs = sandbox.parse_needs(directive_text)
    refused = [f"malformed entry {entry!r}" for entry in needs.malformed]
    refused += sandbox.validate(needs.rules)
    if agent in runner.OPENCODE_AGENTS and not refused:
        # Fail closed at the choke point too, not only in the drain's pick: a
        # need reaching outside the worktree is never an opencode run.
        from agentflow_loop import opencode_lane
        refused += opencode_lane.needs_problems(needs.rules)
    if refused:
        return {"error": "sandbox needs refused: " + "; ".join(refused),
                "status": store.read_state(info.path).status}
    # The permission-mode policy (Dispatch_Permission_Policy): the narrowest
    # mode the declared needs can finish under, derived here at the choke
    # point so every launch path records the same answer.
    from directive_queue_mcp import permission_policy
    mode_decision = permission_policy.permission_mode_for(directive_text)
    lane_note += f"; perm={mode_decision.mode}"
    repo_root = config.WORKSPACE_ROOT / info.repo
    # Gate-death retry gate (Dispatch_Permission_Policy WP3): when the last
    # recorded run for this row died at the non-interactive rejection the
    # death is classified, not retried - the record is stamped gate_rejected
    # and the row Blocks naming the refused tool. A retry is allowed only
    # when the policy answer changed since that dispatch (a different mode,
    # or a `## Sandbox needs` grant set that no longer matches the record).
    if agent in runner.DEVIN_AGENTS:
        prev = runner.last_runs().get((info.repo.lower(), info.queue_name.lower()))
        if prev and not runner.record_alive(prev):
            gate_tool = prev.get("gate_rejected") \
                or runner.gate_rejection(prev.get("log"))
            if gate_tool:
                runner.mark_gate_rejected(prev, gate_tool)
                if not permission_policy.retry_allowed_after_gate(
                        prev, directive_text):
                    note = (f"gate_rejected: {gate_tool} - the last run died at "
                            "the permission gate under the same mode/grants; "
                            "widen `## Sandbox needs` or approve a "
                            "permission_mode change")[:300]
                    try:
                        store.update_status(info.path, repo_root, "Blocked",
                                            state.status, "dispatcher", note=note)
                    except store.StoreError as exc:
                        return {"error": str(exc),
                                "status": store.read_state(info.path).status}
                    if store.push_status(repo_root):
                        store.clear_pending(repo_root)
                    return {"error": note, "status": "Blocked"}
    # The dispatch preflight (2026-09-30): three runs died mid-flight on
    # refusals the directive's own text predicted - commands in untagged
    # Verification fences and cross-repo reads no declared Read() covers.
    # It runs here, after the held gates (a held row keeps Approved) and before
    # any claim, worktree or launch: a finding Blocks the row with what to
    # declare or rewrite, published at once like the stale-branch gate's
    # refusal. Devin and free-lane targets only, like _command_gate_error.
    if agent in runner.DEVIN_AGENTS + runner.FREE_AGENTS:
        try:
            missing = preflight.needs(directive_text, repo=info.repo)
        except Exception:                                    # noqa: BLE001
            missing = []        # a bug in the check itself never blocks a run
        if missing:
            note = ("preflight: needs: " + "; ".join(missing))[:300]
            try:
                store.update_status(info.path, repo_root, "Blocked", "Approved",
                                    "dispatcher", note=note)
            except store.StoreError as exc:
                return {"error": str(exc),
                        "status": store.read_state(info.path).status}
            if store.push_status(repo_root):
                store.clear_pending(repo_root)
            return {"error": note, "status": "Blocked"}
    # The agent type (the directive's `Agent type` / `Persona` rows) is composed at this
    # choke point too: an explicit type that cannot run here - unknown, unresolvable, an
    # unmet need, a command rather than a dispatch - holds with its status kept. No row:
    # the assignee's default type, plus that type's declared persona when it resolves.
    typed = agent_types.compose(agent, state.agent_type, state.persona, _HARNESS_ROOT)
    if typed.hold:
        return {"error": f"held: {typed.hold}", "status": state.status, "held": [typed.hold]}
    if typed.explicit:
        lane_note += f"; type={typed.type}" + (f" as {typed.persona}" if typed.persona else "")
    elif typed.persona:
        lane_note += f"; persona={typed.persona}"   # the type's declared default
    # The capacity gate lives at this choke point too: approve() and
    # redispatch() reach _dispatch without passing the tick's
    # max_concurrent_agents / RAM-floor / budget checks, which is how eight
    # delegated approvals launched eight devin runs in ~2 minutes on
    # 2026-09-23. Held keeps the directive Approved — the next tick dispatches
    # it when a slot frees, same posture as the dependency gate above.
    # Execute-On (Cloud_Execute_On_Dispatch; spec 3.1-3.3) is routed here,
    # beside the admission gate: a cloud-devin row skips the local slot gate
    # (cloud rows hold no max_concurrent_agents slot), is held Approved by the
    # cloud lane's own fail-closed verdict, and launches after the claim
    # checks below through dispatch_launch - the core spawn --where shares.
    if lane_force:                      # `dispatch --force`: skips the lane-limit gate only
        lane_note += f"; lane-limit override: {' '.join(lane_force.split())}"

    def _local_hold(launch_model: str | None = None) -> str | None:
        resolved = model if launch_model is None else launch_model
        return admission.hold(agent, repo=info.repo, claude_lane=claude_lane,
                              policy=state.policy, model=resolved,
                              **({"lane_force": lane_force} if lane_force else {}))
    from agentflow_loop.cloud_agents import dispatch_launch
    # An opencode run is local by construction (its usage gate and worktree
    # gate are this install's); the cloud lane never reroutes it.
    cloud = dispatch_launch.Route() if agent in runner.OPENCODE_AGENTS else \
        dispatch_launch.route(info, state, role=typed.type or state.agent_type or "",
                              local_hold=_local_hold)
    # Refusals return here; a "held" answer instead waits for the remote vote
    # below, so its deferred hold-mark write never lands on a row a peer
    # already claimed (the mark used to be written inside route(), before the
    # _remote_queue_state/_peer_claim_conflict checks).
    if cloud.result is not None and "held" not in cloud.result:
        return cloud.result
    lane_note += cloud.note
    if cloud.prepared is not None or cloud.result is not None:
        held_reason = None
    else:
        held_reason = cloud.local_hold if cloud.consulted else _local_hold()
    # Paid default / free fallback: a devin dispatch held ONLY by the paid-lane
    # budget pause retries once on [dispatch] free_fallback_model when that
    # slug is itself free - quota exhaustion degrades the launch to the free
    # lane instead of holding the row. An explicit `Model` row is the author's
    # answer and keeps the hold. So does the empty-model "strong" lane: it is
    # also where an Escalated bump and an unlisted row land, and _launch_model
    # never quietly downgrades those (docs/LANES.md). A lane the escalation
    # policy chose (a measured floor, or the order's bottom) keeps the hold
    # too: the floor means "this family needs at least this model", and a free
    # run below it is the quiet downgrade the policy exists to prevent. A
    # backlog-policy entry that names a slug (lane "policy") asked for that
    # model the way a Model row does, so it keeps the hold as well; `lane:
    # cheap` asks for the cheap role, not a particular model, and falls back.
    if (held_reason and agent in runner.DEVIN_AGENTS and model
            and lane not in ("explicit", "policy")
            and str(held_reason).startswith("devin budget paused")
            and not _escalation_chose_lane(info, state, agent)):
        fallback = _free_fallback_model(model)
        catalog_error = _model_row_error(dataclasses.replace(state, model=fallback),
                                         agent) if fallback else None
        if catalog_error:
            # The same catalog check _launch_model applies to a Model row: a
            # slug devin would not accept is no fallback, and the paid pause
            # stands with the reason the substitute was skipped.
            held_reason = f"{held_reason} (free fallback {fallback} not used: {catalog_error})"
            fallback = ""
        retry_hold = _local_hold(fallback) if fallback else None
        if fallback and retry_hold is None:
            lane_note = _fallback_lane_note(lane_note, lane, model, fallback)
            model, lane = fallback, "free-fallback"
            held_reason = None
        elif fallback:
            # The free retry is held by another gate: that gate is what the
            # row now waits on, so its reason leads; the paid pause stays in
            # the text. A plain str on purpose - balancing is judged on the
            # row's own (paid) hold, which is not a lane-gate hold.
            held_reason = f"{retry_hold} (free fallback {fallback}; paid {held_reason})"
    # Capacity sharing (docs/superpowers/specs/2026-09-23-capacity-sharing.md):
    # on an install that opted in with [collective] balance = true, an unscoped
    # lane on AgentFlow may be handed to a peer with strictly more headroom -
    # including while this install is itself held, since offloading a saturated
    # install is the point. _balance_context is cheap: unless the lane is
    # unscoped, the repo is AgentFlow, and the opt-in is set, it is None and the
    # dispatch is byte-identical to before. A directive with a recorded branch
    # has local work a plain handoff would strand - it stays here. And a
    # directive whose log already carries a "handoff:" write moved between
    # installs once already: balancing it again would ping-pong the work until
    # the auto-retry edge strands it in Blocked, so it stays where it landed.
    balancing = None if (cloud.prepared is not None or cloud.result is not None
                         or agent in runner.OPENCODE_AGENTS or state.branch or _was_handoff(state)
                         or lane_gate.is_lane_hold(held_reason)) \
        else _balance_context(info, agent)
    if held_reason and balancing is None:
        return {"error": f"held: {held_reason}", "status": state.status,
                "held": [held_reason]}
    # Claim against the remotes, not this checkout: both installs read their own
    # local copy, so only the pushed queue blocks show whether a peer already
    # claimed the directive. Fetch + read every remote's block; every failure is a
    # refusal (offline cannot be distinguished from "peer pushed"), a remote
    # Approved->In progress names its install, and the queue block stays the
    # single claim record — no lease files.
    base = state.base_branch or store.default_branch(repo_root)
    # The declared base is free text that reaches `git fetch <remote> -- <ref>`
    # in worktree_refs: a refspec (`x:refs/heads/y`) or option (`--upload-pack=`)
    # there is a remote write or command run. Reject before anything uses it.
    if not worktree_refs.valid_fetch_ref(repo_root, base):
        return {"error": f"invalid Base branch {base!r}",
                "status": state.status}
    # This install's own Queued/Approved commits may still be sitting local-only:
    # commit_status only pushes at once on an "In progress" transition
    # (store.PUSH_AT_ONCE), so approve()'s own Approved write, one call earlier,
    # is exactly the kind of write the remote check below would otherwise be
    # asked to verify before it was ever published (2026-09-25: Tower "claimed
    # by tower-b", laptop "no queue block on origin/main" - both were this
    # install's own unpushed commit, not a real peer). Best-effort and
    # never-raising, like the commit it flushes.
    store.push_status(repo_root)
    # The vote reads the queue's home branch - this checkout's own, the ref the
    # claim push below targets - not `base` (a stacked row's worktree base) and
    # not origin/HEAD's answer (`main` on a dev-convention repo like ExampleMCP,
    # whose blocks all live on dev: every Approved row refused "cannot verify
    # the remote queue", 2026-10-11).
    remote, reason = _remote_queue_state(
        repo_root, info.path.relative_to(repo_root).as_posix(), store.queue_branch(repo_root))
    if reason is not None:
        return {"error": f"cannot verify the remote queue ({reason}); refusing to claim",
                "status": state.status}
    if remote.status not in ("Queued", "Approved"):
        owner = _claim_owner(remote)
        if owner is not None:
            return {"error": f"claimed by {owner}", "status": remote.status}
        return {"error": f"remote status is {remote.status or 'not queued'}; refusing to claim",
                "status": remote.status}
    # The remote vote only sees what a peer pushed; a claim still uncommitted on
    # the peer shows up only in its live /head view. approve() already asked,
    # before its own write; redispatch and the tick ask here.
    if not peer_checked:
        conflict = _peer_claim_conflict(info)
        if conflict:
            return {"error": conflict, "status": state.status}
    if cloud.result is not None:
        # The remote vote cleared this row, so the cloud hold's mark - carried
        # out of route() instead of written there - lands now. A remotely
        # claimed row returns above with no local mark at all.
        if cloud.hold_mark:
            try:
                store.append_log(info.path, repo_root, cloud.hold_mark,
                                 "dispatcher")
            except store.StoreError:
                pass                  # the returned hold still names the reason
        if cloud.refusal:
            dispatch_launch.note_refusal(cloud.settings, cloud.refusal)
        return cloud.result
    if cloud.prepared is not None:
        cloud_canon = config.canonical_remote_name(repo_root, info.repo)

        def _cloud_claim(branch: str, note: str) -> str | None:
            claimed, refused = _claim_cas(info, repo_root, branch, None, agent,
                                          note=note, canon=cloud_canon)
            if claimed is None and lease_actor is not None:
                claim_retry.release_lease(info.queue_name, lease_actor)
            return refused if claimed is None else None
        return dispatch_launch.dispatch(cloud, info, claim=_cloud_claim)
    # The balance pick happens only after the claim checks - a peer wins nothing
    # until this install has verified the work is unclaimed. A win is recorded as
    # the ordinary Approved -> Blocked "handoff:" write the receiving install's
    # takeover already picks up: no second claim path, and a lost race (the
    # expected-status write fails) is the existing optimistic-concurrency loser.
    if balancing is not None:
        mod, balance_settings = balancing
        try:
            decision = mod.choose(balance_settings, agent)
        except Exception:                                        # noqa: BLE001
            decision = None        # a broken peer read never blocks a dispatch
        peer = (decision or {}).get("peer")
        if peer is not None:
            label = str(peer.get("label") or peer.get("install") or "a peer install")
            local_room = mod.headroom((decision or {}).get("local"))
            note = (f"handoff: continue on {label} - it has {peer.get('headroom')} "
                    f"free slot(s) to this install's "
                    f"{local_room if local_room is not None else 'unknown'}")
            try:
                new_state = store.update_status(
                    info.path, repo_root, "Blocked", "Approved", BALANCE_ACTOR,
                    note=note)
            except store.StoreError as exc:
                return {"error": str(exc),
                        "status": store.read_state(info.path).status}
            return _result(info, new_state, handoff=label,
                           balance={"peer": peer, "peers": decision.get("peers"),
                                    "local": decision.get("local")})
    if held_reason:
        return {"error": f"held: {held_reason}", "status": state.status,
                "held": [held_reason]}
    # The tobor specialist lane: a `## Specialist` section in the directive routes
    # the dispatch to the in-repo roster (packages/agents), which runs one headless
    # model call and commits its note — no CLI process is ever spawned. A tobor
    # directive without the section (or an install lacking the package) takes the
    # legacy `openclaw agent` path below. Imported lazily like devin_cli_mcp: the
    # queue must keep working on an install without it.
    if agent == "tobor":
        try:
            from agentflow_agents import queued as agents_queued
        except ImportError:
            agents_queued = None
        if agents_queued is not None:
            handled = agents_queued.dispatch(info, state)
            if handled is not None:
                return handled
    try:
        cli = runner.resolve_cli(agent)
    except runner.RunnerError as exc:
        return {"error": str(exc), "status": store.read_state(info.path).status}

    branch = workdir = None
    created_worktree = False
    base_note = ""
    copied_note = ""
    branch_note = ""
    provision_note = ""
    provisioned: list[str] | None = None
    base_commit = None
    retry = existed = False
    verdict = None
    setup_seconds = None
    prewarm_result = "cold"
    prewarm_note = ""
    try:
        if agent in runner.CODE_AGENTS:
            # A branch already recorded on the directive is authoritative: if the
            # slug rules have changed since it was cut, recomputing would point the
            # retry at a different branch than the one holding the earlier work.
            # A placeholder ("TBD ...") is non-empty but not a git ref at all -
            # treat it exactly like unset, or `git worktree add -b` fails on it
            # and the row never dispatches (2026-09-25).
            recorded = (state.branch if state.branch
                       and worktree.is_valid_branch_name(repo_root, state.branch) else None)
            if state.branch and recorded is None:
                branch_note = f"; ignored placeholder Branch {state.branch!r}"
            branch = recorded or worktree.branch_name(info.repo, info.queue_name)
            # A branch already recorded on the directive means this has been dispatched
            # before, so this is a retry and the earlier attempt's work is on that
            # branch. `created_worktree` must stay False for a reused one: the error
            # paths below delete what they created, and that would destroy real work.
            retry = bool(recorded)
            # A Base branch naming the very branch this dispatch would create means the
            # base was pre-built on the directive branch itself (the package imports) -
            # the run continues on that branch, and refusing made every tick retry
            # forever (Memory_Package on Tower, 2026-09-25).
            exists = store.branch_exists(repo_root, branch)
            reuse_base = not retry and branch == base and exists
            retry = retry or reuse_base
            # A rolled-back attempt (killed mid-dispatch, marker unclaimed)
            # leaves the same formulaic branch and worktree with no Branch
            # row to name them - the same reuse shape as a recorded retry.
            retry = retry or (branch != base and exists)
            existed = retry and exists
            if existed:
                # The pre-dispatch staleness gate (agentflow_loop.stale): a reused
                # branch whose base merge conflicts on real code is never
                # redispatched - 2026-09-25's Self_Propel_Defaults spent its whole
                # run on a 423-commit-behind branch nothing checked first. Distance
                # alone no longer Blocks (approved branches rotted faster than
                # slots opened, 2026-09-30): the resync in create_worktree merges
                # the base in instead. The same verdict rides into
                # create_worktree, whose resync step uses its merge-tree result
                # instead of computing the check twice.
                verdict = _stale_verdict(repo_root, branch, base)
                if verdict is not None and not verdict.ok:
                    return _stale_block(info, repo_root, verdict.reason)
            if not existed:
                # Only a NEW worktree is rebased on the newest known code; a retry keeps
                # its existing branch exactly as the first attempt left it.
                resolved = worktree.fresh_base(repo_root, base)
                if resolved != base:
                    base_note = f"; base {resolved} (local {base} differs)"
                    base = resolved
                # The commit the worktree is cut from is the ruler mark_done measures
                # "commits of its own" against — record it while we know it.
                sha = store.git(repo_root, "rev-parse", "--verify", base)
                if sha.returncode == 0:
                    base_commit = sha.stdout.strip()
            elif reuse_base:
                # The same ruler, marked at the pre-built tip: without it mark_done
                # cannot tell the run's commits from the import it started on.
                sha = store.git(repo_root, "rev-parse", "--verify", branch)
                if sha.returncode == 0:
                    base_commit = sha.stdout.strip()
            elif not state.base_commit:
                # A retry on an existing branch whose first dispatch predates the
                # Base commit row (or never recorded one) would relaunch with no
                # ruler at all - derive it from the branch's resolved ref against
                # the merge target, the same way the Review edge does. Derivation
                # is never a guess: an unprovable shape simply records nothing.
                derived, how = base_backfill.guarded(
                    repo_root, state,
                    base_backfill.branch_tip(repo_root, branch),
                    base_backfill.target_ref(repo_root, base))
                if derived:
                    base_commit = derived
                    base_note += f"; base commit derived: {how}"
            # The claim precedes the worktree, so the note names the path
            # create_worktree will place the run in - it computes the identical
            # one (worktree.py's <repo>--<branch tail> naming).
            workdir = config.WORKTREES_ROOT / f"{repo_root.name}--{branch.split('/', 1)[-1]}"
        else:
            workdir = repo_root
    except worktree.WorktreeError as exc:
        return {"error": str(exc), "status": store.read_state(info.path).status}

    # Headroom ordering (§3.C): an unscoped row asks which install should claim
    # first - more measured headroom wins, ties break alphabetically, so every
    # install computing on the same rows picks the same first. A reachable peer
    # ahead of us gets this beat; the row stays Approved and the next tick
    # re-evaluates from fresh numbers. This is an optimization, never a gate:
    # unmeasurable capacity or unreachable peers produce no hold, and the CAS
    # below is still the only thing that can grant the claim.
    if agent not in qb.HOST_SCOPED and agent not in qb.SELF_CLAIMING and agent != "robert":
        try:
            from agentflow_loop import balance, peers
            settings = balance.load_settings()
        except Exception:
            settings = None
        if settings is not None:
            try:
                now = datetime.now()
                mine = {"install": config.INSTALL_NAME or "", "capacity": balance.local_capacity(
                    settings, now, balance._all_seams(None))}
                theirs = [{"install": e.get("install"), "capacity": (e.get("doc") or {}).get(
                    "capacity") or {}} for e in peers.cached(settings, now) if e.get("doc")]
                order = claim_order.claim_order([mine, *theirs])
            except Exception:
                order = []                          # unmeasurable: never hold on this alone
            if order and order[0] != (config.INSTALL_NAME or "") and order[0] in {
                    r["install"] for r in theirs}:
                return {"error": f"held: {order[0]} has better headroom for this pool row; "
                                 "ceding one beat", "status": state.status}

    # Declared Copy()/Download() needs are vetted and staged BEFORE the claim
    # (spec S3): a staging failure refuses the dispatch exactly like the
    # sandbox-needs refusal above - the directive stays Approved, nothing
    # launches, and (the claim precedes the worktree) no worktree or branch
    # exists to clean up. The files stage into a scratch directory and move
    # into the worktree's inbox once the claim has been won and the worktree
    # created.
    inbox_lines: list[str] = []
    inbox_names: list[str] = []
    stage_root: Path | None = None
    if agent in runner.CODE_AGENTS:
        if any(sandbox.copy_target(r) or sandbox.download_url(r) for r in needs.rules):
            stage_root = Path(tempfile.mkdtemp(prefix="dq-inbox-"))
            try:
                inbox_lines = _stage_inbox(needs.rules, stage_root, names_out=inbox_names)
            except _StagingError as exc:
                shutil.rmtree(stage_root, ignore_errors=True)
                return {"error": f"inbox staging refused: {exc}",
                        "status": store.read_state(info.path).status}
    elif any(sandbox.copy_target(r) or sandbox.download_url(r) for r in needs.rules):
        # Copy/Download stage into a worktree inbox; a non-code agent has no
        # worktree, so declaring either can never be honoured - refuse rather
        # than launch a run whose declared input was never staged.
        return {"error": f"Copy/Download needs stage into a worktree inbox; "
                         f"{agent} dispatches have no worktree",
                "status": store.read_state(info.path).status}
    inbox_note = "".join(f"; {line}" for line in inbox_lines)

    # THE CLAIM: the Approved -> In progress write is a compare-and-swap whose
    # arbiter is the canonical remote's tip (a plain ff-only push). Before this
    # the write ran after the worktree existed, so two installs both seeing
    # Approved could each dispatch - the 36-second double dispatch of
    # 2026-09-27. A loser stands down here: no worktree, no prompt, no launch.
    canon = config.canonical_remote_name(repo_root, info.repo)

    # Every run gets its own agent id (ids.py): a fresh ULID, this dispatcher as
    # its parent, the directive as its work - the join key agents.jsonl,
    # runs.jsonl, the mailbox and usage rows share instead of guessing. It is
    # minted before the marker and the claim so both name it: the queue log
    # is the only per-dispatch record every install shares, and silver joins
    # this attempt's run records by it (same `child` feeds mail_env,
    # record_extra and agent_types.record below).
    child = agent_types.spawn_env(agent, f"{info.repo}/{info.queue_name}")

    # The pending marker opens before the claim: it is what makes this attempt
    # countable (the wip cap's running_count) and rollback-able (the pulse
    # hard-stop path, the stale-marker sweep) until commit() retires it after
    # record_run. A kill inside the claim -> launch window leaves the row
    # claimed but unrecorded - exactly what the marker exists to unroll
    # (Dispatch_Atomic).
    txn = dispatch_txn.begin(info, repo_root, "dispatcher", branch=branch,
                             workdir=workdir, agent_id=child[ids.ENV_ID])

    def _claim_attempt(note: str | None = None):
        return _claim_cas(
            info, repo_root, branch, base_commit, agent,
            note=note or f"dispatched {agent} on {config.INSTALL_NAME or 'unconfigured'} in "
                 f"{workdir}{base_note}{inbox_note}{branch_note}; {lane_note}"
                 f"; agent_id={child[ids.ENV_ID]}",
            canon=canon)

    def _catch_up() -> bool:
        """Bring the checkout level with the canonical remote after a refused
        push: fetch, then fast-forward only - never --force, never reset
        --hard, never a merge that can create a commit. False when there is no
        canonical remote to catch up to, the ff is refused (the local branch
        carries commits the remote lacks, or an unrelated local edit blocks
        it: force-integrating is the queue push path's job, not this one's), or
        the row stopped reading Approved in between."""
        if canon is None:
            return False
        with store.QueueLock(repo_root):
            store.git(repo_root, "fetch", canon, timeout=worktree.FETCH_TIMEOUT)
            # The refused claim push targeted this checkout's own branch on
            # `canon` - catch up to exactly that ref, not origin/HEAD's answer.
            base = store.queue_branch(repo_root)
            merged = store.git(repo_root, "merge", "--ff-only", f"{canon}/{base}")
            if merged.returncode != 0:
                return False
            return store.read_state(info.path).status == "Approved"

    # A push that lost to the remote moving - with no peer claim on the row -
    # is retried a bounded number of times (catch-up fetch + ff-only, then
    # re-offer the claim commit); every other refusal stands down at once.
    new_state: qb.QueueState | None = None
    claim_err: str | None = None
    try:
        new_state, claim_err = claim_retry.claim_with_retry(
            _claim_attempt, _catch_up,
            log=lambda line: print(f"queue: {line}", file=sys.stderr))
        if new_state is None:
            if stage_root is not None:
                shutil.rmtree(stage_root, ignore_errors=True)
            if claim_err.startswith("claim lost"):
                return {"error": claim_err, "status": "In progress"}
            # A race stand-down and every other non-peer refusal read the
            # row's real status: nobody claimed it, so it is not In progress.
            return {"error": claim_err,
                    "status": store.read_state(info.path).status or state.status}
    finally:
        # The same-install lease was taken before _dispatch ran; a claim that
        # did not land must free it so the row is retried on the next tick
        # rather than waiting out its ttl - on the stand-down return above
        # and on an exception escaping the attempt or the catch-up (a
        # QueueLock timeout) alike. A WON claim does not release: the run
        # owns the row now. The pending marker retires the same way - a claim
        # that never landed has nothing the sweep would need to unroll.
        if new_state is None:
            txn.discard()
            if lease_actor is not None:
                claim_retry.release_lease(info.queue_name, lease_actor)
    txn.stage("claimed")

    # The claim landed on the canonical remote - the row is provably this
    # install's. Only now does the worktree get created; a loser of the CAS
    # never reaches this point, so "lost the claim" is no longer a failure mode
    # created_worktree/worktree.remove_worktree has to unwind.
    if agent in runner.CODE_AGENTS:
        try:
            txn.stage("worktree")
            copied: list[str] = []
            worktree_notes: list[str] = []
            claim_info: dict = {}
            # The create+provision block is timed so runs.jsonl measures the
            # win the prewarm pool exists for (hit vs cold setup_seconds).
            setup_started = time.monotonic()
            workdir = None
            if not existed:
                # A new dispatch may claim a pre-warmed pool slot instead of
                # paying worktree-add + uv-sync on the critical path. Advisory:
                # None (or even a raise) falls back to the cold path exactly as
                # before - and stays inside the `not existed` guard so the
                # created-this-attempt invariant behind created_worktree holds.
                try:
                    workdir = prewarm.claim(repo_root, branch, base,
                                            config.WORKTREES_ROOT,
                                            info_out=claim_info)
                except Exception:                                    # noqa: BLE001
                    claim_info["result"] = "miss"
                    claim_info["reason"] = "claim failed"
            if workdir is None:
                # The disk admission guard's "worktree" check (Disk_Admission_
                # Guard): worktree.py itself sits one line under the 600-line
                # architecture ratchet, so the gate wraps its only cold call
                # site. The raise lands in the WorktreeError path below -
                # Blocked with the guard's reason as the note. Fail-open like
                # every agentflow_loop read in this file.
                try:
                    from agentflow_loop import config as loop_config, disk_guard
                    ok, why = disk_guard.admit(loop_config.load(), "worktree")
                except Exception:                                # noqa: BLE001
                    ok, why = True, ""
                if not ok:
                    raise worktree.WorktreeError(why)
                workdir = worktree.create_worktree(repo_root, branch, base, config.WORKTREES_ROOT,
                                                   reuse=retry, copied_out=copied,
                                                   note_out=worktree_notes,
                                                   stale_verdict=verdict)
                # The janitor reaps only trees the queue provably made (the
                # 2026-12-14 ExampleMCP loss): stamp the owner marker into the
                # admin dir here, at the one dispatch call site, since
                # worktree.py sits at the size ratchet. Best effort.
                from directive_queue_mcp.worktree_owner import mark_owned
                mark_owned(workdir, branch)
            created_worktree = not existed
            if copied:
                # The status note is what a dead-run diagnosis reads, and 'the
                # file was never copied in' is exactly what killed the Studio
                # auto runs - appended as a log line below (the claim note
                # could not know it yet).
                copied_note = f"; copied {', '.join(copied)}"
            if worktree_notes:
                # A reused branch's catch-up result (fast-forwarded to a remote
                # twin, or why it was left alone) belongs in the same note.
                copied_note += "; " + "; ".join(worktree_notes)
            if stage_root is not None:
                # The inbox was staged and vetted before the claim (a refusal
                # there leaves the row Approved with nothing created); the
                # worktree exists now, so the staged files move in.
                shutil.copytree(stage_root / ".agentflow", workdir / ".agentflow",
                                dirs_exist_ok=True)
                _gitignore_inbox(workdir)
            # Pre-provision before the run launches: the dispatcher runs the
            # dependency install itself because the sandboxed run cannot -
            # `git worktree add`/`uv sync`/`npm install` hit a confirmation
            # prompt a headless run cannot answer, and the run dies there
            # silently (2026-09-28, mail #1073/#1074). The claim already stands
            # on the canonical remote, so a failure Blocks from In progress and
            # pushes like the worktree-failure path - never spawns a run that
            # would die on the same call.
            txn.stage("provision")
            try:
                provisioned = runner.provision_worktree(repo_root, workdir)
            except runner.RunnerError as exc:
                if created_worktree:
                    worktree.remove_worktree(repo_root, workdir, branch)
                txn.discard()
                try:
                    store.update_status(
                        info.path, repo_root, "Blocked", "In progress", "dispatcher",
                        note=f"setup failed before spawn: {exc}"[:300])
                except store.StoreError as store_exc:
                    return {"error": str(store_exc),
                            "status": store.read_state(info.path).status}
                # Same push rationale as the stale gate: a dispatch refusal
                # left local-only disagrees with what every remote shows.
                if store.push_status(repo_root):
                    store.clear_pending(repo_root)
                return {"error": str(exc), "status": "Blocked"}
            if provisioned:
                provision_note = f"; provisioned: {'; '.join(provisioned)}"
            setup_seconds = round(time.monotonic() - setup_started)
            if not existed:
                # The prewarm pool's hit/miss (and a stale slot's salvage) is
                # learned only now, after the claim note already landed - it
                # rides the post-launch append_log line below, with the timing
                # in runs.jsonl via record_extra.
                prewarm_result = claim_info.get("result", "miss")
                if prewarm_result in ("hit", "stale"):
                    prewarm_note = "; prewarm: hit" \
                        + (" (stale slot)" if prewarm_result == "stale" else "")
                elif prewarm_result == "miss":
                    prewarm_note = \
                        f"; prewarm: miss ({claim_info.get('reason') or 'no warm slot'})"
        except worktree.MergeConflictError as exc:
            # The resync's merge hit a conflict it could not auto-resolve, but
            # the claim already stands on the canonical remote - _stale_block's
            # expected "Approved" no longer matches, so this Blocks from In
            # progress and pushes like the worktree-failure path. branch_sync
            # already aborted the merge; the worktree sits exactly as it was.
            txn.discard()
            try:
                store.update_status(
                    info.path, repo_root, "Blocked", "In progress", "dispatcher",
                    note=f"worktree failed: {exc}"[:300])
            except store.StoreError:
                pass
            if store.push_status(repo_root):
                store.clear_pending(repo_root)
            return {"error": str(exc), "status": store.read_state(info.path).status}
        except (worktree.WorktreeError, OSError) as exc:
            # The claim already stands on the canonical remote: a worktree
            # (or inbox hand-over) failure now is a dispatch failure, not a
            # lost race - Blocked, and pushed like the launch-failure path
            # below so no install waits on a run that never started.
            if created_worktree:
                worktree.remove_worktree(repo_root, workdir, branch)
            txn.discard()
            try:
                store.update_status(
                    info.path, repo_root, "Blocked", "In progress", "dispatcher",
                    note=f"worktree failed: {exc}")
            except store.StoreError:
                pass
            if store.push_status(repo_root):
                store.clear_pending(repo_root)
            return {"error": str(exc), "status": store.read_state(info.path).status}
        except Exception as exc:
            # Any other setup failure rolls the claim back rather than
            # stranding the row In progress on a phantom - the marker's own
            # verb, so the next tick retries. The exception still reaches the
            # caller like it always did, and the lease frees with the claim.
            txn.rollback(f"setup failed: {exc}")
            claim_retry.release_lease(info.queue_name, lease_actor)
            raise
        finally:
            if stage_root is not None:
                shutil.rmtree(stage_root, ignore_errors=True)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    # The log slug uses the flattened queue name - 'rebuild-Foo' for a
    # subdirectory row - so a twin's dispatch log never lands on its sibling's.
    log_path = config.DISPATCH_LOG_DIR / (
        f"{info.repo}_{Path(info.queue_name.replace('/', '-')).stem}_{agent}_{stamp}.log")
    # The prompt variant keys on the lane the run actually launches under:
    # the claude lane name for a claude dispatch, the model slug for a devin
    # one, and the lane name (free/antigravity) for the wrapper lanes, whose
    # model is only resolved inside the run.
    if agent in runner.FREE_AGENTS + runner.ANTIGRAVITY_AGENTS + runner.OPENCODE_AGENTS:
        variant_lane = lane
    elif agent in runner.CLAUDE_AGENTS:
        variant_lane = claude_lane or lane
    else:
        variant_lane = model or lane
    # A broken prompt-contract variant degrades to the default body rather
    # than killing the dispatch; build_prompt reports the reason through
    # variant_notes so it lands on the queue's own log line below.
    variant_notes: list[str] = []
    prompt_directive = info.path
    if agent in runner.OPENCODE_AGENTS:
        # opencode_agent's denies refuse reads outside the worktree, so the run
        # is pointed at the worktree's copy, and the body rides in the prompt.
        try:
            prompt_directive = workdir / info.path.relative_to(repo_root)
        except ValueError:
            pass
    prompt = typed.preamble + runner.build_prompt(prompt_directive, info.repo, info.queue_name, branch,
                                                  workdir, agent=agent, extra_allow=needs.rules,
                                                  repo_root=repo_root,
                                                  depends_on=tuple(state.depends_on or ()),
                                                  focus_pack=_focus_pack_for(info),
                                                  lessons=_lessons_for(info, directive_text,
                                                                       agent, model),
                                                  lane=variant_lane,
                                                  variant_notes=variant_notes)
    variant_note = "".join(f"; {n}" for n in variant_notes)
    if inbox_names:
        prompt += (" Your declared files are at .agentflow/inbox/<name> for each of: "
                   + ", ".join(inbox_names) + ".")

    # A devin dispatch is adopted by devin_cli_mcp after launch. The session
    # snapshot must precede the process start — on a reused worktree an older
    # run's session is still visible, and late-binding must be able to tell the
    # new session from it. The harness is best-effort: absent or broken means
    # unsupervised, never a failed dispatch.
    before_sessions = None
    supervision_note = None
    if agent in runner.DEVIN_AGENTS:
        try:
            from devin_cli_mcp import registry as devin_registry
            before_sessions = {s.id for s in devin_registry.sessions_for(workdir)}
        except ImportError:
            supervision_note = "running unsupervised: devin_cli_mcp is not installed"
        except Exception as exc:
            supervision_note = f"running unsupervised: session snapshot failed ({exc})"

    pytest_basetemp_for_record = None
    try:
        mcp_config = None
        devin_config = None
        # The mailbox is every run's default channel: hub, token and the run's own name
        # (<assignee>-<install>) ride in its environment - {} when this install has none.
        from directive_queue_mcp import mailbox_client
        mail_env = mailbox_client.run_env(mailbox_client.run_name(agent, config.INSTALL_NAME))
        # `child` was minted before the claim (the queue note names it); the same
        # dict joins the mailbox env every run launches with.
        mail_env = {**mail_env, **child}
        if typed.preamble:
            # Wrapper lanes (`agentflow free-run`, `agentflow antigravity-run`)
            # re-read the directive themselves rather than receiving prompt argv;
            # this is the exact composed prefix the Claude/Devin argv receives.
            mail_env[agent_types.COMPOSED_PREAMBLE_ENV] = typed.preamble
        if provisioned is not None:
            # The dispatcher provisioned this worktree (created it, linked shared
            # deps, ran the install) - the flag is the machine-readable "setup is
            # done" the prompt's ENVIRONMENT_FACTS states in words.
            mail_env[runner.PREPROVISIONED_ENV] = "1"
        if agent in runner.CLAUDE_AGENTS:
            mcp_config = runner.write_mcp_config(log_path.with_suffix(".mcp.json"),
                                                 "claude-dispatched", mail_env)
        elif agent in runner.DEVIN_AGENTS:
            # A devin run's temp writes must live inside the worktree it owns:
            # %TEMP% needs a permission grant the run's config does not have.
            # .devin-scratch/ is gitignored, so the scratch never dirties the diff.
            scratch_tmp = workdir / ".devin-scratch" / "tmp"
            scratch_tmp.mkdir(parents=True, exist_ok=True)
            # pytest's basetemp must NOT inherit that in-worktree scratch dir: AgentFlow's
            # own fixtures build configs whose install.state_dir sits under it, and
            # agentflow_loop.config.load's guard refuses any state_dir inside the checkout
            # - every dispatched full-suite run then dies with ~174 spurious fixture
            # errors (Small_Fixes_3, found live on the Tower 2026-09-26; WIP_Limits
            # reported the inflated count and Headless_Overseers chased it to its death).
            # Put basetemp in a run-scoped dir under the install's own state_dir instead,
            # and grant Devin Write/Read on exactly that one dir - Write stays refused
            # everywhere else outside the worktree. Falls back to the old in-worktree
            # basetemp when no state_dir resolves (unconfigured install, or a test with
            # no AGENTFLOW_CONFIG).
            #
            # The root is short ("pt", not "dispatch_scratch") and the run dir is a
            # 10-hex sha1 of the old descriptive slug, not the slug itself: state_dir is
            # ~70 chars on the laptop, and a descriptive run_slug under "dispatch_scratch"
            # pushed the full basetemp past Windows MAX_PATH once pytest added its own
            # nesting - every dispatched full suite then got ~68 failed/~500 errors, half
            # from "Filename too long" on the git-push fixtures' nested bare repos and
            # half from the literal substring "scratch" in the path tripping
            # test_tobor_prompt_has_neither_new_rule. Both Decision_Telemetry and
            # Smart_ID_Key hit this live; a short, scratch-free basetemp fixes both.
            basetemp_root = config.dispatch_basetemp_root()
            # Copy()/Download() declarations are harness-side staging inputs,
            # already consumed into .agentflow/inbox/ above - they are not
            # Devin permission rules, so they never enter the run's allow list.
            extra_grants = [r for r in needs.rules
                            if not (sandbox.copy_target(r) or sandbox.download_url(r))]
            if basetemp_root is not None:
                live_basetemps = _live_dispatch_basetemps()
                if not _cleanup_dispatch_scratch(basetemp_root, protect=live_basetemps):
                    _note_cleanup_deferred(basetemp_root)
                old_scratch_root = config.dispatch_scratch_root()
                if old_scratch_root is not None:
                    # prune pre-fix leftovers too
                    if not _cleanup_dispatch_scratch(old_scratch_root, protect=live_basetemps):
                        _note_cleanup_deferred(old_scratch_root)
                run_slug = f"{info.repo}_{Path(info.queue_name.replace('/', '-')).stem}_{agent}_{stamp}"
                pytest_basetemp = _run_basetemp(basetemp_root, run_slug)
            else:
                pytest_basetemp = workdir / ".devin-scratch" / "pytest"
            # pytest only creates basetemp lazily, the first time a fixture asks for
            # tmp_path/tmp_path_factory - a fixture that mkdir()s a sibling of its own
            # tmp_path without parents=True dies with FileNotFoundError if basetemp's
            # parent doesn't exist yet (Pulse_Never_Blocks, live, 2026-09-26: all 1734
            # loop tests errored this way, then the run died on a refused env-inspection
            # command it tried instead). Create it up front so it's always there.
            pytest_basetemp.mkdir(parents=True, exist_ok=True)
            pytest_basetemp_for_record = pytest_basetemp
            # Forward slashes on every emitted form of this path, not just the
            # PYTEST_ADDOPTS value below: a Windows backslash path that leaks unquoted
            # into a POSIX shell has its backslashes eaten outright (live evidence: a
            # stray ".devin-scratch" + "pytest" directory with every backslash in its
            # full path stripped, found in AgentFlow--agentflow-auto-untested-module-
            # packages-loo-933408). as_posix() everywhere sidesteps that.
            pytest_basetemp_posix = pytest_basetemp.as_posix()
            if basetemp_root is not None:
                extra_grants += [f"Write({pytest_basetemp_posix})", f"Read({pytest_basetemp_posix})"]
            devin_config = runner.write_devin_config(log_path.with_suffix(".devin.json"), workdir,
                                                     extra_allow=extra_grants, branch=branch,
                                                     repo_root=repo_root, repo=info.repo,
                                                     extra_env=mail_env)
            devin_env = {"TMP": str(scratch_tmp), "TEMP": str(scratch_tmp),
                        "TMPDIR": str(scratch_tmp),
                        "PYTEST_ADDOPTS": f"--basetemp={pytest_basetemp_posix}"}
            # The run's self-check parallelizes through the same env seam: one
            # `-n`, computed at dispatch with worker_count's own rule, appended
            # to the string the basetemp pin already writes. A resolved 1 keeps
            # it byte-for-byte (no xdist controller for nothing); truthy
            # AGENTFLOW_SUITE_SERIAL in the dispatcher's env is the kill switch.
            # ...and only when the target repo's own environment has pytest-xdist:
            # otherwise pytest (and the repo's pre-push hook) exits 4 on `-n`.
            suite_workers = _dispatch_suite_workers()
            if suite_workers > 1 and xdist_probe.repo_has_xdist(workdir, repo_root):
                devin_env["PYTEST_ADDOPTS"] += f" -n {suite_workers}"
            # [verify] test_timeout_s rides the same env seam (Agent_Resource_
            # Tracking item 8): a run's own pytest gets --timeout so one hung
            # test fails instead of holding a worker. Same probe rule as -n:
            # only into a repo whose own env carries pytest-timeout.
            test_timeout = _dispatch_test_timeout()
            if test_timeout > 0 and xdist_probe.repo_has_timeout(workdir, repo_root):
                devin_env["PYTEST_ADDOPTS"] += f" --timeout={test_timeout}"
                if os.name == "nt":
                    devin_env["PYTEST_ADDOPTS"] += " --timeout-method=thread"
            # Pass the loop's CPU state file to devin's watcher so it can detect starved runs
            # under high load and not false-positive stall detection
            cpu_state = config.loop_state_file()
            if cpu_state is not None:
                devin_env["DH_CPU_STATE_FILE"] = str(cpu_state)
            mail_env = {**mail_env, **devin_env}
        prompt_file = None
        if agent in runner.OPENCODE_AGENTS:
            # The prompt travels as a file beside the dispatch log, never argv.
            prompt_file = log_path.with_suffix(".prompt.md")
            prompt_file.parent.mkdir(parents=True, exist_ok=True)
            prompt_file.write_text(prompt + "\n\n--- directive ---\n\n" + directive_text,
                                   encoding="utf-8")
        command = runner.build_command(agent, cli, prompt, mcp_config, devin_config, model=model,
                                       repo=info.repo, filename=info.queue_name,
                                       permission_mode=mode_decision.mode,
                                       prompt_file=prompt_file, workdir=workdir)
        # A slow provision can outlive the marker's freshness window; a sweep
        # that rolled this attempt back already wrote the row to Approved, so
        # launching now would run on an unclaimed row. The row itself is also
        # re-read: a marker can survive while the row moved under it. Either
        # way the answer is the setup-failure cleanup, never a launch.
        try:
            row_status = store.read_state(info.path).status
        except Exception:                                            # noqa: BLE001
            row_status = None                    # unprovable rows abort like revoked ones
        if txn.revoked() or row_status != "In progress":
            if created_worktree:
                worktree.remove_worktree(repo_root, workdir, branch)
            txn.discard()
            if lease_actor is not None:
                claim_retry.release_lease(info.queue_name, lease_actor)
            return {"error": "dispatch revoked: rolled back during setup",
                    "status": row_status}
        txn.stage("launch")
        process = runner.launch(command, workdir, log_path, extra_env=mail_env)
        # The marker now carries the live pid and its creation time - enough
        # for the sweep to tell "dead attempt, roll the claim back" from "run
        # alive but never recorded, keep it counted" without a bare pid test.
        txn.stage("launch", revive=True, pid=int(process.pid),
                  proc_started=runner._proc_started(int(process.pid)))
        # Belt-and-braces: a rollback that landed between the revoked() check
        # and the launch left the row Approved under a live run. Re-assert the
        # claim through the same CAS the claim used, before the launched-pid
        # line appends; a re-claim that loses - a peer took the row - means
        # this run dies rather than live on under a foreign claim.
        try:
            launched_status = store.read_state(info.path).status
        except Exception:                                            # noqa: BLE001
            launched_status = None
        if launched_status == "Approved":
            reclaimed, reclaim_err = claim_retry.claim_with_retry(
                lambda: _claim_attempt(
                    note=f"dispatched {agent} on {config.INSTALL_NAME or 'unconfigured'} in "
                         f"{workdir}; dispatch re-claimed after rollback; launched "
                         f"pid={int(process.pid)}; agent_id={child[ids.ENV_ID]}"),
                _catch_up,
                log=lambda line: print(f"queue: {line}", file=sys.stderr))
            if reclaimed is None:
                try:
                    process.terminate()
                except Exception:                                    # noqa: BLE001
                    pass
                if created_worktree:
                    worktree.remove_worktree(repo_root, workdir, branch)
                txn.discard()
                try:
                    store.update_status(
                        info.path, repo_root, "Blocked", "Approved", "dispatcher",
                        note=(f"launch re-claim failed ({reclaim_err}); terminated "
                              f"pid {int(process.pid)}")[:300])
                except store.StoreError:
                    pass                        # a peer's row is never stomped
                if lease_actor is not None:
                    claim_retry.release_lease(info.queue_name, lease_actor)
                return {"error": f"launch re-claim failed: {reclaim_err}",
                        "status": store.read_state(info.path).status}
            new_state = reclaimed
    except (runner.RunnerError, OSError) as exc:
        txn.discard()
        try:
            store.update_status(
                info.path, repo_root, "Blocked", "In progress", "dispatcher",
                note=f"launch failed: {exc}",
            )
        except store.StoreError:
            pass  # someone else already moved it; still report the failure below
        if created_worktree:
            worktree.remove_worktree(repo_root, workdir, branch)
        return {"error": f"launch failed: {exc}", "status": store.read_state(info.path).status}

    # The claim landed before the pid existed, so the run's pid rides this
    # second write beside the worktree facts the claim note could not know
    # (Dispatch_Atomic: the post-launch pid update is a second write).
    try:
        store.append_log(info.path, repo_root,
                         f"launched pid={process.pid}; worktree {workdir}"
                         f"{copied_note}{provision_note}{prewarm_note}"
                         f"{variant_note}"
                         f"; permission-mode={mode_decision.mode}"
                         f" ({mode_decision.why})",
                         "dispatcher")
    except store.StoreError:
        pass

    try:
        record_extra = {"agent_id": child[ids.ENV_ID], "parent_id": child[ids.ENV_PARENT],
                        "type": typed.type or "", "lane": claude_lane or lane,
                        "model": model or "",
                        "permission_mode": mode_decision.mode,
                        "permission_why": mode_decision.why,
                        "permission_grants": list(mode_decision.grants)}
        if setup_seconds is not None:
            # The prewarm pool's scoreboard: setup_seconds beside the outcome
            # (hit/stale/miss/cold) is how the win is measured, not assumed.
            record_extra["setup_seconds"] = setup_seconds
            record_extra["prewarm"] = prewarm_result
        if pytest_basetemp_for_record is not None:
            # So a later dispatch's _cleanup_dispatch_scratch can tell this run's
            # basetemp is still in use and never prune it out from under it, however
            # stale its mtime looks - see _live_dispatch_basetemps().
            record_extra["basetemp"] = pytest_basetemp_for_record.as_posix()
        runner.record_run(info.repo, info.queue_name, agent, process.pid, log_path,
                          extra=record_extra)
        # The run is recorded and the claim landed: the attempt is no longer
        # pending, so the marker retires. If record_run itself failed the
        # marker stays - it keeps the live-but-unrecorded run countable and
        # out of the phantom report until the sweep ages it out.
        txn.stage("recorded")
        txn.commit()
    except OSError:
        pass  # best-effort: a run still launched even if we couldn't log it
    # agents.jsonl beside dispatch_logs: <state_dir> on an install (dispatch_logs is its
    # child), the test's tmp dir under a test - never a live install's from a test run.
    agent_types.record(config.DISPATCH_LOG_DIR.parent, child, kind=typed.type or agent,
                       model=model or "", install=config.INSTALL_NAME or "")

    # A spawned-but-dead run is indistinguishable from a live one without this check:
    # a CLI that exits instantly (bad flag, missing config) used to leave the directive
    # In progress forever. Give it a few seconds, then Blocked with the log tail as the
    # reason. The worktree and branch stay — a retry reuses both (see create_worktree).
    time.sleep(runner.SPAWN_CHECK_SECONDS)
    if process.poll() is not None:
        note = f"dispatch died at spawn: {runner.log_tail(log_path) or 'no output'}"
        # a provider limit is a fact about the lane, not only this row; never raises
        lane_deaths.observe(log_path, agent=agent, model=model or "",
                            repo=info.repo, file=info.queue_name)
        # A refusal can kill the run inside this window too (Disposable_Run,
        # 2026-10-18): record the refused call while its session is still
        # fresh, and name the tool — never the args — on the death note.
        refused = _spawn_refused_tool(info, agent, workdir, log_path,
                                      before_sessions, child[ids.ENV_ID])
        if refused:
            note += f"; refused {refused}"
        try:
            store.update_status(
                info.path, repo_root, "Blocked", "In progress", "dispatcher",
                note=note,
            )
        except store.StoreError:
            pass  # someone else already moved it; still report the failure below
        return {"error": note, "status": store.read_state(info.path).status,
                "pid": process.pid, "log_path": str(log_path)}

    # The spawn check passed, so the pid is provably live: the exit watcher can
    # hold it open from BEFORE any death - the one moment an exit code is still
    # readable. <log>.exit.json is the run's exit story (code, time, peak RSS,
    # free RAM); the watcher waits, writes one file and exits - never raises.
    try:
        exitwatch.spawn(process.pid, log_path)
    except Exception:                                                    # noqa: BLE001
        pass                                    # the watcher is evidence, never a gate

    # The resource watcher rides beside it (Agent_Resource_Tracking item 2a):
    # a detached sampler holding the run's tree, writing one line to
    # <state_dir>/resource-runs.jsonl at death. Same posture: evidence only.
    try:
        from agentflow_loop import resource_sampler
        interval = None
        install = resource_sampler.install_sampling()
        if install is not None:
            interval = install[1]
        resource_sampler.spawn(
            int(process.pid), agent_kind=resource_sampler.agent_kind(agent),
            repo=info.repo, file=info.queue_name,
            state_dir=config.DISPATCH_LOG_DIR.parent, log_path=log_path,
            interval_s=interval)
    except Exception:                                                    # noqa: BLE001
        pass

    # The spawn check passed, so the run is live: hand it to the supervisor.
    # Anything going wrong here notes the result and nothing more — a run that
    # already launched is never rolled back for a supervision failure.
    if agent in runner.DEVIN_AGENTS and before_sessions is not None:
        try:
            from devin_cli_mcp import dispatch as devin_dispatch
            record = devin_dispatch.supervise_launched(
                info.repo, info.path, workdir, branch, process.pid, log_path,
                before_sessions=before_sessions, model=model, devin_config=devin_config,
                agent_id=child[ids.ENV_ID],
            )
            if record.note:
                supervision_note = record.note
        except Exception as exc:
            supervision_note = f"running unsupervised: supervision failed ({exc})"

    result = _result(info, new_state, pid=process.pid, workdir=str(workdir), log_path=str(log_path))
    # What approve granted on top of the global rules, so the approval is
    # informed. Only a devin run consumes them — the claude-side allowlist is a
    # separate seam (CLAUDE_ALLOWED_TOOLS) this mechanism does not feed.
    result["sandbox_grants"] = list(needs.rules) if agent in runner.DEVIN_AGENTS else []
    if supervision_note:
        result["note"] = supervision_note
    return result


def approve(repo, filename, *, assigned_to=None, base_branch=None, via_chat=False, actor=None,
            note=None, force=None, lint_override=None, lane_kind=None, lane_model=None):
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    try: repo_guard.check(info.repo, action="approve", actor=actor or current_actor())
    except repo_guard.RepoExcluded as exc: return repo_guard.refusal_dict(exc)
    # Approve is idempotent: a second call on anything already past Queued is a
    # state report, never a second dispatch (2026-09-21: two approvers raced and
    # each launched a run). The status read is the live queue block — the same
    # read path the transition below uses — so a concurrent approval is seen.
    state = store.read_state(info.path)
    if state.status != "Queued":
        return _result(info, state, note=f"already {state.status or 'not queued'}; no dispatch")
    who = actor or current_actor()
    denied = repoman_grants.refusal(who, info.repo, "approve")
    if denied:
        return {"error": denied}
    if who == "tobor" and via_chat:
        who = "tobor-chat"
    # A named delegate (DELEGATE_ACTORS) carries Robert's stamp only on installs that
    # opted in via [queue] delegate = true. The flag is read fresh on every call, so
    # deleting that one config line revokes the grant without a restart. mark_done
    # takes the same opt-in on its own path below.
    try:
        delegated = _is_delegated(who)
    except ValueError as exc:
        return {"error": str(exc)}
    envelope_tags: tuple[str, ...] = ()
    if delegated:
        # The [delegate] envelope binds the stamp before any other gate runs:
        # it only ever adds refusals, and its rule 5 adjudicates the Review
        # pile for a delegate so the generic pile check below skips it.
        verdict = _delegate_envelope_error(who, info, state, "approve")
        if verdict.error:
            _record_delegate_action(who, info, "refused", verdict.rule or "delegate.envelope")
            return {"error": verdict.error}
        envelope_tags = verdict.tags
    target = assigned_to or info.assigned_to
    if target not in qb.ASSIGNEES:
        return {"error": f"assign it first: assigned_to must be one of {qb.ASSIGNEES}"}
    if target != "robert" and info.repo in config.PROTECTED_REPOS:
        return {"error": _protected_error(info.repo)}
    # Host-scoped assignees approve on ANY install now: a mismatch defers the
    # launch to the install the assignee names — the write still lands Queued ->
    # Approved, the log carries "dispatch deferred to <install>", and the target
    # install's tick dispatches the row once the queue block syncs to it. The
    # launch-side guard in _dispatch is unchanged: a synced Approved row still
    # refuses to run on the wrong install, and redispatch stays refused. An
    # unconfigured INSTALL_NAME ("") never matches, so it defers too — approval
    # works, dispatch remains refused. (2026-09-21 near-miss that built the
    # original refusal: the Tower nearly approved a laptop-only directive because
    # nothing checked which install read it.)
    deferred_install = qb.HOST_SCOPED.get(target or "")
    if deferred_install is not None and deferred_install == config.INSTALL_NAME:
        deferred_install = None
    bad_model = _model_row_error(state, target)
    if bad_model:
        return {"error": bad_model}
    command_refused = _command_gate_error(info, target)
    if command_refused:
        return {"error": command_refused}
    aider_refused = _aider_eligibility_error(info, target)
    if aider_refused:
        return {"error": aider_refused}
    # The per-repo Review-pile cap (agentflow_loop.wip): the Queued -> Approved
    # edge refuses while the pile is over its cap - the directive stays Queued,
    # nothing is written. force=<reason> is the only override; the reason lands
    # verbatim in the approval's log note below. A delegated call already had
    # the cap adjudicated by the envelope (respect_review_cap, cap_exempt_rows)
    # and is never double-gated here.
    if not force and not delegated:
        pile = _wip_review_hold(info)
        if pile:
            return {"error": pile}
    # The directive's own text is gated too, still before the write: a lint
    # error (a Status value the parser cannot place, no Verification section, a
    # secrets-looking string) refuses the approval unless the caller passes
    # lint_override=<reason> — and then the reason goes verbatim into the
    # status-log note, next to any held note.
    lint_failed = _lint_error(info, state)
    if lint_failed and not lint_override:
        return {"error": lint_failed}
    override_note = f"lint override: {lint_override}" if lint_failed and lint_override else None
    # Evaluate the gate BEFORE the status write: a held approval logs
    # "approved; held for: <deps>" and never reaches _dispatch, so the tick can
    # pick it up later while the record shows exactly why it did not run.
    held = gates.unmet(info.repo, store.read_state(info.path), config.WORKSPACE_ROOT,
                     gates.default_seams(), file=info.queue_name)
    held += budget_gate.hold(config.WORKSPACE_ROOT / info.repo, info.queue_name, target)
    held_note = f"approved; held for: {'; '.join(held)}" if held else None
    force_note = f"force: {force}" if force else None
    defer_note = f"dispatch deferred to {deferred_install}" if deferred_install else None
    # Which envelope clause carried the stamp - `under delegate.band-normal`,
    # `delegate.cap-exempt`, `delegate.self-drafted` - lands in the log note so
    # the audit trail says which rule authorized the approval.
    delegate_note = f"under {', '.join(envelope_tags)}" if envelope_tags else None
    note = "; ".join(part for part in (note, held_note, override_note, force_note,
                                      defer_note, delegate_note) if part)
    # Same stale-file guard as set_status: approving from a checkout whose copy
    # of the directive is older than a remote's writes over a newer queue block.
    stale = _stale_directive_error(info)
    if stale:
        return {"error": stale}
    # Then the live peer check, still before the write: once this approve writes
    # its own log line, every earlier peer event looks older than the block.
    # Only a dispatching approve can double-claim, so a held, self-claimed or
    # deferred target skips it.
    dispatching = (target != "robert" and target not in qb.SELF_CLAIMING
                   and not held and deferred_install is None)
    if dispatching:
        conflict = _peer_claim_conflict(info)
        if conflict:
            return {"error": conflict}
    # The same-install lease, still before the write: a sibling process on this
    # machine holding this directive's claim refuses the approval (fail-open on
    # an unreachable endpoint - the claim is advisory, not a new gate).
    conflict = _local_claim_error(info, who)
    if conflict:
        return {"error": conflict}
    try:
        state = store.update_status(
            info.path, config.WORKSPACE_ROOT / info.repo, "Approved", "Queued", who,
            assigned_to=target, base_branch=base_branch, delegated=delegated,
            note=note,
        )
    except store.StoreError as exc:
        # A concurrent approval can win between the guard above and this write;
        # losing that race is the same outcome as finding the directive already
        # past Queued — report the live state rather than erroring. A refusal
        # that left the directive Queued ("Robert's call", bad assignee) still
        # returns the error.
        state = store.read_state(info.path)
        if state.status != "Queued":
            return _result(info, state, note=f"already {state.status or 'not queued'}; no dispatch")
        return {"error": str(exc)}
    # The delegated approval is now a committed record: the ledger counts it
    # toward approvals_per_hour (the count runs before the write, the record
    # lands after it), and a failed append is surfaced on the result note.
    audit_err = None
    if delegated:
        audit_err = _record_delegate_action(who, info, "approve",
                                            ", ".join(envelope_tags))
    if target == "robert":
        extra = {"held": held} if held else {}
        out = _result(info, state, note="Approved for Robert; nothing dispatched", **extra)
    elif target in qb.SELF_CLAIMING:
        extra = {"held": held} if held else {}
        out = _result(info, state, note=f"Approved for {target}; nothing dispatched - "
                                        f"{target} claims its own work", **extra)
    # A host-scoped assignee approved on the wrong install: the Approved write
    # landed above and the launch is the target install's, not ours — its tick
    # dispatches the row after the queue block syncs across.
    elif deferred_install is not None:
        extra = {"held": held} if held else {}
        out = _result(info, state, dispatch="deferred",
                      dispatch_on=deferred_install, **extra)
    elif held:
        out = _result(info, state, held=held)
    else:
        out = _dispatch(info, state, peer_checked=True, force=force,
                         lease_actor=who, lane_kind=lane_kind, lane_model=lane_model)
    if audit_err:
        out["note"] = "; ".join(
            part for part in (out.get("note"), f"audit ledger write failed: {audit_err}")
            if part)
    return out


def nudge(repo, filename, prompt, *, actor=None):
    """`agentflow nudge <directive> "<prompt>"` — resume a dead Devin run's session.

    The resume-only half of the steering directive: the run's `devin` session is
    continued with `devin --resume <id> -p <prompt>` in its worktree under the
    same per-run sandbox config, logged as a new dispatch-log entry. Live runs
    refuse — steering a running agent is Phase-2 ACP, not this. The queue status
    log records who interfered and why (`nudged: <prompt>`) via store.append_log.
    """
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    # A nudge launches a devin process in the repo's worktree — the same launch
    # surface approve()/_dispatch() refuse on a protected repo.
    if info.repo in config.PROTECTED_REPOS:
        return {"error": _protected_error(info.repo)}
    who = actor or current_actor()
    record = runner.last_runs().get((repo.lower(), info.queue_name.lower()))
    if record is None:
        return {"error": f"no recorded run for {repo}/{info.queue_name}; nothing to nudge"}
    if record.get("agent") not in runner.DEVIN_AGENTS:
        return {"error": f"run's agent is {record.get('agent')!r}; resume-nudge is Devin-only"}
    state = store.read_state(info.path)
    branch = state.branch or ""
    repo_root = config.WORKSPACE_ROOT / info.repo
    workdir = config.WORKTREES_ROOT / f"{repo_root.name}--{branch.split('/', 1)[-1]}"
    if not branch or not workdir.is_dir():
        return {"error": f"no worktree for branch {branch or '—'} at {workdir}; "
                         "nothing to resume in"}
    try:
        cli = runner.resolve_cli(record["agent"])
    except runner.RunnerError as exc:
        return {"error": str(exc)}
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = config.DISPATCH_LOG_DIR / (
        f"{info.repo}_{Path(info.queue_name.replace('/', '-')).stem}_{record['agent']}_nudge_{stamp}.log")
    try:
        result = runner.nudge_record(record, workdir, cli, prompt, log_path)
    except OSError as exc:
        return {"error": f"nudge launch failed: {exc}"}
    if "error" in result:
        return result
    try:
        runner.record_run(info.repo, info.queue_name, record["agent"], result["pid"],
                          Path(result["log_path"]),
                          extra={"nudge_of_pid": record.get("pid"),
                                 "session": result["session"]})
    except OSError:
        pass  # best-effort, same as the original dispatch's record
    # A nudge relaunches devin.exe under a new pid, so it needs its own exit
    # watcher keyed to the nudge log - same rule as a dispatch's live pid.
    try:
        exitwatch.spawn(result["pid"], Path(result["log_path"]))
    except Exception:                                                    # noqa: BLE001
        pass                                    # the watcher is evidence, never a gate
    try:
        store.append_log(info.path, repo_root,
                         f"nudged: {' '.join(prompt.split())[:80]}", who)
    except store.StoreError as exc:
        return {"error": f"nudge launched (pid {result['pid']}) but the status "
                         f"note failed: {exc}", **result}
    try:
        if who in qb.HUMAN_ACTORS and \
                " ".join(str(prompt).lower().split()) == "/model default":
            from agentflow_loop import human_signal
            human_signal.record(config._state_dir(), "model_reset",
                                repo=info.repo, file=info.queue_name,
                                actor=who, detail="default")
    except Exception:                                                    # noqa: BLE001
        pass                                    # the nudge landed; the row never gates it
    return {"status": "nudged", **result}


def redispatch(repo, filename, *, actor=None, force=None, lane_kind=None, lane_model=None):
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    try: repo_guard.check(info.repo, action="requeue", actor=actor or current_actor())
    except repo_guard.RepoExcluded as exc: return repo_guard.refusal_dict(exc)
    who = actor or current_actor()
    # A RepoMan seat dispatches only inside its repo-scoped grant: the same
    # fail-closed check set_status/approve/mark_done already run, placed after
    # the repo resolved so the grant's scope clause can see it. approve()'s own
    # dispatch keeps its "approve" semantics - this gate is the manual
    # redispatch path only (dispatch_directive, `agentflow dispatch`, the tick).
    denied = repoman_grants.refusal(who, info.repo, "dispatch")
    if denied:
        return {"error": denied}
    # DISPATCH_ACTORS' delegate half follows the install's [queue] delegates too:
    # like the built-in delegate, executing approved work needs no delegate flag.
    # A RepoMan reaching this line already holds a "dispatch" grant on info.repo
    # (refusal() fails closed for every ungranted seat), so the seat name alone
    # is the dispatcher proof - the grant's repo scope was adjudicated above.
    try:
        dispatcher = (who in qb.DISPATCH_ACTORS or who in config.delegate_actors()
                      or repoman_grants.is_repoman(who))
    except ValueError as exc:
        return {"error": str(exc)}
    if not dispatcher:
        return {"error": "re-dispatching is Robert's call"}
    state = store.read_state(info.path)
    if state.status != "Approved":
        # Before refusing on this checkout's own content, rule out the
        # 2026-09-27 Tower shape: "the 'only an Approved directive can be
        # dispatched' refusal came from my own checkout's stale file, not the
        # remotes" - a local copy that fell behind a remote's on just this
        # file, same guard approve()/set_status() already run. A genuine peer
        # claim is a different status entirely (still Approved here, only the
        # remote's queue block moved) and is caught below, by _dispatch's own
        # multi-remote vote, with the sharper "claimed by <install>" - this
        # only catches "nothing claimed it; this file is simply stale."
        stale = _stale_directive_error(info)
        if stale:
            return {"error": stale}
        return {"error": f"only an Approved directive can be dispatched; it is {state.status or 'not queued'}"}
    conflict = _local_claim_error(info, actor or current_actor())
    if conflict:
        return {"error": conflict}
    return _dispatch(info, state, lease_actor=actor or current_actor(), lane_force=force,
                     lane_kind=lane_kind, lane_model=lane_model)


def _open_children(info: DirectiveInfo) -> list[str]:
    """This directive's non-terminal children, one "name (status)" string each.

    The sub-task tree is derived by scanning the same repo's docs/directives/
    for a Parent row naming this file - never stored anywhere else (ADR-001).
    Terminal means Done or Superseded; anything else is still open. A child
    file that cannot be read is skipped, same as the workspace scan.
    """
    # A child names its parent by either form - the bare basename every
    # existing Parent row carries, or the queue_name a subdirectory parent's
    # children must use to reach it.
    names = {info.path.name.lower(), info.queue_name.lower()}
    out: list[str] = []
    for path in discover_directive_files(config.WORKSPACE_ROOT / info.repo):
        try:
            child = store.read_state(path)
        except (OSError, store.StoreError):
            # An unreadable sibling (permissions, or a stray non-UTF-8 byte)
            # must not crash mark_done for every directive in the repo just
            # because one file in it cannot be read as a child candidate.
            continue
        if (child.parent or "").lower() in names \
                and child.status not in ("Done", "Superseded"):
            out.append(f"{queue_name(path)} ({child.status or 'not queued'})")
    return out


def _superseded_or(done_note: str | None, outcome: str, sha: str | None,
                   into: str) -> str | None:
    """mark_done's close note: today's Done text unchanged, or the superseded
    form naming the proving sha (`superseded: work already merged at <sha>`)
    - Superseded closes record that the work landed without this directive's
    branch, so the note always names what the merge target showed."""
    if outcome == "Superseded":
        return f"superseded: work already merged at {sha or into}"
    return done_note


_CLOSE_NOTE_CAP = 500
# A note must never look like a second status-log entry (`YYYY-MM-DD HH:MM ·`).
_CLOSE_NOTE_FORGE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} ·")


def _close_note(note: str | None) -> tuple[str, bool] | dict:
    """mark_done's caller note as a safe log fragment: whitespace collapsed,
    marker- and forgery-free, capped at 500 chars. Returns (fragment,
    truncated) — ("", False) for no note — or an {"error": ...} that refuses
    the whole close, not just the note."""
    text = " ".join((note or "").split())
    if not text:
        return "", False
    for bad in ("<!--", "-->", "queue:start", "queue:end"):
        if bad in text:
            return {"error": f"note contains {bad!r}; the close is refused"}
    if _CLOSE_NOTE_FORGE_RE.match(text):
        return {"error": "note must not start with a status-log-shaped "
                         "timestamp (YYYY-MM-DD HH:MM ·) — it could forge an entry"}
    if len(text) > _CLOSE_NOTE_CAP:
        return text[:_CLOSE_NOTE_CAP - 3].rstrip() + "...", True
    return text, False


def _close_note_from_log(log) -> str | None:
    """The ` - note: ` fragment on the newest ` -> Done`/` -> Superseded` log
    entry (either arrow shape), or None when the latest close has none."""
    for entry in reversed(tuple(log or ())):
        if re.search(r"(?:→|->)\s*(?:Done|Superseded)\b", entry):
            frag = entry.rpartition(" note: ")[2] if " note: " in entry else ""
            return frag or None
    return None


def _branch_tip(repo_root: Path, branch: str, canon: str | None) -> str:
    """The branch's resolved tip sha, canonical-first like the merge checks
    ("" when git cannot resolve it)."""
    ref = (canon and store.canonical_ref(repo_root, canon, branch)) \
        or store.resolved_branch_ref(repo_root, branch)
    got = store.git(repo_root, "rev-parse", ref)
    return got.stdout.strip() if got.returncode == 0 else ""


def mark_done(repo, filename, *, actor=None, outcome="Done", superseded_by="",
              note="", expected_status=None):
    """`expected_status`, when given, is the status the caller last saw: the
    close is refused (no write) if the row has moved since - the janitor's
    queue-pickup fix class passes it."""
    info = _find(repo, filename)
    if info is None:
        return _not_found(repo, filename)
    who = actor or current_actor()
    try: repo_guard.check(info.repo, action="done", actor=who)
    except repo_guard.RepoExcluded as exc: return repo_guard.refusal_dict(exc)
    denied = repoman_grants.refusal(who, info.repo, "done")
    if denied:
        return {"error": denied}
    cnote = _close_note(note)
    if isinstance(cnote, dict):
        return cnote
    note_frag, note_truncated = cnote

    def _with_note(base: str | None) -> str | None:
        """Every close path's boilerplate plus the caller's ` - note: ` tail."""
        if not note_frag:
            return base
        return f"{base} - note: {note_frag}" if base else f"note: {note_frag}"

    def _respond(res):
        if note_truncated and isinstance(res, dict) and "error" not in res:
            return {**res, "note_truncated": True}
        return res

    # "Superseded" joins Done as the same close under the same merged-work
    # evidence, for a row whose work landed without its branch: the actor and
    # transition rules are the queue's own, so a human-only edge stays
    # human-only and a delegate is refused by check_transition exactly as it
    # already is everywhere else.
    if outcome not in ("Done", "Superseded"):
        return {"error": f"unknown mark_done outcome {outcome!r}; use Done or Superseded"}
    # superseded_by is the Superseded outcome's evidence form: on a plain Done
    # it would mean skipping the own-branch gate on proof about OTHER work,
    # which the Done gates never allow.
    if superseded_by and outcome != "Superseded":
        return {"error": "superseded_by is the Superseded evidence; "
                         "pass outcome='Superseded' with it"}
    # Same opt-in as approve(): on installs with [queue] delegate = true a named
    # delegate carries Done on queue-visible Review/Blocked (and, 2026-09-25,
    # Queued/Draft) work — the merged-branch check below is unchanged, so a
    # delegated Done on unmerged work fails identically to a human's.
    # (2026-09-28) the delegate's In progress -> Done joins them for a run that
    # died after its branch merged; the legacy close still never reaches this.
    try:
        delegated = _is_delegated(who)
    except ValueError as exc:
        return {"error": str(exc)}
    # robert-claude-<anything> is the same person at a keyboard on another
    # install or under another scoped identity (mailbox identities use the
    # install's full name, e.g. robert-claude-personal-laptop, not the short
    # -laptop/-tower suffix human_actor() derives) - the merged-branch check
    # below, not this actor table, is what actually gates Done.
    is_install_claude = who in qb.HUMAN_ACTORS or who.startswith("robert-claude-")
    # The reserved core actor passes only with the merge-gate note core_close
    # builds after its own evidence check; every gate below still decides.
    is_core = who == qb.CORE_ACTOR and (note or "").startswith("merge-gate: ") \
        and qb.merge_gate_note_ok(note)
    if not is_install_claude and not delegated and not is_core:
        return {"error": f"Review/Blocked -> {outcome} is Robert's call; "
                         f"actor {who!r} cannot make it - {config.done_path_fix(who)}"}
    try:
        state = store.read_state(info.path)
    except store.StoreError as exc:
        return {"error": str(exc)}
    if expected_status is not None and state.status != expected_status:
        return {"error": f"status moved: expected {expected_status}, it is "
                         f"{state.status or 'not queued'}"}
    if is_core and state.status != "Review":
        return {"error": f"the core actor closes Review rows only; it is {state.status or 'not queued'}"}
    # 2026-09-25: work that finished outside a dispatch entirely — its branch
    # merged while the row still said Queued or Draft — had no path to Done at
    # all. Same merged-branch gate below as Review/Blocked; the note says why
    # the row skipped straight there.
    # 2026-09-28: a run that died after its PR merged left the row In progress
    # with no delegate path out (MCP_Entities D3 waited on Robert all day for a
    # fact the queue already saw). A delegate may close it: the merged-branch
    # gate below is unchanged, and set_status's _delegate_done_error then
    # requires the dead-run log evidence. Humans keep the set_status edge as
    # before - mark_done still does not write it for them.
    if state.status not in ("Review", "Blocked", "Queued", "Draft") \
            and not (state.status == "In progress" and delegated):
        return {"error": f"only a Review or Blocked directive can be marked {outcome}; "
                         f"it is {state.status or 'not queued'}"}
    if delegated:
        # The [delegate] envelope: a delegated Done exists only under
        # done_if_merged = true - and even then the merged-evidence chain
        # below (verdict scope proof, merged recorded branch, recorded Head
        # commit, the dead-run beat for In progress rows) still has to prove
        # it. The same seam re-runs inside set_status on every path below.
        verdict = _delegate_envelope_error(who, info, state, "done")
        if verdict.error:
            _record_delegate_action(who, info, "refused",
                                    verdict.rule or "delegate.envelope")
            return {"error": verdict.error}
    # The synthesized claims name a merge a branchless row never had — for a
    # row with no Branch the caller's `note` is the only evidence text, and
    # update_status's Done gate requires it there.
    done_note = (("done: merged outside a dispatch" if state.status in ("Queued", "Draft")
                  else "done: merged while In progress (run dead)"
                  if state.status == "In progress" else None)
                 if state.branch else None)
    # A parent cannot close over open children (sub-tasks spec S6): refuse with
    # every non-terminal child named. A directive with no children is untouched.
    open_children = _open_children(info)
    if open_children:
        return {"error": f"cannot mark {outcome}: open child " + ", ".join(open_children)}
    if superseded_by:
        # The evidenced close: the proof names work that landed ANOTHER way,
        # so the own-branch merged gate below has nothing to measure - the
        # write goes through set_status, which runs the same evidence check on
        # the fetched merge target and records the verified form in the log.
        return _respond(set_status(
            repo, filename, "Superseded", state.status, actor=who,
            delegated=delegated,
            note=f"superseded_by: {superseded_by.strip()}",
            trailing_note=note_frag))
    # Merged means real work merged (worktree.merged): a branch whose tip is just
    # an older commit of the base was never worked on — the Queue_Dependencies run
    # went Done that way with zero commits of its own.
    repo_root = config.WORKSPACE_ROOT / info.repo
    # The copy of record answers "merged?" when this checkout can name one
    # (Canonical_Remote_Directive item c): a stale mirror's tracking ref must
    # never pass work canonical has not merged. canon=None - a repo with no
    # canonical remote at all - keeps the multi-remote path byte-for-byte.
    canon = config.canonical_remote_name(repo_root, info.repo)
    # The merge target is the queue block's Base branch when it names one —
    # a repo whose real line is not origin/HEAD (ExampleMCP's is dev, and its
    # directives say so) otherwise refuses verifiably-merged work forever.
    # The dependency gate reads the same field (gates.unmet).
    into = store.done_target(repo_root, state.base_branch)
    if state.branch or state.base_commit:
        # Fresh tracking refs before judging the merge. With a canonical remote,
        # canonical is correct by definition - fetch and measure it alone rather
        # than newest_main_ref's most-commits vote across remotes. A row without
        # a branch still fetches when a Base commit gives the verdict something
        # to measure a landing from.
        if canon:
            store.canonical_main_ref(repo_root, canon, into)
        else:
            store.newest_main_ref(repo_root, config.remotes_to_check(repo_root), into)
    if state.head_commit:
        # Before any ref is judged: a Head commit this checkout cannot see is
        # unfetched, never unmerged. ensure_head fetches the remote the row's
        # Head remote names (or every checked remote when it names none) and
        # refuses naming the account when the sha stays absent - the 2026-10-01
        # split-remote shape, where an org-copy ref sat at a main commit while
        # the real head lived only on rfd62794.
        refused = head_resolve.ensure_head(repo_root, state)
        if refused:
            return {"error": refused}

    text = _directive_text(info)

    _verdict_cache = []

    def _head_verdict():
        """The one merge verdict on the recorded Head commit - the same
        head, work_commit reduction, merge target and canonical narrowing
        the is_commit_merged checks below used to measure. `merged` is their
        True and `unmerged` their False; `unknown` is never a verdict either
        way and refuses on its own reason. Memoized: the checks sit on
        mutually exclusive paths, but an unmerged answer can fall through
        one block into the next - the verdict for a fixed state cannot
        change, and each call's bounded fetch need not repeat."""
        if not _verdict_cache:
            _verdict_cache.append(merge_evidence.evidence(
                repo_root, state, into, canonical=canon, directive_text=text))
        return _verdict_cache[0]

    def _verdict_close(out: already_on_main.Verdict) -> dict:
        """The close a proving verdict earns (trailing queue-only commits, a
        deleted branch, a branch that never diverged). The checks a landed row
        still owes run here — the delegate's dead-run log evidence, the
        recorded Head commit measured at its own work commit, a competing
        local claim — and the write goes through _verdict_close_write because
        update_status's own Done gate measures a tip this shape can never
        satisfy."""
        if delegated and outcome == "Done" and state.status == "In progress":
            bound = _delegate_done_error(state.log)
            if bound:
                return {"error": bound}
        if state.head_commit:
            head = already_on_main.work_commit(repo_root, state.head_commit,
                                               state.base_commit, text, into=into,
                                               canonical=canon,
                                               tip_on_target_ok=True)
            if head is None:
                return {"error": f"branch {state.branch}'s recorded Head commit "
                                 f"{state.head_commit} carries no work of its own - "
                                 "it is not this row's tip; re-record the head "
                                 "before marking Done"}
            # A squash merge never makes the recorded tip an ancestor; it is
            # held to the verdict's own containment proof instead.
            if not store.is_commit_merged(repo_root, head, into, canonical=canon) \
                    and not already_on_main.squash_covers(repo_root, out, head,
                                                          into, canon):
                return {"error": f"branch {state.branch}'s recorded Head commit "
                                 f"{state.head_commit} is not an ancestor of {into}; "
                                 "the recorded tip and the merged copy disagree - merge "
                                 "or re-point the branch before marking Done"}
        stale = _stale_directive_error(info)
        if stale:
            return {"error": stale}
        conflict = _local_claim_error(info, who)
        if conflict:
            return {"error": conflict}
        note = _superseded_or(f"done: already merged at {out.sha}",
                              outcome, out.sha, into)
        if delegated:
            note = f"{note}; under delegate.done_if_merged"
        note = _with_note(note)
        wrote = _verdict_close_write(info, state.status, outcome, who,
                                     note=note, delegated=delegated)
        if delegated and not isinstance(wrote, dict):
            audit_err = _record_delegate_action(who, info, "done",
                                                "delegate.done_if_merged")
            if audit_err:
                return _result(info, wrote,
                               note=f"audit ledger write failed: {audit_err}")
        return wrote if isinstance(wrote, dict) else _result(info, wrote)

    if state.branch:
        branch_tip = _branch_tip(repo_root, state.branch, canon)
        work_sha = (already_on_main.work_commit(
                        repo_root, branch_tip, state.base_commit, text,
                        into=into, canonical=canon, tip_on_target_ok=True)
                    if state.base_commit and branch_tip else None)

        def _merged_tip_close():
            """The "tip is a main commit" close: the branch ref sits on a main
            commit that is itself merge evidence (merge_evidence.merged_tip -
            the merge-commit shape). Same claim check and write the
            moved-base arm below uses; None when the evidence does not hold
            and the refusal stands."""
            if not merge_evidence.merged_tip(repo_root, state, branch_tip,
                                             work_sha, into, canonical=canon,
                                             text=text):
                return None
            conflict = _local_claim_error(info, who)
            if conflict:
                return {"error": conflict}
            return _respond(set_status(
                repo, filename, outcome, state.status, actor=who,
                delegated=delegated,
                note=_with_note(_superseded_or(
                    "done: branch tip is a main commit (merged via merge "
                    "commit)", outcome, branch_tip, into))))

        def _no_work_error():
            """The shared 'tip is a main commit' refusal, told true
            (2026-11-08: two merged PokeAgent rows were refused 'never
            diverged' when the miss was scope, not the branch). 'never
            diverged' stands only where the branch touched nothing of its
            own past Base; otherwise it names the unmatched scope literals
            and the files the branch did touch."""
            return {"error": already_on_main.no_work_reason(
                repo_root, state.branch, branch_tip, state.base_commit, text,
                into=into, canonical=canon)}

        ref_is_workless = bool(state.base_commit and branch_tip
                               and work_sha is None)
        if ref_is_workless or not worktree.merged(
                repo_root, state.branch, into, state.base_commit,
                canonical=canon):
            # Before any refusal: did the work land anyway? A real branch tip
            # under a trailing queue commit reads merged, and a branch that
            # never diverged (or is gone) is proven by its scope files - every
            # refusal below stays byte-for-byte for a verdict that says none.
            out = already_on_main.verdict(repo_root, state, into, canon, text)
            if out.kind in already_on_main.PROVING:
                return _respond(_verdict_close(out))
            if store.is_merged(repo_root, state.branch, into, canonical=canon):
                # Discriminate between: (1) a branch merged via merge commit whose base
                # was later updated (should allow Done), and (2) a branch that never
                # diverged from main (should refuse with clearer message). The tip is
                # resolved canonical-first, same as worktree.merged just judged it,
                # else resolved_branch_ref's remote-first pick.
                if not branch_tip:
                    # Nothing to measure at all - the "never diverged from main" message
                    # below would be actively misleading here (2026-09-26: this used to
                    # fall through to it silently whenever the tip could not be resolved).
                    return {"error": f"cannot resolve branch {state.branch} on any "
                                     "remote (fetch first?)"}
                if ref_is_workless:
                    # The ref carries no work of its own past Base - only the
                    # recorded Head commit can still prove this row's work
                    # landed (2026-10-01: org-copy directive/* refs sat at the
                    # Base commit while the work was pushed only to rfd62794).
                    # Anything less is "never diverged" - never "base moved".
                    head = (already_on_main.work_commit(
                                repo_root, state.head_commit, state.base_commit,
                                text, into=into, canonical=canon,
                                tip_on_target_ok=True)
                            if state.head_commit else None)
                    if head is not None:
                        mv = _head_verdict()
                        if mv.kind == "merged":
                            conflict = _local_claim_error(info, who)
                            if conflict:
                                return {"error": conflict}
                            return _respond(set_status(
                                repo, filename, outcome, state.status,
                                actor=who, delegated=delegated,
                                note=_with_note(_superseded_or(
                                    done_note, outcome, state.head_commit,
                                    into))))
                        if mv.kind == "unknown":
                            return {"error": f"cannot verify merge state: {mv.reason}"}
                        return {"error": f"branch {state.branch}'s recorded Head "
                                         f"commit {state.head_commit} is not an "
                                         f"ancestor of {into}; merge it before "
                                         "marking Done"}
                    closed = _merged_tip_close()
                    if closed is not None:
                        return closed
                    return _no_work_error()
                if not store.is_on_first_parent_chain(repo_root, branch_tip, into):
                    # Branch merged via merge commit (not on first-parent chain).
                    # If base_commit is set and the tip carries this row's work
                    # and is an ancestor of base_commit, then the base was moved
                    # to an ancestor after the merge (live case:
                    # RFD_Memory_MCP MemoryCountDiscrepancy) - allow Done.
                    # If base_commit is not set, allow Done (no base to check against).
                    if not state.base_commit or \
                       (branch_tip != state.base_commit and work_sha is not None
                        and store.is_commit_merged(repo_root, branch_tip,
                                                   state.base_commit)):
                        conflict = _local_claim_error(info, who)
                        if conflict:
                            return {"error": conflict}
                        return _respond(set_status(
                            repo, filename, outcome, state.status, actor=who,
                            delegated=delegated,
                            note=_with_note(_superseded_or(
                                "work merged via merge commit "
                                "(base moved after merge)",
                                outcome, branch_tip, into))))
                if state.base_branch and into == store.default_branch(repo_root) \
                        and state.head_commit:
                    head = already_on_main.work_commit(
                        repo_root, state.head_commit, state.base_commit, text,
                        into=into, canonical=canon, tip_on_target_ok=True)
                    if head is None:
                        return {"error": f"branch {state.branch}'s recorded Head "
                                         f"commit {state.head_commit} carries no "
                                         "work of its own - it is not this row's "
                                         "tip; re-record the head before marking "
                                         "Done"}
                    mv = _head_verdict()
                    if mv.kind == "unknown":
                        return {"error": f"cannot verify merge state: {mv.reason}"}
                    if mv.kind == "merged":
                        conflict = _local_claim_error(info, who)
                        if conflict:
                            return {"error": conflict}
                        return _respond(set_status(
                            repo, filename, outcome, state.status, actor=who,
                            delegated=delegated,
                            note=_with_note(_superseded_or(
                                done_note, outcome, state.head_commit, into))))
                if state.head_commit and state.head_commit != branch_tip:
                    # The ref is a publish path's stale pointer - a main commit -
                    # while the recorded Head names the real tip (2026-10-01:
                    # org-copy directive/* refs sat at the Base commit while the
                    # work was pushed only to rfd62794). Judge the recorded
                    # commit, never the ref: same measure the deleted-branch
                    # fallback below uses.
                    head = already_on_main.work_commit(
                        repo_root, state.head_commit, state.base_commit, text,
                        into=into, canonical=canon, tip_on_target_ok=True)
                    if head is None:
                        return {"error": f"branch {state.branch}'s recorded Head "
                                         f"commit {state.head_commit} carries no "
                                         "work of its own - it is not this row's "
                                         "tip; re-record the head before marking "
                                         "Done"}
                    mv = _head_verdict()
                    if mv.kind == "unknown":
                        return {"error": f"cannot verify merge state: {mv.reason}"}
                    if mv.kind == "merged":
                        conflict = _local_claim_error(info, who)
                        if conflict:
                            return {"error": conflict}
                        return _respond(set_status(
                            repo, filename, outcome, state.status,
                            actor=who, delegated=delegated,
                            note=_with_note(_superseded_or(
                                done_note, outcome, state.head_commit, into))))
                    return {"error": f"branch {state.branch}'s recorded Head commit "
                                     f"{state.head_commit} is not an ancestor of {into}; "
                                     "the branch ref's tip is a main commit - merge the "
                                     "recorded work before marking Done"}
                closed = _merged_tip_close()
                if closed is not None:
                    return closed
                # Never diverged from main: refuse with clearer message
                return _no_work_error()
            if not store.branch_exists(repo_root, state.branch):
                # The ref itself is gone, and is_merged's own deleted-branch
                # fallback (a merge commit naming it) found nothing either — the
                # shape a merge whose commit message never mentions the branch
                # leaves (2026-09-25: ExampleMCP ExampleCleanup Phases 1-4, merged
                # into dev via PR #1, then had their directive/ branches deleted
                # on GitHub). A recorded Head commit (set by the -> Review write)
                # is the one proof left; without it there is nothing to check.
                if state.head_commit:
                    head = already_on_main.work_commit(
                        repo_root, state.head_commit, state.base_commit, text,
                        into=into, canonical=canon, tip_on_target_ok=True)
                    if head is None:
                        return {"error": f"branch {state.branch}'s recorded Head "
                                         f"commit {state.head_commit} carries no "
                                         "work of its own - it is not this row's "
                                         "tip; re-record the head before marking "
                                         "Done"}
                    mv = _head_verdict()
                    if mv.kind == "unknown":
                        return {"error": f"cannot verify merge state: {mv.reason}"}
                    if mv.kind == "merged":
                        return _respond(set_status(
                            repo, filename, outcome, state.status,
                            actor=who, delegated=delegated,
                            note=_with_note(_superseded_or(
                                done_note, outcome, state.head_commit, into))))
                    return {"error": f"branch {state.branch!r} is gone and its recorded "
                                     f"Head commit {state.head_commit} is not an ancestor "
                                     f"of {into}; merge it before marking Done"}
                return {"error": f"branch {state.branch!r} no longer exists and no Head "
                                 "commit was recorded for it; restore the branch ref, or "
                                 "record its head commit (re-run the -> Review write) "
                                 "before marking Done"}
            measured = store.remote_tracking_refs(repo_root, into)
            if canon:
                ref = store.canonical_ref(repo_root, canon, into)
                measured = [ref] if ref else []
            detail = ", ".join(measured) if measured \
                else f"local {into} (no remote-tracking ref)"
            return {"error": f"branch {state.branch!r} is not merged into {into} "
                             f"(measured against {detail}); merge it before marking Done"}
        # Canonical_Remote §3.3: the cross-remote divergence net runs only when
        # no canonical remote narrows the vote - with canonical set, the checks
        # above already measure canonical alone and have nothing to disagree
        # about. Without one, a stale copy of the SAME branch on another remote
        # can pass is_merged's multi-remote vote while a peer remote's copy
        # provably has not merged (Merge_Sweep_Pulse's false-Done, 2026-09-25).
        if canon is None:
            diverged = store.merge_divergence(repo_root, state.branch, into)
            if diverged:
                remote, sha = diverged
                return {"error": f"branch {state.branch} diverges across remotes: "
                                 f"{remote} shows {sha}, which is not merged into "
                                 f"{into}; another remote's copy looks merged but "
                                 "this one does not - merge or re-point the branch "
                                 "before marking Done"}
        # The Head commit recorded by the -> Review write is measured the same
        # way, canonical narrowing included: a verified tip that is not an
        # ancestor of the base's targets while the branch reads merged is the
        # same kind of drift, caught by sha instead of remote name. It measures
        # the recorded commit's own scope work - a queue-only commit or a
        # main-side sha a bookkeeping write left as the recorded tip can never
        # produce a false "not an ancestor" now.
        if state.head_commit:
            head = already_on_main.work_commit(repo_root, state.head_commit,
                                               state.base_commit, text, into=into,
                                               canonical=canon,
                                               tip_on_target_ok=True)
            if head is None:
                return {"error": f"branch {state.branch}'s recorded Head commit "
                                 f"{state.head_commit} carries no work of its own - "
                                 "it is not this row's tip; re-record the head "
                                 "before marking Done"}
            mv = _head_verdict()
            if mv.kind == "unknown":
                return {"error": f"cannot verify merge state: {mv.reason}"}
            if mv.kind != "merged":
                return {"error": f"branch {state.branch}'s recorded Head commit "
                                 f"{state.head_commit} is not an ancestor of {into}; "
                                 "the recorded tip and the merged copy disagree - merge "
                                 "or re-point the branch before marking Done"}
    else:
        # No branch at all: the branch-side gates above have nothing to judge.
        # The verdict's scope proof still earns its own close (a landing that
        # reached the target under other work); otherwise the row falls through
        # to set_status, where update_status's Done gate takes the caller's
        # note as the evidence - there is no branch to measure.
        out = already_on_main.verdict(repo_root, state, into, canon, text)
        if out.kind == "already_on_main":
            return _respond(_verdict_close(out))
    conflict = _local_claim_error(info, who)
    if conflict:
        return {"error": conflict}
    return _respond(set_status(
        repo, filename, outcome, state.status, actor=who, delegated=delegated,
        note=_with_note(_superseded_or(
            done_note, outcome,
            _branch_tip(repo_root, state.branch, canon)
            if state.branch else None, into))))


# --- the spawn verb: create_directive (sub-tasks spec S5) ---------------------
#
# One validated path writes a child directive under a live parent, enforces the
# ceilings, names the file by convention, and logs both sides of the link. Any
# known actor may call it — the caps and the live-parent rule are the guardrails;
# approval authority is untouched (children are only ever Queued or Draft).

_LIVE_PARENT = ("In progress", "Review")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _find_repo(repo: str) -> Path | None:
    for path in discover_repos(config.WORKSPACE_ROOT):
        if path.name.lower() == repo.lower():
            return path
    return None


def _child_stem(parent_name: str) -> str:
    """The filename prefix children of `parent_name` share: its stem minus the
    trailing _Directive convention (`Phase_1_Directive.md` -> `Phase_1`)."""
    stem = Path(parent_name).stem
    return stem[: -len("_Directive")] if stem.endswith("_Directive") else stem


def _claude_child_model(model: str | None, kind: str | None,
                        parent_state: qb.QueueState, parent_name: str
                        ) -> tuple[str | None, str | None]:
    """The `Model` row a claude-lane child carries, or a refusal: (row, None) or
    (None, reason).

    A claude parent's lane is the child's ceiling (CLAUDE_LANE_RANK, weakest to
    strongest): a spawned lane may only sit at or below it — a lane can go down,
    never up (§3.4). opus/fable are stricter still: never a default and never a
    spawn unless the parent itself runs on one of them. With no explicit row
    the child's `Kind` names its default (CLAUDE_KIND_LANES); a kind default
    above the parent's lane caps down to it, and a rowless child whose
    dispatch-time default would outrank the parent is stamped with the parent's
    lane so the ceiling can never be slipped past at launch. A non-claude
    parent has no lane to bound: only the row's validity and the opus/fable
    refusal apply.
    """
    explicit = model is not None
    lane = config.claude_lane_for(model) if model else None
    if model and lane is None:
        return None, (f"Model {model!r} is not a claude lane; use one of "
                      f"{sorted(config.claude_lanes())} or a slug the lane table lists "
                      "([dispatch.claude_lanes] may add entries)")
    parent_lane = None
    if (parent_state.assigned_to or "") in _CLAUDE_ROW_ASSIGNEES:
        parent_lane = config.claude_lane_for(parent_state.model) \
            or config.claude_default_lane()
    if lane in ("opus", "fable") and parent_lane not in ("opus", "fable"):
        # §3.4: opus/fable children need an opus/fable parent — nothing weaker
        # (and nothing outside the claude lanes) may spawn them.
        runs = f" runs {parent_lane}" if parent_lane else " is not a claude run"
        return None, (f"lane ceiling: {parent_name}{runs}; a child cannot take "
                      f"{lane} — opus/fable require an opus/fable parent")
    if lane is None and kind:
        lane = config.CLAUDE_KIND_LANES.get(str(kind).lower())
        if lane:
            model = lane
    if parent_lane is not None:
        parent_rank = config.CLAUDE_LANE_RANK.get(parent_lane, 1)
        if lane is not None and config.CLAUDE_LANE_RANK.get(lane, 1) > parent_rank:
            if explicit:
                # An explicit `Model` row past the ceiling is a refusal, not a
                # downgrade — the author asked for a lane the parent cannot
                # grant.
                return None, (f"lane ceiling: {parent_name} runs {parent_lane}; a child "
                              f"cannot take {lane} — a lane can only go down, never up")
            # A kind default above the parent's lane caps down to it.
            lane = model = parent_lane
        if lane is None and model is None \
                and config.CLAUDE_LANE_RANK.get(config.claude_default_lane(), 1) \
                > parent_rank:
            # The dispatch-time default would quietly escalate past the parent
            # (a haiku parent's rowless child launching on the default sonnet) —
            # stamp the parent's lane on the row so it cannot.
            model = parent_lane
    return model, None


def create(repo, filename, *, parent, status, title, body, assigned_to, actor=None,
           agent_type=None, persona=None, model=None, kind=None, depends_on=None,
           execute_on=None):
    """Spawn a child directive under a live parent; every refusal is {"error": ...}.

    Validation order, each a hard stop before anything is written: parent given ->
    repo and parent file found -> parent In progress or Review -> parent's own
    fields sane -> depth cap -> children cap -> status and actor -> filename ->
    write child -> mirror log line on the parent.
    """
    who = actor or current_actor()
    denied = observer_denied()
    if denied:
        return denied
    if who == "unknown":
        return {"error": "an unknown actor may not spawn directives (set DQ_ACTOR)"}
    if not parent or not str(parent).strip():
        return {"error": "create_directive is the sub-task verb: parent is required "
                         "(top-level directives are still hand-written or policy-generated)"}
    repo_root = _find_repo(repo)
    if repo_root is None:
        return {"error": f"no repo {repo!r} under {config.WORKSPACE_ROOT}"}
    if repo_root.name in config.PROTECTED_REPOS:
        return {"error": _protected_error(repo_root.name)}
    # The spawn verb writes Draft/Queued children, so the RepoMan grant's
    # draft/queue actions bind it exactly like the matching set_status
    # targets - checked on the resolved repo before the parent scan and any
    # write (2026-11-18 review: create was the one RepoMan edge that resolved
    # a repository and never asked the grant).
    denied = repoman_grants.refusal(
        who, repo_root.name, repoman_grants.status_action(status))
    if denied:
        return {"error": denied}
    parent_name = str(parent).strip()
    parent_matches = [p for p in discover_directive_files(repo_root)
                      if p.name.lower() == parent_name.lower()
                      or queue_name(p).lower() == parent_name.lower()]
    if not parent_matches:
        return {"error": f"parent {parent_name!r} not found in {repo_root.name}/docs/directives/"}
    if len(parent_matches) > 1:
        return {"error": f"parent {parent_name!r} is ambiguous in "
                         f"{repo_root.name}/docs/directives/: "
                         + ", ".join(sorted(queue_name(p) for p in parent_matches))
                         + " - pass the relative path"}
    parent_path = parent_matches[0]
    pname = queue_name(parent_path)
    try:
        parent_state = store.read_state(parent_path)
    except OSError as exc:
        return {"error": f"could not read parent {pname}: {exc}"}
    if parent_state.status not in _LIVE_PARENT:
        return {"error": f"parent {pname} is {parent_state.status or 'not queued'}; "
                         "children spawn only under a live parent (In progress or Review)"}
    try:
        # A malformed Parent/Depth row on the parent is a refusal, never a guess:
        # a non-int depth cannot produce depth + 1.
        qb.check_fields(parent_state)
    except qb.TransitionError as exc:
        return {"error": f"parent {pname}: {exc}"}
    depth = parent_state.depth + 1
    max_depth = config.queue_max_depth()
    if depth > max_depth:
        return {"error": f"depth cap: {pname} is depth {parent_state.depth}, "
                         f"so a child would be {depth} - over [queue] max_depth {max_depth}"}
    parent_names = {parent_path.name.lower(), pname.lower()}
    children: list[str] = []
    for path in discover_directive_files(repo_root):
        if path == parent_path:
            continue
        try:
            state = store.read_state(path)
        except OSError:
            continue
        if (state.parent or "").lower() in parent_names:
            children.append(path.name)
    max_children = config.queue_max_children()
    if len(children) >= max_children:
        return {"error": f"children cap: {pname} already has {len(children)} "
                         f"children ([queue] max_children {max_children})"}
    if status not in ("Queued", "Draft"):
        return {"error": f"the spawn verb creates Queued or Draft children only, not {status!r}"}
    try:
        drafter = status != "Draft" or who in qb.HUMAN_ACTORS or who in config.delegate_actors()
    except ValueError as exc:
        return {"error": str(exc)}
    if not drafter:
        return {"error": f"Draft is for human or delegate actors; actor {who!r} creates Queued children"}
    assignee = assigned_to or parent_state.assigned_to
    if assignee not in qb.ASSIGNEES:
        return {"error": f"assigned_to must be one of {qb.ASSIGNEES} (got {assignee!r})"}
    kind = " ".join(str(kind or "").split()) or None
    if kind is not None and ("|" in kind or "<!--" in kind):
        return {"error": f"kind {kind!r} must not contain table or comment characters"}
    # `Execute-On` (spec 3.1): local is the absent row, so a local child's
    # block stays byte-identical to one written before the field existed.
    execute_on = str(execute_on or "").strip() or None
    if execute_on is not None and execute_on not in qb.EXECUTE_ON:
        return {"error": f"execute_on must be one of {qb.EXECUTE_ON} (got {execute_on!r})"}
    if execute_on == "local":
        execute_on = None
    # Claude lanes (§3.1/§3.4): a claude child's `Model` row names a lane, a
    # `Kind` row names its default, and the parent's own lane is the ceiling.
    # Other assignees keep `model` verbatim — devin rows are validated at
    # approve, exactly like a hand-written row.
    if assignee in _CLAUDE_ROW_ASSIGNEES:
        model, err = _claude_child_model(model, kind, parent_state, pname)
        if err:
            return {"error": err}
    title = " ".join(str(title or "").split())
    if not title:
        return {"error": "title is required"}
    body = str(body or "")
    if qb.START in body or qb.END in body:
        return {"error": "body must not contain queue-block markers"}
    stem = _child_stem(parent_path.name)
    index_re = re.compile(re.escape(stem) + r"__(\d+)_", re.IGNORECASE)
    used = {int(m.group(1)) for name in children if (m := index_re.match(name))}
    index = 1
    while index in used:
        index += 1
    if filename.lower().endswith(".md"):
        match = re.fullmatch(
            re.escape(stem) + r"__(\d+)_([A-Za-z0-9][A-Za-z0-9_-]*)_Directive\.md",
            filename, re.IGNORECASE)
        if match is None:
            return {"error": f"filename must match {stem}__<n>_<slug>_Directive.md (got {filename!r})"}
        if int(match.group(1)) != index:
            return {"error": f"filename index must be the lowest unused ({index}); "
                             f"got {match.group(1)}"}
        child_name = filename
        slug = match.group(2)
    else:
        slug = str(filename).strip()
        if not _SLUG_RE.match(slug):
            return {"error": f"slug {slug!r} must match {_SLUG_RE.pattern}"}
        child_name = f"{stem}__{index}_{slug}_Directive.md"
    # The `Policy: subtask` stamp is derived, never passed in: a create call
    # that matches an unchecked line of the parent's own `## Sub-tasks`
    # checklist (by title or by slug) is a declared child, so the tick's
    # subtask policy may approve it. Anything else gets no row and stays
    # Robert's call — a run cannot stamp a child it invented (spec S8).
    policy = None
    try:
        from directive_queue_mcp import subtasks     # late: subtasks imports service
        item = subtasks.declared_item(
            parent_path.read_text(encoding="utf-8", errors="replace"),
            title=title, slug=slug)
    except OSError:
        item = None
    if item is not None:
        policy = f"subtask:{item.kind}" if item.kind else "subtask"
    # `after <slug>` — the checklist's fifth field: the slug names a sibling
    # and resolves to its deterministic child filename. An existing child wins
    # (the usual sequential-materialise case); else the slug names a checklist
    # line's own position — the name service.create mints when that line
    # materialises. An unresolvable slug refuses the create; the Depends on
    # row is never written unvalidated. (The run-side create_directive path
    # picks the declared line's `after` up the same way via `item`.)
    dep_slug = str(depends_on or (item.after if item is not None else "")
                   or "").strip()
    depends_row = None
    if dep_slug:
        dep_re = re.compile(re.escape(stem) + r"__(\d+)_" + re.escape(dep_slug)
                            + r"_Directive\.md$", re.IGNORECASE)
        dep_name = next((name for name in children if dep_re.match(name)), None)
        if dep_name is None:
            try:
                from directive_queue_mcp import subtasks as _st
                siblings = _st.parse(parent_path.read_text(
                    encoding="utf-8", errors="replace")).items
                for pos, sib in enumerate(siblings, start=1):
                    if _st._slugify(sib.title) == dep_slug.lower():
                        dep_name = (f"{stem}__{pos}_{_st._slugify(sib.title)}"
                                    "_Directive.md")
                        break
            except OSError:
                dep_name = None
        if dep_name is None:
            return {"error": f"after slug {dep_slug!r} names no sibling of "
                             f"{pname} (no child file or checklist "
                             "line matches)"}
        depends_row = [dep_name]
    # The budget gate (agent totals T7): an over-cap spawn is still written - the record
    # exists and waits - with the hold on its first log line; approve and dispatch
    # re-check it, so it runs once the cap is raised.
    over = budget_gate.hold(repo_root, child_name, assignee,
                            parent_file=pname, text=body)
    spawned = f"spawned under {pname}"
    if over:
        spawned += f"; held for budget: {'; '.join(over)}"
    now = store.now_stamp()
    block = qb.render(qb.QueueState(
        status=status,
        assigned_to=assignee,
        policy=policy,
        # Stacked PR by default: the child builds on the parent's branch when it
        # has one, else "-" (the default base at dispatch).
        base_branch=parent_state.branch,
        parent=pname,
        depth=depth,
        model=model,
        kind=kind,
        # A pipeline step's type and persona (pipeline_runner) - never an MCP input.
        agent_type=agent_type,
        persona=persona,
        # The parent's own fields carry to the child: `Depends on` is the
        # resolved `after` edge (write-once at create — the prose backfill
        # cannot help a child created Queued), and `Priority` is the parent's
        # existing row, unchanged — a parent with no row keeps the child
        # rowless, so the band still derives from the child's own fields.
        depends_on=depends_row,
        priority=parent_state.priority,
        execute_on=execute_on,
        log=(f"{now} · {who} · none → {status} — {spawned}",),
    ))
    body = body.strip()
    text = f"# {title}\n\n{body}\n\n{block}\n" if body else f"# {title}\n\n{block}\n"
    child_path = repo_root / "docs" / "directives" / child_name
    try:
        store.create_file(child_path, repo_root, text, status, who)
    except store.StoreError as exc:
        return {"error": str(exc)}
    try:
        store.append_log(parent_path, repo_root, f"spawned {child_name} by {who}", who)
    except store.StoreError as exc:
        # The child file is the record of the spawn; the parent's mirror line is
        # audit. Report which half failed rather than pretending nothing happened.
        return {"error": f"child {child_name} written; parent log append failed: {exc}",
                "file": child_name}
    result = {"repo": repo_root.name, "file": child_name, "status": status,
              "assigned_to": assignee, "branch": None, "parent": pname,
              "depth": depth, "base_branch": parent_state.branch, "policy": policy,
              "model": model, "kind": kind, "execute_on": execute_on or "local"}
    if over:
        result["held"] = over
    # The claim-draft advisory (Directive_Draft_Claims): an unclaimed new
    # filename rides the returned warnings list; a mailbox/git failure is
    # advisory silence, never a failed write.
    try:
        from agentflow_loop import draft_claims
        warnings = draft_claims.create_advisory(repo_root, child_name)
    except Exception:                                  # noqa: BLE001
        warnings = []
    if warnings:
        result["warnings"] = warnings
    return result
