"""One queue row's work for the tick's queue step (moved out of queue.py).

`work_row` is the row body `queue_maintenance` runs for each ring unit: the
dead-run / lost-spawn judgement for In progress rows, the landed probe and
auto-retry for Blocked rows, and the gated dispatch for Approved ones. It takes
its pass context explicitly so the same body runs inline (the pre-slice path)
or in a bounded worker (Flow_Tail_Guarantee live mode).
"""

from __future__ import annotations

from directive_queue_mcp import repo_guard, runner, scanner as _qscanner
from directive_queue_mcp.queue_block import HOST_SCOPED, SELF_CLAIMING, interactive_claimed

from agentflow_loop import gate_log, hardware_alerts, harness_rows, liveness, lost_spawn,     messages, refusals, tick_watchdog
from agentflow_loop.cloud_agents import ledger as cloud_ledger
from agentflow_loop.messages import Message
from agentflow_loop.pulse_steps import (
    AUTO_RETRY_PREFIX, LANDED_NOTE, LANDED_PROBE_MAX, RUN_SILENT_MIN,
    _already_landed, _auto_retry_cause, _backfill_base, _foreign_claim,
    _label, _last_approved_at, _log, _merge_evidence, _merged_review,
    _own_stale_claim, _reap_dead_tree, _stale_before_approval, _wip_note, _wip_segment)
from agentflow_loop.pulse_steps import refusal_block
from agentflow_loop.pulse_steps.queue_slices import _LATE_DISPATCHED
from agentflow_loop.run_alive import run_alive


class _Revoked(Exception):
    """An abandoned row tried to start a new side effect."""


def _check_revoked(rc: dict) -> None:
    if rc.get("revoked"):
        raise _Revoked("row abandoned: no new side effect may start")


def _cloud_final(run: dict) -> str:
    return str((run or {}).get("final_status") or "").strip().lower()


def _record_result(out: dict, result: dict, repo: str, file: str) -> None:
    (out["errors"] if "error" in result
     else out["surfaced"] if result.get("status") == "Review"
     else out["blocked"]).append(f"{repo}/{file}")


def _reap_closed_cloud_row(settings, deps, d, run: dict, repo: str, file: str,
                           rc: dict, out: dict, now) -> None:
    """Move an In progress row whose cloud session already has a closing
    ledger row. session_watch is the only writer of that row; this sweep only
    applies its outcome. An open cloud session never reaches here."""
    final = _cloud_final(run)
    session = str(run.get("provider_session_id") or "unknown-session")
    if final in ("succeeded", "finished"):
        # Success is still a claim until the queue's own merge evidence proves
        # where the work landed - the same merged/Review path a dead local run
        # takes. Unknown evidence moves nothing; unmerged evidence falls
        # through to the ordinary Blocked write below.
        if rc["landed"] < LANDED_PROBE_MAX and not getattr(d, "base_commit", None):
            rc["landed"] += 1
            _backfill_base(deps, repo, file, out)
        result = _merged_review(deps, repo, file)
        if result is not None and "unknown" in result:
            out["merge_unknown"].append(
                f"merge evidence unknown for {repo}/{file}: {result['unknown']}")
            return
        if result is not None:
            _record_result(out, result, repo, file)
            return
    cause = (f"cloud-devin session {session} closed final_status={final or 'unknown'}; "
             f"started {run.get('started')}")
    _check_revoked(rc)
    wip = _wip_segment(
        settings, repo, file,
        getattr(d, "queue_branch", None) or getattr(d, "branch", None),
        now)
    result = deps.set_status(repo, file, "Blocked", "In progress",
                             note=_wip_note(cause, wip))
    _record_result(out, result, repo, file)


