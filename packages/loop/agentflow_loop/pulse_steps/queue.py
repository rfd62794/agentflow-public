"""The tick's queue step: dispatch/hold/retry decisions for queued directives.

`queue_maintenance` moved here verbatim from `tick.py` (layered-architecture
step 3); so did the queue-adjacent passes `run()` used to carry inline -
the opt-in lane sweeps, the trigger scan, the (running, focus) dispatch
context and the maintenance report's log lines. All of it registers under the
names `run()` calls.
"""

from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace

from agentflow_board.focus import order as focus_order
from directive_queue_mcp import priority as priority_mod, repo_guard, scanner as _qscanner
from directive_queue_mcp.queue_block import HOST_SCOPED, SELF_CLAIMING, interactive_claimed

from agentflow_loop import board, detect, flow_debt, flow_slices, gate_log, hard_stop, harness_rows, \
    hardware_alerts, liveness, lost_spawn, messages, refusals, tick_watchdog
from agentflow_loop.pulse_steps import janitor_step, refusal_block
from agentflow_loop.pulse_steps.lane_sweeps import lane_sweeps
from agentflow_loop.messages import Message
from agentflow_loop.pulse_steps import (
    AUTO_RETRY_PREFIX, LANDED_NOTE, LANDED_PROBE_MAX, RUN_SILENT_MIN,
    _already_landed, _auto_retry_cause, _backfill_base, _foreign_claim,
    _label, _last_approved_at, _log, _merge_evidence, _merged_review,
    _own_stale_claim, _pile_over_cap, _prefer_order, _reap_dead_tree,
    _stale_before_approval, _wip_note, _wip_segment, running_count)
from agentflow_loop.pulse_steps.queue_report import (  # noqa: F401  re-exported
    TRIAGE_DAYS, detect_triggers, report_maintenance)
from agentflow_loop.pulse_steps.subtasks import _fanin
from agentflow_loop.pulse_steps.queue_row import _Revoked, _check_revoked, work_row  # noqa: F401
from agentflow_loop.pulse_steps.queue_slices import (  # noqa: F401  re-exported for the tests
    _HEAD_SWEEPS, _LATE_DISPATCHED, _LATE_PASSES, _ORPHANS, _READ_ONLY_DEPS, _Revocable,
    _merge_row_out, _record_row)
from agentflow_loop.pulse_steps.queue_cursor import CURSOR_FILE, _load_cursor, _row_key, _save_cursor
from agentflow_loop.pulse_steps.queue_precheck import _precheck_reviews
from agentflow_loop.run_alive import run_alive


def dispatch_context(settings, deps) -> tuple[int, set[str]]:
    """(running, focus) for this tick. Either read failing is a log line and a
    safe default: an unreadable running count means start nothing new."""
    try:
        running = running_count(deps.directives(), deps.last_runs(), lambda rec: run_alive(rec, pid_check=deps.pid_alive))
    except Exception as exc:
        _log(settings, f"queue unavailable: {exc}")
        running = settings.limits.max_concurrent_agents  # unknown: start nothing new
    try:
        focus = board.focus_repos(settings)
    except Exception as exc:
        _log(settings, f"focus unreadable: {exc}")
        focus = set()
    return running, focus


def _dispatch_order(settings, deps, now: datetime, directives, focus) -> tuple:
    """(directives sorted by dispatch_key, the focus/prefer/harness ordering of
    them, pile_over_cap): the one ordering queue_maintenance and the flow
    prologue's bookkeeping sweep share, so both walk the same rows."""
    # Priority first, focus second (work-prioritization.md section 5):
    # dispatch_key's (band, most-unblocking, age) sorts the candidates, then
    # focus_order's stable partition still moves the focused repo's items
    # first - "otherwise unchanged" now means priority order. pile_over_cap
    # feeds band()'s starve rule: a repo whose Review pile is at cap bands its
    # Policy-stamped rows low until the pile drains
    # (Queue_Generator_Balancing_Directive).
    pile_over_cap = _pile_over_cap(settings, now)
    directives = sorted(directives,
                        key=lambda d: priority_mod.dispatch_key(d, directives, now,
                                                                pile_over_cap=pile_over_cap))
    # Focus only changes the order: Approved work in the focused project is redispatched first.
    ordered = focus_order(directives, lambda x: getattr(x, "repo", None), focus)
    # [queue] prefer reorders only the Approved devin candidates (ordering, never
    # a boundary - host-scoped assignees refuse elsewhere). Absent: unchanged.
    prefer_fn = getattr(deps, "prefer", None)
    if prefer_fn is not None:
        try:
            ordered = _prefer_order(ordered, prefer_fn())
        except Exception:
            pass
    # External projects first (harness_rows): a stable re-sort, so the
    # dispatch_key and focus orders above are kept within each rank.
    ordered = harness_rows.order(
        ordered, settings, repo_of=lambda x: getattr(x, "repo", None),
        priority_of=lambda x: getattr(x, "priority", None))
    return directives, ordered, pile_over_cap


