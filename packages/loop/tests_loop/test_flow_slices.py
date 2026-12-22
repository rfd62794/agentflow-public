"""Flow_Tail_Guarantee: the slice planner and the flow level's guaranteed tail.

The planner (flow_slices) is pure; the flow-level cases run on fake clocks and
seams only - no real subprocess, gh, git, sleep or network. A "hung" row or
step is a spawn seam whose wait() answers "still running", the same shape
test_flow_tiers uses.
"""

import json
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import config, flow_debt, flow_slices, levels, propel, tick
from agentflow_loop.config import Limits
from agentflow_loop.pulse_steps import backlog, queue as queue_steps
from agentflow_loop import pulse_steps

NOW = datetime(2026, 12, 3, 12, 0)
HARD = 420.0


@pytest.fixture(autouse=True)
def _no_live_workers():
    for reg in (levels._LIVE_STEPS, levels._LIVE_WORKERS, queue_steps._ORPHANS,
                queue_steps._LATE_DISPATCHED):
        reg.clear()
    yield
    for reg in (levels._LIVE_STEPS, levels._LIVE_WORKERS, queue_steps._ORPHANS,
                queue_steps._LATE_DISPATCHED):
        reg.clear()


# --- the pure planner ----------------------------------------------------------


@pytest.mark.parametrize("hard", [0.0, 10.0, 90.0, 300.0, 420.0, 900.0])
@pytest.mark.parametrize("tail_s", [0.0, 20.0, 60.0, 400.0, 5000.0])
def test_plan_never_exceeds_the_hard_stop_ceiling_or_goes_below_the_floor(hard, tail_s):
    state = {}
    for step in flow_slices.TAIL_STEPS:
        for _ in range(5):
            flow_slices.record_unit(state, f"tail:{step}", tail_s)
    pl = flow_slices.plan(state, hard_stop_s=hard, elapsed_s=0.0)
    assert pl.tail_need_s <= max(hard, 0.0)                  # the ceiling is never raised
    # the static 45 s reserve beats the 40 percent cap on a short hard stop: cold start = today
    assert pl.tail_need_s <= max(flow_slices.TAIL_CAP_FRACTION * hard, flow_slices.TAIL_FLOOR_S
                                 if hard >= flow_slices.TAIL_FLOOR_S else hard)
    assert pl.tail_need_s >= min(flow_slices.TAIL_FLOOR_S, hard)   # the static reserve is the floor
    assert pl.queue_share_s <= hard
    for budget in pl.prologue_budgets.values():
        assert flow_slices.PROLOGUE_FLOOR_S <= budget <= flow_slices.PROLOGUE_CAP_S


def test_cold_start_plan_equals_todays_static_reserves():
    pl = flow_slices.plan({}, hard_stop_s=HARD, elapsed_s=100.0, prologue_pending=())
    assert pl.tail_need_s == levels._FLOW_MAINT_RESERVE_S == 45.0
    assert pl.queue_share_s == HARD - 100.0 - levels._FLOW_MAINT_RESERVE_S
    assert flow_slices.cost({}, "row:approved", 7.0) == 7.0     # no history: the default
    st = SimpleNamespace(pulse=SimpleNamespace(level_hard_stop_s={"flow": HARD}))
    assert levels._queue_maint_share(st, None, 0.0, lambda: 100.0) == pl.queue_share_s
    assert levels._queue_maint_share(st, None, 0.0, lambda: 100.0, state={}) == pl.queue_share_s


def test_cost_is_p90_of_ok_durations_only():
    state = {}
    for s in range(1, 11):
        flow_slices.record_unit(state, "row:approved", float(s))
    flow_slices.record_unit(state, "row:approved", 500.0, flow_slices.STUCK)
    flow_slices.record_unit(state, "row:approved", 400.0, flow_slices.STARVED)
    assert flow_slices.p90(state, "row:approved") == 9.0
    assert flow_slices.cost(state, "row:approved", 3.0) == 9.0
    assert flow_slices.cost(state, "row:other", 3.0) == 3.0


def test_starved_and_stuck_outcomes_are_recorded_and_stuck_adds_no_budget():
    state = {}
    flow_slices.record_unit(state, "row:approved", 12.0)
    flow_slices.record_unit(state, "row:approved", 200.0, flow_slices.STARVED)
    flow_slices.record_unit(state, "row:approved", 300.0, flow_slices.STUCK)
    rows = state["flow_budget"]["units"]["row:approved"]
    assert [r["outcome"] for r in rows] == ["ok", "starved", "stuck"]
    assert flow_slices.p90(state, "row:approved") == 12.0
    assert flow_slices.unit_budget_s(state, "row:approved", 100.0) == 30.0   # 1.5 x 12 < floor
    cold = flow_slices.unit_budget_s({}, "row:approved", 100.0)
    assert cold == 100.0                                                       # cold = remaining
    stuck_only = {}
    flow_slices.record_unit(stuck_only, "row:approved", 999.0, flow_slices.STUCK)
    assert flow_slices.unit_budget_s(stuck_only, "row:approved", 100.0) == 100.0


def test_units_are_capped_and_malformed_state_reads_as_empty():
    state = {}
    for i in range(30):
        flow_slices.record_unit(state, "sweep:x", float(i), keep=20)
    assert len(state["flow_budget"]["units"]["sweep:x"]) == 20
    for junk in ({"flow_budget": 5}, {"flow_budget": {"units": []}},
                 {"flow_budget": {"units": {"k": "x"}}}, None, []):
        assert flow_slices.p90(junk, "k") is None
        assert flow_debt.tail_debt(junk) == {}
        assert flow_slices.plan(junk, hard_stop_s=HARD, elapsed_s=0.0).tail_need_s == 45.0
    mixed = {"flow_budget": {"units": {"k": [{"s": "bad"}, 3, {"s": 4.0}]}}}
    assert flow_slices.p90(mixed, "k") == 4.0


# --- the queue lane: predictive admission and the per-row budget ---------------


class _Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class _Waiter:
    """run_level spawn seam: runs the body now (inline), then answers wait()."""
    def __init__(self, target, done):
        target()
        self._done = done

    def wait(self, timeout_s):
        return self._done() if callable(self._done) else self._done


