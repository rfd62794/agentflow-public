"""Flow_Budget_Squeeze: the pure budget helpers, and the flow level's honest
step labels, 70% review_pr skip and owed-first rerun - all on fake clocks and
seams (no subprocess, no gh, no sleep)."""

import json
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import (board, collective, config, flow_budget, hard_stop, levels,
                            pulse_steps, tick, tick_watchdog)

NOW = datetime(2026, 12, 3, 12, 0)
LIMIT = 420.0


# --- pure helpers ------------------------------------------------------------

@pytest.mark.parametrize("elapsed,skip", [(293.9, False), (294.0, True), (300.0, True)])
def test_skip_decision_at_69_70_71_percent(elapsed, skip):
    assert flow_budget.should_skip_review_pr(elapsed, LIMIT) is skip


def test_no_hard_stop_never_skips():
    assert not flow_budget.should_skip_review_pr(10_000, None)
    assert not flow_budget.should_skip_review_pr(10_000, 0)
    assert not flow_budget.should_skip_review_pr("junk", "junk")


def test_history_is_capped_and_keeps_the_top_five_steps():
    state = {}
    for i in range(25):
        flow_budget.record_flow(
            state, at=NOW, elapsed_s=float(i), hard_stopped=False, step="end",
            steps=[(f"s{n}", float(n)) for n in range(8)], keep=20)
    history = state["flow_budget"]["history"]
    assert len(history) == 20 and history[-1]["elapsed_s"] == 24.0
    assert history[0]["elapsed_s"] == 5.0
    assert history[-1]["steps"] == [["s7", 7.0], ["s6", 6.0], ["s5", 5.0],
                                    ["s4", 4.0], ["s3", 3.0]]


def _state(*elapsed, stopped=()):
    state = {}
    for i, e in enumerate(elapsed):
        flow_budget.record_flow(state, at=NOW, elapsed_s=e, hard_stopped=i in stopped,
                                step="review_pr", steps=[("review_pr", e / 2)])
    return state


def test_doctor_row_text_and_ok_until_85_percent():
    state = _state(100.0, 200.0, 300.0)
    state["flow_budget"]["review_pr"] = {"skipped_total": 2}
    [(ok, line)] = flow_budget.doctor_rows(state, LIMIT)
    assert ok
    assert line == ("flow budget: last 3 flows avg 200s max 300s of 420s (71%), "
                    "hard stops 0 (last 3), review_pr skipped 2, "
                    "slowest step review_pr 150s")


def test_doctor_row_goes_not_ok_at_85_percent_and_on_a_hard_stop():
    assert flow_budget.doctor_rows(_state(100.0, 357.0), LIMIT)[0][0] is False
    assert flow_budget.doctor_rows(_state(100.0, 356.0), LIMIT)[0][0] is True
    [(ok, line)] = flow_budget.doctor_rows(_state(50.0, 420.0, stopped=(1,)), LIMIT)
    assert not ok and "hard stops 1 (last 2)" in line


def test_without_a_limit_the_row_shows_elapsed_and_never_fails():
    [(ok, line)] = flow_budget.doctor_rows(_state(1000.0), None)
    assert ok and "max 1000s," in line and "%" not in line


@pytest.mark.parametrize("bad", [None, "x", [], {"flow_budget": 3},
                                 {"flow_budget": {"history": "x"}},
                                 {"flow_budget": {"history": [1, None, {"elapsed_s": "z",
                                                                        "steps": 4}]}}])
def test_malformed_state_reads_as_empty_and_never_raises(bad):
    flow_budget.summarize(bad, LIMIT)
    rows = flow_budget.doctor_rows(bad, LIMIT)
    assert all(ok for ok, _ in rows)
    assert flow_budget.review_pr_owed(bad) is False


def test_skip_and_clear_bookkeeping_counts_streak_and_owed():
    state = {"flow_budget": {"review_pr": "garbage"}}
    flow_budget.record_review_pr_skip(state, NOW)
    rec = state["flow_budget"]["review_pr"]
    assert rec == {"owed": True, "skipped_total": 1, "skipped_streak": 1,
                   "last_skip_at": NOW.isoformat()}
    flow_budget.clear_review_pr_owed(state)
    assert not flow_budget.review_pr_owed(state)
    flow_budget.record_review_pr_skip(state, NOW)
    assert state["flow_budget"]["review_pr"]["skipped_total"] == 2
    assert state["flow_budget"]["review_pr"]["skipped_streak"] == 1


# --- the flow level ----------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_live_steps():
    levels._LIVE_STEPS.clear()
    yield
    levels._LIVE_STEPS.clear()


class _Sync:
    """run_level spawn seam: runs the target to completion on its own thread
    (the step journal is thread-local, so an inline run would clear the outer
    level's journal) and reports it finished - no sleep, no real hang."""
    def __init__(self, target):
        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()
        self.thread.join(30)

    def wait(self, timeout_s):
        return True


