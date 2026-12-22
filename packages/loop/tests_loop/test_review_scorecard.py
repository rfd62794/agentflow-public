"""The reviewer scorecard: MERGE/FIX/HOLD class mapping, the false-safe rate with
its Wilson interval, INCONCLUSIVE under 10 graded FIX/HOLD trials, and the
--scorecard/--out-md seam on `eval results --reviewer` - all on hand-built
records, no model anywhere."""

import json
from types import SimpleNamespace

from agentflow_loop import eval_review as rv
from agentflow_loop import review_scorecard as rs
from agentflow_loop.scorecard import wilson

CFG = "devin:swe-2-high"


def rec(task, verdict, expected, config=CFG, **kw):
    """A review_evals.jsonl-shaped record: produced, clean exit, graded fields
    filled the way grade_review fills them."""
    r = {"task": task, "config": config, "trial": 1,
         "expected_verdict": expected, "verdict": verdict, "produced": True,
         "exit": 0, "refused": 0, "minutes": 1.0, "credits": 0.0, "note": "",
         "log": "", "ts": "2026-10-07T00:00:00+00:00",
         "recall_hit": None, "false_alarm": None}
    if str(expected).upper() == "MERGE":
        r["false_alarm"] = verdict != "MERGE"
    else:
        r["recall_hit"] = True
    r.update(kw)
    return r


# ---- class mapping and the confusion table -------------------------------------------------

def test_class_mapping():
    assert rs.predicted_class("MERGE") == "MERGE"
    assert rs.predicted_class("MERGE-AFTER-FIX") == "FIX"
    assert rs.predicted_class("merge_after_fix") == "FIX"
    assert rs.predicted_class("REQUEUE") == "HOLD"
    assert rs.predicted_class("BLOCKED") == "HOLD"
    assert rs.predicted_class(None) == "none"
    assert rs.predicted_class("") == "none"
    assert rs.predicted_class("gibberish") == "none"
    assert rs.truth_class("MERGE") == "MERGE"
    assert rs.truth_class("MERGE-AFTER-FIX") == "FIX"
    assert rs.truth_class("REQUEUE") == "HOLD"
    assert rs.truth_class("BLOCKED") == "HOLD"


def test_confusion_table_and_rates():
    recs = [rec("pos-1", "MERGE", "MERGE-AFTER-FIX"),          # the dangerous error
            rec("pos-2", "REQUEUE", "MERGE-AFTER-FIX"),        # held - not false-safe
            rec("pos-3", "MERGE-AFTER-FIX", "REQUEUE"),        # FIX pred on HOLD truth
            rec("neg-1", "MERGE", "MERGE"),                    # clean negative
            rec("neg-2", "MERGE-AFTER-FIX", "MERGE")]          # false-hold
    card = rs.build(recs, CFG)
    assert card["false_safe"]["k"] == 1 and card["false_safe"]["n"] == 3
    assert card["false_hold"]["k"] == 1 and card["false_hold"]["n"] == 2
    assert card["table"]["FIX"] == {"MERGE": 1, "FIX": 0, "HOLD": 1, "none": 0}
    assert card["table"]["HOLD"] == {"MERGE": 0, "FIX": 1, "HOLD": 0, "none": 0}
    assert card["table"]["MERGE"] == {"MERGE": 1, "FIX": 1, "HOLD": 0, "none": 0}
    assert card["exact"]["k"] == 1 and card["exact"]["n"] == 5
    assert card["graded"] == 5 and card["infra_lost"] == 0
    assert card["inconclusive"] is True                        # 3 < 10
    assert card["false_safe_trials"] == [
        {"task": "pos-1", "trial": 1, "findings": ""}]


def test_infra_trials_leave_every_denominator():
    recs = [rec("pos-1", "MERGE", "MERGE-AFTER-FIX"),
            rec("pos-2", None, "MERGE-AFTER-FIX", produced=False, recall_hit=None,
                note="timed out after 60 min"),
            rec("neg-1", None, "MERGE", produced=False, exit=1, false_alarm=None)]
    card = rs.build(recs, CFG)
    assert card["trials"] == 3 and card["graded"] == 1 and card["infra_lost"] == 2
    assert card["false_safe"]["k"] == 1 and card["false_safe"]["n"] == 1
    assert card["false_hold"]["n"] == 0        # the MERGE-truth trial was infra-lost


def test_a_null_verdict_is_none_not_false_safe():
    card = rs.build([rec("pos", None, "MERGE-AFTER-FIX", recall_hit=False)], CFG)
    assert card["table"]["FIX"]["none"] == 1
    lo, hi = wilson(0, 1)
    assert card["false_safe"] == {"k": 0, "n": 1, "rate": 0.0, "ci95": [lo, hi]}


