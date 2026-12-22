"""free_promotion_gate: the advisory -> prescreen gate (Free_Promotion_Gate).

Hand-built row lists and tmp_path state only - no live provider, no live
state dir, no live config.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_free import outcomes
from agentflow_loop import free_prescreen
from agentflow_loop import free_promotion_gate as gate

NOW = datetime(2026, 10, 2, 12, 0, 0)
PROTECTED = frozenset({"ProtectedApp", "ProtectedLists"})


def _settings(tmp_path, promotion=None, protected=frozenset()):
    free = {}
    if promotion is not None:
        free["promotion"] = promotion
    return SimpleNamespace(state_dir=tmp_path / "state", free=free,
                           workspace=str(tmp_path / "ws"),
                           protected=protected)


def _ledger(settings):
    return settings.state_dir / "free" / outcomes.OUTCOMES_FILE


def _gate_file(settings):
    return settings.state_dir / "free" / gate.STATE_FILE


def _set_gate(settings, workload, stage, moved_at=None, reason="test"):
    _gate_file(settings).parent.mkdir(parents=True, exist_ok=True)
    state = {"workloads": {workload: {"stage": stage, "moved_at": moved_at,
                                    "reason": reason}}}
    _gate_file(settings).write_text(json.dumps(state), encoding="utf-8")


def _record(settings, workload, i, pred, verdict, note=None, repo="R",
            at=None):
    ident = f"{workload}:{repo}/F{i}.md:sha{i}"
    outcomes.record_prediction(_ledger(settings), workload=workload,
                               id=ident, prediction=pred, at=at or NOW)
    outcomes.record_outcome(_ledger(settings), workload=workload, id=ident,
                            outcome=verdict, note=note, at=at or NOW)


def _row(workload="review-triage", pred="PASS", verdict="correct",
         note=None, repo="R", i=0, resolved_at=None):
    return {"workload": workload,
            "id": f"{workload}:{repo}/F{i}.md:sha{i}",
            "prediction": pred, "outcome": verdict, "note": note,
            "at": NOW.isoformat(timespec="seconds"),
            "resolved_at": resolved_at or NOW.isoformat(timespec="seconds")}


def _shadow_row(pred="MERGE", truth="MERGE", verdict="correct", i=0):
    return _row(workload="shadow-review", pred=pred, verdict=verdict,
                note=f"truth={truth}; test", i=i)


def _qualifying_rows(n_pass=90, n_flag=10):
    """100 resolved rows: precision 1.0, 10 risky (FLAG was right), no
    false-safe - the smallest set that clears every floor."""
    rows = [_row(pred="PASS", verdict="correct", i=i) for i in range(n_pass)]
    rows += [_row(pred="FLAG", verdict="correct", i=n_pass + i)
             for i in range(n_flag)]
    return rows


# ---- the four promotion conditions -----------------------------------------


def test_promotion_requires_all_four_conditions(tmp_path):
    cfg = gate._cfg(_settings(tmp_path))
    rows = _qualifying_rows()
    assert gate.decide("review-triage", "advisory", rows, cfg)[0] == "prescreen"
    # samples: 99 of the same rows cannot move
    stage, reason = gate.decide("review-triage", "advisory", rows[:99], cfg)
    assert stage == "advisory" and "resolved rows" in reason
    # precision: six false alarms (FLAG graded wrong - not risky, not
    # false-safe) drag 100 samples under 0.95
    weak = ([_row(pred="PASS", verdict="correct", i=i) for i in range(94)]
            + [_row(pred="FLAG", verdict="wrong", i=94 + i)
               for i in range(6)])
    stage, reason = gate.decide("review-triage", "advisory", weak, cfg)
    assert stage == "advisory" and "precision" in reason
    # risky: a gate that never saw a bad row has not been tested
    clean = [_row(pred="PASS", verdict="correct", i=i) for i in range(100)]
    stage, reason = gate.decide("review-triage", "advisory", clean, cfg)
    assert stage == "advisory" and "risky" in reason
    # shadow-review earns it the same way, on truths instead of verdicts
    srows = [_shadow_row(i=i) for i in range(90)]
    srows += [_shadow_row(pred="FIX", truth="FIX", i=90 + i)
              for i in range(10)]
    assert gate.decide("shadow-review", "advisory", srows, cfg)[0] == "prescreen"


def test_one_false_safe_blocks(tmp_path):
    cfg = gate._cfg(_settings(tmp_path))
    # anywhere in the risky history, not just the tail
    rows = _qualifying_rows(n_pass=89, n_flag=10)
    rows.append(_row(pred="PASS", verdict="wrong", i=99))
    stage, reason = gate.decide("review-triage", "advisory", rows, cfg)
    assert stage == "advisory" and "false-safe" in reason
    rows = [_row(pred="PASS", verdict="wrong", i=0)] + _qualifying_rows()
    stage, reason = gate.decide("review-triage", "advisory", rows, cfg)
    assert stage == "advisory" and "false-safe" in reason
    # shadow-review: MERGE predicted where the truth was HOLD
    srows = [_shadow_row(i=i) for i in range(90)]
    srows += [_shadow_row(pred="FIX", truth="FIX", i=90 + i)
              for i in range(9)]
    srows.append(_shadow_row(pred="MERGE", truth="HOLD",
                             verdict="wrong", i=99))
    stage, reason = gate.decide("shadow-review", "advisory", srows, cfg)
    assert stage == "advisory" and "false-safe" in reason


def test_demotion_and_cooldown(tmp_path):
    moved = (NOW - timedelta(days=2)).isoformat(timespec="seconds")
    # the newest-50 window dips under 0.90 -> demote
    s = _settings(tmp_path)
    _set_gate(s, "review-triage", "prescreen", moved_at=moved)
    for i in range(90):
        _record(s, "review-triage", i, "PASS", "correct")
    for i in range(90, 100):
        _record(s, "review-triage", i, "FLAG", "wrong")
    out = gate.sweep(s, NOW)
    rec = out["review-triage"]
    assert rec["stage"] == "advisory" and "precision" in rec["reason"]
    assert rec["moved_at"] == NOW.isoformat(timespec="seconds")
    # a false-safe resolved after the last move -> demote
    s2 = _settings(tmp_path / "b")
    _set_gate(s2, "review-triage", "prescreen", moved_at=moved)
    for i, r in enumerate(_qualifying_rows()):
        _record(s2, "review-triage", i, r["prediction"], r["outcome"])
    _record(s2, "review-triage", 100, "PASS", "wrong")
    out = gate.sweep(s2, NOW)
    rec = out["review-triage"]
    assert rec["stage"] == "advisory" and "false-safe" in rec["reason"]
    # cooldown: a workload that moved an hour ago cannot move again, even on
    # a fully qualifying ledger; past the cooldown the same rows promote
    s3 = _settings(tmp_path / "c")
    _set_gate(s3, "review-triage", "advisory",
              moved_at=(NOW - timedelta(hours=1)).isoformat(timespec="seconds"))
    for i, r in enumerate(_qualifying_rows()):
        _record(s3, "review-triage", i, r["prediction"], r["outcome"])
    out = gate.sweep(s3, NOW)
    rec = out["review-triage"]
    assert rec["stage"] == "advisory" and "cooldown" in rec["reason"]
    out = gate.sweep(s3, NOW + timedelta(hours=24))
    assert out["review-triage"]["stage"] == "prescreen"


def test_demotion_ignores_cooldown(tmp_path):
    # cooldown blocks only re-promotion (advisory->prescreen), not demotion
    # (prescreen->advisory): a workload promoted 1h ago with false-safe must
    # demote immediately, even within the 24h cooldown window
    s = _settings(tmp_path)
    _set_gate(s, "review-triage", "prescreen",
              moved_at=(NOW - timedelta(hours=1)).isoformat(timespec="seconds"))
    # qualifying rows but add a false-safe resolved after the promotion
    for i, r in enumerate(_qualifying_rows()):
        _record(s, "review-triage", i, r["prediction"], r["outcome"])
    _record(s, "review-triage", 100, "PASS", "wrong",
            at=(NOW - timedelta(minutes=30)).isoformat(timespec="seconds"))
    out = gate.sweep(s, NOW)
    rec = out["review-triage"]
    # must demote despite being within the 1-hour cooldown
    assert rec["stage"] == "advisory" and "false-safe" in rec["reason"]
    assert rec["moved_at"] == NOW.isoformat(timespec="seconds")


# ---- eligibility is structural, floors cannot loosen -------------------------


def test_code_writing_never_promotes_and_floors_hold(tmp_path, monkeypatch):
    cfg = gate._cfg(_settings(tmp_path))
    rows = _qualifying_rows()
    for name in ("skeletal-draft", "mail-draft", "eval-digest",
                 "blocked-classify", "code-gen", "aider-run",
                 "patch-notes", "fix-it"):
        stage, reason = gate.decide(name, "advisory", rows, cfg)
        assert stage == "advisory" and reason == "workload not eligible"
    # a code workload added to ELIGIBLE later is refused anyway
    monkeypatch.setattr(gate, "ELIGIBLE", gate.ELIGIBLE + ("skeletal-draft",))
    stage, reason = gate.decide("skeletal-draft", "advisory", rows, cfg)
    assert stage == "advisory" and reason == "workload not eligible"
    _set_gate(_settings(tmp_path), "skeletal-draft", "prescreen")
    assert gate.stage_for(_settings(tmp_path), "skeletal-draft") == "advisory"
    # config can only tighten: loose values snap back to the floors
    loose = gate._cfg(_settings(tmp_path, promotion={
        "min_samples": 1, "min_precision": 0.1, "min_risky": 1}))
    assert loose["min_samples"] == gate.MIN_SAMPLES
    assert loose["min_precision"] == gate.MIN_PRECISION
    assert loose["min_risky"] == gate.MIN_RISKY
    tight = gate._cfg(_settings(tmp_path, promotion={
        "min_samples": 200, "min_precision": 0.99, "min_risky": 25}))
    assert (tight["min_samples"], tight["min_precision"],
            tight["min_risky"]) == (200, 0.99, 25)
    # and the tighter floor really gates: 150 qualifying rows is not enough
    many = _qualifying_rows() + [_row(pred="PASS", verdict="correct",
                                      i=100 + i) for i in range(50)]
    assert gate.decide("review-triage", "advisory", many, tight)[0] \
        == "advisory"


# ---- protected repos are never evidence --------------------------------------


def test_protected_repos_excluded(tmp_path):
    s = _settings(tmp_path, protected=PROTECTED)
    for i in range(90):
        _record(s, "review-triage", i, "PASS", "correct")
    for i in range(10):
        _record(s, "review-triage", 100 + i, "FLAG", "correct",
                repo="ProtectedApp")
    rows = gate.rows_for(s, "review-triage")
    assert len(rows) == 90
    assert all("ServiceOne" not in r["id"] for r in rows)
    # what the evidence cannot see cannot promote: 90 samples, 0 risky
    stage, reason = gate.decide("review-triage", "advisory", rows, gate._cfg(s))
    assert stage == "advisory"
    # and reorder never moves a protected repo's item, even at prescreen
    s2 = _settings(tmp_path / "b", protected=PROTECTED)
    _set_gate(s2, "shadow-review", "prescreen")
    outcomes.record_prediction(
        _ledger(s2), workload="shadow-review",
        id="shadow-review:ProtectedApp/F.md:p1",
        prediction="HOLD", at=NOW)
    outcomes.record_prediction(_ledger(s2), workload="shadow-review",
                               id="shadow-review:R/F.md:p2",
                               prediction="HOLD", at=NOW)
    items = [{"sha": "p1", "repo": "ProtectedApp"},
             {"sha": "p2", "repo": "R"},
             {"sha": "p3", "repo": "R"}]
    got = free_prescreen.reorder(s2, items, lambda i: i["sha"],
                                 lambda i: i["repo"])
    assert [i["sha"] for i in got] == ["p1", "p3", "p2"]


# ---- the state file fails closed ----------------------------------------------


def test_state_fails_closed(tmp_path):
    s = _settings(tmp_path)
    assert gate.stage_for(s, "review-triage") == "advisory"      # missing
    _gate_file(s).parent.mkdir(parents=True)
    _gate_file(s).write_text("{{{{", encoding="utf-8")
    assert gate.stage_for(s, "review-triage") == "advisory"      # malformed
    _gate_file(s).write_text(json.dumps({"workloads": {"review-triage":
                                                      {"stage": "turbo"}}}),
                             encoding="utf-8")
    assert gate.stage_for(s, "review-triage") == "advisory"      # bad stage
    gate._save_state(s, {"workloads": {"review-triage":
                                       {"stage": "prescreen"}}})
    assert gate.stage_for(s, "review-triage") == "prescreen"
    assert json.loads(_gate_file(s).read_text())["workloads"][
        "review-triage"]["stage"] == "prescreen"
    # atomic writes: no tmp litter beside the state file
    assert [p for p in _gate_file(s).parent.iterdir()
            if p.name.endswith(".tmp")] == []
    # a sweep over empty evidence writes all-advisory rows, not a dead file
    out = gate.sweep(s, NOW)
    assert out["review-triage"]["stage"] == "advisory"
    assert out["shadow-review"]["stage"] == "advisory"


# ---- the report lines -----------------------------------------------------------


def test_status_lines_report_the_floors(tmp_path):
    s = _settings(tmp_path)
    gate.sweep(s, NOW)
    lines = gate.status_lines(s)
    joined = "\n".join(lines)
    assert "promotion gate" in joined
    for name in gate.ELIGIBLE:
        line = next(l for l in lines if l.startswith(name))
        assert "advisory" in line and "/100" in line \
            and "0.95" in line and "/10" in line