class _Stall(BaseException):
    """Escapes every `except Exception` in flow, so run_level names the step."""


def _settings(tmp_path):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "accounts-ok").write_text(NOW.isoformat(), encoding="utf-8")
    return SimpleNamespace(
        workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log",
        lock_file=sd / "tick.lock", state_file=sd / "state.json", inbox=sd / "inbox",
        processing=sd / "processing", done=sd / "done", reviews=sd / "reviews",
        alive_file=sd / "resident.alive", protected=frozenset(), board_file=None,
        pulse=config.Pulse(levels=("flow",), level_hard_stop_s={"flow": int(LIMIT)},
                           flow_slices="off"))   # these cases pin the pre-slice flow


def _rig(tmp_path, monkeypatch, maint_cost=0.0):
    """A flow harness on a fake clock: queue maintenance 'takes' maint_cost
    seconds; review_pr and judgment are recorded in `order`."""
    clock = {"t": 0.0}
    order = []

    def maintenance(*a, **k):
        order.append("maintenance")
        clock["t"] += maint_cost
        return {"blocked": [], "dispatched": [], "errors": []}

    def review(settings, deps, now, notify_fn, **kw):
        order.append("review_pr")
        assert kw.get("deadline_s") == levels._REVIEW_PR_BOUND_S
        return {"posed": [], "held": [], "errors": []}

    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setattr(tick, "queue_maintenance", maintenance)
    monkeypatch.setitem(pulse_steps.REGISTRY, "review_pr", review)
    monkeypatch.setitem(pulse_steps.REGISTRY, "judgment_pass",
                        lambda *a, **k: order.append("judgment") or {})
    sm = SimpleNamespace(
        task_state=lambda name: "Running", notifier=lambda s_: SimpleNamespace(
            notify=lambda text, urgent=False: "sent"),
        enough_ram=lambda s_: (True, ""), snapshot=lambda s_, now: None,
        watch=lambda s_, n: {"watched": True},
        deps=lambda s_: SimpleNamespace(directives=lambda: [], last_runs=lambda: {},
                                        pid_alive=lambda pid: False),
        pid_alive=lambda pid: False, monotonic=lambda: clock["t"], spawn_step=_Sync)
    return clock, order, sm


def _flow(settings, state, sm, clock):
    return levels.flow(settings, state, NOW, sm, levels._Budget(0, clock=sm.monotonic))


def test_a_late_level_skips_review_pr_and_records_it(tmp_path, monkeypatch):
    """390 s of a 420 s hard stop is gone after queue maintenance: review_pr is
    not called, the skip is recorded, and the level returns normally."""
    st_ = _settings(tmp_path)
    clock, order, sm = _rig(tmp_path, monkeypatch, maint_cost=390.0)
    state = {}
    out = _flow(st_, state, sm, clock)
    assert "review_pr" not in order and order[-1] == "judgment"
    assert out["review_pr"] == {"skipped": "level 70% spent", "elapsed_s": 390.0,
                                "limit_s": LIMIT}
    rec = state["flow_budget"]["review_pr"]
    assert rec["owed"] is True and rec["skipped_total"] == 1 and rec["skipped_streak"] == 1
    assert rec["last_skip_at"] == NOW.isoformat()
    assert "error" not in out


def test_under_budget_review_pr_runs_after_maintenance_as_before(tmp_path, monkeypatch):
    st_ = _settings(tmp_path)
    clock, order, sm = _rig(tmp_path, monkeypatch, maint_cost=100.0)
    state = {}
    out = _flow(st_, state, sm, clock)
    assert order == ["maintenance", "review_pr", "judgment"]
    assert out["review_pr"] == {"posed": [], "held": [], "errors": []}
    assert "flow_budget" not in state


def test_no_hard_stop_configured_never_skips(tmp_path, monkeypatch):
    st_ = _settings(tmp_path)
    st_.pulse = config.Pulse(levels=("flow",))
    st_.pulse.level_hard_stop_s.pop("flow", None)
    clock, order, sm = _rig(tmp_path, monkeypatch, maint_cost=9999.0)
    _flow(st_, {}, sm, clock)
    assert "review_pr" in order


def test_a_skipped_review_pr_runs_first_next_pass_and_is_never_skipped_twice(
        tmp_path, monkeypatch):
    st_ = _settings(tmp_path)
    clock, order, sm = _rig(tmp_path, monkeypatch, maint_cost=390.0)
    state = {}
    _flow(st_, state, sm, clock)                         # pass 1: skipped, owed
    assert state["flow_budget"]["review_pr"]["owed"] is True
    order.clear()
    clock["t"] = 0.0
    out = _flow(st_, state, sm, clock)                   # pass 2: late again
    assert order[:2] == ["review_pr", "maintenance"]     # owed work goes first
    assert order.count("review_pr") == 1
    assert out["review_pr"] == {"posed": [], "held": [], "errors": []}
    rec = state["flow_budget"]["review_pr"]
    assert rec["owed"] is False and rec["skipped_streak"] == 0
    assert rec["skipped_total"] == 1


