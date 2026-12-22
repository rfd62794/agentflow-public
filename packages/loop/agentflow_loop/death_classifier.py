"""Death classifier: code decides why a run died and what happens next.

docs/directives/Death_Classifier_Policy_Directive.md (determinism research
proposal #2, docs/notes/2026-09-25-determinism-research.md). Until now a
dispatched run that exited without reporting spent a full `claude -p` call every
time: headless.py's "exited" task asked a model to read the log tail and name
the cause. The signature table below names the deaths the harness has already
seen; first match wins, root cause before consequence - the same ordering
discipline as scorecard.CAUSES, which stays a different consumer (it classifies
historical queue-log notes, this one a live dead run's log tail plus the
worktree facts a caller already has).

Pure, on precheck.py's seam pattern: classify() gets the log tail (the caller
reads the last precheck.LOG_TAIL_CHARS) and a dict of worktree facts; nothing
here derives state from the filesystem or git. The record writers take their
file path from the caller for the same reason - the module owns the record
SHAPE (death_events.jsonl / unknown_signatures.jsonl, both beside runs.jsonl),
the caller owns where state lives.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agentflow_loop import death_signals_sigterm


@dataclass(frozen=True)
class Signature:
    name: str                     # a scorecard.CAUSES-shaped slug, but this table is independent
    pattern: re.Pattern           # matched against the log tail
    facts: tuple[str, ...] = ()   # worktree facts that must also hold; () = log-only


@dataclass(frozen=True)
class Policy:
    action: str                   # "salvage_wip" | "requeue" | "reroute_install" | "block_human"
    max_requeues: int = 0         # per directive, lifetime; 0 = never auto-requeue
    note_template: str = ""       # the canned Status-log note, {reason} filled from the signature
    limit_death: bool = False     # lane_limit: its own requeue count, WIP salvaged first


#: A facts-only signature carries no log constraint - the fact alone is the
#: signature (the work the run died over is the evidence, not its last words).
_ANY_LOG = re.compile(r"[\s\S]*")

#: The refusal is a death signature only as the tail's LAST act. The bare
#: "rejected a tool call" prefix covers smart-mode's full "rejected a tool call
#: that requires confirmation" and the clipped near-variant printed without the
#: reason - the same death class (2026-09-28, mail #1073/#1074). What may follow
#: the rejection's own line: blank lines, more rejections (a refusal-death often
#: ends in a wall of them) and "sse stream error" transport noise - never real
#: output. A rejection the run worked past is not the death (Economics_Report
#: went another 25 minutes after one) - the same end-anchor runner.diagnose_log
#: applies to a whole dispatch log.
_REFUSAL_TAIL = re.compile(
    r"rejected a tool call[^\n]*"
    r"(?:\n[ \t]*|\n[^\n]*(?:rejected a tool call|sse stream error)[^\n]*)*"
    r"\s*$")

#: The seed table, from the deaths of 2026-09-25. Order is the matching order:
#: first hit wins, so a refusal that also left uncommitted work is the refusal.
SIGNATURES: tuple[Signature, ...] = (
    Signature("refused_confirmation", _REFUSAL_TAIL),
    Signature("host_restart",
              # the marker boot_reconcile appends to a lost run's dispatch log
              re.compile(r"\[lost-at-boot\] host restarted")),
    # facts-only: lane_deaths.facts sets it for a recorded provider-limit death,
    # and never while [limits] lane_block_dry_run is on
    Signature("lane_limit", _ANY_LOG, ("lane_limit_requeue",)),
    Signature("daily_quota",
              re.compile(r"(?=[\s\S]*agent_stopped)(?=[\s\S]*quota_exhausted)", re.I)),
    Signature("precheck_timeout",
              # the exact string precheck.review writes for a review-check timeout
              re.compile(r"pre-check timed out; not a failure")),
    Signature("antigravity_print_timeout",
              # the exact string antigravity_run writes for its own wall-clock
              # kill of agy - agy's --print-timeout is suspected unreliable upstream
              re.compile(r"antigravity: killed after \d+s wall-clock timeout")),
    Signature("sandbox_denied_merge",
              re.compile(r"(?=[\s\S]*Exec\(git (?:merge|cherry-pick))"
                         r"(?=[\s\S]*(?:denied|refused|rejected|not permitted|not allowed))", re.I)),
    Signature("prepush_hook_death",
              re.compile(r"(?=[\s\S]*pre-push)(?=[\s\S]*(?:hook|rejected))", re.I)),
    # after every refusal-class signature: a refusal that also mentions the
    # cap stays the refusal (first hit wins)
    Signature("setup_hardlink_cap",
              # the Windows hard-link cap surfaces three ways: uv's verb, the
              # bare error number ('supports. (os error 1142)'), and the
              # cause class runner stamps on a spent retry
              re.compile(r"os error 1142|failed to hardlink|\[setup-hardlink\]", re.I)),
    # cloud session deaths (agentflow_loop.cloud_agents.dead.mark_dead): the
    # poller's own log line carries the cause in brackets; they sit after
    # setup_hardlink_cap and before the facts-only entries
    Signature("cloud_expired", re.compile(r"\[cloud_expired\]")),
    Signature("cloud_timeout", re.compile(r"\[cloud_timeout\]")),
    Signature("cloud_quota", re.compile(r"\[cloud_quota\]")),
    Signature("stale_tracking_branch", _ANY_LOG, ("tracks_default_branch",)),
    Signature("stale_base_conflict",
              re.compile(r"conflict|CONFLICT|rebase", re.I), ("stale_base",)),
    Signature("uncommitted_at_death", _ANY_LOG, ("uncommitted",)),
    # Death_Silent_Exit_And_Sandbox_Needs (2026-10-10): the launch and worktree
    # deaths sit after uncommitted_at_death so a dirty worktree still wins its
    # salvage; the silent_exit pair splits one cause in two because
    # Signature.facts is AND-only - exit 0 OR a missing record, both on a log
    # cut mid-line.
    Signature("launch_failed_path",
              re.compile(r"WinError 267|The directory name is invalid"
                         r"|WinError 3\b|cannot find the path")),
    Signature("worktree_deleted_midrun",
              re.compile(r"was deleted mid-run|not a git repository"
                         r"|fatal: cannot change to")),
    Signature("silent_exit_zero", _ANY_LOG,
              ("log_ended_midline", "exit_code_zero")),
    Signature("silent_exit_norecord", _ANY_LOG,
              ("log_ended_midline", "exit_record_missing")),
    # Dead_Run_Cause_Classifier (2026-10-11): the SIGTERM pair sits last - a
    # refusal or a dirty worktree still wins over the kill.
    *death_signals_sigterm.SIGNATURE,
)

#: The silent exit's shared policy, named once because Signature.facts is
#: AND-only and the cause therefore occupies two table entries.
_SILENT_EXIT_POLICY = Policy(
    "requeue", max_requeues=1,
    note_template="death-classifier: {reason} - the agent exited without "
                  "reporting (exit 0 or no exit record, log cut mid-line); "
                  "requeued once; a second silent death blocks")

#: cause -> what happens next. A refused command is a directive-text problem,
#: not a transient one; a quota is per-install; a precheck timeout is never a
#: block (precheck.py's 2026-09-25 fix - Observed_Capacity_Guard's suite simply
#: needed longer); a hook death or stale tracking leaves real work to salvage.
POLICIES: dict[str, Policy] = {
    "refused_confirmation": Policy(
        "block_human",
        note_template="death-classifier: {reason} - a tool call needing confirmation ended the "
                      "run; the directive text or its ## Sandbox needs list must change"),
    "host_restart": Policy(
        "requeue", max_requeues=1,
        note_template="death-classifier: {reason} - the host shut down or restarted "
                      "under the run; WIP checkpointed, requeued once"),
    "lane_limit": Policy(
        "requeue", max_requeues=3, limit_death=True,
        note_template="death-classifier: {reason} - the provider limit ended the run; "
                      "the lane block is recorded, requeued (at most 3 times)"),
    "daily_quota": Policy(
        "reroute_install",
        note_template="death-classifier: {reason} - the daily quota is exhausted; reroute to "
                      "the sibling install or wait for the reset"),
    "precheck_timeout": Policy(
        "requeue", max_requeues=1,
        note_template="death-classifier: {reason} - the review pre-check timed out, which is "
                      "not a failure; requeued once"),
    "antigravity_print_timeout": Policy(
        "requeue", max_requeues=1,
        note_template="death-classifier: {reason} - agy's own --print-timeout may not have "
                      "fired (google-antigravity/antigravity-cli#548); requeued once"),
    "sandbox_denied_merge": Policy(
        "block_human",
        note_template="death-classifier: {reason} - the sandbox refused a git merge/cherry-pick; "
                      "a human/Claude adds a ## Sandbox needs grant or drops the merge"),
    "prepush_hook_death": Policy(
        "salvage_wip",
        note_template="death-classifier: {reason} - a pre-push hook ended the run; the "
                      "worktree's commits are real - salvaged, not discarded"),
    "setup_hardlink_cap": Policy(
        "requeue", max_requeues=1,
        note_template="death-classifier: {reason} - the Windows hard-link cap "
                      "cleared by retry in copy mode; requeued once"),
    "cloud_expired": Policy(
        "requeue", max_requeues=1,
        note_template="death-classifier: {reason} - the cloud session expired "
                      "before finishing; requeued once, the row may then run local"),
    "cloud_timeout": Policy(
        "requeue", max_requeues=1,
        note_template="death-classifier: {reason} - no 'finished' within the "
                      "timeout; requeued once, the row may then run local"),
    "cloud_quota": Policy(
        "block_human",
        note_template="death-classifier: {reason} - the plan quota is spent; "
                      "a person or Claude decides"),
    "stale_tracking_branch": Policy(
        "salvage_wip",
        note_template="death-classifier: {reason} - the branch tracks the default branch, not "
                      "its own directive remote; salvaged rather than lost"),
    "stale_base_conflict": Policy(
        "block_human",
        note_template="death-classifier: {reason} - the recorded base is no longer an ancestor "
                      "of the base tip and the run hit conflicts; a human rebases"),
    "uncommitted_at_death": Policy(
        "salvage_wip",
        note_template="death-classifier: {reason} - the run died with uncommitted work; "
                      "salvaged rather than lost"),
    "launch_failed_path": Policy(
        "requeue", max_requeues=2,
        note_template="death-classifier: {reason} - the launch died on a bad "
                      "worktree path before any work; requeued"),
    "worktree_deleted_midrun": Policy(
        "requeue", max_requeues=1,
        note_template="death-classifier: {reason} - the worktree vanished under "
                      "the run (janitor race); the branch is intact; requeued once"),
    # silent_exit_zero and silent_exit_norecord share this one policy object.
    "silent_exit_zero": _SILENT_EXIT_POLICY,
    "silent_exit_norecord": _SILENT_EXIT_POLICY,
    # sigterm_killed_log and sigterm_killed_exit share the satellite's policy.
    **{s.name: death_signals_sigterm.POLICY for s in death_signals_sigterm.SIGNATURE},
}

#: The typed pause/resume half of a death record (the portability note's item
#: 1, LangGraph's interrupt shape): resume_hint is why the action is safe,
#: expected_resume what a human/Claude approving the next step should expect.
_RESUME: dict[str, tuple[str, str]] = {
    "salvage_wip": ("the worktree's commits are real; salvage then requeue", "requeue"),
    "requeue": ("the death is transient; the requeue already landed", "dispatch"),
    "reroute_install": ("the quota is per-install; the sibling install can run it",
                        "dispatch on the sibling install"),
    "block_human": ("the fix needs a human/Claude decision first", "human decision"),
}


def requeue_markers() -> tuple[str, ...]:
    """The Blocked-note prefix every requeue-policy cause writes:
    ``death-classifier: <name> `` for each POLICIES entry whose action is
    ``requeue``. queue_bookkeeping's step (c) matches a row's last Blocked
    note against these - the causes that clear by themselves, taken from the
    one table that owns them so a new requeue policy needs no second edit.
    ``block_human``, ``salvage_wip`` and ``reroute_install`` actions never
    produce a marker here: their rows are not for a tick to requeue."""
    return tuple(f"death-classifier: {name} "
                 for name, policy in POLICIES.items()
                 if policy.action == "requeue")


def classify(log_tail: str, facts: dict) -> Signature | None:
    """The first signature whose pattern matches the log tail and whose required
    facts all hold. None means nothing recognised the death - the caller falls
    back to the model task unchanged."""
    for sig in SIGNATURES:
        if not sig.pattern.search(log_tail or ""):
            continue
        if all(facts.get(f) for f in sig.facts):
            return sig
    return None


def action_for(signature: Signature) -> Policy:
    """The policy for a classified signature. An unmapped name blocks for a
    human - the safe default for a signature no policy was written for."""
    return POLICIES.get(signature.name) or Policy(
        "block_human",
        note_template="death-classifier: {reason} - recognised but no policy written; "
                      "a human decides")


def _append(path: Path, name: str, record: dict) -> dict:
    """One stamped line via the registry (ledgers.append_path): `v` + `ts`
    land beside the caller's fields. The record dict is returned even when
    the write itself could not land."""
    from agentflow_loop import ledgers
    return ledgers.append_path(path, name, record) or record


def record_death(path, *, repo: str, directive: str, signature: Signature, policy: Policy,
                 at: datetime | None = None, extra: dict | None = None) -> dict:
    """One line of death_events.jsonl (beside runs.jsonl), one per classified
    death: why the run died, the action applied, and the resume fields nudge
    and the beat read. `extra` merges additive keys - the caller's .exit.json
    fields (exit_code, exited_at, peak_working_set_mb, free_ram_gb_at_death):
    the module owns the record's shape, the caller owns where it read them."""
    resume_hint, expected_resume = _RESUME.get(policy.action, ("", ""))
    record = {
        "at": (at or datetime.now()).isoformat(timespec="seconds"),
        "repo": repo,
        "directive": directive,
        "signature": signature.name,
        "cause": signature.name,
        "action": policy.action,
        "note": policy.note_template.format(reason=signature.name),
        "resume_hint": resume_hint,
        "expected_resume": expected_resume,
    }
    record.update({k: v for k, v in (extra or {}).items() if k not in record})
    return _append(Path(path), "dispatch_logs/death_events", record)


def record_unknown(path, *, repo: str, directive: str, diagnosis: str,
                   log_tail: str, facts: dict, free_hint: str | None = None,
                   at: datetime | None = None) -> dict:
    """One line of unknown_signatures.jsonl: the model fallback's one-line
    diagnosis beside the inputs that produced it. This is input for a
    human/Claude deciding whether a new seed signature is worth adding - an
    unknown is never auto-promoted into the table.

    `free_hint` (Free_Lane_Ramp's blocked-classify, at gated+) is the free
    lane's label riding along as evidence for that human - it never enters
    classify() itself."""
    record = {
        "at": (at or datetime.now()).isoformat(timespec="seconds"),
        "repo": repo,
        "directive": directive,
        "diagnosis": diagnosis,
        "log_tail": log_tail,
        "facts": dict(facts or {}),
    }
    if free_hint:
        record["free_hint"] = free_hint
    return _append(Path(path), "dispatch_logs/unknown_signatures", record)