def _maint_settings(tmp_path, pulse=None):
    sd = tmp_path / "state"
    return SimpleNamespace(
        name="t", workspace=tmp_path / "ws", state_dir=sd, protected=frozenset(),
        limits=Limits(max_concurrent_agents=5, max_wakes_per_day=2, min_free_ram_gb=1),
        memory_triage=False, approvers=("robert",),
        inbox=sd / "inbox", processing=sd / "processing", done=sd / "done",
        outbox=sd / "outbox", state_file=sd / "state.json",
        lock_file=sd / "tick.lock", log_file=sd / "agentflow.log",
        reviews=sd / "reviews", digest=sd / "digest.md",
        backlog_policy=sd / "backlog_policy.yaml",
        backlog_state=sd / "backlog.json", decisions_file=sd / "decisions.json",
        decisions_sent=sd / "decisions.sent", alive_file=sd / "resident.alive",
        claude_cli="claude", pulse=pulse or config.Pulse(), board_file=None,
        dispatch_logs=sd / "dispatch_logs")


def _d(repo, name, label="Approved"):
    return SimpleNamespace(
        repo=repo, path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
        queue_label=label, explicit_status=label, has_queue_block=True,
        branch="b", base_branch="main", title=name,
        last_modified=NOW.timestamp(), assigned_to="devin")


def _deps(directives, redispatch=None):
    return SimpleNamespace(
        directives=lambda: directives, last_runs=lambda: {},
        pid_alive=lambda pid, s=None: False,
        set_status=lambda *a, **k: {}, redispatch=redispatch or (lambda repo, file: {}),
        approve=lambda repo, file: {}, diagnose_run=lambda repo, file, path: None)


def _slices(state, mode="live", **kw):
    base = {"mode": mode, "state": state, "spawn": None, "skip_sweeps": set(),
            "live_steps": levels._LIVE_STEPS, "alive": levels._worker_alive}
    base.update(kw)
    return base


def _history(state, key, seconds, n=5):
    for _ in range(n):
        flow_slices.record_unit(state, key, seconds)


def test_row_is_deferred_when_remaining_share_is_below_its_p90(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = {}
    _history(state, "row:approved", 50.0)
    dispatched = []
    deps = _deps([_d("R", "A.md"), _d("R", "B.md")],
                 lambda repo, file: dispatched.append(file) or {})
    sl = _slices(state)
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=40.0,
                                        clock=_Clock(), slices=sl)
    assert out["deferred_rows"] == ["R/A.md", "R/B.md"]   # named, like a spent share
    assert dispatched == []                                # and never started
    assert "40s left < p90 50s" in sl["deferred_why"]["R/A.md"]
    assert flow_debt.defer_count(state, "R/A.md") == 1
    # sweeps still ran: the deferral is per row, not the pass
    assert "fan-in pass" not in out["deferred"]


def test_row_deferred_max_defer_passes_times_is_admitted_next(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = {}
    _history(state, "row:approved", 50.0)
    dispatched = []
    deps = _deps([_d("R", "A.md"), _d("R", "B.md")],
                 lambda repo, file: dispatched.append(file) or {})
    for pass_no in range(flow_slices.MAX_DEFER_PASSES):
        out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=40.0,
                                            clock=_Clock(), slices=_slices(state))
        assert out["deferred_rows"] == ["R/A.md", "R/B.md"], pass_no
    assert dispatched == []
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=40.0,
                                        clock=_Clock(), slices=_slices(state))
    assert dispatched[0] == "A.md"                         # admitted, first in the ring
    assert "R/A.md" not in out["deferred_rows"]
    assert flow_debt.defer_count(state, "R/A.md") == 0   # served: the streak clears


def test_hanging_row_is_abandoned_at_unit_budget_rolled_back_and_tail_still_runs(
        tmp_path, monkeypatch):
    st_ = _maint_settings(tmp_path)
    state = {}
    hung = {"on": False}
    seen = []

    clock = _Clock()

    def redispatch(repo, file):
        seen.append(file)
        if file == "A.md":
            hung["on"] = True                               # this row never returns
            clock.t += 200.0
        return {}

    rolled = []
    from directive_queue_mcp import dispatch_txn
    monkeypatch.setattr(dispatch_txn, "rollback_if_pending",
                        lambda sd, file, reason="": rolled.append((file, reason)) or [])
    timeouts = []

    def spawn(target):
        def done():
            was, hung["on"] = hung["on"], False
            return not was
        return _Waiter(target, done)

    sl = _slices(state, spawn=lambda t: (timeouts.append(1), spawn(t))[1])
    deps = _deps([_d("R", "A.md"), _d("R", "B.md")], redispatch)
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0,
                                        clock=clock, slices=sl)
    assert rolled == [("A.md", "flow row over budget")]    # its claim went back
    assert "R/A.md" in out["deferred_rows"]                # deferred, not killed
    assert "over its 1000s unit budget" in sl["deferred_why"]["R/A.md"]
    assert seen == ["A.md", "B.md"]                        # the next row still ran
    assert out["dispatched"] == ["R/B.md"]
    assert out["deferred"] == []                           # and every tail sweep ran
    assert "fan-in pass" not in out["deferred"] and out["errors"] == []
    rows = state["flow_budget"]["units"]["row:approved"]
    assert [r["outcome"] for r in rows] == ["stuck", "ok"]  # no step progress: stuck


def test_a_hung_row_that_was_still_progressing_is_recorded_starved(tmp_path):
    from agentflow_loop import tick_watchdog
    st_ = _maint_settings(tmp_path)
    state = {}
    clock = _Clock()

    def redispatch(repo, file):
        clock.t += 150.0
        tick_watchdog.note_step("a later step")             # a boundary near the end
        clock.t += 50.0
        return {}

    sl = _slices(state, spawn=lambda t: _Waiter(t, False))
    queue_steps.queue_maintenance(st_, _deps([_d("R", "A.md")], redispatch), NOW, 0,
                                  budget_s=1000.0, clock=clock, slices=sl)
    rows = state["flow_budget"]["units"]["row:approved"]
    assert [r["outcome"] for r in rows] == ["starved"]
    assert "progressing" in sl["deferred_why"]["R/A.md"]