def work_row(ctx, d, out, rc, deps):
    """ctx: settings, now, last_runs, dispatch_ok, notify_fn of this pass."""
    settings, now, last_runs = ctx.settings, ctx.now, ctx.last_runs
    dispatch_ok, notify_fn = ctx.dispatch_ok, ctx.notify_fn
    repo = getattr(d, "repo", None)
    path = getattr(d, "path", None)
    file = _qscanner.queue_name(path) if path is not None else None
    status = _label(d)
    if not repo or not file:
        return
    tick_watchdog.note_step(f"queue row {file}")

    if status == "In progress":
        # An interactive claim (an install Claude working the row by hand)
        # has no run record by construction - its claim is the marker on the
        # newest In progress entry, and this sweep only judges dispatch
        # records. A later dispatch appends its own entry and the marker
        # stops being newest, so this skip can never hide a real run.
        if interactive_claimed(getattr(d, "queue_log", ()) or ()):
            return
        run = last_runs.get((repo.lower(), file.lower()))
        if not run:
            # Lost-spawn, the no-record half (Lost_Spawn_Sweep, plan G6):
            # this install's own dispatch claim went In progress and the
            # dispatch died before it could record a run - the shape the
            # #1111 rework row sat in. Hands off when anything else could
            # still explain it: a supervisor-owned devin session (a
            # missing runs.jsonl line proves nothing there), a pending
            # dispatch marker, or a claim not provably this install's own
            # and past the phantom grace.
            if str(getattr(d, "assigned_to", "") or "").startswith("devin"):
                verdict = liveness.devin_record_verdict(repo, file)
                if verdict is not None and verdict[0]:
                    return
            claim = _own_stale_claim(
                getattr(d, "queue_log", ()) or (),
                getattr(settings, "name", ""), now,
                lost_spawn.STALE_CLAIM_S)
            if claim is not None and not lost_spawn.marker_pending(
                    getattr(settings, "state_dir", None), repo, file):
                lost_spawn.requeue(
                    deps, repo, file,
                    f"{lost_spawn.CAUSE}: claimed {claim}; the dispatch "
                    "never recorded a run", out)
            return
        # Only this install's own claim is ours to judge. A row another install
        # dispatched (or claimed by hand after our last run) is read-only here: our
        # runs.jsonl and Devin's sessions.db only hold OUR older runs of it, and on
        # 2026-09-24 those stale refusals Blocked the Tower's live Fastpath_Events
        # run twice from the laptop.
        if _foreign_claim(getattr(d, "queue_log", ()) or (), run,
                          getattr(settings, "name", "")):
            return
        # A cloud row is pid 0 by design: pid and dispatch-log liveness are
        # local-process probes it can never satisfy. While its ledger session
        # is open the sweep leaves it untouched; once session_watch appends
        # the closing row, that row's final_status decides the queue move.
        if cloud_ledger.is_cloud_run(run):
            if not _cloud_final(run):
                return
            _reap_closed_cloud_row(settings, deps, d, run, repo, file, rc, out, now)
            return
        # A devin run's liveness is the supervisor's call, not the pid's:
        # a --resume relaunch is a new process nobody recorded, so a dead
        # recorded pid is normal mid-recovery. An opencode run keeps the row's
        # devin assignee, so the run's own agent keeps it off this path: an older
        # devin record must never reap its live pid.
        if str(getattr(d, "assigned_to", "") or "").startswith("devin") \
                and run.get("agent") not in runner.OPENCODE_AGENTS:
            verdict = liveness.devin_record_verdict(repo, file)
            if verdict is not None:
                owned, note = verdict
                if owned:
                    return
                # The verdict is terminal but the recorded pid's tree can
                # outlive it by minutes (devin.exe + MCP children): reap it
                # in the same pass so `runs` stops counting the corpse and
                # the dispatch slot frees now. Salvage still runs below.
                _check_revoked(rc)
                _reap_dead_tree(settings, deps, run)
                # A dead run whose branch already merged surfaces in Review,
                # not Blocked - the merge is the evidence the work finished.
                # The merged check reads none without a recorded Base commit:
                # backfill it first, once and inside the probe budget.
                if rc["landed"] < LANDED_PROBE_MAX \
                        and not getattr(d, "base_commit", None):
                    rc["landed"] += 1
                    _backfill_base(deps, repo, file, out)
                result = _merged_review(deps, repo, file)
                if result is not None and "unknown" in result:
                    # An unverifiable merge state moves nothing: log the
                    # reason and leave the row for a tick that can measure.
                    out["merge_unknown"].append(
                        f"merge evidence unknown for {repo}/{file}: "
                        f"{result['unknown']}")
                    return
                if result is None:
                    # Checkpoint the worktree to wip/<slug> on origin before
                    # the Block so the work survives this machine.
                    _check_revoked(rc)
                    wip = _wip_segment(
                        settings, repo, file,
                        getattr(d, "queue_branch", None) or getattr(d, "branch", None),
                        now)
                    result = deps.set_status(repo, file, "Blocked", "In progress",
                                             note=_wip_note(note, wip))
                (out["errors"] if "error" in result
                 else out["surfaced"] if result.get("status") == "Review"
                 else out["blocked"]).append(f"{repo}/{file}")
                return
        try:
            alive = run_alive(run, pid_check=deps.pid_alive)
        except (TypeError, ValueError):
            alive = False
        if alive:
            return
        # Lost-spawn, the record half: the recorded pid is gone and every
        # log has been quiet past LOST_SPAWN_MIN (10 min, the directive's
        # bound - shorter than the dead-run sweep's 20 because a run that
        # never produced output has nothing to be "quiet" about). A run
        # whose log never grew is the lost spawn - requeued through the
        # guard path; one that left output stays a dead run and keeps the
        # diagnose+Block path below untouched.
        if liveness.recently_active(run.get("log"), repo, file, now,
                                    lost_spawn.LOST_SPAWN_MIN):
            return
        if lost_spawn.is_lost(run, now):
            # Lost spawn unless merged/unmeasurable (dead-run path below).
            if not getattr(d, "base_commit", None):
                _backfill_base(deps, repo, file, out)
            if _merge_evidence(deps, repo, file, "merged_branch_sha")[0] \
                    not in ("merged", "unknown"):
                lost_spawn.requeue(deps, repo, file,
                                   lost_spawn.note_for(run), out)
                return
        # A dead pid is not proof the work stopped: a resumed session is a new process
        # nobody recorded, and it writes <session>-resume*.log rather than the
        # dispatch log. Require silence in every log the run could be writing.
        if liveness.recently_active(run.get("log"), repo, file, now, RUN_SILENT_MIN):
            return
        cause = deps.diagnose_run(repo, file, run.get("log"))
        _check_revoked(rc)
        refusals.record(repo, file, run.get("log"))
        what = cause or f"run pid {run.get('pid')} is gone and the directive never moved"
        note = f"{what}; started {run.get('started')}"
        # A dead run whose branch already merged surfaces in Review, not
        # Blocked - the merge is the evidence the work finished. The merged
        # check reads none without a recorded Base commit: backfill it
        # first, once and inside the probe budget.
        if rc["landed"] < LANDED_PROBE_MAX and not getattr(d, "base_commit", None):
            rc["landed"] += 1
            _backfill_base(deps, repo, file, out)
        result = _merged_review(deps, repo, file)
        if result is not None and "unknown" in result:
            # Same contract as the devin path above: unknown moves nothing,
            # logged once and skipped until a tick can measure it.
            out["merge_unknown"].append(
                f"merge evidence unknown for {repo}/{file}: "
                f"{result['unknown']}")
            return
        if result is None:
            # The dead pid means smart-kill's autosave never ran: checkpoint
            # the worktree to wip/<slug> on origin before the Block so the
            # work survives this machine (Small_Fixes_3's salvage, widened
            # 2026-09-30 to the local-only-commit case, ffd3047e).
            _check_revoked(rc)
            wip = _wip_segment(
                settings, repo, file,
                getattr(d, "queue_branch", None) or getattr(d, "branch", None),
                now)
            result = deps.set_status(repo, file, "Blocked", "In progress",
                                     note=_wip_note(note, wip))
        (out["errors"] if "error" in result
         else out["surfaced"] if result.get("status") == "Review"
         else out["blocked"]).append(f"{repo}/{file}")

    elif status == "Blocked":
        # A row can reach Blocked by any road (a dispatcher stale-branch
        # Block, a Review pre-check bounce, a human) and still have its work
        # land on main afterwards; nothing re-examined it before
        # (2026-09-30: four rows sat Blocked until Robert closed them by
        # hand). Probe first - bounded, skipped once it already surfaced -
        # before any auto-retry burns a redispatch for finished work.
        if rc["landed"] < LANDED_PROBE_MAX and not _already_landed(d):
            rc["landed"] += 1
            # The landed probe's verdict reads none without a recorded
            # Base commit: backfill it first, once per row that lacks one.
            if not getattr(d, "base_commit", None):
                _backfill_base(deps, repo, file, out)
            kind, sha, reason = _merge_evidence(deps, repo, file, "landed_sha")
            if kind == "unknown":
                # Unverifiable is neither landed nor dead: log the reason
                # and skip - never a Review write, never an auto-retry on
                # work whose merge state the queue cannot see (the
                # 2026-10-03 flip moved exactly this shape to Review).
                out["merge_unknown"].append(
                    f"merge evidence unknown for {repo}/{file}: {reason}")
                return
            if kind == "merged":
                result = deps.set_status(repo, file, "Review", "Blocked",
                                         note=f"{LANDED_NOTE} {sha}")
                (out["errors"] if "error" in result
                 else out["surfaced"]).append(f"{repo}/{file}")
                return
        cause = _auto_retry_cause(d, now, getattr(deps, 'branch_has_commits', None))
        if cause is None:
            return
        note = f"{AUTO_RETRY_PREFIX} {cause}"
        result = deps.set_status(repo, file, "Queued", "Blocked", note=note)
        if "error" not in result:
            result = deps.set_status(repo, file, "Approved", "Queued", note=note)
        if "error" in result:
            out["errors"].append(f"{repo}/{file}: auto-retry refused: {result['error']}")
            return
        out["retried"].append(f"{repo}/{file}")
        # The retry lands Approved, so the ordinary dispatch below picks it up
        # under the same concurrency limit as any other approved directive.
        status = "Approved"

    if status == "Approved":
        assigned_to = getattr(d, "assigned_to", None)
        if getattr(d, "policy", None) == "judgment" or assigned_to in SELF_CLAIMING:
            return          # judgment rows answer via judgment_pass; claude-cloud self-starts
        # An Approved row host-scoped to a sibling install is that install's
        # work; so is an install-excluded repo's row - offerable() drops it
        # before any dispatch work, so the tick skips it quietly rather than
        # logging "dispatch refused" every pass. The redispatch refusal is
        # unchanged - an unconfigured install name matches nothing, deferring
        # everywhere. Also covers the dead-pid diagnose-and-Block path below:
        # it reads this install's OWN runs.jsonl, which can hold a stale
        # record for a directive rescoped to another install's name.
        install = getattr(settings, "name", "")
        scoped_to = HOST_SCOPED.get(assigned_to or "")
        if (scoped_to is not None and scoped_to != install) or not dispatch_ok \
                or rc["running"] >= hardware_alerts.agent_cap(settings, now) \
                or not repo_guard.offerable([d], install=install or None, actor="agentflow-tick"):
            return
        # A harness row (default: AgentFlow) is held for external work
        # unless it is a blocker (Priority urgent) or a person approved it.
        # Held, never written: the row stays Approved and a human or
        # overseer approve releases it. A row carrying no queue log at all
        # keeps the old path - a real Approved row always has its entry.
        if getattr(d, "queue_log", None) and not harness_rows.auto_work_allowed(
                settings, d, harness_rows.people()):
            _check_revoked(rc)
            gate_log.note(getattr(settings, "state_dir", None),
                          f"harness-held: {repo}/{file}",
                          "not a blocker and not approved by a person",
                          lambda line: _log(settings, line))
            out["held"].append(f"{repo}/{file}")
            out["held_reasons"][f"{repo}/{file}"] = \
                ["AgentFlow row held: not a blocker and not approved by a person"]
            return
        _check_revoked(rc)
        gate_log.clear(getattr(settings, "state_dir", None),
                       f"harness-held: {repo}/{file}")   # re-log a later hold
        run = last_runs.get((repo.lower(), file.lower()))
        if run:
            cloud_run = cloud_ledger.is_cloud_run(run)
            if cloud_run:
                # Neither an open nor a closed cloud row is evidence about a
                # local pid: skip the dead-pid diagnosis below and let the
                # dispatch itself answer. Its ledger dedup holds an open
                # session as `already live`; a closed one is prior-attempt
                # history and may be redispatched.
                pass
            else:
                try:
                    if run_alive(run, pid_check=deps.pid_alive):
                        return
                except (TypeError, ValueError):
                    pass
            # A dead-pid record is known-bad history, not a fresh start:
            # when the branch provably holds no commits, diagnose and Block
            # it the way the "In progress" branch does instead of burning a
            # dispatch cycle every tick redispatching it. Same guard as
            # _auto_retry_cause: the probe only runs on a named branch, any
            # failure reads as no work, and a branch already holding commits
            # is finished work - that one still falls through to redispatch.
            branch = getattr(d, "queue_branch", None) or getattr(d, "branch", None)
            head = getattr(deps, "branch_has_commits", None)
            no_work = False
            if branch and head is not None:
                try:
                    no_work = not head(repo, branch)
                except Exception:                            # noqa: BLE001
                    no_work = True
            if no_work and not cloud_run:
                queue_log = getattr(d, "queue_log", ()) or ()
                # Cross-install protection, the same _foreign_claim the "In
                # progress" branch uses (built after the 2026-09-24
                # Fastpath_Events incident): a claim naming another install,
                # or any claim newer than our own dead run, means our
                # runs.jsonl record describes an older, already-finished
                # attempt - never evidence this Approved row is dead now.
                if _foreign_claim(queue_log, run, install):
                    return
                # This install's own record can still predate the row's
                # latest Approved stamp (a re-approval/auto-retry after our
                # dead attempt): that record is stale history too, not
                # evidence about the current approval. It must not eat the
                # redispatch either - it falls through to the launch below.
                if not _stale_before_approval(run, _last_approved_at(queue_log)):
                    cause = deps.diagnose_run(repo, file, run.get("log"))
                    _check_revoked(rc)
                    refusals.record(repo, file, run.get("log"))
                    what = cause or f"run pid {run.get('pid')} is gone and the directive never moved"
                    note = f"{what}; started {run.get('started')}"
                    result = deps.set_status(repo, file, "Blocked", "Approved",
                                             note=note[:300])
                    (out["errors"] if "error" in result else out["blocked"]).append(
                        f"{repo}/{file}")
                    return
        gated = bool(getattr(d, "depends_on", None))
        if gated:
            # A gate that cannot be evaluated fails closed: holding costs a tick,
            # dispatching a gated directive early breaks the ordering Robert set.
            try:
                held = deps.unmet(repo, file)
            except Exception as exc:
                out["errors"].append(f"{repo}/{file}: gate check failed: {exc}")
                return
            if held:
                out["held"].append(f"{repo}/{file}")
                out["held_reasons"][f"{repo}/{file}"] = [str(x) for x in held]
                return
        if f"{repo}/{file}" in _LATE_DISPATCHED:
            return                  # launched by an abandoned worker: its run is landing
        result = deps.redispatch(repo, file)
        if "held" in result:
            # The admission gate inside _dispatch held it (capacity/RAM/
            # budget changed between this tick's check and the launch):
            # a hold is not a failure — it joins the dependency holds, is
            # retried on every pass, and is named in the beat report.
            out["held"].append(f"{repo}/{file}")
            out["held_reasons"][f"{repo}/{file}"] = \
                [str(x) for x in result.get("held") or []] or ["admission hold"]
        elif "error" in result:
            # A deterministic refusal (sandbox grants, directive lint)
            # cannot pass on retry: Block the row once instead of
            # refusing the identical dispatch every pass.
            if not refusal_block.block_refused(deps, repo, file,
                                               result["error"], out):
                # The reason goes in the log: a bare file name hid a refusal for two days.
                out["errors"].append(f"{repo}/{file}: dispatch refused: {result['error']}")
        else:
            out["dispatched"].append(f"{repo}/{file}")
            rc["running"] += 1
            if gated and notify_fn:
                _check_revoked(rc)
                messages.deliver(notify_fn, Message(
                    sender=messages.sender_of(settings), category="fyi",
                    what=f"{repo}: {file} unblocked - dispatching",
                    affects="its dependencies merged"))
