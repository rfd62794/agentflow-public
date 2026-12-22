"""The pulse step registry and the helpers the tick's steps share.

Step 3 of `docs/superpowers/specs/2026-09-24-layered-architecture.md` (section 5,
Open/Closed: "new pulse behaviour is a new registered step"): each module under
`pulse_steps/` contributes its step(s) through `register_steps`, and `tick.run`
invokes them by name through `run_step` in the same order it called them
directly. The registry is built once at import time - never lazily - so the
run's ordering cannot become dependent on when a module first happened to load.

The private helpers below moved out of `tick.py` unchanged (the directive's
shared-utilities rule): they are glue the registered steps and the runner both
reach for, not steps in their own right.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Callable

from agentflow_loop import act, dead_run_wip, inbox, messages, tick_watchdog, wip
from agentflow_loop.messages import Message
from agentflow_loop.pulse_steps.claims import (  # noqa: F401  re-exported
    _APPROVED_RE, _CLAIM_RE, _foreign_claim, _last_approved_at, _own_stale_claim,
    _stale_before_approval)

RESIDENT_ALIVE_MIN = 35      # a resident session touches alive_file each time it re-arms (<= 29 min)
RUN_SILENT_MIN = 20          # a run whose log has been quiet this long is really gone
BACKLOG_PREFIX = "Auto_"     # how a generated directive is recognised on sight


# ---- the registry ---------------------------------------------------------------------------

REGISTRY: dict[str, Callable] = {}

#: Scheduling tiers (Pulse_Tiered_Scheduler): tier 1 is the essential path -
#: lock, inbox intake/drain, the stale-trigger janitor, state save, dispatch -
#: always run first and never deferred behind tier-2 work. Tier 2 is
#: best-effort: each step bounded on its own and skipped honestly on overrun,
#: so expensive optional work can never starve a tier-1 step.
TIER_ESSENTIAL = 1
TIER_BEST_EFFORT = 2

#: name -> {"tier": int, "budget_s": float}, declared at registration. The
#: default is tier 2 / unbounded: a step the scheduler must not starve has to
#: say so. The flow level's own step table (levels.FLOW_STEP_BUDGET_S) is the
#: same policy for steps that are not tick steps.
STEP_META: dict[str, dict] = {}

#: The step modules, in the order `tick.run` has always run them. Built once at
#: import time below; `tick.__getattr__` also walks this tuple to re-export
#: moved names until the surfaces step removes the shim.
STEP_MODULES: tuple = ()


def register(name: str, fn: Callable, *, tier: int = TIER_BEST_EFFORT,
             budget_s: float = 0.0) -> None:
    """Add one step under its name; a duplicate name is a real bug, not an overwrite."""
    if name in REGISTRY:
        raise ValueError(f"duplicate pulse step: {name}")
    REGISTRY[name] = fn
    STEP_META[name] = {"tier": tier, "budget_s": float(budget_s)}


def step_meta(name: str) -> dict:
    """`{"tier", "budget_s"}` for a registered step; the unregistered default is
    tier 2 / unbounded - a step is essential only when it declares it."""
    return STEP_META.get(name) or {"tier": TIER_BEST_EFFORT, "budget_s": 0.0}


def run_step(name: str, *args, **kwargs):
    """Call the registered step `name` with the runner's arguments."""
    return REGISTRY[name](*args, **kwargs)


# ---- glue the runner and the steps share ----------------------------------------------------


def _log(settings, line: str) -> None:
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    with open(settings.log_file, "a", encoding="utf-8") as handle:
        handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")


def _resident_alive(settings, now: datetime) -> bool:
    try:
        age = now.timestamp() - settings.alive_file.stat().st_mtime
    except OSError:
        return False
    return age < RESIDENT_ALIVE_MIN * 60