class _BudgetSettings:
    """settings with [queue] queue_bookkeeping_budget_s overridden: the prologue
    gives the sweep its slice without touching the sweep's own signature."""

    def __init__(self, settings, budget_s):
        self._settings = settings
        queue = dict(getattr(settings, "queue", None) or {})
        queue["queue_bookkeeping_budget_s"] = budget_s
        self.queue = queue

    def __getattr__(self, name):
        return getattr(self._settings, name)


def bookkeeping_prologue(settings, deps, now: datetime, *, budget_s: float,
                         focus: set[str] = frozenset()) -> dict:
    """The queue bookkeeping sweep and the ownership sweep on their own, ahead
    of queue maintenance (Flow_Tail_Guarantee): the same two calls the ring's
    `queue bookkeeping sweep` unit makes, over the same ordered rows, with the
    sweep's own cooperative budget set to the prologue slice. No dispatch, no
    approval: the sweep writes only through the queue's own verbs, and every
    flag off means zero calls. Returns {"bookkeeping", "ownership", "errors"}."""
    out = {"errors": []}
    try:
        directives = deps.directives()
        last_runs = deps.last_runs()
        _directives, ordered, _cap = _dispatch_order(settings, deps, now, directives, focus)
        from agentflow_loop import ownership_sweep, queue_bookkeeping
        log = lambda line: _log(settings, line)                   # noqa: E731
        out["bookkeeping"] = queue_bookkeeping.sweep(
            _BudgetSettings(settings, budget_s), deps, ordered, last_runs, now, log=log)
        out["ownership"] = ownership_sweep.sweep(
            settings, deps, ordered, last_runs, now, log=log)
    except Exception as exc:                                          # noqa: BLE001
        out["errors"].append(f"queue bookkeeping sweep failed: {exc}")
    return out