def test_abandoned_row_result_never_writes_into_the_pass(tmp_path):
    """The hung worker's private result dict is dropped: nothing it appends later
    can reach the pass that moved on."""
    st_ = _maint_settings(tmp_path)
    state = {}
    late = {}

    def redispatch(repo, file):
        late["go"] = True
        return {}

    deps = _deps([_d("R", "A.md")], redispatch)
    sl = _slices(state, spawn=lambda t: _Waiter(t, False))
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=100.0,
                                        clock=_Clock(), slices=sl)
    assert late["go"] and out["dispatched"] == []          # ran, but abandoned: not merged


# --- the flow level -------------------------------------------------------------


class _Sync:
    """run_level spawn: the target runs to completion on its own thread."""
    def __init__(self, target):
        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()
        self.thread.join(30)

    def wait(self, timeout_s):
        return True


def _flow_settings(tmp_path, slices="live", hard=HARD, **pulse_kw):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "accounts-ok").write_text(NOW.isoformat(), encoding="utf-8")
    st_ = _maint_settings(tmp_path, config.Pulse(
        levels=("flow",), level_hard_stop_s={"flow": int(hard)},
        flow_slices=slices, **pulse_kw))
    return st_


def _flow_rig(tmp_path, monkeypatch, slices="live", tier2_cost=0.0, maint=None, hard=HARD,
              **pulse_kw):
    st_ = _flow_settings(tmp_path, slices, hard, **pulse_kw)
    clock = _Clock()
    order = []
    calls = {"maint": [], "propel": [], "dispatch": []}

    def watch(s_, n):
        clock.t += tier2_cost
        return {"behind": {}}

    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setitem(pulse_steps.REGISTRY, "review_pr",
                        lambda *a, **k: order.append("review_pr") or {"posed": []})
    monkeypatch.setitem(pulse_steps.REGISTRY, "judgment_pass",
                        lambda *a, **k: order.append("judgment") or {})

    def bookkeeping(settings, deps, now, *, budget_s, focus=frozenset()):
        order.append("bookkeeping")
        calls.setdefault("bk_budget", []).append(budget_s)
        return {"bookkeeping": {"done": []}, "errors": []}

    monkeypatch.setattr(queue_steps, "bookkeeping_prologue", bookkeeping)

    def propel_pass(settings, deps, now, notify_fn, devin_ok, create=True):
        order.append("propel")
        calls["propel"].append(create)

    monkeypatch.setitem(pulse_steps.REGISTRY, "propel_pass", propel_pass)

    real = queue_steps.queue_maintenance

    def maintenance(*a, **k):
        order.append("maintenance")
        calls["maint"].append(k)
        if maint:
            return maint(clock, *a, **k)
        return real(*a, **k)

    monkeypatch.setattr(tick, "queue_maintenance", maintenance)
    sm = SimpleNamespace(
        task_state=lambda name: "Running",
        notifier=lambda s_: SimpleNamespace(notify=lambda text, urgent=False: "sent"),
        enough_ram=lambda s_: (True, ""), snapshot=lambda s_, now: None,
        watch=watch, monotonic=clock, spawn_step=_Sync,
        deps=lambda s_: _deps([]), pid_alive=lambda pid: False)
    return st_, clock, order, calls, sm


def _flow(st_, state, sm, clock):
    return levels.flow(st_, state, NOW, sm, levels._Budget(0, clock=clock))


def _log(st_):
    path = st_.state_dir / "agentflow.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_prologue_runs_before_queue_maintenance_and_never_dispatches(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch)
    st_.propel = {"enabled": True}
    dispatched = []
    sm.deps = lambda s_: _deps([_d("R", "A.md")],
                               lambda repo, file: dispatched.append(file) or {})
    state = {}
    out = _flow(st_, state, sm, clock)
    assert order[:3] == ["bookkeeping", "propel", "maintenance"]
    assert order.index("maintenance") < order.index("review_pr")
    assert calls["propel"] == [False]                       # the sync half only
    assert out["bookkeeping"] == {"done": []}
    # the ring kept its place for the sweep but did no second pass of it
    assert calls["maint"][0]["slices"]["skip_sweeps"] == {"queue bookkeeping sweep"}
    assert dispatched == ["A.md"]                           # dispatch stayed in the lane
    assert "flow slices: prologue ran=bookkeeping" in _log(st_)
    assert "consecutive skips 0" in _log(st_)


def test_prologue_switch_off_leaves_the_ring_untouched(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, flow_prologue=False)
    out = _flow(st_, {}, sm, clock)
    assert "bookkeeping" not in order and "propel" not in order
    assert calls["maint"][0]["slices"]["skip_sweeps"] == set()    # the ring runs it, as today
    assert "bookkeeping" in out                                    # ...and it did


def test_bookkeeping_and_propel_sync_never_skipped_two_passes_in_a_row(
        tmp_path, monkeypatch):
    """Rows and tier-2 work eat the pass: the prologue is skipped once (no room),
    carries debt, then runs FIRST next pass with its floor slice - even late."""
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, tier2_cost=380.0)
    st_.propel = {"enabled": True}
    # drive through levels.run so the journal accounting is the real one
    run_seams = SimpleNamespace(**{**vars(sm), "task_state": lambda n: "Running",
                                   "start_task": lambda n: True, "port_open": lambda p: True,
                                   "spawn_tick": lambda: None, "ps": lambda c: (0, ""),
                                   "devin": lambda exe, *a: (0, "latest"),
                                   "last_runs": lambda: {},
                                   "canonical_remote": lambda repo: "origin"})
    orig_budget = levels._Budget
    monkeypatch.setattr(levels, "_Budget", lambda s: orig_budget(s, clock=clock))
    levels.run(st_, NOW, seams=run_seams)
    state1 = json.loads((st_.state_dir / "levels.json").read_text())
    assert flow_debt.tail_debt(state1) == {"bookkeeping": 1, "propel": 1}
    assert "bookkeeping" not in order and "propel" not in order
    assert "prologue not reached: bookkeeping (debt x1), propel (debt x1)" in _log(st_)

    clock.t = 0.0
    sm.watch = lambda s_, n: (setattr(clock, "t", clock.t + 405.0), {"behind": {}})[1]
    order.clear()
    later = datetime(2026, 12, 3, 13, 0)
    levels.run(st_, later, seams=run_seams)
    assert order[:2] in (["bookkeeping", "propel"], ["propel", "bookkeeping"])
    state2 = json.loads((st_.state_dir / "levels.json").read_text())
    assert flow_debt.tail_debt(state2) == {}              # ran late, debt cleared


