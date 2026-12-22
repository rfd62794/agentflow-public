"""free_ramp + free_ramp_emit: the per-workload promotion ramp (Free_Lane_Ramp).

Everything model-touching is faked: the sweep's joiners run over dicts and
JSONL fixtures, the fill's store seam is called directly, and mail_send takes
a spy send_fn. No provider call happens anywhere in this file.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_free import outcomes, quality, usage
from agentflow_loop import free_outcomes_report, free_ramp, free_ramp_emit

NOW = datetime(2026, 10, 2, 12, 0, 0)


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


def _set_stage(settings, workload, stage, moved_at=None):
    _ramp_file(settings).parent.mkdir(parents=True, exist_ok=True)
    state = {"workloads": {workload: {"stage": stage,
                                    "moved_at": moved_at}}}
    _ramp_file(settings).write_text(json.dumps(state), encoding="utf-8")


def _predict(settings, workload, ident, prediction, at=None):
    outcomes.record_prediction(_ledger(settings), workload=workload, id=ident,
                               prediction=prediction, at=at or NOW)


def _ctx(**kw):
    base = dict(directive=lambda repo, file: None,
                head_commit=lambda d: None,
                verify_report=lambda repo, branch, sha: None,
                death_events=[], unknowns=[],
                draft_status=lambda sig: None, now=NOW)
    base.update(kw)
    return SimpleNamespace(**base)


# ---- the arithmetic ------------------------------------------------------------


def test_precision_window_scores_and_caps():
    rows = ([{"outcome": "correct"}] * 8 + [{"outcome": "partial"}] * 2
            + [{"outcome": "wrong"}])
    score, samples = free_ramp.precision(rows, 30)
    assert samples == 11 and score == pytest.approx(9 / 11)
    score, samples = free_ramp.precision(rows, 5)
    assert samples == 5                        # the newest five only


def test_evaluate_one_step_only_and_thresholds():
    cfg = dict(free_ramp.DEFAULTS)
    # not enough evidence: nothing moves, whatever the score
    assert free_ramp.evaluate("w", 1.0, cfg["min_samples"] - 1, "advisory", cfg) == "advisory"
    # one stage step, never a skip
    assert free_ramp.evaluate("w", 1.0, 50, "advisory", cfg) == "gated"
    assert free_ramp.evaluate("w", 1.0, 50, "gated", cfg) == "autonomous"
    # demotion
    assert free_ramp.evaluate("w", 0.1, 50, "gated", cfg) == "advisory"
    assert free_ramp.evaluate("w", 0.1, 50, "autonomous", cfg) == "gated"
    # holds between the thresholds
    assert free_ramp.evaluate("w", 0.75, 50, "gated", cfg) == "gated"


def test_evaluate_max_stage_cap():
    cfg = dict(free_ramp.DEFAULTS,
               workloads={"eval-digest": {"max_stage": "gated"}})
    assert free_ramp.evaluate("eval-digest", 1.0, 99, "gated", cfg) == "gated"
    assert free_ramp.evaluate("eval-digest", 1.0, 99, "advisory", cfg) == "gated"


def test_evaluate_per_workload_threshold_override():
    cfg = dict(free_ramp.DEFAULTS,
               workloads={"w": {"min_samples": 30}})
    assert free_ramp.evaluate("w", 1.0, 29, "advisory", cfg) == "advisory"
    assert free_ramp.evaluate("w", 1.0, 30, "advisory", cfg) == "gated"


def test_stage_for_fails_closed(tmp_path):
    s = _settings(tmp_path)
    assert free_ramp.stage_for(s, "review-triage") == "advisory"
    _ramp_file(s).parent.mkdir(parents=True)
    _ramp_file(s).write_text("{{{{", encoding="utf-8")
    assert free_ramp.stage_for(s, "review-triage") == "advisory"
    _ramp_file(s).write_text(json.dumps({"workloads": {"review-triage":
                                                      {"stage": "turbo"}}}),
                             encoding="utf-8")
    assert free_ramp.stage_for(s, "review-triage") == "advisory"


# ---- the sweep ------------------------------------------------------------------


def test_sweep_writes_ramp_state_and_evaluates(tmp_path):
    s = _settings(tmp_path)
    for i in range(12):
        _predict(s, "eval-digest", f"eval-digest:2026-10-0{i}", f"sha256:{i}")
        outcomes.record_outcome(_ledger(s), workload="eval-digest",
                                id=f"eval-digest:2026-10-0{i}", outcome="correct")
    out = free_ramp.sweep(s, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"
    assert out["eval-digest"]["samples"] == 12
    assert out["eval-digest"]["precision"] == 1.0
    state = json.loads(_ramp_file(s).read_text(encoding="utf-8"))
    assert state["workloads"]["eval-digest"]["stage"] == "gated"
    # every workload got an entry, all the quiet ones still advisory
    assert free_ramp.stage_for(s, "mail-draft") == "advisory"


def test_sweep_cooldown_holds_the_second_move(tmp_path):
    s = _settings(tmp_path)
    moved = (NOW - timedelta(hours=2)).isoformat(timespec="seconds")
    _set_stage(s, "eval-digest", "gated", moved_at=moved)
    for i in range(12):
        _predict(s, "eval-digest", f"d:{i}", "x")
        outcomes.record_outcome(_ledger(s), workload="eval-digest",
                                id=f"d:{i}", outcome="correct")
    out = free_ramp.sweep(s, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "gated"      # 2h < 86400s cooldown


def test_sweep_demotes_on_bad_precision(tmp_path):
    s = _settings(tmp_path)
    _set_stage(s, "eval-digest", "gated")
    for i in range(12):
        _predict(s, "eval-digest", f"d:{i}", "x")
        outcomes.record_outcome(_ledger(s), workload="eval-digest",
                                id=f"d:{i}", outcome="wrong")
    out = free_ramp.sweep(s, NOW, seams=_ctx())
    assert out["eval-digest"]["stage"] == "advisory"


def test_sweep_survives_a_raised_joiner(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    _predict(s, "review-triage", "review-triage:R/F.md:abc", "FLAG")
    monkeypatch.setitem(free_ramp.JOINERS, "review-triage",
                        lambda row, ctx: (_ for _ in ()).throw(RuntimeError("boom")))
    out = free_ramp.sweep(s, NOW, seams=_ctx())
    assert out["join_errors"] == 1
    assert "review-triage" in out                   # the sweep still finished


def test_sweep_makes_no_model_calls_and_empty_state_is_fine(tmp_path):
    s = _settings(tmp_path)
    out = free_ramp.sweep(s, NOW, seams=_ctx())
    assert set(out) >= set(free_ramp.WORKLOADS)


# ---- review-triage joiner --------------------------------------------------------


def _d(status, branch="b", path="F.md"):
    return SimpleNamespace(queue_label=status, branch=branch,
                           path=Path(path), repo="R")


def test_review_join_done_proves_pass():
    row = {"id": "review-triage:R/F.md:abc123", "prediction": "FLAG",
           "at": "2026-10-02T10:00:00"}
    ctx = _ctx(directive=lambda r, f: _d("Done"))
    assert free_ramp._join_review_triage(row, ctx)[0] == "wrong"
    row["prediction"] = "PASS"
    assert free_ramp._join_review_triage(row, ctx)[0] == "correct"


def test_review_join_superseded_and_verify_bounce_prove_flag():
    row = {"id": "review-triage:R/F.md:abc123", "prediction": "FLAG",
           "at": "2026-10-02T10:00:00"}
    assert free_ramp._join_review_triage(
        row, _ctx(directive=lambda r, f: _d("Superseded")))[0] == "correct"
    ctx = _ctx(directive=lambda r, f: _d("Blocked"),
               verify_report=lambda r, b, s: {"outcome": "not_safe"})
    assert free_ramp._join_review_triage(row, ctx)[0] == "correct"
    ctx = _ctx(directive=lambda r, f: _d("Blocked"),
               verify_report=lambda r, b, s: None)
    assert free_ramp._join_review_triage(row, ctx) is None   # inconclusive


def test_review_join_head_moved_proves_flag():
    row = {"id": "review-triage:R/F.md:abc123", "prediction": "PASS",
           "at": "2026-10-02T10:00:00"}
    ctx = _ctx(directive=lambda r, f: _d("Review"),
               head_commit=lambda d: "def456")
    assert free_ramp._join_review_triage(row, ctx)[0] == "wrong"
    ctx = _ctx(directive=lambda r, f: _d("Review"),
               head_commit=lambda d: "abc123")
    assert free_ramp._join_review_triage(row, ctx) is None   # same head, pending


def test_review_join_skips_unparsed_predictions():
    row = {"id": "review-triage:R/F.md:abc", "prediction": "other",
           "at": "2026-10-02T10:00:00"}
    ctx = _ctx(directive=lambda r, f: _d("Done"))
    assert free_ramp._join_review_triage(row, ctx) is None


def test_review_join_missing_row_discards_only_past_horizon():
    row = {"id": "review-triage:R/F.md:abc123", "prediction": "FLAG",
           "at": (NOW - timedelta(days=8)).isoformat(timespec="seconds")}
    assert free_ramp._join_review_triage(row, _ctx()) == \
        ("discarded", "queue row gone past the stale horizon")
    row["at"] = NOW.isoformat(timespec="seconds")
    assert free_ramp._join_review_triage(row, _ctx()) is None   # fresh, pending


def test_review_explain_missing_row_names_the_horizon():
    row = {"workload": "review-triage", "id": "review-triage:R/F.md:abc",
           "at": NOW.isoformat(timespec="seconds")}
    assert free_outcomes_report.explain(row, _ctx()) == \
        "no queue row for R/F.md (discards at 7d)"


# ---- blocked-classify joiner ------------------------------------------------------


def test_classify_join_death_event_signature():
    row = {"id": "blocked-classify:R/F.md:4321",
           "prediction": "daily_quota", "at": "2026-10-02T10:00:00"}
    ctx = _ctx(death_events=[{"repo": "R", "directive": "F.md",
                              "signature": "daily_quota",
                              "at": "2026-10-02T11:00:00"}])
    assert free_ramp._join_blocked_classify(row, ctx)[0] == "correct"
    ctx.death_events[0]["signature"] = "refused_confirmation"
    assert free_ramp._join_blocked_classify(row, ctx)[0] == "wrong"
    ctx.death_events[0]["at"] = "2026-10-02T09:00:00"       # before the prediction
    assert free_ramp._join_blocked_classify(row, ctx) is None


def test_classify_join_unknown_diagnosis_and_self_grade_skip():
    row = {"id": "blocked-classify:R/F.md:4321",
           "prediction": "daily_quota", "at": "2026-10-02T10:00:00"}
    ctx = _ctx(unknowns=[{"repo": "R", "directive": "F.md",
                          "diagnosis": "hit the daily quota mid-run",
                          "at": "2026-10-02T11:00:00"}])
    assert free_ramp._join_blocked_classify(row, ctx)[0] == "correct"
    # the lane wrote the diagnosis itself (autonomous path): never self-graded
    ctx.unknowns[0]["free_hint"] = "daily_quota"
    ctx.unknowns[0]["diagnosis"] = "daily_quota"
    assert free_ramp._join_blocked_classify(row, ctx) is None


# ---- skeletal-draft + mail-draft joiners -------------------------------------------


def test_skeletal_join_promoted_and_stale():
    row = {"id": "skeletal-draft:daily_quota:2026-10-01", "prediction": "sha256:x",
           "at": "2026-10-01T09:00:00"}
    ctx = _ctx(draft_status=lambda sig: "Queued")
    assert free_ramp._join_skeletal_draft(row, ctx)[0] == "correct"
    ctx = _ctx(draft_status=lambda sig: "Draft")
    assert free_ramp._join_skeletal_draft(row, ctx) is None      # still pending
    old = dict(row, at=(NOW - timedelta(days=8)).isoformat(timespec="seconds"))
    ctx = _ctx(draft_status=lambda sig: None)
    assert free_ramp._join_skeletal_draft(old, ctx)[0] == "discarded"
    assert free_ramp._join_skeletal_draft(row, ctx) is None      # fresh, pending


def test_mail_join_stale_is_discarded():
    row = {"id": "mail-draft:2026-10-01:x", "prediction": "sha256:y",
           "at": (NOW - timedelta(days=2)).isoformat(timespec="seconds")}
    assert free_ramp._join_mail_draft(row, _ctx())[0] == "discarded"
    row["at"] = NOW.isoformat(timespec="seconds")
    assert free_ramp._join_mail_draft(row, _ctx()) is None


# ---- review-triage's claim order ------------------------------------------------------


def test_claim_order_advisory_is_a_passthrough(tmp_path):
    s = _settings(tmp_path)
    items = [{"sha": "a"}, {"sha": "b"}, {"sha": "c"}]
    assert free_ramp.claim_order(s, items, lambda i: i["sha"]) == items
    assert free_ramp.claim_order(None, items, lambda i: i["sha"]) == items


def test_claim_order_gated_reorders_flagged_to_the_back(tmp_path):
    s = _settings(tmp_path)
    _set_stage(s, "review-triage", "gated")
    _predict(s, "review-triage", "review-triage:R/F.md:bbb", "FLAG")
    items = [{"sha": "aaa"}, {"sha": "bbb"}, {"sha": "ccc"}]
    got = free_ramp.claim_order(s, items, lambda i: i["sha"])
    assert [i["sha"] for i in got] == ["aaa", "ccc", "bbb"]  # demoted, never dropped


def test_claim_order_autonomous_defers_one_pass(tmp_path):
    s = _settings(tmp_path)
    _set_stage(s, "review-triage", "autonomous")
    _predict(s, "review-triage", "review-triage:R/F.md:bbb", "FLAG")
    items = [{"sha": "aaa"}, {"sha": "bbb"}]
    first = free_ramp.claim_order(s, items, lambda i: i["sha"])
    assert [i["sha"] for i in first] == ["aaa"]             # bbb sits out this pass
    second = free_ramp.claim_order(s, items, lambda i: i["sha"])
    assert [i["sha"] for i in second] == ["aaa", "bbb"]     # then it runs
    third = free_ramp.claim_order(s, items, lambda i: i["sha"])
    assert [i["sha"] for i in third] == ["aaa", "bbb"]      # deferral consumed


def test_self_influenced_outcome_excluded(tmp_path):
    """A FLAG that reordered the queue never scores the outcome it moved:
    the reorder lands in acted.json and the precision join drops that row,
    shrinking the provider's denominator (Free_Lane_Limits_Fail_Closed)."""
    s = _settings(tmp_path)
    usage.record(s.state_dir, {"ts": NOW.isoformat(timespec="seconds"),
                               "provider": "openrouter", "model": "m",
                               "kind": "review", "tokens_in": 0,
                               "tokens_out": 0, "ok": True})
    for ident, verdict in (("review-triage:R/F.md:aaa", "PASS"),
                           ("review-triage:R/F.md:bbb", "FLAG")):
        outcomes.record_prediction(_ledger(s), workload="review-triage",
                                   id=ident, prediction=verdict, model="m",
                                   provider="openrouter", at=NOW)
    _set_stage(s, "review-triage", "gated")
    ordered = free_ramp.claim_order(s, [{"sha": "aaa"}, {"sha": "bbb"}],
                                    lambda i: i["sha"])
    assert [i["sha"] for i in ordered] == ["aaa", "bbb"]
    acted = outcomes.actions(_ledger(s))
    assert acted["review-triage:R/F.md:bbb"]["action"] == "reorder"
    later = datetime.now() + timedelta(hours=1)   # after the acted stamp
    for ident in ("review-triage:R/F.md:aaa", "review-triage:R/F.md:bbb"):
        outcomes.record_outcome(_ledger(s), workload="review-triage",
                                id=ident, outcome="correct", at=later)
    bucket = quality.provider_kind_precision(s.state_dir)["openrouter"]["review"]
    assert bucket["samples"] == 1                         # bbb moved its own row
    assert bucket["precision"] == 1.0