def _record_wake_minutes(settings, trig: dict, started: datetime, elapsed_s: float) -> None:
    """Append the run's measured minutes to the wake ledger. runs.jsonl only sees
    dispatches - this file is how the tick's own claude wakes reach the pool. A
    failed write is only logged: it must not eat the run's outcome."""
    try:
        from agentflow_budget import wakes as budget_wakes
        budget_wakes.record(settings.state_dir / "wake-minutes.jsonl", trig,
                            started, elapsed_s / 60.0)
    except Exception as exc:                                # noqa: BLE001
        _log(settings, f"wake-minutes record failed: {exc}")


def _run_headless(settings, path, now: datetime, deps, notify_fn) -> str:
    claimed = inbox.claim(path, settings.processing)
    trig = inbox.read(claimed)
    started, t0 = datetime.now(), time.monotonic()
    try:
        result, raw = deps.run_headless(trig)
    finally:
        _record_wake_minutes(settings, trig, started, time.monotonic() - t0)
    outcome = act.apply(trig, result, raw, now, reviews=settings.reviews, notify_fn=notify_fn,
                        set_status=deps.set_status)
    inbox.finish(claimed, settings.done, {"by": "headless", "outcome": outcome,
                                          "summary": (result or {}).get("summary", "")})
    _log(settings, f"headless {trig['id']} -> {outcome}")
    return outcome


def _label(d) -> str:
    return (getattr(d, "queue_label", "") or "").strip()


def account_gate(settings, now: datetime, notify_fn, check_accounts) -> str | None:
    """run()'s account preflight: every configured account must verify before
    anything dispatches. Returns the skip reason, or None when the gate passed
    and the fresh `accounts-ok` stamp the flow level dispatches under is written."""
    failed = [c for c in check_accounts(settings) if not c.ok]
    if failed:
        why = "; ".join(f"{c.tool}: {c.detail}" for c in failed)
        messages.deliver(notify_fn, Message(
            sender=messages.sender_of(settings), category="alert",
            what="AgentFlow did not run",
            affects=f"account check failed: {why}",
            reply="fix the account; the next tick checks again"),
            urgent=True)
        _log(settings, f"account check failed: {why}")
        return f"account check failed: {why}"
    # The pulse's flow level only dispatches under recently verified accounts.
    (settings.state_dir / "accounts-ok").write_text(now.isoformat(timespec="seconds"),
                                                   encoding="utf-8")
    return None


#: Wall-clock share of the whole daily_housekeeping step inside the tick. The
#: three passes share it; one that runs out stops, logs why and resumes on the
#: next tick (its once-a-day marker is only stamped when it finished), so the
#: tick always reaches propulsion.
HOUSEKEEPING_BUDGET_S = 600.0


