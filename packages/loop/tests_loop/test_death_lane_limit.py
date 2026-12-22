"""The `lane_limit` death signature (LIM-2): gated on dry run, requeue capped at 3
on its own counter, uncommitted work salvaged first. Every seam is patched."""

from __future__ import annotations

import json

import pytest

from agentflow_loop import beat, death_classifier as dc, headless_death
from directive_queue_mcp import lane_deaths

SIG = next(s for s in dc.SIGNATURES if s.name == "lane_limit")
TAIL = "Error: Agent error: Reached free model rate limit.: {}\n"


def test_signature_needs_the_live_fact():
    assert dc.classify(TAIL, {}) is None                       # dry run: no fact, no match
    assert dc.classify(TAIL, {"lane_limit_requeue": True}).name == "lane_limit"


def test_policy_requeues_at_most_three_times():
    policy = dc.action_for(SIG)
    assert (policy.action, policy.max_requeues, policy.limit_death) == ("requeue", 3, True)
    assert "death-classifier: lane_limit " in dc.requeue_markers()


def test_the_limit_is_named_before_the_uncommitted_work_it_left():
    facts = {"lane_limit_requeue": True, "uncommitted": True}
    assert dc.classify(TAIL, facts).name == "lane_limit"
    assert dc.classify(TAIL, {"uncommitted": True}).name == "uncommitted_at_death"


def _events(tmp_path, *signatures):
    lines = [json.dumps({"repo": "R", "directive": "F.md", "signature": name,
                         "action": "requeue"}) for name in signatures]
    (tmp_path / "death_events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_lane_limit_requeues_are_counted_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(headless_death, "_death_dir", lambda: tmp_path)
    _events(tmp_path, "lane_limit", "lane_limit", "precheck_timeout")
    assert headless_death._requeues_used("R", "F.md", True) == 2
    assert headless_death._requeues_used("R", "F.md") == 1


@pytest.fixture
def applied(tmp_path, monkeypatch):
    statuses = []
    monkeypatch.setattr(headless_death, "_death_dir", lambda: tmp_path)
    monkeypatch.setattr(headless_death, "_gate_retry_veto", lambda *a: None)
    monkeypatch.setattr(headless_death, "_salvage", lambda trigger: "abc1234")
    monkeypatch.setattr(headless_death, "_set_status",
                        lambda repo, file, status, expected, **kw:
                        statuses.append((status, kw.get("note"))) or {})
    return statuses


def test_requeue_lands_approved_with_the_work_salvaged(tmp_path, applied):
    out = headless_death._apply_death_action({}, dc.action_for(SIG), "R", "F.md", "note")
    assert out == "requeued"
    assert [s for s, _ in applied] == ["Blocked", "Queued", "Approved"]
    assert "salvaged WIP abc1234" in applied[0][1]


def test_the_fourth_death_blocks(tmp_path, applied):
    _events(tmp_path, "lane_limit", "lane_limit", "lane_limit")
    out = headless_death._apply_death_action({}, dc.action_for(SIG), "R", "F.md", "note")
    assert out == "blocked (requeue cap spent)"
    assert [s for s, _ in applied] == ["Blocked"]


def test_classified_death_dry_run_writes_no_status(tmp_path, applied, monkeypatch):
    """Dry run: the fact is absent, so the death is not this signature and no
    queue write comes from it."""
    monkeypatch.setattr(lane_deaths, "facts", lambda *a: {})
    from agentflow_loop import free_ramp
    monkeypatch.setattr(free_ramp, "handled_unknown", lambda *a: None)
    assert headless_death._classified_death({"repo": "R", "file": "F.md", "log": "-"},
                                            TAIL, {}) is None
    assert applied == []


def test_classified_death_live_requeues(tmp_path, applied, monkeypatch):
    monkeypatch.setattr(lane_deaths, "facts", lambda *a: {"lane_limit_requeue": True})
    from agentflow_loop import refusals
    monkeypatch.setattr(refusals, "record", lambda *a: None)
    result, raw = headless_death._classified_death(
        {"repo": "R", "file": "F.md", "log": "-"}, TAIL, {})
    assert raw == "death-classifier: lane_limit -> requeue (requeued)"
    assert [s for s, _ in applied] == ["Blocked", "Queued", "Approved"]


def test_beat_apply_salvages_then_requeues(monkeypatch):
    from agentflow_loop import headless
    calls = []
    monkeypatch.setattr(headless, "_salvage", lambda trigger: "abc1234")
    monkeypatch.setattr(headless, "_requeues_used", lambda *a: calls.append(a) or 0)
    monkeypatch.setattr(beat, "_requeue",
                        lambda service, repo, file, note, assigned, out:
                        {**out, "outcome": "requeued", "note": note})
    out = beat._apply("R", "F.md", {}, dc.action_for(SIG), "note")
    assert out["outcome"] == "requeued" and out["note"].endswith("salvaged WIP abc1234")
    assert calls == [("R", "F.md", True)]
