"""compat: the model x task-category probe over a fake call_model seam -
results land under state_dir/models/ (never the checkout) in the reference
suite's shape, failures record their reason, and the summary table renders.
Nothing here touches a real model."""

import json
from datetime import datetime

from agentflow_models import compat, registry


def _fake_call(spec, prompt):
    """A model that answers both probe tasks correctly."""
    if "Reply with exactly" in prompt:
        return "OK"
    return '{"verdict": "PASS", "explanation": "probe", "issues": []}'


def test_run_records_every_model_x_task_under_state_dir(tmp_path):
    doc = compat.run(tmp_path, call_model=_fake_call, models=["a", "b"],
                     now=datetime(2026, 9, 28, 12))
    assert len(doc["results"]) == 4          # 2 models x 2 tasks
    assert doc["run_at"] == "2026-09-28T12:00:00"
    assert all(r["ok"] for r in doc["results"])
    assert {r["task"] for r in doc["results"]} == {"short_reply", "json_contract"}

    path = compat.results_file(tmp_path)
    assert path == tmp_path / "models" / "model_compat_results.json"
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["results"] == doc["results"]


def test_run_defaults_to_the_registry_roster(tmp_path):
    doc = compat.run(tmp_path, call_model=_fake_call)
    assert {r["model"] for r in doc["results"]} == set(registry.load().names())


def test_a_wrong_answer_is_a_recorded_check_failure(tmp_path):
    doc = compat.run(tmp_path, call_model=lambda spec, prompt: "wrong answer",
                     models=["a"])
    assert all(r["ok"] is False for r in doc["results"])
    assert all(r["error"] == "check_failed" for r in doc["results"])
    assert doc["results"][0]["text_preview"] == "wrong answer"


def test_a_dead_call_is_a_recorded_failure_not_a_crash(tmp_path):
    def boom(spec, prompt):
        raise RuntimeError("claude exited 1: overloaded")

    doc = compat.run(tmp_path, call_model=boom, models=["a"])
    assert all(r["ok"] is False for r in doc["results"])
    assert "overloaded" in doc["results"][0]["error"]


def test_durations_come_from_the_clock(tmp_path):
    ticks = iter([0.0, 2.5, 10.0, 13.5])
    doc = compat.run(tmp_path, call_model=_fake_call, models=["a"],
                     clock=lambda: next(ticks))
    assert [r["duration_s"] for r in doc["results"]] == [2.5, 3.5]


def test_load_results_missing_and_malformed(tmp_path):
    assert compat.load_results(tmp_path / "nope.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert compat.load_results(bad) is None
    bad.write_text('{"run_at": "x"}', encoding="utf-8")
    assert compat.load_results(bad) is None


def test_the_summary_table(tmp_path):
    calls = {"good": _fake_call}

    def call_model(spec, prompt):
        if spec == "bad":
            return "nonsense"
        return calls["good"](spec, prompt)

    doc = compat.run(tmp_path, call_model=call_model, models=["good", "bad"])
    text = compat.summary_text(doc)
    assert "good: short_reply=PASS" in text
    assert "bad: short_reply=FAIL" in text
    assert "json_contract=" in text
    assert compat.summary_text({"results": []}) == "no probe results"


def test_the_json_contract_check():
    assert compat._json_verdict('{"verdict": "PASS"}')
    assert compat._json_verdict('prose ```json {"verdict": "flag"} ``` tail')
    assert not compat._json_verdict('{"verdict": "MAYBE"}')
    assert not compat._json_verdict("no json at all")
