"""
The machine-managed queue block inside a directive file.

Pure text in, text out — no file or git I/O (that lives in store.py).
The block is delimited by HTML comment markers so a write can never
touch anything else in the directive: the legacy `| Status |` regex in
scanner.py also matches unrelated tables (VoidDrift's SDD corrections
table has `| Status | Open | **Resolved** |`), so it is read-only.

Moved here from directive_queue_mcp.queue_block (Core_Extract, layered
migration step 1); that module is now a shim re-exporting every name. The
one piece that reads config - the install's extra [queue] delegates - stays
queue-side: check_transition and apply take it as `delegates`, a callable
returning the delegate set, called only after a caller vouched `delegated`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta

# Re-exported for every existing caller (order_file.py, sandbox.py, eval_tasks.py,
# directive_lint_checks.py) — see block_anchor.py's module docstring for why
# the anchoring code lives there instead of here.
from agentflow_core.domain.overseers import claim_names, overseer_actors
from agentflow_core.domain.block_anchor import MAX_BLOCK_LINES, block_pattern, guard_span, is_marker_line  # noqa: F401
from agentflow_core.domain.core_actor import CORE_ACTOR, core_edge_ok, merge_gate_note_ok  # noqa: F401
# Re-exported likewise: the block's data shape and its parse/render live in
# queue_state.py (split 2026-10-01 for the same ratchet); the rules stay here.
# STATUSES and TransitionError joined them 2026-10-14 - render() enforces the
# Status grammar and this module imports queue_state, never the reverse.
from agentflow_core.domain.queue_state import (  # noqa: F401
    _BLOCK_RE, END, ESCALATION_ACTOR, EXECUTE_ON, MODEL_RE, START, STATUSES, QueueState,
    TransitionError, parse, render,
)

# The Priority row's legal bands. Defined here because core imports nothing;
# directive_queue_mcp.priority.BANDS is this tuple (it imports it from here).
PRIORITY_BANDS = ("urgent", "high", "normal", "low")

# [install].name -> the short suffix its host-scoped names carry. Adding an
# install is one row here plus docs/identity/<name>.actors - nothing else.
INSTALL_SUFFIXES = {"tower-b": "tower", "personal-laptop": "laptop",
                    "cleanroom": "cleanroom", "towera": "towera"}
# Host-scoped assignee -> the [install].name it requires: <agent>-<suffix> for
# the agents that take install-scoped dispatch. service uses this for the
# approve-time deferral (Queued -> Approved, launch left to the named install)
# and the dispatch-time refusal; a missing INSTALL_NAME never matches.
HOST_SCOPED = {
    f"{agent}-{suffix}": install
    for install, suffix in INSTALL_SUFFIXES.items()
    for agent in ("claude", "devin", "aider", "antigravity")
}
# The HOST_SCOPED names of claude, devin and aider are install-bound:
# service._dispatch() refuses them when config.INSTALL_NAME doesn't match the
# install they name (fail-closed on ""), and approve() answers the same
# mismatch by deferring - Queued -> Approved lands, the launch waits for the
# named install's tick. The unscoped names stay valid: a devin directive is
# first-come across installs, a scoped one is a hard boundary at launch.
ASSIGNEES = tuple(dict.fromkeys((
    "claude", "claude-tower", "claude-laptop", "claude-cloud", "devin", "devin-tower",
    "devin-laptop", "aider", "aider-tower", "aider-laptop", "antigravity",
    "tobor", "robert",
) + tuple(HOST_SCOPED) + (
    # Capability pools (pipeline-v2 D2): a *-any row names "any install able to
    # run this family", and the dispatchers order their claims by headroom
    # (claim_order.py) before the canonical CAS decides. They are aliases for
    # the family - devin-any takes devin's exact CLI/admission path - not a new
    # authority, and free-any is gated by the same free-lane checks aider is.
    # antigravity-any is queued-but-not-yet-dispatchable: ANTIGRAVITY_AGENTS
    # landed with the antigravity lane's scoped names, but the pool name is
    # deliberately not in it (the lane's rollout is human-gated per the
    # Antigravity directive), so resolve_cli refuses it.
    "devin-any", "claude-review-any", "free-any", "antigravity-any",
)))
# Self-claiming assignees are agents no runner launches: claude-cloud works from a
# GitHub clone. Approving their row dispatches nothing (like robert); the agent itself
# moves Approved -> In progress, and only on a row already assigned to it. Queued ->
# Approved stays Robert's call exactly as for every other assignee.
SELF_CLAIMING = frozenset({"claude-cloud"})
# robert-claude-<suffix> install-scoped forms. Pinned, NOT derived from
# INSTALL_SUFFIXES.values(): a new suffix there (e.g. towera, for agy's
# claim names) must never silently mint a human-grade actor (PR #1195 review).
HUMAN_SCOPED_SUFFIXES = frozenset({"tower", "laptop", "cleanroom"})
HUMAN_ACTORS = frozenset(
    {"robert-claude", "tobor-chat", "robert-slack"}
    | {f"robert-claude-{suffix}" for suffix in HUMAN_SCOPED_SUFFIXES}
)
# Named delegates carry Robert's stamp forward on installs that opt in
# ([queue] delegate = true in agentflow.toml): they may approve Queued work,
# dispatch it, mark Done on Review/Blocked work whose branch is already merged,
# requeue a dead Blocked run under _delegate_requeue_check's bounds, and close
# a merged dead run's In progress row — but they are NOT humans: the legacy
# close and every other human-only edge refuse them by construction. A separate
# set precisely so membership here can never leak into HUMAN_ACTORS. This is
# the built-in set; the queue-side delegate_actors() adds the install's [queue]
# delegates and is what check_transition/apply receive as `delegates`.
DELEGATE_ACTORS = OVERSEER_ACTORS = overseer_actors(INSTALL_SUFFIXES.values())  # claude/devin/agy, equal
# Install-scoped interactive Devin/Agy sessions claim the same way an install
# Claude does - an install's own builder working a row by hand, the gap
# opened for Devin 2026-10-06 and agy 2026-12-01 (Robert: equal footing).
# Bare agent names, the delegates themselves, "devin-any" (pool alias) and
# dispatched runs stay refused.
INTERACTIVE_CLAIM_DEVIN = claim_names(INSTALL_SUFFIXES.values())  # claude, devin, agy alike (name kept for callers)
# Starting work Robert already approved is not a decision, so the unattended tick may do it.
# Found 2026-09-21: every tick since the port had its "Approved -> dispatched" step refused.
# Delegates dispatch unconditionally: executing what is already approved is the smaller grant.
DISPATCH_ACTORS = HUMAN_ACTORS | DELEGATE_ACTORS | {"agentflow-tick"}


_ALLOWED: dict[str | None, set[str]] = {
    None: {"Draft", "Queued", "Done"},  # None -> Done is the human-only legacy close
    # Draft/Queued -> Review and -> Done: work finished OUTSIDE a dispatch entirely
    # (a branch pushed by hand, or a merge that landed while the row still said
    # Queued/Draft) has no In progress step to record it through the usual
    # Blocked/Review edges. Both are human-only (see _HUMAN_ONLY) with the same
    # evidence the In progress/Blocked -> Review and Review/Blocked -> Done edges
    # already require - store.update_status's Review/Done checks don't key off
    # the FROM status, so reaching either edge here gets the identical proof.
    "Draft": {"Queued", "Superseded", "Review", "Done"},
    # Queued -> In progress is the interactive claim and ONLY that: an install
    # Claude or install-scoped Devin working the row by hand, under the stamp
    # check_transition verifies (robert-claude-* or INTERACTIVE_CLAIM_DEVIN
    # actor, a branch, the marked note). The dispatcher's edge stays
    # Approved -> In progress; no delegate carries this.
    "Queued": {"Draft", "Approved", "In progress", "Superseded", "Review", "Done"},
    "Approved": {"In progress", "Blocked", "Superseded"},
    # In progress -> Done: a Claude session Robert is driving did the work and it is already
    # merged, so there is no unmerged branch to put in Review. Human-only + bounded delegate close.
    # In progress -> Approved is the dispatch transaction's rollback edge: the dispatcher
    # alone takes it, when its own claim unwinds before a run could be recorded.
    "In progress": {"Review", "Blocked", "Superseded", "Done", "Approved"},
    # Review -> Blocked: the tick's mechanical pre-check bounces a branch it can
    # prove is broken (no commits, missing outputs, failing check) for any actor.
    "Review": {"Done", "Superseded", "Blocked"},
    # Blocked -> Done is human-only like Review -> Done: the 2026-09-22 sweep found
    # merged work stuck in Blocked with no path out. Blocked -> Review is any actor
    # (a run that finished while blocked puts its work back up). Blocked -> Queued
    # is human-only except for the tick's one marked auto-retry (_auto_retry) and a
    # delegate's bounded requeue (_delegate_requeue_check).
    "Blocked": {"Queued", "Superseded", "Review", "Done"},
    "Done": set(),
    "Superseded": set(),
}
_HUMAN_ONLY = {("Queued", "Approved"), ("Blocked", "Queued"), ("Review", "Done"), (None, "Done"),
               ("In progress", "Done"), ("Blocked", "Done"), ("Queued", "Review"), ("Draft", "Review"),
               ("Queued", "Done"), ("Draft", "Done")}


# The one actor that is neither a human nor the dispatcher. See check_transition.
POLICY_ACTOR = "backlog-policy"
assert CORE_ACTOR not in HUMAN_ACTORS | DELEGATE_ACTORS | DISPATCH_ACTORS | {POLICY_ACTOR}  # reserved, never presentable
# A policy value is a category name, optionally qualified `:<kind>` — the
# sub-task stamp uses that form (`subtask:tests`) so the row names both the
# authorising policy and the kind the parent's checklist declared.
_POLICY_RE = re.compile(r"^[a-z][a-z0-9-]{2,39}(?::[a-z][a-z0-9-]{1,39})?$")
# The subtask stamp specifically: `subtask` or `subtask:<kind>`. service.create
# writes it only for children a parent's own `## Sub-tasks` checklist declared,
# which is what lets the unattended tick approve them under the install's
# `subtask` policy row (sub-tasks spec S8).
_SUBTASK_RE = re.compile(r"^subtask(?::[a-z][a-z0-9-]{1,39})?$")


def _policy_approval(current: str | None, new: str, actor: str, policy: str | None) -> bool:
    """Is this the one non-human approval the queue allows?

    Robert is not always at a keyboard, and a queue that can only be advanced by him
    stops the moment it drains. But `Queued -> Approved` is the edge that decides what
    work gets DONE, and handing it to an actor outright would let the system choose its
    own tasks.

    So the exception is attached to the DIRECTIVE, not to the actor. A directive may be
    approved without a human only when it carries a `| Policy | <kind> |` row, which the
    backlog generator writes at creation from a category Robert authorised in
    `backlog_policy.yaml`. The approval is still his: he gave it when he added that line.
    What moved is where it is recorded, not whether it exists.

    Two properties make this safe to reason about:

      * `apply()` carries `policy` forward from the existing block and offers no
        parameter to set it, so a running agent cannot add the row to its own directive
        and approve itself. The row exists only if the generator wrote it at creation.
      * The exception covers exactly one edge. `Review -> Done`, `Blocked -> Queued` and
        the legacy close stay human-only for the policy actor, so nothing a policy
        directive produces can reach `main` unattended.

    The `subtask` stamp opens a second, narrower version of the same edge for
    the unattended tick (AUTO_RETRY_ACTOR = agentflow-tick): a `subtask` or
    `subtask:<kind>` row exists only on a child a parent's declared checklist
    spawned, so the tick may approve it when the install's `subtask` policy
    row authorises the kind. Generator rows (`roadmap-step`, the backlog
    kinds) stay backlog-policy's alone — the tick can never ride one.
    """
    if (current, new) != ("Queued", "Approved"):
        return False
    if actor == POLICY_ACTOR:
        return bool(policy and _POLICY_RE.match(policy))
    if actor == AUTO_RETRY_ACTOR:
        return bool(policy and _SUBTASK_RE.match(policy))
    return False


# The tick's one self-driven path. A run that died the generic way - "pid is gone
# and the directive never moved", no diagnosis, no refusal - is a transient death
# (the laptop was shut down mid-run), so the tick requeues it exactly once:
# Blocked -> Queued -> Approved, both writes carrying the marker note. The marker
# is the tick's own: any other actor carrying it is refused, and a second marker
# already in the log means the one retry is spent.
AUTO_RETRY_ACTOR = "agentflow-tick"
AUTO_RETRY_MARKER = "auto-retry 1/1:"

#: The interactive claim's note marker (Interactive_Claim_Edge): an install
#: Claude building a Queued/Approved directive by hand records In progress
#: itself, with `interactive claim: <note>; no dispatch` written by
#: interactive_claim.claim(). A row whose newest In progress entry carries it
#: has no dispatch run record by construction - the tick must never judge it
#: as a dead run.
INTERACTIVE_CLAIM_PREFIX = "interactive claim:"


def interactive_claimed(log) -> bool:
    """True when the newest '-> In progress' entry carries the claim marker.

    A later dispatch appends its own -> In progress entry, so the marker only
    says "this row was claimed by hand" while it is the newest - which is
    exactly the window in which no run record can exist."""
    for entry in reversed(tuple(log or ())):
        if "→ In progress" in str(entry):
            return INTERACTIVE_CLAIM_PREFIX in str(entry)
    return False


def _auto_retry(current: str | None, new: str, actor: str, note: str | None,
                log: tuple[str, ...]) -> bool:
    """Is this the tick's auto-retry edge, with the marker and the log evidence?

    Blocked -> Queued needs the marker note and a log with no earlier auto-retry -
    the cause itself was checked by the tick before it called. Queued -> Approved
    needs the marker note and, as its last log entry, the tick's own requeue of
    this same directive - so the marker alone can never approve fresh Queued work.
    """
    if actor != AUTO_RETRY_ACTOR or not (note or "").startswith(AUTO_RETRY_MARKER):
        return False
    if (current, new) == ("Blocked", "Queued"):
        return not any(AUTO_RETRY_MARKER in entry for entry in log)
    if (current, new) == ("Queued", "Approved"):
        return bool(log) and f"{AUTO_RETRY_ACTOR} · Blocked → Queued — {AUTO_RETRY_MARKER}" in log[-1]
    return False


#: The direction-closure note prefix (Direction_Row_Closure): when a repo's
#: interview finished, its Auto_missing-direction row is obsolete, and the
#: backlog pass retires it under the policy actor. The marker is the whole of
#: the grant - the two edges below, the one actor, the one note shape; every
#: other Superseded stays human-only.
DIRECTION_ANSWERED_PREFIX = "direction-answered: "


def _direction_answered(current: str | None, new: str, actor: str, note: str | None) -> bool:
    """Is this the backlog pass retiring an answered question sheet?

    The Auto_missing-direction rows are written Queued for robert and never
    dispatched; once all six answers exist the row's only content is stale -
    but Superseded is a human-only edge, so closure gets exactly this: the
    policy actor, Queued/Approved -> Superseded, and a note naming why."""
    return (
        actor == POLICY_ACTOR
        and (current, new) in {("Queued", "Superseded"), ("Approved", "Superseded")}
        and (note or "").startswith(DIRECTION_ANSWERED_PREFIX)
    )


#: A delegate's Blocked -> Queued is bounded the way the overseer's standing
#: orders bound it: the cause goes in the note, the Assignee row cannot move in
#: the same write, and a directive requeues at most once an hour no matter who
#: moved it last (a human or tick requeue inside the window holds the delegate
#: too). Every bound fails closed.
REQUEUE_COOLDOWN_MINUTES = 60
# Log entries render "<ts> · <actor> · <from> → <to>"; a requeue is the third
# field. A hand-edited entry could mention the transition in its note, so the
# actor field must sit between the timestamp and the transition text.
_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) · ")
_REQUEUE_RE = re.compile(r" · [^·]* · Blocked → Queued(?: |$)")

#: What a Blocked note looks like when the run died on a refused command. Case
#: is matched exactly - "refused" lowercase catches the sandbox's own wording,
#: "Refused command" the harness's, "rejected a tool call" the CLI's.
_REFUSAL_MARKERS = ("refused", "rejected a tool call", "Refused command")


def _delegate_requeue_check(now: str | None, note: str | None, log: tuple[str, ...],
                            assigned_to: str | None, new_assigned_to: str | None) -> None:
    """Raise TransitionError unless a delegate's Blocked -> Queued is safe to carry."""
    if not (note or "").strip():
        raise TransitionError("a delegate's requeue needs the cause in note")
    if new_assigned_to is not None and new_assigned_to != assigned_to:
        raise TransitionError(
            "a delegate's requeue cannot reassign; change Assignee in a separate write")
    # A run that died on a refused command re-dies the same way on the same note:
    # its requeue must say what changed, or the storm just repeats (2026-09-25:
    # a delegate requeued the identical note and the same refusal killed the
    # run again, twice). Human actors never reach this check - check_transition
    # calls it only inside the delegate conditional.
    blocked = [entry for entry in log if "→ Blocked" in entry]
    if blocked:
        last = blocked[-1]
        blocked_note = last.split(" — ", 1)[1] if " — " in last else last
        if any(marker in blocked_note for marker in _REFUSAL_MARKERS):
            if " ".join(note.split()) == " ".join(blocked_note.split()) \
                    or "instead" not in note.lower():
                raise TransitionError("a refused command repeats; say what changes")
    prior = [entry for entry in log if _REQUEUE_RE.search(entry)]
    if not prior:
        return
    try:
        now_dt = datetime.strptime(now or "", "%Y-%m-%d %H:%M")
    except ValueError:
        raise TransitionError("cannot verify the requeue window: no current timestamp")
    window = timedelta(minutes=REQUEUE_COOLDOWN_MINUTES)
    for entry in prior:
        stamp = _LOG_TS_RE.match(entry)
        if stamp is None:
            raise TransitionError(
                "cannot verify the requeue window: a prior requeue entry has no timestamp")
        if now_dt - datetime.strptime(stamp.group(1), "%Y-%m-%d %H:%M") < window:
            raise TransitionError(
                f"requeued already at {stamp.group(1)} — once per directive per hour")


