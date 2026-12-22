"""flow_slices = "prologue": the cheap tail (bookkeeping sweep, propel sync) runs
first in its own slices; the queue walk is EXACTLY today's. Same queue state ->
the same row actions in the same order as `off`, on the same fake seams."""

from types import SimpleNamespace

import pytest

from agentflow_loop import config, flow_slices, levels, pulse_steps
from agentflow_loop.pulse_steps import queue as queue_steps
from tests_loop.test_flow_slices import (HARD, NOW, _d, _deps, _flow, _flow_rig, _history,
                                         _log, _no_live_workers)  # noqa: F401


def _world(tmp_path, monkeypatch, mode):
    """A queue with every row kind the walk acts on, recording each deps write."""
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices=mode, tier2_cost=60.0)
    st_.propel = {"enabled": True}
    acts = []
    rows = [_d("R", "A.md"), _d("R", "B.md"), _d("R", "C.md", "Blocked"),
            _d("R2", "A.md"), _d("R", "D.md", "Queued")]
    deps = _deps(rows, lambda repo, file: acts.append(("redispatch", repo, file)) or {})
    deps.set_status = lambda *a, **k: acts.append(("set_status", a)) or {}
    deps.approve = lambda repo, file: acts.append(("approve", repo, file)) or {}
    sm.deps = lambda s_: deps
    state = {}
    # history that would make LIVE defer, promote and slice these rows (never in prologue)
    _history(state, "row:approved", 600.0)
    _history(state, "row@R/A.md", 600.0)
    return st_, clock, order, calls, sm, state, acts


def _run(tmp_path, monkeypatch, mode):
    st_, clock, order, calls, sm, state, acts = _world(tmp_path, monkeypatch, mode)
    out = _flow(st_, state, sm, clock)
    return st_, order, calls, state, acts, out


def test_prologue_mode_walks_the_queue_exactly_as_off_does(tmp_path, monkeypatch):
    _s, off_order, off_calls, off_state, off_acts, off_out = _run(
        tmp_path / "off", monkeypatch, "off")
    st_, order, calls, state, acts, out = _run(tmp_path / "pro", monkeypatch, "prologue")
    assert acts == off_acts and acts                       # same writes, same order, nonempty
    for key in ("dispatched", "blocked", "errors", "held", "deferred_rows", "deferred",
                "retried", "surfaced"):
        assert out.get(key) == off_out.get(key), key
    assert calls["maint"][0]["budget_s"] == off_calls["maint"][0]["budget_s"]   # today's share
    # the only difference is the prologue itself
    assert order[:2] == ["bookkeeping", "propel"] and calls["propel"] == [False]
    assert "bookkeeping" not in off_order and off_calls["propel"] == []
    assert order[2:] == off_order                          # maintenance, review_pr, judgment as before
    # no row slicing machinery: no p90 admission, workers, orphans or out-of-band marks
    assert calls["maint"][0]["slices"] == {"mode": "prologue",
                                           "skip_sweeps": {"queue bookkeeping sweep"}}
    assert queue_steps._ORPHANS == {} and "deferred_why" not in calls["maint"][0]["slices"]
    units = state.get("flow_budget", {}).get("units", {})
    assert {k for k in units if k.startswith("row@")} == {"row@R/A.md"}   # only the seeded one
    assert "out_of_band" not in out and "out_of_band" not in state.get("flow_budget", {})


def test_prologue_mode_logs_its_one_line(tmp_path, monkeypatch):
    st_, order, calls, state, acts, out = _run(tmp_path, monkeypatch, "prologue")
    line = next(ln for ln in _log(st_).splitlines() if "flow slices (prologue)" in ln)
    assert "ran bookkeeping" in line and "propel" in line
    share = HARD - 60.0 - levels._FLOW_MAINT_RESERVE_S
    assert f"queue share {share:.0f}s (static)" in line


def test_the_ring_keeps_its_bookkeeping_unit_when_the_prologue_did_not_run(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices="prologue",
                                             flow_prologue=False)
    _flow(st_, {}, sm, clock)
    assert "bookkeeping" not in order
    assert calls["maint"][0]["slices"]["skip_sweeps"] == set()


def test_prologue_mode_never_skips_the_tail_twice_in_a_row(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices="prologue",
                                             tier2_cost=380.0)
    st_.propel = {"enabled": True}
    run_seams = SimpleNamespace(**{**vars(sm), "start_task": lambda n: True,
                                   "port_open": lambda p: True, "spawn_tick": lambda: None,
                                   "ps": lambda c: (0, ""), "devin": lambda e, *a: (0, "latest"),
                                   "last_runs": lambda: {}, "canonical_remote": lambda r: "origin"})
    orig = levels._Budget
    monkeypatch.setattr(levels, "_Budget", lambda s: orig(s, clock=clock))
    import json
    levels.run(st_, NOW, seams=run_seams)
    debt = json.loads((st_.state_dir / "levels.json").read_text())["flow_budget"]["tail_debt"]
    assert debt == {"bookkeeping": 1, "propel": 1}          # no room: skipped once, owed
    order.clear()
    clock.t = 0.0
    sm.watch = lambda s_, n: (setattr(clock, "t", clock.t + 405.0), {"behind": {}})[1]
    from datetime import datetime
    levels.run(st_, datetime(2026, 12, 3, 13, 0), seams=run_seams)
    assert order[:2] in (["bookkeeping", "propel"], ["propel", "bookkeeping"])
    assert not json.loads((st_.state_dir / "levels.json").read_text())["flow_budget"]["tail_debt"]


def test_config_accepts_prologue_and_still_rejects_junk():
    assert config._pulse({"flow_slices": "prologue"}).flow_slices == "prologue"
    with pytest.raises(config.ConfigError, match="prologue"):
        config._pulse({"flow_slices": "on"})
    assert levels._slices_mode(SimpleNamespace(pulse=config.Pulse(flow_slices="prologue"))) \
        == "prologue"
    assert levels._prologue_on(SimpleNamespace(pulse=config.Pulse(flow_slices="prologue")))
    assert not levels._prologue_on(SimpleNamespace(pulse=config.Pulse(flow_slices="shadow")))


def test_an_infeasible_plan_classifies_rows_against_todays_share_not_the_clamp(
        tmp_path, monkeypatch):
    """Live, plan infeasible (fixed costs eat the budget): plan_share_s must be the
    static share, never the clamped 0 that would make every row heavy or out-of-band."""
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices="live",
                                             tier2_cost=345.0)
    _flow(st_, {}, sm, clock)
    sl = calls["maint"][0]["slices"]
    elapsed = 345.0                                       # watch; the fake gates cost nothing
    assert sl["plan_share_s"] == pytest.approx(HARD - elapsed - levels._FLOW_MAINT_RESERVE_S)
    assert sl["plan_share_s"] > 0