def test_run_order_puts_the_step_with_debt_first():
    state = {}
    assert flow_debt.run_order(state) == ["bookkeeping", "propel"]
    flow_debt.note_prologue(state, "propel", "skipped")
    assert flow_debt.run_order(state) == ["propel", "bookkeeping"]
    flow_debt.note_prologue(state, "propel", "ran")
    assert flow_debt.tail_debt(state) == {}


def test_hanging_row_does_not_stop_the_level_in_flow(tmp_path, monkeypatch):
    """A flow pass whose only row hangs: the row is deferred and rolled back, the
    prologue already ran and the tail (review_pr, judgment) still runs."""
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch)
    hung = {"on": False}
    from directive_queue_mcp import dispatch_txn
    rolled = []
    monkeypatch.setattr(dispatch_txn, "rollback_if_pending",
                        lambda sd, file, reason="": rolled.append(file) or [])

    def redispatch(repo, file):
        hung["on"] = True
        return {}

    sm.deps = lambda s_: _deps([_d("R", "A.md")], redispatch)

    def spawn(target):
        w = _Waiter(target, lambda: hung["on"] is False)
        return w

    # tier-2 steps and the prologue go through the same seam; only the row hangs
    sm.spawn_step = spawn
    out = _flow(st_, {}, sm, clock)
    assert rolled == ["A.md"]
    assert out["deferred_rows"] == ["R/A.md"]
    assert order[0] == "bookkeeping" and "review_pr" in order and "judgment" in order
    assert "deferred=R/A.md" in _log(st_)


def test_off_mode_is_byte_identical_to_the_current_flow(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices="off")
    st_.propel = {"enabled": True}
    state = {}
    out = _flow(st_, state, sm, clock)
    assert "slices" not in calls["maint"][0]                # the call is the old call
    assert calls["maint"][0]["budget_s"] == HARD - clock.t - levels._FLOW_MAINT_RESERVE_S
    assert "bookkeeping" not in order and calls["propel"] == []
    assert "flow_budget" not in state                       # nothing recorded
    assert "flow slices" not in _log(st_)
    assert order == ["maintenance", "review_pr", "judgment"]


def test_shadow_mode_logs_the_plan_and_changes_nothing(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices="shadow")
    st_.propel = {"enabled": True}
    state = {}
    _history(state, "row:approved", 600.0)                  # would be deferred if live
    dispatched = []
    sm.deps = lambda s_: _deps([_d("R", "A.md")],
                               lambda repo, file: dispatched.append(file) or {})
    out = _flow(st_, state, sm, clock)
    assert dispatched == ["A.md"]                           # ran exactly as today
    assert "bookkeeping" not in order and calls["propel"] == []
    assert out["deferred_rows"] == []
    line = [ln for ln in _log(st_).splitlines() if "flow slices (shadow)" in ln]
    # a 600 s row is beyond the one-row cap: shadow now reports it as heavy/out-of-band
    assert line and "heavy row: R/A.md p90 600s needs out-of-band dispatch" in line[0]
    assert "would reserve tail 45s" in line[0]
    assert "would run prologue bookkeeping (10s slice), propel (10s slice)" in line[0]
    assert calls["maint"][0]["budget_s"] == HARD - clock.t - levels._FLOW_MAINT_RESERVE_S


def test_a_live_pass_logs_one_line_with_the_tail_debt(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch)
    state = {}
    flow_debt.note_prologue(state, "bookkeeping", "skipped")
    _flow(st_, state, sm, clock)
    lines = [ln for ln in _log(st_).splitlines() if "flow slices:" in ln]
    assert len(lines) == 1
    assert "prologue ran=bookkeeping" in lines[0]            # debt step ran
    assert "tail debt none" in lines[0] and "consecutive skips 0" in lines[0]


def test_debt_defers_the_advisory_tier2_steps_behind_maintenance(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch)
    state = {"maintenance_deferred": {"streak": 2, "rows": ["R/A.md"], "sweeps": []}}
    out = _flow(st_, state, sm, clock)
    assert "deferred tier-2" not in [r["step"] for r in out.get("skipped_tier2", [])]


# --- propel's sync half -----------------------------------------------------------


def test_propel_create_false_calls_no_create_replan_or_approve(tmp_path, monkeypatch):
    from tests_loop import test_propel as tp
    st = tp.settings(tmp_path, board=tp.board_yaml(("R", "active")))
    tp.repo(tmp_path, "R", tp.rm_block(tp.milestone("M1", exits=("file: missing.txt",), steps=[
        tp.step("M1.1", title="write the tests", kind="tests", size="S",
                accept=('test: "uv run pytest -q"',))])))
    sm = tp.seams(tmp_path)
    for name in ("_create", "_replan", "_next_step"):
        monkeypatch.setattr(propel, name, lambda *a, **k: pytest.fail("create path ran"))
    out = propel.run(st, NOW, sm, create=False)
    assert out["created"] == [] and sm.calls["approve"] == []


def test_propel_create_false_still_syncs_a_done_directive(tmp_path):
    from tests_loop import test_propel as tp
    from agentflow_board import roadmap
    st = tp.settings(tmp_path, board=tp.board_yaml(("R", "active")))
    root = tp.repo(tmp_path, "R", tp.rm_block(tp.milestone("M1", steps=[
        tp.step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md",
                accept=("file: marker.txt",))])), {"marker.txt": "x"})
    tp.write_directive(root, "Roadmap_M1_M1.1_Directive.md", "Done",
                       log=("2026-09-22 08:00 · agentflow-tick · none → Queued — made",
                            "2026-09-22 09:30 · robert-claude · Review → Done"))
    sm = tp.seams(tmp_path)
    out = propel.run(st, tp.NOW, sm, create=False)
    steps = {s.id: s for m in roadmap.load(root).milestones for s in m.steps}
    assert steps["M1.1"].status == "done" and out["created"] == []