def splice(text: str, state: QueueState, *, source: str | None = None) -> str:
    """The text with `state` rendered over its first queue block.

    The block-only half of a write that does not move the status (the parent's
    spawn-mirror log line — store.append_log). Same guarantee as apply: nothing
    outside the <!-- queue:start -->...<!-- queue:end --> markers is touched.
    A text with no block gets one appended, matching apply's tail behaviour.

    `source` is a label (a path, typically) for guard_span's error message only —
    this function stays pure text in, text out; passing it does no I/O.
    """
    block = render(state)
    match = _BLOCK_RE.search(text)
    if match:
        guard_span(match, source=source, error_cls=TransitionError)
        return text[:match.start()] + block + text[match.end():]
    return text.rstrip("\n") + "\n\n" + block + "\n"


def check_transition(
    current: str | None, new: str, actor: str, *, branch: str | None = None, note: str | None = None,
    policy: str | None = None, delegated: bool = False, log: tuple[str, ...] = (),
    assigned_to: str | None = None, new_assigned_to: str | None = None,
    now: str | None = None, current_branch: str | None = None, cloud_reattach: bool = False,
    delegates: Callable[[], frozenset[str]]) -> None:
    if new not in STATUSES:
        raise TransitionError(f"unknown status {new!r}; use one of {STATUSES}")
    same_status_reassignment = (
        new == current and new_assigned_to is not None and new_assigned_to != assigned_to
    )
    # A row in ANY status may move only its Branch row — Review/Blocked was the
    # original shape (the bookkeeping write after work was rebuilt and merged
    # under a new branch name); this generalises it to a plain correction of a
    # wrong Branch row on any other status (2026-09-25: a directive's Branch
    # pointed at an empty branch while the real work sat on a differently named
    # one, and nothing short of a status round-trip could fix it). The shape is
    # allowed here; store.update_status verifies the target — merged for
    # Review/Blocked, merely pushed to a remote for every other status —
    # before letting the write through.
    same_status_branch_move = (
        new == current and branch is not None and branch != current_branch
    )
    if new not in _ALLOWED.get(current, set()) and not same_status_reassignment \
            and not same_status_branch_move:
        raise TransitionError(f"cannot move {current or 'no status'} -> {new}")
    if actor == CORE_ACTOR and not core_edge_ok(current, new, note):   # Core_Merge_Closes_Row WP1
        raise TransitionError(f"{current} -> {new} is refused for {actor!r}: it closes Review rows only, with a merge-gate note")
    # assigned_to is the row's assignee *before* this write, so an agent cannot name
    # itself and claim in one step - the same reason policy is never a parameter.
    self_claim = actor in SELF_CLAIMING and actor == assigned_to
    # The interactive claim (Interactive_Claim_Edge): an install Claude or
    # install-scoped Devin working the row by hand moves it to In progress
    # itself. The stamp is the install-scoped actor, a branch the caller
    # names, and the marked note - all three, so a bare "robert-claude", a
    # delegate (a delegate's name can never start with robert-claude- or sit
    # in INTERACTIVE_CLAIM_DEVIN), the tick, and unscoped agent actors stay
    # refused.
    interactive_claim = (
        (actor.startswith("robert-claude-") or actor in INTERACTIVE_CLAIM_DEVIN)
        and branch is not None
        and (note or "").startswith(INTERACTIVE_CLAIM_PREFIX + " ")
    )
    if (current, new) == ("Approved", "In progress") and actor != "dispatcher" \
            and actor not in HUMAN_ACTORS and not self_claim and not interactive_claim:
        raise TransitionError(
            f"Approved -> In progress happens when the queue dispatches the work; actor {actor!r} cannot set it"
        )
    # The rollback edge (Dispatch_Atomic): mirror of the claim above - the
    # dispatcher alone unclaims its own attempt; every other actor refuses.
    if (current, new) == ("In progress", "Approved") and actor != "dispatcher":
        raise TransitionError(
            f"In progress -> Approved is the dispatch rollback; actor {actor!r} cannot unclaim it"
        )
    if (current, new) == ("Queued", "In progress") and cloud_reattach and not (note or "").strip():
        raise TransitionError("cloud reattach needs a note naming the repair")
    if (current, new) == ("Queued", "In progress") and not interactive_claim and not cloud_reattach:
        raise TransitionError(
            f"Queued -> In progress is an interactive claim by an install Claude; "
            f"actor {actor!r} cannot make it"
        )
    human_only = (current, new) in _HUMAN_ONLY or new == "Superseded"
    if human_only and actor not in HUMAN_ACTORS and not _policy_approval(current, new, actor, policy):
        # A delegate carries Robert's stamp across these edges — Queued -> Approved,
        # Review/Blocked -> Done, a bounded Blocked -> Queued, (2026-09-25) the
        # Queued/Draft -> Review and Queued/Draft -> Done edges for work that
        # finished outside a dispatch, and (2026-09-28) In progress -> Done for a
        # merged dead run — and only when the caller vouches the install opted in
        # ([queue] delegate = true). The Done edges stay gated on the branch being
        # merged and, on the In progress edge, on the dead-run log read (both in
        # service.py before this runs); the legacy close and Superseded stay refused.
        delegated_stamp = (
            delegated and actor in delegates()
            and (current, new) in {("Queued", "Approved"), ("Review", "Done"), ("Blocked", "Done"),
                                   ("Queued", "Review"), ("Draft", "Review"),
                                   ("Queued", "Done"), ("Draft", "Done"), ("In progress", "Done")}
        )
        if (not delegated_stamp and delegated and actor in delegates()
                and (current, new) == ("Blocked", "Queued")):
            _delegate_requeue_check(now, note, log, assigned_to, new_assigned_to)
            delegated_stamp = True
        # robert-claude-<anything>: same rule as mark_done's own gate, and the
        # same two edges only - never widen this to approve()'s edges (Queued ->
        # Approved), never the legacy close (None -> Done), never
        # In progress -> Done, never Blocked -> Queued.
        install_claude_stamp = (
            actor.startswith("robert-claude-")
            and (current, new) in {("Review", "Done"), ("Blocked", "Done")}
        )
        # 2026-10-02 (Supersede_With_Evidence): an install Claude or an enabled
        # delegate may also carry Blocked/Review -> Superseded when the note
        # names the proof - a dispatched actor (devin, claude-cloud) never can.
        # Shape check only: service verifies the superseded_by: evidence
        # against the fetched merge target before the write. Every other
        # Superseded edge stays human-only.
        evidenced_supersede = (
            (actor.startswith("robert-claude-")
             or (delegated and actor in delegates()))
            and (current, new) in {("Blocked", "Superseded"), ("Review", "Superseded")}
            and (note or "").startswith("superseded_by: ")
        )
        core_merge_close = actor == CORE_ACTOR   # core_edge_ok above already proved edge and note shape
        if not delegated_stamp and not install_claude_stamp and not evidenced_supersede \
                and not core_merge_close and not _direction_answered(current, new, actor, note) \
                and not _auto_retry(current, new, actor, note, log):
            raise TransitionError(f"{current} -> {new} is Robert's call; actor {actor!r} cannot make it")
        # The auto-retry marker is the tick's own note; a delegate may not borrow it.
        if delegated_stamp and (note or "").startswith(AUTO_RETRY_MARKER):
            raise TransitionError(f"{current} -> {new} is Robert's call; actor {actor!r} cannot make it")
    if new == "Review" and not branch:
        raise TransitionError("Review needs a Branch (the branch holding the work)")
    if new == "Blocked" and not (note and note.strip()):
        raise TransitionError("Blocked needs a reason in note")
    if current is None and new == "Done" and not (note and note.strip()):
        raise TransitionError("legacy close needs a note citing the evidence (commit or ADR)")
    if current == "In progress" and new == "Done" and not (note and note.strip()):
        raise TransitionError("closing work that skipped Review needs a note citing the merge (PR or commit)")


