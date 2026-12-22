"""free_prescreen: shadow-review's prescreen reorder (Free_Promotion_Gate)
plus the two free_ramp seams being failure-isolated.

tmp_path state and hand-built rows only - no live provider, state dir or
config is ever read.
"""

import json
from datetime import datetime
from types import SimpleNamespace

from agentflow_free import outcomes
from agentflow_loop import free_prescreen, free_ramp
from agentflow_loop import free_promotion_gate as gate

NOW = datetime(2026, 10, 2, 12, 0, 0)


def _settings(tmp_path, protected=frozenset()):
    return SimpleNamespace(state_dir=tmp_path / "state", free={},
                           workspace=str(tmp_path / "ws"),
                           protected=protected)


def _ledger(settings):
    return settings.state_dir / "free" / outcomes.OUTCOMES_FILE


def _set_gate(settings, workload, stage, moved_at=None):
    path = settings.state_dir / "free" / gate.STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"workloads": {workload: {"stage": stage, "moved_at": moved_at}}}),
        encoding="utf-8")


def _predict(settings, ident, prediction):
    outcomes.record_prediction(_ledger(settings), workload="shadow-review",
                               id=ident, prediction=prediction, at=NOW)


def _ctx(**kw):
    base = dict(directive=lambda repo, file: None,
                head_commit=lambda d: None,
                verify_report=lambda repo, branch, sha: None,
                death_events=[], unknowns=[],
                draft_status=lambda sig: None, now=NOW)
    base.update(kw)
    return SimpleNamespace(**base)


# ---- reorder deprioritises, never drops --------------------------------------


def test_reorder_only_deprioritises(tmp_path):
    s = _settings(tmp_path)
    _set_gate(s, "shadow-review", "prescreen")
    for ident, pred in (("shadow-review:R/F.md:fix1", "FIX"),
                        ("shadow-review:R/G.md:hold1", "HOLD"),
                        ("shadow-review:R/H.md:merge1", "MERGE"),
                        ("shadow-review:R/I.md:other1", "other")):
        _predict(s, ident, pred)
    items = [{"sha": "fix1"}, {"sha": "merge1"}, {"sha": "hold1"},
             {"sha": "other1"}, {"sha": "none1"}]
    got = free_prescreen.reorder(s, items, lambda i: i["sha"],
                                 lambda i: "R")
    # FIX/HOLD to the back in place order; MERGE, other and unpredicted stay
    assert [i["sha"] for i in got] == ["merge1", "other1", "none1",
                                     "fix1", "hold1"]
    assert len(got) == len(items)                    # reorder, never a drop
    # at advisory the list passes through untouched - even with FIX rows
    s2 = _settings(tmp_path / "b")
    for ident, pred in (("shadow-review:R/F.md:fix1", "FIX"),):
        _predict(s2, ident, pred)
    assert free_prescreen.reorder(s2, items, lambda i: i["sha"],
                                  lambda i: "R") == items
    # and a missing settings is a passthrough too
    assert free_prescreen.reorder(None, items, lambda i: i["sha"],
                                  lambda i: "R") == items


def test_reorder_reads_the_latest_prediction(tmp_path):
    s = _settings(tmp_path)
    _set_gate(s, "shadow-review", "prescreen")
    _predict(s, "shadow-review:R/F.md:fix1", "MERGE")
    _predict(s, "shadow-review:R/F.md:fix1", "FIX")   # the last one wins
    items = [{"sha": "fix1"}, {"sha": "keep1"}]
    got = free_prescreen.reorder(s, items, lambda i: i["sha"],
                               lambda i: "R")
    assert [i["sha"] for i in got] == ["keep1", "fix1"]


# ---- the seams are failure-isolated -------------------------------------------


def test_seams_are_failure_isolated(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    # free_ramp.sweep returns a prescreen key ...
    out = free_ramp.sweep(s, NOW, seams=_ctx())
    assert "prescreen" in out
    assert set(out["prescreen"]) >= set(gate.ELIGIBLE)
    # ... and survives a raising gate
    monkeypatch.setattr(
        gate, "sweep",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    out = free_ramp.sweep(s, NOW, seams=_ctx())
    assert "prescreen" not in out
    assert set(out) >= set(free_ramp.WORKLOADS)
    # claim_order survives a raising reorder, list unchanged
    monkeypatch.setattr(
        free_prescreen, "reorder",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    items = [{"sha": "a"}, {"sha": "b"}]
    assert free_ramp.claim_order(s, items, lambda i: i["sha"]) == items


def test_claim_order_runs_prescreen_reorder(tmp_path):
    """review-triage at advisory no longer short-circuits the reorder."""
    s = _settings(tmp_path)
    _set_gate(s, "shadow-review", "prescreen")         # triage: advisory
    _predict(s, "shadow-review:R/F.md:fix1", "FIX")
    items = [{"sha": "fix1", "repo": "R"}, {"sha": "keep1", "repo": "R"}]
    got = free_ramp.claim_order(s, items, lambda i: i["sha"])
    assert [i["sha"] for i in got] == ["keep1", "fix1"]