def test_the_propel_pass_step_threads_create_false(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(propel, "default_seams", lambda *a, **k: object())
    monkeypatch.setattr(propel, "run", lambda settings, now, seams, **kw:
                        seen.update(kw) or {"created": [], "advanced": []})
    st_ = SimpleNamespace(propel={"enabled": True}, state_dir=tmp_path, log_file=tmp_path / "l")
    backlog.propel_pass(st_, None, NOW, None, True, create=False)
    assert seen == {"create": False}
    seen.clear()
    backlog.propel_pass(st_, None, NOW, None, True)
    assert seen == {}                                       # the tick's own pass is unchanged


# --- doctor -------------------------------------------------------------------------


def test_doctor_row_names_tail_debt_and_starved_steps():
    assert flow_debt.doctor_row({}, HARD) is None
    state = {}
    _history(state, "row:approved", 22.0)
    flow_debt.note_prologue(state, "bookkeeping", "skipped")
    ok, line = flow_debt.doctor_row(state, HARD)
    assert ok and "tail debt bookkeeping x1" in line and "row p90 22s" in line
    assert "prologue skipped 1 (last 20)" in line and "of 420s" in line
    flow_debt.note_prologue(state, "bookkeeping", "skipped")
    ok, line = flow_debt.doctor_row(state, HARD)
    assert not ok and "bookkeeping x2" in line               # skipped twice in a row
    state2 = {}
    for _ in range(3):
        flow_debt.note_prologue(state2, "propel", "starved")
    ok, line = flow_debt.doctor_row(state2, HARD)
    assert not ok                                            # starved in 3 of the last 5


def test_doctor_flow_budget_rows_include_the_slices_row(tmp_path):
    from agentflow_loop import doctor
    state = {}
    _history(state, "row:approved", 10.0)
    sd = tmp_path / "state"
    sd.mkdir()
    (sd / "levels.json").write_text(json.dumps(state), encoding="utf-8")
    st_ = SimpleNamespace(state_dir=sd, pulse=SimpleNamespace(level_hard_stop_s={"flow": 420}))
    rows = doctor._flow_budget_rows(st_)
    assert any(text.startswith("flow slices:") for _ok, text in rows)


# --- review round: shadow default, config, replay -----------------------------------


def test_flow_slices_defaults_to_shadow_and_validates():
    assert config.Pulse().flow_slices == "shadow"
    assert config._pulse({}).flow_slices == "shadow"
    for mode in ("off", "shadow", "live", "LIVE"):
        assert config._pulse({"flow_slices": mode}).flow_slices == mode.lower()
    for bad in ("on", "", "true", 1):
        with pytest.raises(config.ConfigError, match="flow_slices"):
            config._pulse({"flow_slices": bad})
    assert levels._slices_mode(SimpleNamespace(pulse=config.Pulse())) == "shadow"


def test_flow_prologue_string_false_never_reads_as_true():
    assert config._pulse({}).flow_prologue is True
    assert config._pulse({"flow_prologue": False}).flow_prologue is False
    assert config._pulse({"flow_prologue": "false"}).flow_prologue is False
    assert config._pulse({"flow_prologue": "False"}).flow_prologue is False
    assert config._pulse({"flow_prologue": "true"}).flow_prologue is True
    for bad in ("no", 0, ""):
        with pytest.raises(config.ConfigError, match="flow_prologue"):
            config._pulse({"flow_prologue": bad})
    assert config._pulse({}).flow_max_orphans == 2
    assert config._pulse({"flow_max_orphans": 3}).flow_max_orphans == 3


def test_the_known_pulse_keys_include_the_new_ones():
    assert {"flow_slices", "flow_prologue", "flow_max_orphans"} <= config._KNOWN_KEYS["pulse"]


def test_shadow_default_flow_changes_nothing_and_logs_the_would_lines(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices="shadow")
    state = {}
    out = _flow(st_, state, sm, clock)
    assert order == ["maintenance", "review_pr", "judgment"]
    assert out["deferred_rows"] == [] and "slices" in calls["maint"][0]
    assert any("flow slices (shadow): would run prologue" in ln for ln in _log(st_).splitlines())


def test_replay_reads_a_levels_json_by_path_and_never_writes_it(tmp_path):
    from agentflow_loop import flow_slices_report
    hist = [{"at": "x", "elapsed_s": 420.0, "hard_stopped": True, "step": "queue row A.md",
             "steps": []},
            {"at": "x", "elapsed_s": 420.0, "hard_stopped": True, "step": "review_pr",
             "steps": []},
            {"at": "x", "elapsed_s": 182.0, "hard_stopped": False, "step": "end", "steps": []}]
    state = {"flow_budget": {"history": hist}}
    _history(state, "row:approved", 20.0)
    path = tmp_path / "levels.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    before = path.read_bytes()
    r = flow_slices_report.replay(path, 420.0)
    assert (r["passes"], r["hard_stops"], r["would_become_row_deferrals"]) == (3, 2, 1)
    assert r["stops_elsewhere"] == {"review_pr": 1} and r["row_p90_s"] == 20.0
    assert r["tail_need_s"] == 45.0
    text = flow_slices_report.report(path, 420.0)
    assert "hard stops 2, of which 1 at a queue row" in text and "review_pr x1" in text
    assert flow_slices_report.main([str(path)]) == 0
    assert path.read_bytes() == before
    assert "no recorded flow passes" in flow_slices_report.report(tmp_path / "missing.json")


# --- review round: abandoned rows are not free -------------------------------------


class _Alive:
    """A worker that is still running (wait(0) says not finished)."""
    def __init__(self):
        self.finished = False

    def wait(self, timeout_s):
        return self.finished


def _hang_slices(state, **kw):
    return _slices(state, spawn=lambda t: _Waiter(t, False), **kw)


def test_an_abandoned_row_holds_an_agent_slot_until_its_thread_ends(tmp_path, monkeypatch):
    from agentflow_loop import hardware_alerts
    monkeypatch.setattr(hardware_alerts, "agent_cap", lambda settings, now: 1)
    st_ = _maint_settings(tmp_path)
    state = {}
    seen = []
    deps = _deps([_d("R", "A.md"), _d("R", "B.md")],
                 lambda repo, file: seen.append(file) or {})
    first = {"n": 0}

    def spawn(target):                           # only the first row hangs
        first["n"] += 1
        return _Waiter(target, first["n"] > 1)

    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0, clock=_Clock(),
                                        slices=_slices(state, spawn=spawn))
    assert seen == ["A.md"]                    # A hung: its slot is taken, B must not dispatch
    assert out["dispatched"] == [] and "R/A.md" in out["deferred_rows"]
    assert set(queue_steps._ORPHANS) == {"R/A.md"}       # keyed repo + file


