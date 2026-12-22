"""Flow_Tail_Guarantee fix: the queue share is planned against the hard stop at
the START of the queue walk, is never below the 30 s minimum while that is
feasible, never negative, and says so when it is not.

The measured profile (Tower C, 2026-12-04 06:06): hard stop 420 s, watch
90 s every pass, budget gates 41 s, measured tail (publish ~41 s, review_pr
~32 s) = 88 s with the 1.2 margin. The first shadow line read a NEGATIVE share
because it planned with the elapsed time AFTER the walk.
"""

from types import SimpleNamespace

import pytest

from agentflow_loop import flow_slices, levels, tick
from tests_loop.test_flow_slices import (HARD, _flow, _flow_rig, _history, _log,
                                         _no_live_workers)  # noqa: F401  (autouse fixture)


def _tower_state():
    state = {}
    _history(state, "tail:publish", 41.0)
    _history(state, "tail:review_pr", 32.0)
    return state


def test_the_measured_profile_plans_a_positive_share_and_keeps_the_tail():
    state = _tower_state()
    # inbox + autosave + watch 90 + other tier-2 + budget gates 41 + prologue = 217 s
    pl = flow_slices.plan(state, hard_stop_s=HARD, elapsed_s=217.0, prologue_pending=())
    assert pl.feasible and pl.tail_need_s == pytest.approx(87.6, abs=0.5)   # 1.2 x (41 + 32)
    assert pl.queue_share_s == pytest.approx(HARD - 217.0 - pl.tail_need_s)
    assert pl.queue_share_s >= flow_slices.QUEUE_MIN_S


def test_a_heavier_pass_squeezes_the_tail_toward_the_floor_to_keep_the_minimum():
    state = _tower_state()
    pl = flow_slices.plan(state, hard_stop_s=HARD, elapsed_s=320.0, prologue_pending=())
    assert pl.feasible and pl.queue_share_s == flow_slices.QUEUE_MIN_S
    assert flow_slices.TAIL_FLOOR_S <= pl.tail_need_s < 87.6          # squeezed, never below 45 s
    assert "squeezed" in pl.note
    assert pl.tail_need_s + pl.queue_share_s + 320.0 == pytest.approx(HARD)   # still inside 420 s


def test_an_infeasible_pass_is_flagged_clamped_and_keeps_the_static_tail():
    state = _tower_state()
    pl = flow_slices.plan(state, hard_stop_s=HARD, elapsed_s=375.0, prologue_pending=())
    assert not pl.feasible and pl.queue_share_s == 0.0               # never negative
    assert pl.tail_need_s == flow_slices.TAIL_FLOOR_S
    assert "fixed costs 375s" in pl.note and "static tail 45s" in pl.note
    worse = flow_slices.plan(state, hard_stop_s=HARD, elapsed_s=999.0)
    assert worse.queue_share_s == 0.0 and not worse.feasible


def test_live_falls_back_to_todays_share_when_the_plan_is_infeasible(tmp_path):
    state = _tower_state()
    st_ = SimpleNamespace(pulse=SimpleNamespace(level_hard_stop_s={"flow": HARD}),
                          state_dir=tmp_path, log_file=tmp_path / "agentflow.log")
    share = levels._queue_maint_share(st_, None, 0.0, lambda: 375.0, state=state)
    assert share == HARD - 375.0 - levels._FLOW_MAINT_RESERVE_S        # exactly today's
    assert "plan infeasible" in (tmp_path / "agentflow.log").read_text(encoding="utf-8")
    # a feasible pass uses the plan (>= the minimum), not the legacy value
    assert levels._queue_maint_share(st_, None, 0.0, lambda: 217.0, state=state) \
        == pytest.approx(HARD - 217.0 - 87.6, abs=0.5)


def _tower_flow(tmp_path, monkeypatch, slices):
    """A flow pass on the measured profile: watch 90, budget gates 41, a queue
    walk that itself takes 200 s (the elapsed the old shadow line wrongly used)."""
    def walk(clock, *a, **k):
        clock.t += 200.0
        return {"blocked": [], "dispatched": [], "errors": [], "deferred_rows": []}

    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices=slices,
                                             tier2_cost=90.0, maint=walk)
    monkeypatch.setattr(tick, "budget_gates",
                        lambda s_, now, fn: (setattr(clock, "t", clock.t + 41.0), (True, True))[1])
    return st_, clock, order, calls, sm


def test_the_shadow_line_plans_at_the_start_of_the_walk_and_is_never_negative(
        tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _tower_flow(tmp_path, monkeypatch, "shadow")
    state = _tower_state()
    _flow(st_, state, sm, clock)
    line = next(ln for ln in _log(st_).splitlines() if "flow slices (shadow)" in ln)
    share = float(line.split("queue share would be ")[1].split("s")[0])
    assert share >= flow_slices.QUEUE_MIN_S and ">= 30s guaranteed" in line
    assert "would reserve tail 88s" in line and "would run prologue" in line
    assert "-" not in line.split("queue share would be ")[1].split("(")[0]


def test_live_gives_the_walk_a_positive_share_on_the_measured_profile(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _tower_flow(tmp_path, monkeypatch, "live")
    state = _tower_state()
    _flow(st_, state, sm, clock)
    budget = calls["maint"][0]["budget_s"]
    assert budget >= flow_slices.QUEUE_MIN_S                        # the walk gets real time
    assert order.index("bookkeeping") < order.index("maintenance") < order.index("judgment")
