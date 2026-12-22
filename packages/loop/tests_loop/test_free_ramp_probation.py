"""free_ramp_probation: the first-fortnight stricter ramp rules.

Every clock is fake and every outcome row is written straight to a tmp_path
ledger - no model calls, no network, no real state dir.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_free import outcomes
from agentflow_loop import free_ramp, free_ramp_probation, free_ramp_probation_doctor

NOW = datetime(2026, 12, 2, 12, 0, 0)


def _settings(tmp_path, ramp=None):
    free = {}
    if ramp is not None:
        free["ramp"] = ramp
    return SimpleNamespace(state_dir=tmp_path / "state", free=free,
                           workspace=str(tmp_path / "ws"))


def _ledger(settings):
    return settings.state_dir / "free" / outcomes.OUTCOMES_FILE


def _ramp_file(settings):
    return settings.state_dir / "free" / free_ramp.RAMP_FILE


def _set_entry(settings, workload, **entry):
    _ramp_file(settings).parent.mkdir(parents=True, exist_ok=True)
    state = {"workloads": {workload: entry}}
    _ramp_file(settings).write_text(json.dumps(state), encoding="utf-8")


def _entry(settings, workload="eval-digest"):
    state = json.loads(_ramp_file(settings).read_text(encoding="utf-8"))
    return state["workloads"][workload]


def _ctx():
    return SimpleNamespace(directive=lambda repo, file: None,
                           head_commit=lambda d: None,
                           verify_report=lambda repo, branch, sha: None,
                           death_events=[], unknowns=[], human_signals=[],
                           draft_status=lambda sig: None, now=NOW)


def _verdicts(settings, workload, verdicts):
    for i, verdict in enumerate(verdicts):
        ident = f"{workload}:R/F.md:{i}"
        outcomes.record_prediction(_ledger(settings), workload=workload,
                                   id=ident, prediction="x", at=NOW)
        outcomes.record_outcome(_ledger(settings), workload=workload,
                                id=ident, outcome=verdict, at=NOW)


def _move_rows(settings):
    path = settings.state_dir / "free" / "ramp_moves.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _iso(at):
    return at.isoformat(timespec="seconds")


# ---- the pure probation arithmetic ------------------------------------------


def test_days_left_counts_whole_days_and_in_probation():
    entry = {"probation_started": _iso(NOW - timedelta(days=3, hours=23)),
             "probation_days": 14}
    assert free_ramp_probation.days_left(entry, NOW) == 11
    assert free_ramp_probation.in_probation(entry, NOW)
    assert free_ramp_probation.days_left(entry, NOW + timedelta(days=11)) == 0
    assert not free_ramp_probation.in_probation(entry, NOW + timedelta(days=11))


def test_demote_decision_is_false_outside_probation():
    rows = [{"outcome": "wrong"}] * 3
    cfg = dict(free_ramp.DEFAULTS)
    assert free_ramp_probation.demote_decision("eval-digest", rows, cfg, {}, NOW) == (False, "")


# ---- starting probation -------------------------------------------------------


def test_promotion_starts_probation_and_writes_one_move(tmp_path):
    settings = _settings(tmp_path)
    _verdicts(settings, "eval-digest", ["correct"] * 12)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    entry = _entry(settings)
    assert entry["probation_started"] == _iso(NOW)
    assert entry["probation_days"] == 14
    moves = _move_rows(settings)
    assert len(moves) == 1
    assert moves[0]["reason"] == "promote"
    assert moves[0]["from"] == "advisory" and moves[0]["to"] == "gated"
    assert moves[0]["pin"] is None


def test_live_entry_starts_probation_once(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)))
    free_ramp.sweep(settings, NOW, seams=_ctx())
    assert _entry(settings)["probation_started"] == _iso(NOW)
    free_ramp.sweep(settings, NOW + timedelta(days=1), seams=_ctx())
    assert _entry(settings)["probation_started"] == _iso(NOW)


def test_probation_days_zero_disables_probation(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"probation_days": 0}}})
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)))
    _verdicts(settings, "eval-digest", ["wrong"] * 3)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    assert "probation_started" not in _entry(settings)


def test_bad_probation_days_falls_back_to_fourteen(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"probation_days": "bad"}}})
    _verdicts(settings, "eval-digest", ["correct"] * 12)
    free_ramp.sweep(settings, NOW, seams=_ctx())
    assert _entry(settings)["probation_days"] == 14


# ---- stricter demotion and cooldown ------------------------------------------


def test_day_three_precision_068_demotes_inside_probation(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started=_iso(NOW - timedelta(days=3)),
               probation_days=14)
    # 17/25 = 0.68: below 0.60 + 0.10 but above the ordinary 0.60 demotion bar.
    _verdicts(settings, "eval-digest", ["wrong"] * 8 + ["correct"] * 17)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "advisory"
    moves = _move_rows(settings)
    assert len(moves) == 1
    assert moves[0]["reason"] == "probation-demote-precision"


def test_precision_068_does_not_demote_outside_probation(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started=_iso(NOW - timedelta(days=20)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["wrong"] * 8 + ["correct"] * 17)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    assert _move_rows(settings) == []
    assert "probation_started" not in _entry(settings)


def test_probation_precision_demotion_honours_cooldown(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(hours=2)),
               probation_started=_iso(NOW - timedelta(days=3)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["wrong"] * 8 + ["correct"] * 17)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    assert _move_rows(settings) == []


def test_three_wrong_demote_at_once_inside_cooldown_and_under_min_samples(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(hours=2)),
               probation_started=_iso(NOW - timedelta(days=3)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["wrong"] * 3)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "advisory"
    moves = _move_rows(settings)
    assert len(moves) == 1
    assert moves[0]["reason"] == "probation-demote-streak"
    assert moves[0]["samples"] == 3


def test_partial_breaks_the_wrong_streak(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started=_iso(NOW - timedelta(days=3)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["wrong", "partial", "wrong"])
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    assert _move_rows(settings) == []


def test_discarded_breaks_the_wrong_streak(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started=_iso(NOW - timedelta(days=3)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["wrong", "discarded", "wrong"])
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    assert _move_rows(settings) == []


# ---- passing, expiry and bad bookkeeping --------------------------------------


def test_probation_pass_at_day_fourteen_records_passed(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"max_stage": "gated"}}})
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started=_iso(NOW - timedelta(days=14)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["correct"] * 10)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    entry = _entry(settings)
    assert entry["probation_passed"] == _iso(NOW)
    assert "probation_started" not in entry
    moves = _move_rows(settings)
    assert len(moves) == 1 and moves[0]["reason"] == "probation-passed"


def test_unparseable_stamp_is_not_probation_but_is_restamped(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started="not-a-date", probation_days=14)
    _verdicts(settings, "eval-digest", ["wrong"] * 3)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    assert _entry(settings)["probation_started"] == _iso(NOW)
    assert _move_rows(settings) == []


# ---- pins and the move ledger ---------------------------------------------------


def test_pin_live_blocks_a_promotion_and_logs_it(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"stage": "pin-live"}}})
    _verdicts(settings, "eval-digest", ["correct"] * 12)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "advisory"
    moves = _move_rows(settings)
    assert len(moves) == 1
    assert moves[0]["reason"] == "pin-blocked-promote"
    assert moves[0]["pin"] == "pin-live"
    assert "probation_started" not in _entry(settings)


def test_pin_live_blocks_a_streak_demotion_and_logs_it(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"stage": "pin-live"}}})
    started = _iso(NOW - timedelta(days=3))
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started=started, probation_days=14)
    _verdicts(settings, "eval-digest", ["wrong"] * 3)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    moves = _move_rows(settings)
    assert len(moves) == 1
    assert moves[0]["reason"] == "pin-blocked-demote"
    assert moves[0]["pin"] == "pin-live"
    assert _entry(settings)["probation_started"] == started


def test_pin_shadow_forces_advisory(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"stage": "pin-shadow"}}})
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)))
    _verdicts(settings, "eval-digest", ["correct"] * 12)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "advisory"


def test_pin_shadow_demotion_is_in_the_ledger(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"stage": "pin-shadow"}}})
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)))
    _verdicts(settings, "eval-digest", ["correct"] * 12)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "advisory"
    moves = _move_rows(settings)
    assert len(moves) == 1
    assert (moves[0]["from"], moves[0]["to"]) == ("gated", "advisory")
    assert moves[0]["reason"] == "demote"
    assert moves[0]["pin"] == "pin-shadow"


def test_pin_block_is_logged_once_across_sweeps(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"stage": "pin-live"}}})
    _verdicts(settings, "eval-digest", ["correct"] * 12)
    for minutes in (0, 1, 2):
        free_ramp.sweep(settings, NOW + timedelta(minutes=minutes), seams=_ctx())
    moves = _move_rows(settings)
    assert len(moves) == 1
    assert moves[0]["reason"] == "pin-blocked-promote"


def test_cooldown_zero_keeps_the_default_cooldown(tmp_path):
    settings = _settings(tmp_path, ramp={"cooldown_s": 0})
    _set_entry(settings, "eval-digest", stage="advisory",
               moved_at=_iso(NOW - timedelta(minutes=1)))
    _verdicts(settings, "eval-digest", ["correct"] * 12)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "advisory"
    assert _move_rows(settings) == []


def test_streak_demotion_holds_advisory_instead_of_repromoting(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started=_iso(NOW - timedelta(days=3)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["correct"] * 27 + ["wrong"] * 3)
    first = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert first["eval-digest"]["stage"] == "advisory"
    # Two days on the cooldown has passed and the old window would re-promote,
    # but the probation demotion still holds, so the stage stays put.
    later = free_ramp.sweep(settings, NOW + timedelta(days=2), seams=_ctx())
    assert later["eval-digest"]["stage"] == "advisory"
    moves = _move_rows(settings)
    assert [row["reason"] for row in moves] == ["probation-demote-streak"]


def test_ordinary_demotion_writes_exactly_one_ledger_line(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               moved_at=_iso(NOW - timedelta(days=30)),
               probation_started=_iso(NOW - timedelta(days=20)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["wrong"] * 12)
    out = free_ramp.sweep(settings, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "advisory"
    moves = _move_rows(settings)
    assert len(moves) == 1 and moves[0]["reason"] == "demote"


# ---- display and doctor rows ----------------------------------------------------


def test_ramp_text_shows_probation_days_left(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               probation_started=_iso(NOW - timedelta(days=2)),
               probation_days=14)
    line = next(row for row in free_ramp.ramp_text(settings, NOW).splitlines()
                if row.startswith("eval-digest"))
    assert "12d left" in line


def test_doctor_row_text_for_active_probation(tmp_path):
    settings = _settings(tmp_path)
    _set_entry(settings, "eval-digest", stage="gated",
               probation_started=_iso(NOW - timedelta(days=5)),
               probation_days=14)
    _verdicts(settings, "eval-digest", ["correct"] * 12)
    assert free_ramp_probation_doctor.checks(settings, NOW) == [
        (True, "free ramp probation: eval-digest 9 days left (precision 1.00 over 12)")]


def test_doctor_row_for_pinned_live_workload(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {"eval-digest": {"stage": "pin-live"}}})
    _set_entry(settings, "eval-digest", stage="gated",
               probation_started=_iso(NOW - timedelta(days=5)),
               probation_days=14)
    assert free_ramp_probation_doctor.checks(settings, NOW) == [
        (True, "free ramp probation: eval-digest pinned live (owner)")]


def test_doctor_is_silent_when_nothing_is_in_probation(tmp_path):
    settings = _settings(tmp_path)
    assert free_ramp_probation_doctor.checks(settings, NOW) == []


def test_doctor_rows_for_pins_without_a_probation_stamp(tmp_path):
    settings = _settings(tmp_path, ramp={"workloads": {
        "eval-digest": {"stage": "pin-live"},
        "mail-draft": {"stage": "pin-shadow"}}})
    assert free_ramp_probation_doctor.checks(settings, NOW) == [
        (True, "free ramp probation: eval-digest pinned live (owner)"),
        (True, "free ramp probation: mail-draft pinned shadow (owner)")]