def test_a_late_result_from_an_abandoned_row_is_reported_next_pass(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = {}
    worker = {}

    class W(_Alive):
        def __init__(self):
            super().__init__()
            worker["w"] = self

    def spawn(target):
        target()
        return W()

    sl = _slices(state, spawn=spawn)
    out1 = queue_steps.queue_maintenance(st_, _deps([_d("R", "A.md")]), NOW, 0,
                                         budget_s=1000.0, clock=_Clock(), slices=sl)
    assert out1["dispatched"] == []                      # abandoned: not merged yet
    worker["w"].finished = True                          # its thread ends
    out2 = queue_steps.queue_maintenance(st_, _deps([]), NOW, 0, budget_s=1000.0,
                                         clock=_Clock(), slices=_slices(state))
    assert out2["dispatched"] == ["R/A.md"]              # no under-report
    assert queue_steps._ORPHANS == {}


def test_the_orphan_cap_admits_no_further_rows_and_logs_it(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = {}
    for name in ("R/X.md", "R/Y.md"):
        queue_steps._ORPHANS[name] = {"worker": _Alive(), "row_out": {}, "row_rc": {}, "key": name}
    seen = []
    deps = _deps([_d("R", "A.md"), _d("R", "B.md")],
                 lambda repo, file: seen.append(file) or {})
    sl = _slices(state, max_orphans=2)
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0, clock=_Clock(),
                                        slices=sl)
    assert seen == [] and out["deferred_rows"] == ["R/A.md", "R/B.md"]
    assert "cap 2" in sl["deferred_why"]["R/A.md"]
    assert _log(st_).count("orphan cap reached") == 1     # one line per pass, not per row
    # below the cap rows are admitted again
    queue_steps._ORPHANS.pop("R/Y.md")
    queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0, clock=_Clock(),
                                  slices=_slices(state, max_orphans=2))
    assert seen == ["A.md", "B.md"]


def test_a_row_hung_before_its_first_side_effect_cannot_start_one_after_abandonment(tmp_path):
    """No dispatch marker exists yet, so rollback is a no-op: the revoked flag is
    what stops the orphan from dispatching (or writing status) later."""
    st_ = _maint_settings(tmp_path)
    state = {}
    held = {}
    effects = []

    def spawn(target):
        held["target"] = target                           # the worker never even started
        return _Waiter(lambda: None, False)

    deps = _deps([_d("R", "A.md")], lambda repo, file: effects.append(("redispatch", file)) or {})
    deps.set_status = lambda *a, **k: effects.append(("set_status", a)) or {}
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0, clock=_Clock(),
                                        slices=_slices(state, spawn=spawn))
    assert "R/A.md" in out["deferred_rows"] and effects == []
    held["target"]()                                      # the orphan wakes up late
    assert effects == []                                  # ...and may not dispatch or write
    # an un-revoked row (the normal path) still dispatches through the same guard
    out = queue_steps.queue_maintenance(st_, _deps([_d("R", "B.md")],
                                                   lambda r, f: effects.append(("redispatch", f)) or {}),
                                        NOW, 0, budget_s=1000.0, clock=_Clock(),
                                        slices=_slices(state))
    assert effects == [("redispatch", "B.md")] and out["dispatched"] == ["R/B.md"]


def test_revocable_deps_only_block_non_reads():
    rc = {"revoked": False}
    deps = SimpleNamespace(directives=lambda: [1], redispatch=lambda r, f: "ok",
                           service=SimpleNamespace(set_status=lambda *a: "ok"))
    guard = queue_steps._Revocable(deps, rc)
    assert guard.redispatch("R", "A.md") == "ok" and guard.service.set_status() == "ok"
    rc["revoked"] = True
    assert guard.directives() == [1]                      # reads stay available
    with pytest.raises(queue_steps._Revoked):
        guard.redispatch("R", "A.md")
    with pytest.raises(queue_steps._Revoked):
        guard.service.set_status()


# --- review round: ordering, cursor, cost classes ------------------------------------


def _ordered_run(tmp_path, monkeypatch, state, budget, cost=100.0):
    from agentflow_loop import auto_approve
    st_ = _maint_settings(tmp_path)
    clock = _Clock()
    seen = []
    monkeypatch.setattr(auto_approve, "auto_approve",
                        lambda *a, **k: seen.append("auto-approve") or {})
    from agentflow_loop import priority_maintenance
    monkeypatch.setattr(priority_maintenance, "sweep",
                        lambda *a, **k: seen.append("priority") or {})

    def redispatch(repo, file):
        seen.append(file)
        clock.t += cost
        return {}

    deps = _deps([_d("R", f"{c}.md") for c in "ABCD"], redispatch)
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=budget, clock=clock,
                                        slices=_slices(state))
    return st_, seen, out


def test_starved_rows_run_after_the_head_sweeps_in_ring_order(tmp_path, monkeypatch):
    state = {"flow_budget": {"row_defer": {"R/D.md": 2, "R/C.md": 2}}}
    _st, seen, out = _ordered_run(tmp_path, monkeypatch, state, budget=1000.0)
    assert seen[:2] == ["auto-approve", "priority"]       # the sweeps stay first
    assert seen[2:6] == ["C.md", "D.md", "A.md", "B.md"]   # starved in ring order, then the rest