def daily_housekeeping(settings, deps, now: datetime, notify_fn, claude_ok: bool,
                       *, budget_s: float = HOUSEKEEPING_BUDGET_S,
                       clock=time.monotonic) -> None:
    """The tick's daily bookkeeping passes between the board pass and propulsion:
    the trajectory harvest, the claude audit, and the review-clone gc - each
    under its own try, a failure a log line, never a lost tick, and all of them
    inside one `budget_s` share: a pass that hits it is deferred, not abandoned."""
    from agentflow_loop import audit, review_clone
    deadline = clock() + budget_s
    # Trajectory harvest (silver spec D0): once a day, stage every attempt's
    # full run before Claude Code's cleanupPeriodDays or sessions.db retention
    # can delete the source data - data lost to the cleanup is unrecoverable.
    # Its own marker file; a harvest failure is a log line, never a lost tick.
    try:
        from agentflow_loop import trajectory
        if trajectory.due(settings, now):
            tick_watchdog.note_step("housekeeping: trajectory harvest")
            summary = trajectory.run(settings, now=now, deadline=deadline, clock=clock)
            r = summary.get("last_run") or {}
            if r.get("deferred"):
                _log(settings, f"trajectory harvest deferred: {int(budget_s)}s housekeeping "
                               "budget spent; it resumes on the next tick")
            else:
                trajectory.mark_done(settings, now)
            _log(settings, f"trajectory harvest: {r.get('written', 0)} attempt(s) "
                           f"written, {r.get('skipped', 0)} unchanged, "
                           f"{r.get('coordinator_written', 0)} coordinator written, "
                           f"{r.get('errors', 0)} error(s)")
    except Exception as exc:                                        # noqa: BLE001
        _log(settings, f"trajectory harvest failed: {exc}")

    if claude_ok and audit.due(settings, now) and clock() < deadline:
        try:
            tick_watchdog.note_step("housekeeping: audit")
            result = audit.run(settings, deps, now, seams={"notify": notify_fn},
                               deadline=deadline, clock=clock)
            if result.get("deferred"):
                _log(settings, f"audit deferred: {int(budget_s)}s housekeeping budget spent; "
                               f"{', '.join(result['deferred'])} wait for the next tick")
            else:
                audit.mark_done(settings, now)
        except Exception as exc:
            _log(settings, f"audit pass failed: {exc}")

    # Review clones are throwaway: collect the >24h ones once a day, the
    # same due/mark_done shape the audit pass uses. A gc failure is a
    # log line, never an interrupted tick.
    if review_clone.due(settings, now) and clock() < deadline:
        try:
            tick_watchdog.note_step("housekeeping: review-clone gc")
            collected = review_clone.gc(settings, now=now, deadline=deadline, clock=clock)
            if collected.get("deferred"):
                _log(settings, f"review-clone gc deferred: {int(budget_s)}s housekeeping "
                               "budget spent; it resumes on the next tick")
            else:
                review_clone.mark_done(settings, now)
            _log(settings, f"review-clone gc: {len(collected['removed'])} removed, "
                           f"{len(collected['skipped'])} skipped")
        except Exception as exc:
            _log(settings, f"review-clone gc failed: {exc}")


def scoped_deps(settings, deps):
    """`deps` with directives() filtered to the non-protected repos - the seam
    `run()` and the `decide` verbs share. `deps` is mutated and returned."""
    raw_directives = deps.directives
    deps.directives = lambda: [x for x in raw_directives()
                               if getattr(x, "repo", None) not in settings.protected]
    return deps


def default_deps(settings):
    """scoped_deps over the default seam (no ledger) - the decide verbs' build."""
    from agentflow_loop import deps as deps_mod
    return scoped_deps(settings, deps_mod.default(settings, None))


def _prefer_order(items, prefer) -> list:
    """[queue] prefer: this install dispatches Approved devin directives from the
    preferred repos first, in prefer order. Ordering only — every other directive
    keeps its slot, and nothing is dropped. Empty/absent prefer is a no-op.
    Ties keep the queue's own order: the sort is stable and non-preferred
    candidates all share one rank, so focus ordering still applies within a tier."""
    items = list(items)
    if not prefer:
        return items
    rank = {str(r).lower(): i for i, r in enumerate(prefer)}
    spots = [i for i, d in enumerate(items)
             if _label(d) == "Approved"
             and str(getattr(d, "assigned_to", "") or "").startswith("devin")]
    chosen = sorted((items[i] for i in spots),
                    key=lambda d: rank.get(str(getattr(d, "repo", "") or "").lower(), len(rank)))
    for i, d in zip(spots, chosen):
        items[i] = d
    return items


#: The block note a dead run gets when its log has no diagnosis: the process is
#: simply gone and the directive never moved. That is a transient death (the
#: laptop was shut down mid-run), not a refusal - so the tick may requeue it ONCE.
GENERIC_DEAD_RUN = "is gone and the directive never moved"
AUTO_RETRY_PREFIX = "auto-retry 1/1:"


#: How old a generic death may be and still be worth retrying. Past this the
#: world has moved on: 2026-09-22 the tick retried a run that died two days
#: earlier, on a directive whose branch already held three commits of finished
#: work, and the relaunch died on refusals within a minute.
AUTO_RETRY_MAX_AGE_H = 12


