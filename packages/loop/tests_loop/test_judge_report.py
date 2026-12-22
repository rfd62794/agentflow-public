"""judge_report.render_calibration: the diagnosable report - signal mode and
pinned model in the header, marginals, skip reasons, send-back classes,
subset kappa, and a rows table with the judge's own evidence line."""

from agentflow_loop import judge_pin as jp
from agentflow_loop import judge_report as jr


def _report(**over):
    items = [
        {"repo": "AgentFlow", "directive": "A.md",
         "started": "2026-10-01 10:00", "label": "accept", "judge": "accept",
         "model": "slug-y", "reason_class": "", "evidence": "diff clean",
         "redactions": 1},
        {"repo": "AgentFlow", "directive": "B.md",
         "started": "2026-10-01 09:00", "label": "sendback",
         "judge": "sendback", "model": "slug-y", "reason_class": "verify",
         "evidence": "rule A: suite has failures | 3 red", "redactions": 3},
        {"repo": "AgentFlow", "directive": "C.md",
         "started": "2026-10-01 08:00", "label": "sendback",
         "judge": "error", "model": "slug-z", "reason_class": "harness",
         "evidence": "pinned model slug-y not served; got slug-z",
         "redactions": 0},
    ]
    report = {"date": "2026-10-10", "models": ["slug-y"], "scored": 3,
              "skipped": 0, "limit": 30, "matches": 2, "rate": 66.7,
              "kappa": 0.31, "kappa_subset": 0.5, "signal": "review",
              "judge_model": {"provider": "openrouter", "slug": "slug-y"},
              "pin_file": "/state/evals/judge_pinned.json",
              "confusion": {"accept": {"accept": 1},
                            "sendback": {"sendback": 1, "error": 1}},
              "items": items, "missing": [
                    {"id": "feedfacebeef", "repo": "AgentFlow",
                     "directive": "Gone.md", "label": "sendback",
                     "reason_class": "unknown"}]}
    return {**report, **over}


def test_header_names_signal_mode_and_pinned_model():
    text = jr.render_calibration(_report())
    assert "Signal: review" in text
    assert "Judge model pinned: openrouter:slug-y" in text
    assert "/state/evals/judge_pinned.json" in text
    for i in _report()["items"]:
        assert jp.item_id(i) in text


def test_rows_render_model_and_evidence_with_pipes_escaped():
    text = jr.render_calibration(_report())
    assert "| id | repo | directive | label | join | judge | model | reason_class | evidence |" in text
    assert "rule A: suite has failures \\| 3 red" in text   # pipe escaped
    assert "| error | slug-z | harness |" in text          # error rows visible
    assert "diff clean" in text


def test_marginals_and_reason_histogram_render():
    text = jr.render_calibration(_report())
    assert "judge accept rate" in text and "send-back recall" in text
    assert "accept recall" in text
    assert "- verify: 1" in text and "- harness: 1" in text
    assert "- unknown: 1" in text                          # the missing row counts
    assert "feedfacebeef" in text and "| missing |" in text


def test_subset_kappa_is_named_informational():
    text = jr.render_calibration(_report())
    assert "judgement subset" in text and "0.50" in text
    assert "Kappa: 0.31" in text                            # the all-rows number


def test_a_row_judged_by_another_model_gets_its_own_line():
    text = jr.render_calibration(_report())
    assert "was judged by slug-z, not the header model slug-y" in text


def test_redactions_mean_and_skip_reasons_render():
    report = _report()
    report["items"][1]["skip"] = "no-signal"
    text = jr.render_calibration(report)
    assert "[redacted] mean per prompt" in text
    assert "- no-signal: 1" in text
    assert "- missing: 1" in text