def test_the_cursor_never_resumes_past_an_unvisited_unit(tmp_path, monkeypatch):
    from agentflow_loop.pulse_steps.queue_cursor import _load_cursor
    state = {"flow_budget": {"row_defer": {"R/D.md": 2}}}
    st_, seen, out = _ordered_run(tmp_path, monkeypatch, state, budget=200.0)
    assert seen[:4] == ["auto-approve", "priority", "D.md", "A.md"]   # D jumped, then A
    # visited: aa, priority, D, A. The ring prefix aa, priority, A ends before B (unvisited);
    # D, visited out of order, must not drag the cursor past B and C.
    assert _load_cursor(st_) == "row:R/A.md"
    assert "R/B.md" in out["deferred_rows"] and "R/C.md" in out["deferred_rows"]


def test_the_cost_classes_do_not_mix_instant_rows_with_real_dispatches():
    state = {}
    for _ in range(5):
        queue_steps._record_row(state, "R/held.md", "row:approved", 0.1, flow_slices.OK, False)
    queue_steps._record_row(state, "R/real.md", "row:approved", 60.0, flow_slices.OK, True)
    assert flow_slices.p90(state, "row:approved") == 60.0      # not diluted by the held rows
    assert flow_slices.p90(state, "row:other") == 0.1


def test_a_chronically_hung_row_raises_its_own_cost_but_not_the_class():
    state = {}
    for _ in range(4):
        queue_steps._record_row(state, "R/hung.md", "row:approved", 200.0,
                                flow_slices.STUCK, False)
    assert flow_slices.p90(state, "row:approved") is None           # class stays ok-only
    assert flow_slices.row_cost(state, "row:approved", "R/hung.md") == 200.0
    assert flow_slices.row_cost(state, "row:approved", "R/other.md") == 0.0
    assert flow_slices.unit_budget_s(state, "row:approved", 1000.0, row_key="R/hung.md") == 300.0


# --- review round: skip_sweeps only when the prologue ran; live twins ----------------


def test_the_ring_keeps_its_bookkeeping_unit_when_the_prologue_did_not_run(
        tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch)
    hang = {"on": False}

    def bookkeeping(settings, deps, now, *, budget_s, focus=frozenset()):
        order.append("bookkeeping")
        hang["on"] = True                                  # the prologue step hangs
        return {}

    monkeypatch.setattr(queue_steps, "bookkeeping_prologue", bookkeeping)

    def spawn(target):
        def done():
            was, hang["on"] = hang["on"], False
            return not was
        return _Waiter(target, done)

    sm.spawn_step = spawn
    _flow(st_, {}, sm, clock)
    assert calls["maint"][0]["slices"]["skip_sweeps"] == set()      # the ring still runs it
    assert "prologue bookkeeping over its" in _log(st_)


def test_bookkeeping_prologue_runs_before_auto_approve_and_the_dead_run_logic(
        tmp_path, monkeypatch):
    from agentflow_loop import auto_approve
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(auto_approve, "auto_approve",
                        lambda *a, **k: order.append("auto_approve") or {})
    dead = SimpleNamespace(
        repo="R", path=Path("C:/ws/R/docs/directives/Dead.md"), queue_label="In progress",
        explicit_status="In progress", has_queue_block=True, branch="b", base_branch="main",
        title="Dead", last_modified=NOW.timestamp(), assigned_to="claude")
    deps = _deps([dead])
    deps.last_runs = lambda: {("r", "dead.md"): {"pid": 4242, "started": "2026-12-03T11:00:00",
                                                  "log": None}}
    deps.set_status = lambda *a, **k: order.append("set_status") or {}
    sm.deps = lambda s_: deps
    _flow(st_, {}, sm, clock)
    assert order.index("bookkeeping") < order.index("auto_approve")
    if "set_status" in order:                              # the dead-run Review/Blocked write
        assert order.index("bookkeeping") < order.index("set_status")


def _watch_timeout(tmp_path, slices, hard):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "accounts-ok").write_text(NOW.isoformat(), encoding="utf-8")
    pulse = (config.Pulse(watch_budget_s=90, flow_slices=slices) if hard is None else
             config.Pulse(watch_budget_s=90, flow_slices=slices, level_hard_stop_s={"flow": hard}))
    st_ = _maint_settings(tmp_path, pulse)
    timeouts = []

    def spawn(target):
        target()

        class W:
            def wait(self, t):
                timeouts.append(t)
                return False
        return W()

    sm = SimpleNamespace(
        task_state=lambda n: "Running", notifier=lambda s_: SimpleNamespace(
            notify=lambda text, urgent=False: "sent"),
        enough_ram=lambda s_: (True, ""), snapshot=lambda s_, now: None,
        watch=lambda s_, n: {"behind": {}}, spawn_step=spawn,
        deps=lambda s_: _deps([]), pid_alive=lambda pid: False)
    levels._LIVE_STEPS.clear()                   # each case is its own pass
    levels.flow(st_, {}, NOW, sm)
    return timeouts[0]


def test_a_hung_watch_is_cut_at_the_computed_bound_under_slices(tmp_path):
    """live: step bound = min(240 s floor, hard stop - elapsed - reserve), reserve =
    tail need 45 + two 10 s prologue slices + the 30 s queue minimum = 95 s. 205 s at
    the 300 s default hard stop; 240 s at 420 s. Live mode can only tighten the
    bound, never loosen it."""
    assert _watch_timeout(tmp_path / "a", "live", None) == pytest.approx(205.0, abs=1.0)
    assert _watch_timeout(tmp_path / "b", "live", 420) == pytest.approx(240.0, abs=1.0)
    # shadow and off leave the pre-slice 240 s / 60 s-reserve arithmetic alone
    assert _watch_timeout(tmp_path / "c", "shadow", None) == pytest.approx(240.0, abs=1.0)
    assert _watch_timeout(tmp_path / "d", "off", None) == pytest.approx(240.0, abs=1.0)


def test_live_flow_records_the_tail_units(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch)
    state = {}
    _flow(st_, state, sm, clock)
    units = state["flow_budget"]["units"]
    assert {"tail:review_pr", "tail:judgment", "tail:publish", "prologue:bookkeeping"} <= set(units)
    assert all(rows[0]["outcome"] == "ok" for rows in units.values())


# --- review round: propel's prologue never runs a suite -------------------------------