def check_fields(state: QueueState) -> None:
    """Refuse a write to a block whose immutable fields are malformed.

    Parent and Depth are written when the file is created and never accepted as
    parameters, so a bad row can only arrive by hand-editing. It still parses -
    a bad row must never break scanning - but no status write may land until it
    is fixed, which is exactly how a malformed Status behaves today.
    """
    if type(state.depth) is not int or state.depth < 0:
        raise TransitionError(f"malformed Depth {state.depth!r}; want a non-negative integer")
    if state.parent is not None and ("/" in state.parent or "\\" in state.parent):
        raise TransitionError(
            f"malformed Parent {state.parent!r}; want a filename in the same docs/directives/"
        )
    if state.priority is not None and state.priority not in PRIORITY_BANDS:
        raise TransitionError(
            f"malformed Priority {state.priority!r}; want one of {PRIORITY_BANDS}"
        )
    if state.execute_on is not None and state.execute_on not in EXECUTE_ON:
        raise TransitionError(f"malformed Execute-On {state.execute_on!r}; want one of {EXECUTE_ON}")


def apply(
    text: str,
    new_status: str,
    actor: str,
    now: str,
    *,
    assigned_to: str | None = None,
    branch: str | None = None,
    base_branch: str | None = None,
    note: str | None = None,
    delegated: bool = False, cloud_reattach: bool = False,
    base_commit: str | None = None,
    head_commit: str | None = None,
    head_remote: str | None = None,
    depends_on: list[str] | None = None,
    source: str | None = None,
    delegates: Callable[[], frozenset[str]],
) -> str:
    if assigned_to is not None and assigned_to not in ASSIGNEES:
        raise TransitionError(f"unknown assignee {assigned_to!r}; use one of {ASSIGNEES}")
    # Normalize note: collapse newlines/tabs/runs of spaces to single spaces
    note = " ".join(note.split()) if note else note
    # Reject HTML comment markers in note, branch, base_branch
    if note and ("<!--" in note or "-->" in note):
        raise TransitionError("note must not contain HTML comment markers")
    if branch and ("<!--" in branch or "-->" in branch):
        raise TransitionError("branch must not contain HTML comment markers")
    if base_branch and ("<!--" in base_branch or "-->" in base_branch):
        raise TransitionError("base_branch must not contain HTML comment markers")
    # Reject table characters in branch, base_branch — they render a row (§3's table)
    if branch and ("|" in branch or "\n" in branch or "\r" in branch):
        raise TransitionError("branch must not contain table characters (| or a newline)")
    if base_branch and ("|" in base_branch or "\n" in base_branch or "\r" in base_branch):
        raise TransitionError("base_branch must not contain table characters (| or a newline)")
    if base_commit and ("<!--" in base_commit or "-->" in base_commit):
        raise TransitionError("base_commit must not contain HTML comment markers")
    if base_commit and ("|" in base_commit or "\n" in base_commit or "\r" in base_commit):
        raise TransitionError("base_commit must not contain table characters (| or a newline)")
    if head_commit and ("<!--" in head_commit or "-->" in head_commit):
        raise TransitionError("head_commit must not contain HTML comment markers")
    if head_commit and ("|" in head_commit or "\n" in head_commit or "\r" in head_commit):
        raise TransitionError("head_commit must not contain table characters (| or a newline)")
    if head_remote and ("<!--" in head_remote or "-->" in head_remote):
        raise TransitionError("head_remote must not contain HTML comment markers")
    if head_remote and ("|" in head_remote or "\n" in head_remote or "\r" in head_remote):
        raise TransitionError("head_remote must not contain table characters (| or a newline)")
    current = parse(text) or QueueState()
    check_fields(current)
    new_branch = branch or current.branch
    # `policy` is read from the existing block and never taken as a parameter: a
    # dispatched agent edits its own queue block by design, and a settable policy row
    # would let it authorise itself. It can only ever be written at creation.
    check_transition(current.status, new_status, actor, branch=new_branch, note=note,
                     policy=current.policy, delegated=delegated, log=current.log,
                     assigned_to=current.assigned_to, new_assigned_to=assigned_to,
                     now=now, current_branch=current.branch, cloud_reattach=cloud_reattach,
                     delegates=delegates)
    # A carried stamp logs the delegate's own name plus "(delegated)", so the
    # record shows Robert's stamp was carried, not given in person.
    shown = f"{actor} (delegated)" if delegated and actor in delegates() else actor
    if new_status == current.status and assigned_to and assigned_to != current.assigned_to:
        entry = f"{now} · {shown} · assignee {current.assigned_to or 'none'} -> {assigned_to}"
    else:
        entry = f"{now} · {shown} · {current.status or 'none'} → {new_status}"
    if note:
        entry += f" — {note}"
    block = render(
        QueueState(
            status=new_status,
            assigned_to=assigned_to or current.assigned_to,
            branch=new_branch,
            base_branch=base_branch or current.base_branch,
            policy=current.policy,
            depends_on=list(current.depends_on) if depends_on is None else list(depends_on),
            base_commit=base_commit or current.base_commit,
            parent=current.parent,
            depth=current.depth,
            phase=current.phase,
            model=current.model,
            escalated=current.escalated,
            agent_type=current.agent_type,
            persona=current.persona,
            pipeline=current.pipeline,
            head_commit=head_commit or current.head_commit,
            head_remote=head_remote or current.head_remote,
            kind=current.kind,
            priority=current.priority,
            execute_on=current.execute_on,
            log=current.log + (entry,),
        )
    )
    match = _BLOCK_RE.search(text)
    if match:
        guard_span(match, source=source, error_cls=TransitionError)
        return text[:match.start()] + block + text[match.end():]
    return text.rstrip("\n") + "\n\n" + block + "\n"


_DONE_WORDS = ("done", "complet", "resolved", "retroactive", "supersed", "verified", "implemented")


def legacy_bucket(explicit_status: str) -> str:
    """Map a free-text legacy Status to a display bucket (read-only; never dispatched)."""
    low = explicit_status.lower()
    if any(word in low for word in _DONE_WORDS):
        return "Done (legacy)"
    if "ready for" in low or "queued" in low:
        return "Queued (legacy)"
    return "Unknown (legacy)"