# ---- blocked-classify's record evidence -------------------------------------------------


def test_unknown_hint_stage_gated(tmp_path):
    s = _settings(tmp_path)
    _predict(s, "blocked-classify", "blocked-classify:R/F.md:7", "daily_quota")
    assert free_ramp.unknown_hint("R", "F.md", settings=s) is None      # advisory
    _set_stage(s, "blocked-classify", "gated")
    assert free_ramp.unknown_hint("R", "F.md", settings=s) == "daily_quota"
    assert free_ramp.unknown_hint("R", "Other.md", settings=s) is None


def test_handled_unknown_only_at_autonomous(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    _predict(s, "blocked-classify", "blocked-classify:R/F.md:7", "daily_quota")
    monkeypatch.setattr(free_ramp, "_load_settings", lambda: s)
    death_dir = tmp_path / "dispatch"
    monkeypatch.setattr("agentflow_loop.headless._death_dir", lambda: death_dir)
    trigger = {"repo": "R", "file": "F.md"}
    assert free_ramp.handled_unknown(trigger, ("tail", {})) is None     # advisory
    _set_stage(s, "blocked-classify", "autonomous")
    result, raw = free_ramp.handled_unknown(trigger, ("tail", {}))
    assert result["status_change"]["status"] == "Blocked"
    assert "daily_quota" in result["summary"]
    rows = [json.loads(l) for l in
            (death_dir / "unknown_signatures.jsonl").read_text().splitlines()]
    assert rows[0]["diagnosis"] == "daily_quota"
    assert rows[0]["free_hint"] == "daily_quota"
    assert rows[0]["repo"] == "R" and rows[0]["directive"] == "F.md"


# ---- the emit seam --------------------------------------------------------------------


def test_serve_writes_note_and_prediction(tmp_path):
    s = _settings(tmp_path)
    item = {"key": "review:R/F.md:b@abc", "workload": "review-triage",
            "id": "review-triage:R/F.md:abc", "kind": "review"}
    free_ramp_emit.serve(s, NOW, "reviews", item, True,
                         "VERDICT: FLAG\nreason", {"model": "m"})
    served = list((s.state_dir / "free" / "served").glob("*.md"))
    assert len(served) == 1
    assert "advisory, free lane, model m" in served[0].read_text()
    rows = outcomes.predictions(_ledger(s))
    assert rows[0]["prediction"] == "FLAG"
    assert rows[0]["model"] == "m"


def test_serve_failed_ask_keeps_the_note_records_no_prediction(tmp_path):
    s = _settings(tmp_path)
    item = {"key": "k", "workload": "blocked-classify",
            "id": "blocked-classify:R/F.md:1"}
    free_ramp_emit.serve(s, NOW, "classify", item, False, "boom", {})
    assert list((s.state_dir / "free" / "served").glob("*.md"))
    assert outcomes.predictions(_ledger(s)) == []


def test_serve_untagged_item_is_byte_identical_note(tmp_path):
    s = _settings(tmp_path)
    free_ramp_emit.serve(s, NOW, "drafts", {"key": "draft:R/F.md:b"}, True,
                         "TITLE: x", {"model": "m"})
    text = next((s.state_dir / "free" / "served").glob("*.md")).read_text()
    assert text.startswith("# drafts: draft:R/F.md:b")
    assert "- advisory, free lane, model m" in text


def test_claim_parses_verdict_label_and_hash():
    assert free_ramp_emit._claim("review-triage", "VERDICT: PASS\nx") == "PASS"
    assert free_ramp_emit._claim("review-triage", "no verdict") == "other"
    assert free_ramp_emit._claim("blocked-classify", "daily_quota\nx") == "daily_quota"
    assert free_ramp_emit._claim("blocked-classify", "huh") == "unknown"
    assert free_ramp_emit._claim("skeletal-draft", "body").startswith("sha256:")


# ---- mail-draft + eval-digest call sites -----------------------------------------------


def _long_body(n=25):
    return "\n".join(f"line {i} of the report" for i in range(n))


def test_mail_draft_short_body_and_dead_lane(tmp_path):
    s = _settings(tmp_path)
    assert free_ramp_emit.mail_draft(s, "one line") is None
    # no [free] providers and no ask seam: the lane is dead, no draft
    assert free_ramp_emit.mail_draft(s, _long_body()) is None


def test_mail_send_emits_then_sends_then_notes(tmp_path):
    s = _settings(tmp_path)
    body = _long_body()
    asks, sent = [], []

    def ask(kind, prompt, item):
        asks.append(kind)
        return True, "the draft body", {"model": "m"}

    def send_fn(text):
        sent.append(text)
        return 42

    mid = free_ramp_emit.mail_send(s, body, send_fn, now=NOW, ask=ask)
    assert mid == 42 and asks == ["draft"]
    rows = _ledger_rows(s)
    pred = [r for r in rows if r.get("workload") == "mail-draft"
            and r.get("outcome") is None]
    verdicts = [r for r in rows if r.get("outcome") is not None]
    assert len(pred) == 1 and len(verdicts) == 1
    assert verdicts[0]["id"] == pred[0]["id"]
    assert verdicts[0]["outcome"] in outcomes.VERDICTS
    note = next((s.state_dir / "free" / "served").glob("*mail-draft*"))
    assert "the draft body" in note.read_text()


def _ledger_rows(settings):
    path = _ledger(settings)
    return outcomes.rows(path)


def test_mail_send_no_draft_still_sends(tmp_path):
    s = _settings(tmp_path)
    sent = []
    mid = free_ramp_emit.mail_send(s, "short", lambda t: sent.append(t) or 7,
                                   now=NOW, ask=lambda *a: (False, "", {}))
    assert mid == 7 and sent == ["short"]


def test_digest_append_advisory_passthrough_and_gated_fold(tmp_path):
    s = _settings(tmp_path)
    body = "the report"
    assert free_ramp_emit.digest_append(s, body) == body        # advisory
    _set_stage(s, "eval-digest", "gated")
    served = s.state_dir / "free" / "served"
    served.mkdir(parents=True)
    (served / "2026-10-02-drafts-digest-2026-10-02.md").write_text(
        "# header\n\nmodel a: 3 passed\nmodel b: 1 failed\n")
    folded = free_ramp_emit.digest_append(s, body)
    assert "eval digest" in folded and "model a: 3 passed" in folded
    assert folded.startswith(body)


# ---- the CLI surface --------------------------------------------------------------------


def test_outcome_cli_then_ramp_shows_the_sample(tmp_path, capsys):
    s = _settings(tmp_path)
    _predict(s, "eval-digest", "eval-digest:2026-10-02", "sha256:x")
    args = SimpleNamespace(workload="eval-digest", id="eval-digest:2026-10-02",
                           verdict="correct", note="looked right")
    assert free_ramp.outcome_main(s, args) == 0
    out = capsys.readouterr().out
    assert "eval-digest" in out and "correct" in out
    text = free_ramp.ramp_text(s, NOW)
    line = next(l for l in text.splitlines() if l.startswith("eval-digest"))
    assert "1.00" in line and "1/" in line


def test_outcome_cli_refuses_bad_workload_and_verdict(tmp_path, capsys):
    s = _settings(tmp_path)
    args = SimpleNamespace(workload="nope", id="x", verdict="correct", note="")
    assert free_ramp.outcome_main(s, args) == 2
    args = SimpleNamespace(workload="eval-digest", id="x", verdict="meh", note="")
    assert free_ramp.outcome_main(s, args) == 2


def test_status_trailer_one_line_per_workload(tmp_path):
    s = _settings(tmp_path)
    lines = free_ramp.status_trailer(s)
    assert len(lines) == len(free_ramp.WORKLOADS)
    assert all(l.startswith("ramp: ") for l in lines)
    assert all(l.endswith("advisory") for l in lines)
    _set_stage(s, "review-triage", "gated")
    assert "ramp: review-triage gated" in free_ramp.status_trailer(s)


# ---- the fill-side emitters -----------------------------------------------------


def test_skeletal_items_recurring_signatures_only(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    now = NOW.isoformat(timespec="seconds")
    events = [{"signature": "daily_quota", "directive": "A.md", "at": now,
               "note": "n1"},
              {"signature": "daily_quota", "directive": "B.md", "at": now,
               "note": "n2"},
              {"signature": "other_sig", "directive": "A.md", "at": now}]
    monkeypatch.setattr(free_ramp_emit, "_death_events",
                        lambda settings: events)
    items = free_ramp_emit.skeletal_items(s, NOW, [])
    assert [i["id"].split(":")[1] for i in items] == ["daily_quota"]
    assert items[0]["workload"] == "skeletal-draft"
    # a pending prediction dedupes the next pass
    _predict(s, "skeletal-draft", "skeletal-draft:daily_quota:2026-10-02", "x")
    assert free_ramp_emit.skeletal_items(s, NOW, []) == []
    # and a fix file that already exists ends the drafting for good
    monkeypatch.setattr(free_ramp_emit, "_death_events",
                        lambda settings: events)
    fix = SimpleNamespace(path=Path("auto_death-class-daily_quota.md"))
    assert free_ramp_emit.skeletal_items(s, NOW, [fix]) == []


def test_digest_items_once_a_day_shape(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    monkeypatch.setattr(free_ramp_emit, "_failure_causes",
                        lambda settings, day: [])
    evals = s.state_dir / "evals"
    evals.mkdir(parents=True)
    (evals / "evals.jsonl").write_text(
        json.dumps({"ts": NOW.isoformat(), "config": "aider/m", "resolved": True})
        + "\n" + json.dumps({"ts": "2026-10-01T00:00:00", "config": "x"}) + "\n",
        encoding="utf-8")
    items = free_ramp_emit.digest_items(s, NOW)
    assert len(items) == 1
    assert items[0]["workload"] == "eval-digest"
    assert items[0]["id"] == "eval-digest:2026-10-02"
    assert "aider/m" in items[0]["prompt"]