def _auto_retry_cause(d, now: datetime | None = None, head=None) -> str | None:
    """The generic-death cause when this Blocked directive may be retried once.

    None when the block was diagnosed (a refusal or a pre-check verdict - those
    die the same way again and burn the resume cap), when a human blocked it,
    when the log already shows an auto-retry (the one retry is spent), when the
    death is older than AUTO_RETRY_MAX_AGE_H, or when the directive's branch
    already has commits: finished work belongs in Review for a human, not under
    a second run that may redo or contradict it.
    """
    log = getattr(d, "queue_log", ()) or ()
    if not log:
        return None
    last = log[-1]
    if "→ Blocked" not in last or GENERIC_DEAD_RUN not in last:
        return None
    if any(AUTO_RETRY_PREFIX in entry for entry in log):
        return None
    if now is not None:
        stamp = last.lstrip("- ").split(" · ", 1)[0].strip()
        try:
            when = datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=now.tzinfo)
        except ValueError:
            when = None
        if when is not None and (now - when) > timedelta(hours=AUTO_RETRY_MAX_AGE_H):
            return None
    branch = getattr(d, "queue_branch", None) or getattr(d, "branch", None)
    if branch and head is not None:
        try:
            if head(getattr(d, "repo", ""), branch):
                return None
        except Exception:                                    # noqa: BLE001
            pass
    cause = last.rsplit("—", 1)[-1].strip()
    return cause.split("; started", 1)[0].strip()


def running_count(directives, last_runs=None, alive=None) -> int:
    """How many agents run on THIS machine. With run records, an In-progress directive counts
    only when this install launched it and its run record proves it alive: the Tower's runs share
    the queue files but not the laptop's CPU, and on 2026-09-21 two of them held both laptop slots
    for an hour. `alive` takes the whole run record - run_alive's record check - never a bare pid
    probe: a recycled pid number alone cannot say whose process it is. Without records (older
    callers) every In-progress directive counts."""
    busy = [d for d in directives if _label(d) == "In progress"]
    if last_runs is None or alive is None:
        return len(busy)
    count = 0
    from directive_queue_mcp import scanner as _qscanner
    for d in busy:
        path = getattr(d, "path", None)
        run = last_runs.get((str(getattr(d, "repo", "")).lower(),
                             _qscanner.queue_name(path).lower())) if path else None
        try:
            count += bool(run) and alive(run)
        except (TypeError, ValueError):
            pass
    return count


def _wip_segment(settings, repo: str, file: str, branch, now: datetime) -> str:
    """dead_run_wip.checkpoint's note segment, or '' when there is no branch or
    the checkpoint crashed - strictly best-effort: the Block must always land."""
    if not branch:
        return ""
    try:
        return dead_run_wip.checkpoint(settings, repo, file, branch, now).note
    except Exception:                                                   # noqa: BLE001
        return ""


def _wip_note(cause: str, segment: str) -> str:
    """'<cause>; <segment>' under the queue's 300-char Blocked-note cap - the
    cause is what gets truncated, never the wip segment naming where the dead
    run's work was checkpointed."""
    cause = cause or ""
    if not segment:
        return cause[:300]
    room = 300 - len(segment) - 2
    if room <= 0:
        return segment[:300]
    return f"{cause[:room]}; {segment}"


#: Grace for a dead-declared run's lingering tree before the forced kill - the
#: close message first, the forced tree kill as the follow-up, the same
#: sequence kill._terminate runs for the sweep's deliberate kills.
_REAP_GRACE_SECONDS = 5.0