def test_propel_create_false_never_runs_a_scoped_test_entry(tmp_path):
    from tests_loop import test_propel as tp
    st = tp.settings(tmp_path, board=tp.board_yaml(("R", "active")))
    tp.repo(tmp_path, "R", tp.rm_block(tp.milestone(
        "M1", exits=('test: "uv run pytest -q tests/test_x.py"',),
        steps=[tp.step("M1.1", status="done")])))
    sm = tp.seams(tmp_path)
    out = propel.run(st, tp.NOW, sm, create=False)
    assert sm.calls["run"] == []                           # no suite inside the short slice
    assert any("test left to the full propel pass" in line for line in out["skipped"])
    (st.state_dir / "propel.json").unlink()                # forget the exit-check cadence
    sm2 = tp.seams(tmp_path)
    propel.run(st, tp.NOW, sm2)                            # the full pass still measures it
    assert sm2.calls["run"]


# --- follow-ups: keys, pruning, orphan cap floor, the late dispatch ---------------------


def test_same_named_files_in_two_repos_do_not_collide_as_orphans(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = {}
    seen = []
    deps = _deps([_d("R1", "A.md"), _d("R2", "A.md")],
                 lambda repo, file: seen.append(repo) or {})
    sl = _slices(state, spawn=lambda t: _Waiter(t, False), max_orphans=5)
    queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0, clock=_Clock(), slices=sl)
    assert set(queue_steps._ORPHANS) == {"R1/A.md", "R2/A.md"}     # neither overwrote the other
    assert {k for k in levels._LIVE_STEPS} == {"row:R1/A.md", "row:R2/A.md"}


def test_per_row_records_are_capped_and_keep_the_newest():
    state = {}
    for i in range(flow_slices.MAX_ROW_KEYS + 100):
        flow_slices.record_unit(state, f"row@R/F{i}.md", 1.0)
    flow_slices.record_unit(state, "tail:publish", 1.0)
    units = state["flow_budget"]["units"]
    rows = [k for k in units if k.startswith("row@")]
    assert len(rows) == flow_slices.MAX_ROW_KEYS
    assert f"row@R/F{flow_slices.MAX_ROW_KEYS + 99}.md" in units and "row@R/F0.md" not in units
    assert "tail:publish" in units                       # only row@ keys are pruned
    flow_slices.record_unit(state, "row@R/F100.md", 2.0)  # touching a row keeps it
    assert "row@R/F100.md" in state["flow_budget"]["units"]


def test_flow_max_orphans_below_one_is_rejected():
    for bad in (0, -1, 1.5, "2"):
        with pytest.raises(config.ConfigError, match="flow_max_orphans"):
            config._pulse({"flow_max_orphans": bad})
    assert config._pulse({"flow_max_orphans": 1}).flow_max_orphans == 1


def test_a_zero_cap_in_the_slice_dict_still_limits_orphans(tmp_path):
    st_ = _maint_settings(tmp_path)
    for name in ("R/X.md", "R/Y.md"):                   # 0 reads as the default cap of 2
        queue_steps._ORPHANS[name] = {"worker": _Alive(), "row_out": {}, "row_rc": {}, "key": name}
    seen = []
    deps = _deps([_d("R", "A.md")], lambda repo, file: seen.append(file) or {})
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0, clock=_Clock(),
                                        slices=_slices({}, max_orphans=0))
    assert seen == [] and out["deferred_rows"] == ["R/A.md"]


def test_a_late_dispatch_is_not_repeated_and_counts_against_the_cap(tmp_path, monkeypatch):
    from agentflow_loop import hardware_alerts
    st_ = _maint_settings(tmp_path)
    worker = {}

    class W(_Alive):
        def __init__(self):
            super().__init__()
            worker["w"] = self

    def spawn(target):
        target()                                     # the dispatch COMPLETES, but late
        return W()

    state = {}
    queue_steps.queue_maintenance(st_, _deps([_d("R", "A.md")]), NOW, 0, budget_s=1000.0,
                                  clock=_Clock(), slices=_slices(state, spawn=spawn))
    worker["w"].finished = True
    seen = []
    # the queue still reads the row as Approved (its claim was rolled back): do not dispatch again
    deps = _deps([_d("R", "A.md"), _d("R", "B.md")], lambda repo, file: seen.append(file) or {})
    caps = []
    monkeypatch.setattr(hardware_alerts, "agent_cap",
                        lambda settings, now: caps.append(1) or 1)
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0, clock=_Clock(),
                                        slices=_slices(state))
    assert out["dispatched"] == ["R/A.md"]               # the late dispatch is reported...
    assert seen == []                                    # ...A is not dispatched again, and the
    assert "R/A.md" in queue_steps._LATE_DISPATCHED      # slot it holds keeps B (cap 1) waiting
    for _ in range(queue_steps._LATE_PASSES):
        queue_steps.queue_maintenance(st_, _deps([]), NOW, 0, budget_s=1000.0, clock=_Clock(),
                                      slices=_slices(state))
    assert queue_steps._LATE_DISPATCHED == {}            # the guard expires; the queue's own state rules


def test_an_abandoned_row_cannot_reach_the_unguarded_calls_after_revocation(
        tmp_path, monkeypatch):
    """diagnose_run is no longer whitelisted, and refusals.record / gate_log are
    checked: a revoked worker that wakes inside the dead-run path writes nothing."""
    from agentflow_loop import gate_log, refusals
    st_ = _maint_settings(tmp_path)
    calls = []
    monkeypatch.setattr(refusals, "record", lambda *a, **k: calls.append("refusals"))
    monkeypatch.setattr(gate_log, "clear", lambda *a, **k: calls.append("gate_clear"))
    held = {}

    def spawn(target):
        held["target"] = target
        return _Waiter(lambda: None, False)

    deps = _deps([_d("R", "A.md")])
    deps.last_runs = lambda: {("r", "a.md"): {"pid": 4242, "started": "2026-12-03T11:00:00",
                                              "log": None}}
    deps.branch_has_commits = lambda repo, branch: False
    deps.diagnose_run = lambda *a: calls.append("diagnose") or None
    queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=1000.0, clock=_Clock(),
                                  slices=_slices({}, spawn=spawn))
    held["target"]()
    assert calls == []