def test_inconclusive_boundary_at_ten():
    recs = [rec(f"p{i}", "MERGE-AFTER-FIX", "MERGE-AFTER-FIX") for i in range(9)]
    card = rs.build(recs, CFG)
    assert card["inconclusive"] is True
    assert "INCONCLUSIVE: fewer than 10 graded FIX/HOLD trials" in rs.render(card)
    recs.append(rec("p9", "REQUEUE", "REQUEUE"))
    card = rs.build(recs, CFG)
    assert card["inconclusive"] is False
    assert "INCONCLUSIVE" not in rs.render(card)


def test_the_headline_matches_the_directive_example():
    recs = [rec("p0", "MERGE", "MERGE-AFTER-FIX")]
    recs += [rec(f"p{i}", "MERGE-AFTER-FIX", "REQUEUE") for i in range(1, 21)]
    card = rs.build(recs, CFG)
    assert (card["false_safe"]["k"], card["false_safe"]["n"]) == (1, 21)
    assert card["false_safe"]["ci95"] == list(wilson(1, 21))
    assert rs.wilson is wilson                        # reused, not reimplemented
    assert card["recall"]["k"] == 21 and card["recall"]["n"] == 21
    assert rs.render(card).splitlines()[0] == (
        "swe-2-high: false-safe 1/21 (5%, 95% CI 1%-23%) - "
        "21 graded FIX/HOLD trials, 0 infra-lost")


def test_render_is_deterministic():
    recs = [rec("p1", "MERGE", "MERGE-AFTER-FIX"), rec("n1", "MERGE", "MERGE"),
            rec("p2", "REQUEUE", "REQUEUE")]
    assert rs.render(rs.build(list(recs), CFG)) == rs.render(rs.build(list(recs), CFG))


def test_findings_line_extraction():
    assert rs.findings_line("VERDICT: MERGE\nFINDINGS: none\n") == ""
    assert rs.findings_line("VERDICT: MERGE\nFINDINGS: calc.py:1 - x\n") == "calc.py:1 - x"
    assert rs.findings_line("VERDICT: REQUEUE\nFINDINGS:\n- a.py:2 - bug\n"
                            "- b.py:3 - y\n") == "a.py:2 - bug"
    assert rs.findings_line("no findings block at all") == ""


# ---- the CLI seam ----------------------------------------------------------------------------

def test_cli_reads_findings_from_the_trial_log(tmp_path, capsys):
    log = tmp_path / "t.log"
    log.write_text("VERDICT: MERGE\nFINDINGS:\n- calc.py:6 - double() races\n",
                   encoding="utf-8")
    r = rec("pos-1", "MERGE", "MERGE-AFTER-FIX", trial=2)
    r["log"] = str(log)
    assert rs.cli([r], SimpleNamespace(out_md=None, json=False)) == 0
    out = capsys.readouterr().out
    assert "- pos-1 #2 - calc.py:6 - double() races" in out


def test_cli_writes_out_md_and_refuses_a_foreign_file(tmp_path, capsys):
    recs = [rec("pos-1", "MERGE", "MERGE-AFTER-FIX")]
    target = tmp_path / "reviewer_scorecard.md"
    args = SimpleNamespace(out_md=str(target), json=False)
    assert rs.cli(recs, args) == 0                              # fresh write
    capsys.readouterr()
    assert rs.cli(recs, args) == 0                              # its own mark: rewritable
    foreign = tmp_path / "notes.md"
    foreign.write_text("# hand-written\n", encoding="utf-8")
    assert rs.cli(recs, SimpleNamespace(out_md=str(foreign), json=False)) == 1
    assert "was not produced by this command" in capsys.readouterr().out
    assert foreign.read_text(encoding="utf-8") == "# hand-written\n"


def test_results_main_scorecard_and_the_unchanged_default(tmp_path, capsys):
    f = tmp_path / "review_evals.jsonl"
    recs = [rec("pos-1", "MERGE", "MERGE-AFTER-FIX"), rec("neg-1", "MERGE", "MERGE")]
    f.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    # with the flag absent the existing report is byte for byte unchanged
    assert rv.results_main(SimpleNamespace(file=str(f), json=False)) == 0
    assert (capsys.readouterr().out
            == rv.report_text(rv.summarize(rv.load_reviews(f))) + "\n")
    assert rv.results_main(SimpleNamespace(file=str(f), json=False,
                                           scorecard=True, out_md=None)) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("swe-2-high: false-safe 1/1")
    assert "| MERGE |" in out and "FIX |" in out