def _reap_dead_tree(settings, deps, run, *, terminate=None, kill=None,
                    sleep=None) -> str | None:
    """Terminate the recorded pid's whole tree when the run is already declared
    dead. A refusal/death verdict ends the run's work but not its processes:
    devin.exe and its MCP children linger for minutes and the still-live pid
    keeps the run counting as alive - it holds its dispatch slot until someone
    kills the tree by hand (Pulse_Never_Blocks, laptop 2026-09-26, ~7 min).

    `proc_started` is the same pid-reuse guard runner.pid_alive applies
    everywhere else: a live pid that provably is not the recorded process is
    never touched, and a liveness check that cannot run at all reaps nothing -
    including a record with no usable `proc_started`, which is skipped and logged.
    Returns kill._terminate's outcome ('graceful'/'forced'), or None when the
    pid is already gone. Teardown itself is kill.py's - this adds no second
    kill path."""
    try:
        pid = int(run.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    raw_started = run.get("proc_started")
    try:
        proc_started = float(raw_started)
        if isinstance(raw_started, bool) or proc_started != proc_started:
            raise ValueError("not a start time")
    except (TypeError, ValueError):
        # A legacy record without a usable start time cannot prove the pid is
        # still the run's process - a pid-only check would kill whatever holds
        # that pid now. Reap nothing; the rest of the dead-run handling goes on.
        _log(settings, f"reap skipped: no proc_started for pid {pid} "
                       "(cannot prove it still belongs to the run)")
        return None
    try:
        alive = deps.pid_alive(pid, proc_started)
    except Exception:                                                # noqa: BLE001
        return None                             # cannot prove it is the run's - never kill
    if not alive:
        return None
    from agentflow_loop import kill as kill_mod
    seams = SimpleNamespace(
        pid_alive=lambda p: deps.pid_alive(p, proc_started),
        terminate=terminate or kill_mod._default_terminate,
        kill=kill or kill_mod._default_kill,
        sleep=sleep or time.sleep)
    try:
        how = kill_mod._terminate(pid, _REAP_GRACE_SECONDS, seams)
        _log(settings, f"dead-run reap: {run.get('repo')}/{run.get('file')} "
                       f"pid {pid} ended {how}")
        return how
    except Exception:                                                # noqa: BLE001
        return None            # a reap that cannot complete must not stall the sweep


def _salvage_dead_worktree(settings, repo: str, file: str, branch, now: datetime,
                           seams=None) -> str | None:
    """Thin wrapper kept for headless._salvage: the dead-run checkpoint
    (dead_run_wip.checkpoint) commits the worktree's uncommitted work and
    pushes its HEAD to wip/<slug> on origin. Returns the checkpoint sha for
    the caller's note, or None when nothing was found to checkpoint."""
    try:
        res = dead_run_wip.checkpoint(settings, repo, file, branch, now, seams)
    except Exception:                                                   # noqa: BLE001
        return None                        # salvage is best-effort; the Block still lands
    if not res.note or res.note == "no worktree to checkpoint":
        return None
    return res.sha


def _merge_evidence(deps, repo: str, file: str, probe: str) -> tuple[str, str, str]:
    """The row's merge verdict through the deps seam - (kind, sha, reason).

    service.merge_verdict is the one judge both probes now delegate to: kind
    "merged" carries the proving sha, "unmerged" means measured and not
    landed, "unknown" means the evidence itself could not be gathered - the
    caller must not move the row on it, so it logs the reason and skips. A
    seam that predates merge_verdict falls back to the named sha probe, a
    present sha reading merged and anything else unmerged (the sha probes
    already fold unknown into None - the fallback simply cannot distinguish
    it). Any exception is unmerged - the fail-soft contract the sha probes
    always carried."""
    svc = getattr(deps, "service", None)
    judge = getattr(svc, "merge_verdict", None)
    if judge is not None:
        try:
            verdict = judge(repo, file)
        except Exception:                                               # noqa: BLE001
            verdict = None
        if verdict is not None:
            return (getattr(verdict, "kind", "unknown"),
                    getattr(verdict, "sha", "") or "",
                    getattr(verdict, "reason", "") or "")
    probe_fn = getattr(svc, probe, None)
    if probe_fn is not None:
        try:
            sha = probe_fn(repo, file)
        except Exception:                                               # noqa: BLE001
            sha = None
        if sha:
            return "merged", str(sha), ""
    return "unmerged", "", ""


def _merged_review(deps, repo: str, file: str) -> dict | None:
    """Write a dead run's In progress row to Review when its branch already
    merged - the 2026-09-28 MCP_Entities D3 gap: a run that died after its PR
    landed left the row stuck, and Blocking it hid work the queue could already
    see merged. The proof is the row's one merge verdict (service.merge_verdict;
    merged_branch_sha is the fallback seam) - ancestry-verified, never a
    commit-message match - and the tick is a dispatcher-class actor for the
    Review edge only: it never marks Done.

    None when the verdict says unmerged (or the seam cannot answer at all),
    leaving the caller's ordinary Blocked write to stand; {"unknown": reason}
    when the evidence itself could not be gathered - an unverifiable merge
    state moves nothing, so the caller logs one line and skips the row."""
    kind, _sha, reason = _merge_evidence(deps, repo, file, "merged_branch_sha")
    if kind == "unknown":
        return {"unknown": reason or "unmeasurable merge evidence"}
    if kind != "merged":
        return None
    return deps.set_status(repo, file, "Review", "In progress")


#: How many Blocked rows one tick may probe for landed work - each probe is a
#: few git reads, but a workspace that accumulates stale Blocked rows must not
#: turn queue_maintenance into a git sweep (the row count is unbounded).
LANDED_PROBE_MAX = 10
#: The note a landed surfacing writes; also the marker _already_landed skips on.
LANDED_NOTE = "already merged at"


def _already_landed(d) -> bool:
    """True when this Blocked row's last queue-log entry already carries the
    landed note - a row the probe surfaced and something bounced back with the
    note intact is not re-probed every tick."""
    log = getattr(d, "queue_log", ()) or ()
    return bool(log) and LANDED_NOTE in str(log[-1])


def _pile_over_cap(settings, now: datetime):
    """band()'s `pile_over_cap` callable for the candidate sort: true when the
    repo's Review count is at or over the cap wip.caps computes - the same
    counters service._wip_review_hold consults, but `>=` where the hold refuses
    on `>`, so a pile sitting exactly at the cap starves the generator too.
    Cached per repo: the sort asks once per candidate and the pile does not
    move mid-tick. Fail-soft like the holds - counters that cannot run answer
    False, which is band()'s "no starve" answer anyway."""
    workspace = getattr(settings, "workspace", ".")
    cache: dict[str, bool] = {}

    def over_cap(repo) -> bool:
        key = str(repo or "")
        if key not in cache:
            try:
                review_count, _ = wip.counts(key, workspace)
                cache[key] = review_count >= wip.caps(key, settings, now).review_cap
            except Exception:                                    # noqa: BLE001
                cache[key] = False
        return cache[key]

    return over_cap


def _backfill_base(deps, repo: str, file: str, out: dict) -> None:
    """service.backfill_base_commit through the deps seam, once per row that
    lacks a base, before the landed/merged proofs that need one to measure.

    Callers hold it inside the same LANDED_PROBE_MAX budget as the probes it
    feeds - it fetches remotes exactly the way landed_sha does. A refusal (or
    a skip, which is a refused derivation) is logged through out["errors"],
    never raised; a recorded base lives on the row and is all the return the
    next check needs."""
    svc = getattr(deps, "service", None)
    probe = getattr(svc, "backfill_base_commit", None)
    if probe is None:
        return
    try:
        res = probe(repo, file)
    except Exception:                                                    # noqa: BLE001
        return
    if isinstance(res, dict):
        why = res.get("error") or res.get("skipped")
        if why:
            out["errors"].append(f"{repo}/{file}: base backfill: {why}")


# ---- build the default registry at import time ----------------------------------------------
# Never lazy: run()'s ordering must not depend on when a module first loads.

from agentflow_loop.pulse_steps import backlog, budget, decisions, pacing, queue, rebalance, review_pr, subtasks  # noqa: E402
from agentflow_loop.pulse_steps import judgment  # noqa: E402

STEP_MODULES = (queue, review_pr, backlog, subtasks, decisions, budget, pacing, judgment, rebalance)

for _module in STEP_MODULES:
    _module.register_steps(register)

# The account preflight and the daily housekeeping block are steps of run()'s
# even though they live here with the shared glue (they are glue every
# preflight/bookkeeping pass shares, not one domain's work).
register("account_gate", account_gate, tier=TIER_ESSENTIAL)
register("daily_housekeeping", daily_housekeeping)