def queue_maintenance(settings, deps, now: datetime, running: int, focus: set[str] = frozenset(),
                      dispatch_ok: bool = True, notify_fn=None,
                      budget_s: float | None = None, clock=time.monotonic,
                      slices: dict | None = None, dispatch_first: bool = False) -> dict:
    """The two queue actions that need no Claude session, so they work while nobody watches.

      dead run, still In progress  ->  Review when its branch already merged;
                                       Blocked otherwise, with the run's own evidence
      Blocked, generic dead run    ->  Queued -> Approved once, then dispatched
      Approved, nothing running    ->  dispatched, while under the concurrency limit
      Approved with Depends on     ->  held until the dependencies have merged

    It never approves ordinary work. Queued -> Approved is Robert's — except for
    the marked auto-retry of a run that died the generic way (once), and the band
    auto-approve sweep, which hands the high-band Queued rows this install opted
    into to service.approve's own gates (Band_Auto_Approve_Directive: delegation
    spent, never widened — no force, no lint_override).

    budget_s is the pass's wall-clock share (Flow_Watch_Step_Budget), checked at
    each row and each sweep: at it the pass yields, naming the rows it did not
    reach in out["deferred_rows"] and the sweeps in out["deferred"]. The gated
    work is one ring - the two head sweeps, the sorted rows, the five tail
    sweeps - and CURSOR_FILE records the last unit a pass completed, so the
    next pass starts after it and the deferred remainder goes first instead
    of starving under the head's re-sort (the rework for the review's
    BLOCKER). None keeps the pre-budget always-finish contract: canonical
    order from the head, no cursor.
    """
    out = {"blocked": [], "dispatched": [], "errors": [], "retried": [], "held": [],
           "surfaced": [], "held_reasons": {}, "merge_unknown": [],
           "requeued": [], "deferred": [], "deferred_rows": []}
    t0 = clock()
    tick_watchdog.note_step("queue scan")
    try:
        directives = deps.directives()
        last_runs = deps.last_runs()
    except Exception as exc:
        out["errors"].append(f"queue unavailable: {exc}")
        return out

    # Priority first, focus second, harness rows ahead: see _dispatch_order.
    directives, ordered, pile_over_cap = _dispatch_order(settings, deps, now, directives, focus)

    # The band auto-approve sweep (Band_Auto_Approve_Directive): high-band Queued
    # rows approve themselves through service.approve's own gates — bounded per
    # tick, every answer granted or refused recorded in out["auto_approve"].
    # Wrapped like every other maintenance pass: a broken sweep must never take
    # the tick's dispatch loop down with it.
    def _auto_approve_sweep():
        try:
            from agentflow_loop import auto_approve
            out["auto_approve"] = auto_approve.auto_approve(
                settings, directives, now, service=getattr(deps, "service", None),
                pile_over_cap=pile_over_cap)
        except Exception as exc:
            out["errors"].append(f"auto-approve sweep failed: {exc}")
    # Recurring death classes stamp their own fix directives high - one bounded
    # sweep (<=3 stamps or one skeletal draft) after the candidate sort, never
    # approving or dispatching. Fail-soft like the other sweeps.
    def _priority_sweep():
        try:
            from agentflow_loop import priority_maintenance
            sweep = priority_maintenance.sweep(settings, deps, now, directives)
            out["priority_escalations"] = sweep.get("stamps", [])
            out["priority_drafts"] = sweep.get("drafts", [])
            out["errors"] += sweep.get("errors", [])
        except Exception as exc:                                        # noqa: BLE001
            out["errors"].append(f"priority escalation sweep failed: {exc}")

    # Queue bookkeeping sweep (Queue_Bookkeeping_Tick_Directive): merged rows
    # -> Done, finished pushed branches -> Review, transient-death Blocked ->
    # Queued - all flag-gated, dry-run-defaulted, and write-only through the
    # queue's own verbs inside the module; a failure is an error line here.
    def _bookkeeping_sweep():
        try:
            from agentflow_loop import ownership_sweep, queue_bookkeeping
            out["bookkeeping"] = queue_bookkeeping.sweep(
                settings, deps, ordered, last_runs, now,
                log=lambda line: _log(settings, line))
            out["ownership"] = ownership_sweep.sweep(settings, deps, ordered, last_runs, now, log=lambda line: _log(settings, line))
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"queue bookkeeping sweep failed: {exc}")

    # The fan-in reassembler (extraction phase E, sub-tasks spec): a child's
    # terminal state folds back onto its parent's row - a Blocked child is named
    # on the parent with its reason, and a parent blocked FOR a child returns
    # to Review when the last child settles. Same seam as the sweep above:
    # derived queue state only, no scheduler of its own.
    def _fanin_sweep():
        try:
            fin = _fanin(deps)
            out["fanin"] = fin.get("forwarded", [])
            out["surfaced"] += fin.get("surfaced", [])
            out["errors"] += fin.get("errors", [])
        except Exception as exc:
            out["errors"].append(f"fan-in pass failed: {exc}")

    # The deliberate-kill sweep, attached where spawn-death detection already
    # walks runs.jsonl: dead-pid reaping above, live-run evidence tiers here.
    # Opt-in only - [kill] enabled=false (the default) makes it a no-op.
    def _kill_sweep():
        try:
            from agentflow_loop import kill
            sweep = kill.sweep(settings, deps, now, notify_fn=notify_fn)
            out["killed"] = sweep.get("killed", [])
            out["escalated"] = sweep.get("escalated", [])
            out["reaped"] = sweep.get("reaped", [])
            out["reported"] = sweep.get("reported", [])
            out["branches_deleted"] = sweep.get("branches_deleted", [])
            out["branches_kept"] = sweep.get("branches_kept", [])
            out["pruned"] = sweep.get("pruned", [])
            out["errors"] += sweep.get("errors", [])
        except Exception as exc:
            out["errors"].append(f"smart-kill sweep failed: {exc}")

    # The deterministic janitor pass, attached where the kill sweep already runs:
    # reaps proven-dead verify temp dirs and session worktrees, reports orphan test
    # processes. Opt-in only - [janitor] enabled=false (the default) makes it a no-op;
    # its actions land in state_dir/janitor.jsonl, nothing here threads further.
    def _janitor_sweep():
        try:
            janitor_step.run(settings, now, budget_s, clock() - t0)  # skipped when [core] janitor_lane owns it
        except Exception as exc:
            out["errors"].append(f"janitor pass failed: {exc}")

    # The prewarm pool's refresh, beside the janitor pass: at most one
    # missing-or-stale slot rebuilt per configured repo per pass (a build is
    # the worktree-add + uv-sync cost a dispatch used to pay), gated on
    # [dispatch.prewarm] enabled inside refresh - default off = a no-op.
    def _prewarm_sweep():
        try:
            from directive_queue_mcp import prewarm
            for line in prewarm.refresh(settings):
                _log(settings, line)
        except Exception as exc:
            out["errors"].append(f"prewarm refresh failed: {exc}")

    # The gated work is one ring of units (Flow_Watch_Step_Budget rework): the
    # two head sweeps, every sort-ordered row, then the five tail sweeps.
    # queue-cursor.json names the last unit a budgeted pass completed; the
    # next pass starts AFTER it, so a share too short for the whole list
    # rotates through the work instead of deferring the same tail every pass
    # (before the cursor, the sorted list re-ran from the head and starved
    # whatever the share never reached). dispatch_first is the full tick's
    # lane-first contract: Approved rows (the harness-critical launches) keep
    # their priority order among themselves but all run before bulk
    # In-progress/Blocked maintenance rows.
    row_ordered = ordered
    if dispatch_first:
        row_ordered = ([d for d in ordered if _label(d) == "Approved"]
                       + [d for d in ordered if _label(d) != "Approved"])
    units = ([("sweep", "auto-approve sweep", _auto_approve_sweep),
              ("sweep", "priority escalation sweep", _priority_sweep)]
             + [("row", key, d) for d in row_ordered
                if (key := _row_key(d)) is not None]
             + [("sweep", "queue bookkeeping sweep", _bookkeeping_sweep),
                ("sweep", "fan-in pass", _fanin_sweep),
                ("sweep", "smart-kill sweep", _kill_sweep),
                ("sweep", "janitor pass", _janitor_sweep),
                ("sweep", "prewarm refresh", _prewarm_sweep)])
    sl_pre = slices if (slices and slices.get("mode") in ("live", "shadow")) else None
    start = 0
    cursor = _load_cursor(settings) if budget_s is not None else None
    if cursor:
        for j, (kind_, key_, _p) in enumerate(units):
            if f"{kind_}:{key_}" == cursor:
                start = (j + 1) % len(units)
                break
    seq = units[start:] + units[:start]
    base_seq = seq
    if sl_pre is not None and sl_pre["mode"] == "live":
        # A row deferred max_defer passes in a row is admitted early (starvation
        # guard) - but never ahead of the two head sweeps, and in the ring's own
        # (dispatch_key) order among themselves. The cursor is computed from the
        # unreordered ring below, so it never resumes past an unvisited unit.
        starved_keys = set(flow_debt.starved_rows(
            sl_pre["state"], [k for kd, k, _p in seq if kd == "row"],
            sl_pre.get("max_defer", flow_slices.MAX_DEFER_PASSES)))
        if starved_keys:
            head = [u for u in units if u[0] == "sweep" and u[1] in _HEAD_SWEEPS]
            first = [u for u in units if u[0] == "row" and u[1] in starved_keys]
            seq = head + first + [u for u in seq if u not in head and u not in first]
    visited: set = set()
    last_done = cursor
    yielded = False
    # One row's work. Inline (the pre-slice path) it mutates the pass's own
    # `out`; under Flow_Tail_Guarantee's live mode it runs in a bounded worker
    # against a private `out`/`rc` that merge back only if the row finishes, so
    # an abandoned row can never write into a pass that has moved on.
    rc = {"running": running, "landed": 0}
    sl_mode = slices.get("mode") if slices else None
    orphans_alive = [0]
    if sl_mode == "live":
        # Abandoned rows from earlier passes: a finished one hands its late result
        # (a dispatch it completed after being abandoned) to THIS pass; a live one
        # still holds an agent slot and counts toward the orphan cap.
        for okey in list(_LATE_DISPATCHED):
            _LATE_DISPATCHED[okey] -= 1
            if _LATE_DISPATCHED[okey] <= 0:
                del _LATE_DISPATCHED[okey]
        for okey, rec in list(_ORPHANS.items()):
            if slices["alive"](rec["worker"]):
                orphans_alive[0] += 1
            else:
                _merge_row_out(out, rec["row_out"])
                if rec["row_out"].get("dispatched"):
                    _LATE_DISPATCHED[okey] = _LATE_PASSES
                    _log(settings, f"flow: abandoned row {okey} completed its dispatch late; "
                                   f"not redispatched for {_LATE_PASSES} passes")
                del _ORPHANS[okey]
                (slices.get("live_steps") or {}).pop(f"row:{okey}", None)
        rc["running"] += orphans_alive[0] + len(_LATE_DISPATCHED)

    work_ctx = SimpleNamespace(settings=settings, now=now, last_runs=last_runs,
                               dispatch_ok=dispatch_ok, notify_fn=notify_fn)

    def _work_row(d, out, rc, deps=deps):
        work_row(work_ctx, d, out, rc, deps)

    sl = slices if (slices and slices.get("mode") in ("live", "shadow")) else None
    live = sl is not None and sl["mode"] == "live"
    skip_sweeps = (slices or {}).get("skip_sweeps") or ()    # prologue mode too: no slicing

    def _slice_row(d, key, file):
        """The row through the flow slice plan: predictive admission, then a
        per-unit budget in a bounded worker (live), or the same plan logged
        and nothing changed (shadow)."""
        state = sl["state"]
        cls = flow_slices.row_class(_label(d))
        remaining = None if budget_s is None else budget_s - (clock() - t0)
        need = flow_slices.row_cost(state, cls, key)
        predicted = remaining is not None and remaining < need
        cap_now = (None if sl.get("protected_cap_s") is None
                   else sl["protected_cap_s"] - (clock() - t0))
        kind, hneed, hslice = flow_slices.classify_row(
            state, cls, key, sl.get("plan_share_s", budget_s), cap_now)
        t1 = clock()
        if not live:
            if kind != "light":
                sl.setdefault("would_heavy", []).append((key, hneed, hslice, kind))
            elif predicted:
                sl.setdefault("would_defer", []).append(key)
            n0 = len(out["dispatched"])
            _work_row(d, out, rc)
            _record_row(state, key, cls, clock() - t1, flow_slices.OK,
                        len(out["dispatched"]) > n0)
            return
        cap = max(1, int(sl.get("max_orphans", 2) or 2))     # never "no cap"
        if orphans_alive[0] >= cap:
            out["deferred_rows"].append(key)
            sl.setdefault("deferred_why", {})[key] = (
                f"{orphans_alive[0]} abandoned row worker(s) still alive (cap {cap})")
            if not sl.get("orphan_cap_logged"):
                sl["orphan_cap_logged"] = True
                _log(settings, f"flow: orphan cap reached ({orphans_alive[0]} abandoned "
                               f"row workers alive) - no further rows admitted this pass")
            return
        heavy_unit = None
        if kind != "oob":
            flow_debt.note_oob(state, key, None)        # it fits again: clear the flag
        if kind == "oob":
            why = (f"needs out-of-band dispatch: p90 {hneed:.0f}s exceeds the "
                   f"{max(0.0, cap_now):.0f}s a pass can give one row; left for the full tick")
            out["deferred_rows"].append(key)
            out.setdefault("out_of_band", []).append(f"{key}: {why}")
            sl.setdefault("deferred_why", {})[key] = why
            if flow_debt.note_oob(state, key, why):
                _log(settings, f"flow: queue row {key} {why}")
            return
        if kind == "heavy":
            # A heavy row runs ALONE with a protected slice, one per pass, and
            # alternates with light passes while light rows wait.
            light_waiting = any(
                kd == "row" and k != key and f"row:{k}" not in visited
                and _label(dd) == "Approved"
                and flow_slices.own_cost(state, flow_slices.row_class(_label(dd)), k) <= budget_s
                for kd, k, dd in units)
            skip = ("a heavy row already ran this pass" if sl.get("heavy_ran") else
                    "alternating with light rows (a heavy row ran last pass)"
                    if flow_debt.heavy_last(state) and light_waiting else None)
            if skip:
                out["deferred_rows"].append(key)
                sl.setdefault("deferred_why", {})[key] = f"heavy row p90 {hneed:.0f}s: {skip}"
                return
            heavy_unit = hslice
            sl["heavy_ran"] = (key, hslice)
        elif predicted and flow_debt.defer_count(state, key) < sl.get(
                "max_defer", flow_slices.MAX_DEFER_PASSES):
            n = flow_debt.note_deferred(state, key)
            out["deferred_rows"].append(key)
            sl.setdefault("deferred_why", {})[key] = (
                f"{remaining:.0f}s left < p90 {need:.0f}s (deferred {n}x)")
            return
        flow_debt.clear_deferred(state, key)
        live_steps = sl.get("live_steps")
        worker_key = f"row:{key}"
        prev = live_steps.get(worker_key) if live_steps is not None else None
        if prev is not None:
            if sl["alive"](prev):
                out["deferred_rows"].append(key)
                sl.setdefault("deferred_why", {})[key] = "previous worker still running"
                return
            del live_steps[worker_key]
        unit_s = heavy_unit or flow_slices.unit_budget_s(
            state, cls, remaining if remaining is not None else 1e9, row_key=key)
        row_out = {k: ([] if isinstance(v, list) else {})
                   for k, v in out.items() if isinstance(v, (list, dict))}
        row_rc = dict(rc, revoked=False)
        row_deps = _Revocable(deps, row_rc)
        outcome = hard_stop.run_level(
            lambda: _work_row(d, row_out, row_rc, row_deps), timeout_s=unit_s, clock=clock,
            spawn=sl.get("spawn"))
        if outcome.timed_out:
            # Abandoned, never killed: the worker finishes (or hangs) on its own
            # and cannot write into this pass. It is revoked first, so a worker
            # still short of its first side effect (nothing for the dispatch
            # rollback to find) can never start one; it holds an agent slot
            # until its thread ends, and counts toward the orphan cap.
            last_span = outcome.steps[-1][1] if outcome.steps else outcome.elapsed_s
            progressed = len(outcome.steps) > 1 and last_span <= outcome.elapsed_s / 3.0
            # A heavy row still progressing is NOT revoked or rolled back: it may be
            # past the dispatch's point of no return. We stop waiting; it finishes,
            # holds its slot, and its late result is reported (and not redispatched).
            keep_going = heavy_unit is not None and progressed
            row_rc["revoked"] = not keep_going
            if live_steps is not None and outcome.worker is not None:
                live_steps[worker_key] = outcome.worker
            if outcome.worker is not None:
                _ORPHANS[key] = {"worker": outcome.worker, "row_out": row_out,
                                  "row_rc": row_rc, "key": key}
                orphans_alive[0] += 1
            rc["running"] += 1
            _record_row(state, key, cls, outcome.elapsed_s,
                        flow_slices.STARVED if progressed else flow_slices.STUCK, False)
            try:
                from directive_queue_mcp import dispatch_txn
                rolled = [] if keep_going else dispatch_txn.rollback_if_pending(
                    settings.state_dir, file, reason="flow row over budget")
                if rolled:
                    _log(settings, f"pending dispatch rolled back: {rolled}")
            except Exception as exc:                                  # noqa: BLE001
                _log(settings, f"pending-dispatch rollback failed: {exc}")
            out["deferred_rows"].append(key)
            why = (f"over its {unit_s:.0f}s unit budget at "
                   f"{outcome.step if outcome.step != 'start' else 'start'}"
                   f" ({'progressing' if progressed else 'no progress'})")
            sl.setdefault("deferred_why", {})[key] = why
            _log(settings, f"flow: queue row {file} {why} - deferred, tail continues")
            return
        if outcome.error is not None:
            raise outcome.error
        _merge_row_out(out, row_out)
        rc.update(row_rc)
        _record_row(state, key, cls, outcome.elapsed_s, flow_slices.OK,
                    bool(row_out.get("dispatched")))

    for i, (kind, key, payload) in enumerate(seq):
        if kind == "sweep" and key in skip_sweeps:
            # The prologue already ran this sweep this pass: the unit keeps its
            # place in the ring (so the cursor stays valid) but does no work.
            visited.add(f"{kind}:{key}")
            continue
        # i > 0: a chronically spent share still completes one unit per
        # pass, so the ring keeps advancing instead of pinning at the cursor.
        if budget_s is not None and i > 0 and clock() - t0 >= budget_s:
            yielded = True
            # The pass's share is spent: name every unit it did not reach -
            # rows in deferred_rows, sweeps in deferred - and stop. The saved
            # cursor resumes the ring at the next unit, so the remainder goes
            # first next pass instead of starving at the sorted list's tail.
            for kind_, key_, _p in seq[i:]:
                if kind_ == "sweep" and key_ in skip_sweeps:
                    continue
                (out["deferred_rows"] if kind_ == "row"
                 else out["deferred"]).append(key_)
            break
        visited.add(f"{kind}:{key}")
        if kind == "sweep":
            tick_watchdog.note_step(key)
            if sl is not None:
                t1 = clock()
                payload()
                flow_slices.record_unit(sl["state"], f"sweep:{key}", clock() - t1,
                                        flow_slices.OK)
            else:
                payload()
            continue
        d = payload
        repo = getattr(d, "repo", None)
        path = getattr(d, "path", None)
        file = _qscanner.queue_name(path) if path is not None else None
        if not repo or not file:
            continue
        tick_watchdog.note_step(f"queue row {file}")
        if sl is None:
            _work_row(d, out, rc)
        else:
            _slice_row(d, key, file)

    # The resume point is the end of the contiguous visited prefix of the ring as
    # the pass started it (not of the starved-first order it ran in), so the
    # cursor can never move past a unit this pass did not visit.
    for kind_, key_, _p in base_seq:
        if f"{kind_}:{key_}" not in visited:
            break
        last_done = f"{kind_}:{key_}"
    if budget_s is not None:
        # A pass that yielded records where to resume; one that walked the
        # whole ring clears the cursor so the next pass restarts at the
        # head and priority/focus order is not inverted for good.
        _save_cursor(settings, last_done if yielded else None)
    if live:
        flow_debt.note_heavy_pass(sl["state"], bool(sl.get("heavy_ran")))
        # Deferral streaks of rows that left the queue are dropped, so the
        # starvation guard's record never outlives the row it names.
        defer = sl["state"].get("flow_budget", {}).get("row_defer")             if isinstance(sl["state"].get("flow_budget"), dict) else None
        if isinstance(defer, dict):
            present = {k for kd, k, _p in units if kd == "row"}
            for gone in [k for k in defer if k not in present]:
                defer.pop(gone, None)
    return out


def register_steps(registry) -> None:
    """Register this module's steps under the names run() has always used. The
    dispatch path - maintenance, context and the trigger scan - is tier 1; the
    optional sweeps stay best-effort."""
    from agentflow_loop.pulse_steps import TIER_ESSENTIAL
    registry("queue_maintenance", queue_maintenance, tier=TIER_ESSENTIAL)
    registry("dispatch_context", dispatch_context, tier=TIER_ESSENTIAL)
    registry("report_maintenance", report_maintenance, tier=TIER_ESSENTIAL)
    registry("detect_triggers", detect_triggers, tier=TIER_ESSENTIAL)
    registry("_precheck_reviews", _precheck_reviews)
    registry("lane_sweeps", lane_sweeps)