def test_an_abandoned_review_pr_worker_is_bounded_and_not_stacked(tmp_path, monkeypatch):
    st_ = _settings(tmp_path)
    clock, order, sm = _rig(tmp_path, monkeypatch)

    def spawn(target):
        worker = _Sync(target)
        if order and order[-1] == "review_pr":      # only review_pr's worker hangs
            worker.wait = lambda timeout_s: False
        return worker

    sm.spawn_step = spawn
    out = _flow(st_, {}, sm, clock)
    assert out["review_pr"]["bounded"] == ["review_pr: bounded"]
    assert "review_pr" in levels._LIVE_STEPS              # reuses the tier-2 rule
    order.clear()
    out = _flow(st_, {}, sm, clock)                       # worker "still alive"
    assert order.count("review_pr") == 0
    assert out["review_pr"] == {"skipped": "previous worker still running"}


@pytest.mark.parametrize("where,expected", [
    ("hidden-children hook", "hidden-children hook"),
    ("console hider", "console hider"),
    ("budget gates", "budget gates"),
    ("focus repos", "focus repos"),
    ("judgment", "judgment_pass"),
    ("snapshot", "snapshot"),
    ("collective publish", "collective publish"),
])
def test_each_formerly_folded_step_is_named_by_the_hard_stop(
        tmp_path, monkeypatch, where, expected):
    st_ = _settings(tmp_path)
    st_.collective = {"enabled": True}
    clock, order, sm = _rig(tmp_path, monkeypatch)

    def stall(*a, **k):
        raise _Stall()

    if where == "hidden-children hook":
        monkeypatch.setattr(tick_watchdog, "ensure_hidden_children", stall)
    else:
        monkeypatch.setattr(tick_watchdog, "ensure_hidden_children", lambda s_: [])
    if where == "console hider":
        monkeypatch.setattr(tick_watchdog, "ensure_console_hider", stall)
    else:
        monkeypatch.setattr(tick_watchdog, "ensure_console_hider", lambda s_: "present")
    if where == "budget gates":
        monkeypatch.setattr(tick, "budget_gates", stall)
    if where == "focus repos":
        monkeypatch.setattr(board, "focus_repos", stall)
    else:
        monkeypatch.setattr(board, "focus_repos", lambda s_: None)
    if where == "judgment":
        monkeypatch.setitem(pulse_steps.REGISTRY, "judgment_pass", stall)
    monkeypatch.setattr(board, "enabled", lambda s_: True)
    if where == "snapshot":
        sm.snapshot = stall
    monkeypatch.setattr(collective, "publish_if_changed",
                        stall if where == "collective publish" else lambda *a, **k: {})
    outcome = hard_stop.run_level(
        lambda: _flow(st_, {}, sm, clock), clock=sm.monotonic, spawn=_Sync)
    assert isinstance(outcome.error, _Stall)
    assert outcome.step == expected


def test_the_doctor_row_reads_levels_json_against_the_flow_limit(tmp_path):
    from agentflow_loop import doctor
    st_ = _settings(tmp_path)
    assert doctor._flow_budget_rows(st_) == []            # no levels.json yet
    state = _state(100.0, 380.0)
    (st_.state_dir / "levels.json").write_text(json.dumps(state), encoding="utf-8")
    [(ok, line)] = doctor._flow_budget_rows(st_)
    assert not ok and line.startswith("flow budget: last 2 flows avg 240s max 380s of 420s (90%)")


# --- Flow_Tail_Guarantee: the units record rides beside the pass history -----------


def test_units_record_coexists_with_the_flow_history_and_malformed_state_reads_empty():
    from agentflow_loop import flow_slices
    state = {}
    flow_budget.record_flow(state, at=NOW, elapsed_s=12, steps=[("watch", 9)],
                            hard_stopped=False, step="end")
    flow_slices.record_unit(state, "tail:review_pr", 40.0)
    assert state["flow_budget"]["history"][0]["elapsed_s"] == 12.0
    assert state["flow_budget"]["units"]["tail:review_pr"][0]["s"] == 40.0
    assert flow_budget.summarize(state, LIMIT)["count"] == 1
    for junk in ({"flow_budget": {"units": "x", "history": []}}, {"flow_budget": []}):
        assert flow_slices.p90(junk, "tail:review_pr") is None
        assert flow_budget.summarize(junk, LIMIT)["count"] == 0
