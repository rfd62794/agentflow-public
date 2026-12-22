"""free_outcomes_report: the outcome-gap report (Free_Outcome_Loop_Close).

Ledgers are written under tmp_path through outcomes' own writers and the
ctx is the same SimpleNamespace fake test_free_ramp uses - no provider
call, no live state dir, no live agentflow.toml anywhere in this file.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_free import outcomes
from agentflow_loop import free_cli, free_outcomes_report, free_ramp

NOW = datetime(2026, 10, 2, 12, 0, 0)


def _settings(tmp_path, ramp=None):
    free = {}
    if ramp is not None:
        free["ramp"] = ramp
    return SimpleNamespace(state_dir=tmp_path / "state", free=free,
                           workspace=str(tmp_path / "ws"))


def _ledger(settings):
    return settings.state_dir / "free" / outcomes.OUTCOMES_FILE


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


def _summary(settings, window=30):
    return free_outcomes_report.summarize(
        outcomes.rows(_ledger(settings)), NOW, window)


# ---- summarize -----------------------------------------------------------------


def test_summarize_counts_and_precision(tmp_path):
    s = _settings(tmp_path)
    _predict(s, "review-triage", "review-triage:R/F.md:a", "PASS")
    _predict(s, "review-triage", "review-triage:R/F.md:b", "FLAG")
    _predict(s, "review-triage", "review-triage:R/G.md:c", "PASS",
             at=NOW - timedelta(hours=6))
    outcomes.record_outcome(_ledger(s), workload="review-triage",
                            id="review-triage:R/F.md:a", outcome="correct")
    outcomes.record_outcome(_ledger(s), workload="review-triage",
                            id="review-triage:R/F.md:b", outcome="wrong")
    got = _summary(s)["review-triage"]
    assert got["predictions"] == 3
    assert got["resolved"] == 2 and got["unresolved"] == 1
    # free_ramp.precision over the joined rows: 1 correct + 1 wrong = 0.5
    assert got["samples"] == 2
    assert got["precision"] == pytest.approx(0.5)
    assert got["by_verdict"] == {"correct": 1, "partial": 0,
                                "wrong": 1, "discarded": 0}
    assert got["oldest_unresolved_age_s"] == pytest.approx(6 * 3600)
    # a workload the ledger holds but WORKLOADS does not lists after them
    _predict(s, "legacy-thing", "legacy-thing:R/F.md:x", "p")
    assert list(_summary(s))[-1] == "legacy-thing"


def test_repredicted_key_resolves_once_latest_wins(tmp_path):
    # resolved()'s latest-wins rule, in-memory: a rerun appends a second
    # prediction row for the same (workload, id), but the join still
    # resolves the key ONCE - repeating one input can never inflate the
    # report's resolved count
    s = _settings(tmp_path)
    _predict(s, "review-triage", "review-triage:R/F.md:a", "PASS")
    outcomes.record_outcome(_ledger(s), workload="review-triage",
                            id="review-triage:R/F.md:a", outcome="correct")
    _predict(s, "review-triage", "review-triage:R/F.md:a", "FLAG")
    got = _summary(s)["review-triage"]
    assert got["predictions"] == 2            # both rows are recorded
    assert got["resolved"] == 1               # ...but the key scores once
    assert got["unresolved"] == 0
    assert got["precision"] == pytest.approx(1.0)


# ---- explain ---------------------------------------------------------------------


def test_explain_reasons_per_workload():
    old = (NOW - timedelta(hours=3)).isoformat(timespec="seconds")
    rt = {"workload": "review-triage", "id": "review-triage:R/F.md:abc",
          "at": old}
    assert free_outcomes_report.explain(rt, _ctx()) \
        == "no queue row for R/F.md (discards at 7d)"
    d = SimpleNamespace(queue_label="Review")
    assert free_outcomes_report.explain(
        rt, _ctx(directive=lambda r, f: d)) == "row is Review, head unchanged"
    bc = {"workload": "blocked-classify", "id": "blocked-classify:R/F.md:1",
          "at": old}
    assert free_outcomes_report.explain(bc, _ctx()) == \
        "no death event or unknown record at or after the prediction"
    md = {"workload": "mail-draft", "id": "mail-draft:2026-10-02:x", "at": old}
    assert free_outcomes_report.explain(md, _ctx()) == "send pending (age 3h)"
    ed = {"workload": "eval-digest", "id": "eval-digest:2026-10-02", "at": old}
    assert free_outcomes_report.explain(ed, _ctx()) == "awaiting manual rating"
    sk = {"workload": "skeletal-draft", "id": "skeletal-draft:sig:2026-10-01",
          "at": old}
    assert free_outcomes_report.explain(
        sk, _ctx(draft_status=lambda sig: "Draft")) == "fix file still Draft"
    assert free_outcomes_report.explain(
        sk, _ctx(draft_status=lambda sig: None)) == "no fix file yet"
    other = {"workload": "made-up", "id": "made-up:1", "at": old}
    assert free_outcomes_report.explain(other, _ctx()) == "no joiner"
    # a raising ctx accessor degrades to the fallback, never an exception
    def boom(repo, file):
        raise RuntimeError("boom")

    assert free_outcomes_report.explain(rt, _ctx(directive=boom)) \
        == "reason unavailable"


# ---- stale is a report label only ---------------------------------------------------


def test_stale_is_report_only(tmp_path):
    s = _settings(tmp_path)
    old = (NOW - timedelta(days=8)).isoformat(timespec="seconds")
    _predict(s, "eval-digest", "eval-digest:2026-09-24", "sha256:x", at=old)
    before = outcomes.rows(_ledger(s))
    doc = free_outcomes_report.summary_json(s, now=NOW, ctx=_ctx())
    assert doc["unresolved"][0]["stale"] is True
    assert " stale" in free_outcomes_report.text(s, now=NOW, ctx=_ctx())
    # the report wrote nothing: same rows, still pending, no verdict added
    assert outcomes.rows(_ledger(s)) == before
    assert len(outcomes.pending(_ledger(s))) == 1


# ---- every workload lists -----------------------------------------------------------


def test_all_workloads_listed_when_empty(tmp_path):
    s = _settings(tmp_path)
    summary = _summary(s)
    assert list(summary) == list(free_ramp.WORKLOADS)
    assert summary["eval-digest"]["predictions"] == 0
    assert summary["mail-draft"]["predictions"] == 0
    # rows in one workload still leave the zero-row ones in the table
    _predict(s, "review-triage", "review-triage:R/F.md:a", "PASS")
    text = free_outcomes_report.text(s, now=NOW, ctx=_ctx())
    for name in ("eval-digest", "mail-draft"):
        line = next(l for l in text.splitlines() if l.startswith(name))
        assert line.split()[1:4] == ["0", "0", "0"]
    # a truly empty ledger gets the message instead of the table
    empty = _settings(tmp_path / "empty")
    assert free_outcomes_report.text(empty, now=NOW, ctx=_ctx()) \
        == "no free-lane predictions recorded yet"


# ---- the CLI seam -------------------------------------------------------------------


def test_cli_outcomes_and_json(tmp_path, capsys, monkeypatch):
    s = _settings(tmp_path)
    _predict(s, "review-triage", "review-triage:R/F.md:a", "PASS")
    outcomes.record_outcome(_ledger(s), workload="review-triage",
                            id="review-triage:R/F.md:a", outcome="correct")
    _predict(s, "blocked-classify", "blocked-classify:R/F.md:1",
             "daily_quota", at=NOW - timedelta(hours=2))
    # the report's default ctx is the sweep's seams - faked so no live
    # workspace or death dir is read
    monkeypatch.setattr(free_ramp, "default_seams",
                        lambda settings, now: _ctx())
    rc = free_cli.main(s, SimpleNamespace(free_cmd="outcomes", json=False))
    assert rc == 0
    out = capsys.readouterr().out
    assert "unresolved" in out and "blocked-classify" in out
    assert "no death event or unknown record" in out
    rc = free_cli.main(s, SimpleNamespace(free_cmd="outcomes", json=True))
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["workloads"]["blocked-classify"]["unresolved"] == 1
    assert doc["workloads"]["review-triage"]["resolved"] == 1
    assert doc["unresolved"][0]["workload"] == "blocked-classify"
    # the singular command still records manual verdicts
    rc = free_cli.main(s, SimpleNamespace(
        free_cmd="outcome", workload="eval-digest",
        id="eval-digest:2026-10-02", verdict="correct", note=""))
    assert rc == 0
    assert "eval-digest" in capsys.readouterr().out


def test_unresolved_list_caps_at_twenty_with_a_tail(tmp_path, capsys):
    s = _settings(tmp_path)
    for i in range(23):
        _predict(s, "eval-digest", f"eval-digest:d{i:02}", f"sha256:{i}",
                 at=NOW - timedelta(hours=i))
    text = free_outcomes_report.text(s, now=NOW, ctx=_ctx())
    unresolved_lines = [l for l in text.splitlines()
                        if l.startswith("eval-digest eval-digest:")]
    assert len(unresolved_lines) == 20
    assert "... and 3 more" in text
    # newest first: the hour-zero prediction leads the list
    assert unresolved_lines[0].startswith("eval-digest eval-digest:d00")
