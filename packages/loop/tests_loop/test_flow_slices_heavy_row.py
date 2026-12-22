"""Flow_Tail_Guarantee: a heavy row (own p90 above the pass's queue share) gets a
protected slice of its own instead of the defer / starve / abandon / roll-back
cycle. Profile: this install's measured rows, 109-197 s; hard stop 420 s; fixed
costs 217 s before the walk (watch 90, budget gates 41, ...); measured tail 88 s,
so the queue share is ~115 s and ONE row can be given 420 - 217 - 45 = 158 s.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import flow_debt, flow_slices, levels, tick_watchdog
from agentflow_loop.pulse_steps import queue as queue_steps
from tests_loop.test_flow_slices import (HARD, NOW, _Clock, _d, _deps, _flow, _flow_rig,
                                         _history, _log, _maint_settings, _no_live_workers)  # noqa: F401

SHARE, CAP = 115.0, 158.0


def _state(**p90s):
    """levels.json flow_budget.units with per-row history: name -> seconds."""
    state = {}
    for key, secs in p90s.items():
        for _ in range(6):
            queue_steps._record_row(state, f"R/{key}.md", "row:approved", secs, flow_slices.OK, True)
    return state


def _sl(state, **kw):
    base = {"mode": "live", "state": state, "spawn": None, "skip_sweeps": set(),
            "live_steps": levels._LIVE_STEPS, "alive": levels._worker_alive,
            "protected_cap_s": CAP}
    base.update(kw)
    return base


class _Rec:
    """spawn seam: runs the row now and records the unit budget it was given."""
    def __init__(self, waits, done=True):
        self.waits, self.done = waits, done

    def __call__(self, target):
        target()
        waits, done = self.waits, self.done

        class W:
            def wait(self, timeout_s):
                waits.append(timeout_s)
                return done
        return W()


def test_classify_light_heavy_and_out_of_band():
    state = _state(L=20.0, H=150.0, X=197.0)
    assert flow_slices.classify_row(state, "row:approved", "R/L.md", SHARE, CAP)[0] == "light"
    kind, need, slice_s = flow_slices.classify_row(state, "row:approved", "R/H.md", SHARE, CAP)
    assert (kind, need) == ("heavy", 150.0) and slice_s == CAP        # 1.25 x 150 capped at 158
    kind, need, slice_s = flow_slices.classify_row(state, "row:approved", "R/H.md", SHARE, 400.0)
    assert slice_s == pytest.approx(187.5)                            # uncapped: 1.25 x p90
    assert flow_slices.classify_row(state, "row:approved", "R/X.md", SHARE, CAP)[0] == "oob"
    assert flow_slices.classify_row(state, "row:approved", "R/H.md", None, CAP)[0] == "light"


def test_a_heavy_row_runs_alone_with_a_protected_slice_and_lighter_rows_wait(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = _state(H=150.0, L=20.0, H2=160.0)
    clock, waits, seen = _Clock(), [], []

    def redispatch(repo, file):
        seen.append(file)
        clock.t += 150.0 if file == "H.md" else 20.0
        return {}

    deps = _deps([_d("R", "H.md"), _d("R", "L.md"), _d("R", "H2.md")], redispatch)
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=SHARE, clock=clock,
                                        slices=_sl(state, spawn=_Rec(waits)))
    assert seen == ["H.md"]                                  # alone: the light row waits this pass
    assert waits == [CAP] and out["dispatched"] == ["R/H.md"]
    assert set(out["deferred_rows"]) >= {"R/L.md"} and "R/H2.md" in out["deferred_rows"]
    assert flow_debt.heavy_last(state)                       # the next pass alternates


def test_a_second_heavy_row_in_the_same_pass_is_deferred_with_its_reason(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = _state(H=150.0, H2=150.0)
    seen, sl = [], _sl(state, spawn=_Rec([]))
    deps = _deps([_d("R", "H.md"), _d("R", "H2.md")], lambda r, f: seen.append(f) or {})
    queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=SHARE, clock=_Clock(), slices=sl)
    assert seen == ["H.md"]
    assert "a heavy row already ran this pass" in sl["deferred_why"]["R/H2.md"]


def test_heavy_rows_alternate_with_light_passes_while_light_rows_wait(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = _state(H=150.0, L=20.0)
    flow_debt.note_heavy_pass(state, True)                   # a heavy row ran last pass
    seen = []
    deps = _deps([_d("R", "H.md"), _d("R", "L.md")], lambda r, f: seen.append(f) or {})
    sl = _sl(state, spawn=_Rec([]))
    queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=SHARE, clock=_Clock(), slices=sl)
    assert seen == ["L.md"]                                  # the light row went; heavy waits a pass
    assert "alternating with light rows" in sl["deferred_why"]["R/H.md"]
    assert not flow_debt.heavy_last(state)                   # this was a light pass
    seen.clear()
    queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=SHARE, clock=_Clock(),
                                  slices=_sl(state, spawn=_Rec([])))
    assert seen[0] == "H.md"                                 # next pass: its turn
    # with NO light row waiting, a heavy row is not held back
    flow_debt.note_heavy_pass(state, True)
    seen.clear()
    queue_steps.queue_maintenance(st_, _deps([_d("R", "H.md")], lambda r, f: seen.append(f) or {}),
                                  NOW, 0, budget_s=SHARE, clock=_Clock(),
                                  slices=_sl(state, spawn=_Rec([])))
    assert seen == ["H.md"]


def test_a_row_that_cannot_fit_even_its_protected_slice_goes_out_of_band_once(tmp_path):
    st_ = _maint_settings(tmp_path)
    state = _state(X=197.0)
    seen = []
    deps = _deps([_d("R", "X.md")], lambda r, f: seen.append(f) or {})
    out = queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=SHARE, clock=_Clock(),
                                        slices=_sl(state, spawn=_Rec([])))
    assert seen == [] and out["deferred_rows"] == ["R/X.md"]
    assert "needs out-of-band dispatch" in out["out_of_band"][0]
    assert "left for the full tick" in out["out_of_band"][0]
    queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=SHARE, clock=_Clock(),
                                  slices=_sl(state, spawn=_Rec([])))
    assert _log(st_).count("needs out-of-band dispatch") == 1          # logged once, not every pass
    for k in ("row@R/X.md", "row:approved"):                          # its cost fell (e.g. #1277)
        state["flow_budget"]["units"].pop(k)
    queue_steps.queue_maintenance(st_, deps, NOW, 0, budget_s=SHARE, clock=_Clock(),
                                  slices=_sl(state, spawn=_Rec([])))
    assert seen == ["X.md"] and "R/X.md" not in state["flow_budget"].get("out_of_band", {})


def _overrun(tmp_path, monkeypatch, progressing):
    from directive_queue_mcp import dispatch_txn
    rolled = []
    monkeypatch.setattr(dispatch_txn, "rollback_if_pending",
                        lambda sd, file, reason="": rolled.append(file) or [])
    st_ = _maint_settings(tmp_path)
    state = _state(H=150.0)
    clock = _Clock()

    def redispatch(repo, file):
        clock.t += 150.0
        if progressing:
            tick_watchdog.note_step("a later step")
        clock.t += 50.0
        return {}

    queue_steps.queue_maintenance(st_, _deps([_d("R", "H.md")], redispatch), NOW, 0,
                                  budget_s=SHARE, clock=clock,
                                  slices=_sl(state, spawn=_Rec([], done=False)))
    return rolled, queue_steps._ORPHANS["R/H.md"]["row_rc"]


def test_a_progressing_heavy_row_is_never_revoked_or_rolled_back(tmp_path, monkeypatch):
    rolled, row_rc = _overrun(tmp_path, monkeypatch, progressing=True)
    assert rolled == [] and row_rc["revoked"] is False       # may be past the point of no return


def test_a_stuck_heavy_row_is_still_revoked_and_rolled_back(tmp_path, monkeypatch):
    rolled, row_rc = _overrun(tmp_path, monkeypatch, progressing=False)
    assert rolled == ["H.md"] and row_rc["revoked"] is True


def test_the_shadow_line_names_the_heavy_row_and_its_protected_slice(tmp_path, monkeypatch):
    st_, clock, order, calls, sm = _flow_rig(tmp_path, monkeypatch, slices="shadow",
                                             tier2_cost=170.0)
    sm.deps = lambda s_: _deps([_d("R", "Install.md"), _d("R", "Big.md")])
    state = _state(Install=150.0, Big=400.0)
    _history(state, "tail:publish", 41.0)                          # the measured 88 s tail
    _history(state, "tail:review_pr", 32.0)
    _flow(st_, state, sm, clock)
    line = next(ln for ln in _log(st_).splitlines() if "flow slices (shadow)" in ln)
    assert "heavy row: R/Install.md p90 150s would get a protected slice of " in line
    assert "heavy row: R/Big.md p90 400s needs out-of-band dispatch (full tick)" in line
    assert calls["maint"][0]["slices"]["mode"] == "shadow"


def test_row_costs_age_out_in_eight_visits_and_can_be_reset():
    state = {}
    for _ in range(20):                                       # pre-fix: the scratch cleanup dominated
        queue_steps._record_row(state, "R/H.md", "row:approved", 190.0, flow_slices.OK, True)
    assert flow_slices.p90_all(state, "row@R/H.md") == 190.0
    for _ in range(flow_slices.ROW_KEEP):                      # PR #1277 bounds cleanup: ~20 s rows
        queue_steps._record_row(state, "R/H.md", "row:approved", 20.0, flow_slices.OK, True)
    assert flow_slices.p90_all(state, "row@R/H.md") == 20.0    # stale high p90 gone after 8 visits
    assert len(state["flow_budget"]["units"]["row@R/H.md"]) == flow_slices.ROW_KEEP
    assert flow_slices.reset_rows(state) >= 2                  # operator reset: row@ and row:* keys
    assert flow_slices.p90_all(state, "row@R/H.md") is None
