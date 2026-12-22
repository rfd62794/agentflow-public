"""_eval_rows: evals.jsonl aider:<slug> rows merge into the free scorecard.

A billing- or refusal-marked (infra) trial is neither a pass nor a fail -
2026-09-29's gemini billing-error trials were worthless (the model never
ran) yet counted as `fail` for the slug until infra rows were skipped.
"""

import json

from agentflow_free import scorecard


def _evals(tmp_path, rows):
    folder = tmp_path / "evals"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "evals.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return tmp_path


def test_eval_rows_counts_real_trials_and_skips_infra(tmp_path):
    rows = [
        {"task": "t", "config": "aider:groq/x", "resolved": True, "refused": 0,
         "note": ""},
        {"task": "t", "config": "aider:groq/x", "resolved": False, "refused": 0,
         "note": ""},
        {"task": "t", "config": "aider:groq/x", "resolved": False, "refused": 1,
         "note": "billing: Your prepayment credits are depleted"},
        {"task": "t", "config": "aider:groq/y", "resolved": False, "refused": 0,
         "note": "billing: payment required"},
        {"task": "t", "config": "aider:groq/z", "resolved": False, "refused": 0,
         "note": "refused: exec git push"},
        {"task": "t", "config": "devin:swe-1.5", "resolved": False,
         "refused": 0, "note": ""},
    ]
    out = scorecard._eval_rows(_evals(tmp_path, rows))
    assert out["groq/x"] == {"pass": 1, "fail": 1}
    assert "groq/y" not in out            # every row billing -> nothing recorded
    assert "groq/z" not in out            # refusal-noted rows skip too
    assert all(not slug.startswith("swe") for slug in out)   # devin rows never enter


def test_eval_rows_missing_file_is_an_empty_card(tmp_path):
    assert scorecard._eval_rows(tmp_path) == {}
