"""Eval phase 4: the estimators against hand-computed values, the paired bootstrap, the gate."""

import json
import math
from types import SimpleNamespace

from agentflow_loop import eval_stats as es


def recs(config, table):
    """table: {task: [True, False, ...]} -> evals.jsonl-shaped records, each carrying
    "refused": 0 - a trial the harness checked for a refusal and found none, so a False
    here is a real attempt the grader failed ("unresolved"), not "unknown"."""
    return [{"task": t, "config": config, "resolved": r, "credits": 1.0, "minutes": 10,
             "refused": 0}
            for t, results in table.items() for r in results]


def test_pass_at_and_pass_hat_match_the_closed_forms():
    assert math.isclose(es.pass_at(3, 1, 1), 1 / 3) and math.isclose(es.pass_hat(3, 1, 1), 1 / 3)
    assert math.isclose(es.pass_at(3, 1, 3), 1.0) and es.pass_hat(3, 1, 3) == 0.0
    assert math.isclose(es.pass_at(4, 2, 2), 1 - 1 / 6)     # 1 - C(2,2)/C(4,2)
    assert math.isclose(es.pass_hat(4, 2, 2), 1 / 6)        # C(2,2)/C(4,2)
    assert es.pass_hat(3, 3, 3) == 1.0


def test_summaries_carry_wilson_and_reliability():
    rows = recs("devin", {"a": [True, True, True], "b": [True, False, False]})
    [s] = es.summarize(rows, k=3)
    d = s.as_dict()
    assert (d["tasks"], d["trials"], d["pass@1"]) == (2, 6, round(4 / 6, 3))
    assert d["pass^3"] == 0.5 and d["pass@3"] == 1.0         # a always; b sometimes
    assert d["credits_per_resolved"] == 1.5 and d["median_minutes"] == 10
    assert "pass^3" in es.legacy_report_text([s])
    # every trial here is fully signaled (refused=0, no note): nothing is infra or
    # unknown, so the fair view matches the all-trials one exactly.
    assert (s.unresolved, s.infra, s.unknown) == (2, 0, 0)
    assert d["fair_trials"] == 6 and d["fair_pass@1"] == round(4 / 6, 3)
    new_text = es.report_text([s])
    assert "fair trials" in new_text and "infra-lost" in new_text and "pass^3" not in new_text


def test_classify_the_four_outcomes():
    assert es.classify({"resolved": True}) == ("resolved", "")
    assert es.classify({"resolved": False, "refused": 2}) == ("infra", "refused")
    assert es.classify({"resolved": False, "refused": 0,
                        "note": "timed out after 60 min"}) == ("infra", "timeout")
    assert es.classify({"resolved": False, "refused": 0,
                        "note": "no diff produced"}) == ("infra", "no_diff")
    assert es.classify({"resolved": False, "refused": 0, "exit": 1}) == ("infra", "died")
    # refused=0 and a clean note: the harness checked and found nothing wrong.
    assert es.classify({"resolved": False, "refused": 0}) == ("unresolved", "")
    # no "refused" key at all: a pre-refusal-tracking trial - never guessed "unresolved".
    outcome, reason = es.classify({"resolved": False})
    assert outcome == "unknown" and "pre-refusal-tracking" in reason


def test_a_billing_note_classifies_infra_on_its_own():
    """run_trial stamps "billing:" ahead of the note on an unresolved aider
    trial whose log shows a billing/quota error - and the marker alone must
    classify the row as infra even when no refused count was recorded."""
    assert es.classify({"resolved": False, "refused": 0,
                        "note": "billing: Your prepayment credits are depleted"}) == \
        ("infra", "billing")
    # no "refused" key at all (a pre-tracking row): the note still saves it
    # from "unknown"/"unresolved".
    assert es.classify({"resolved": False,
                        "note": "billing: payment required"}) == ("infra", "billing")
    assert es.classify({"resolved": False, "refused": 0,
                        "note": "billing: x; timed out after 5 min"}) == \
        ("infra", "billing")


def test_infra_reasons_counts_by_reason_across_configs():
    rows = [{"task": "a", "config": "x", "resolved": False, "refused": 1},
            {"task": "b", "config": "y", "resolved": False, "refused": 0,
             "note": "timed out after 20 min"},
            {"task": "c", "config": "x", "resolved": False, "refused": 0}]
    assert es.infra_reasons(rows) == {"refused": 1, "timeout": 1}


def test_fair_pass1_excludes_infra_and_unknown_trials():
    """A task run 5 times: 1 resolved, 1 real miss, 2 refused (infra), 1 pre-tracking
    (unknown). Fair pass@1 is 1/2, not 1/5 (old) and not counting the infra/unknown 3
    against it."""
    rows = [
        {"task": "t", "config": "devin", "resolved": True, "refused": 0},
        {"task": "t", "config": "devin", "resolved": False, "refused": 0},   # unresolved
        {"task": "t", "config": "devin", "resolved": False, "refused": 1},   # infra
        {"task": "t", "config": "devin", "resolved": False, "refused": 3},   # infra
        {"task": "t", "config": "devin", "resolved": False},                 # unknown
    ]
    [s] = es.summarize(rows, k=1)
    d = s.as_dict()
    assert (s.resolved, s.unresolved, s.infra, s.unknown) == (1, 1, 2, 1)
    assert d["trials"] == 5 and d["pass@1"] == round(1 / 5, 3)      # legacy: unchanged
    assert d["fair_trials"] == 2 and d["fair_pass@1"] == 0.5
    assert d["infra_lost"] == 2 and d["unknown"] == 1


def test_paired_comparison_uses_only_common_tasks():
    rows = recs("base", {"a": [True] * 3, "b": [True] * 3, "only_base": [False] * 3}) + \
        recs("cand", {"a": [False] * 3, "b": [True] * 3, "only_cand": [True] * 3})
    cmp = es.paired(rows, "base", "cand")
    assert cmp["tasks"] == 2 and cmp["mean_diff"] == -0.5


def test_the_gate_catches_a_real_drop_and_a_broken_capability():
    base = {f"t{i}": [True] * 3 for i in range(10)}
    worse = {f"t{i}": [False] * 3 for i in range(10)}
    ok, reasons = es.gate(recs("b", base) + recs("c", worse), "b", "c")
    assert not ok and "pass rate dropped -100%" in reasons[0]

    same_but_one = dict(base, t3=[True, False, False])      # average barely moves
    ok, reasons = es.gate(recs("b", base) + recs("c", same_but_one), "b", "c")
    assert not ok and reasons == ["t3: baseline resolved 3/3, candidate failed 2/3"]

    ok, reasons = es.gate(recs("b", base) + recs("c", base), "b", "c")
    assert ok and reasons == []
    assert es.gate([], "b", "c") == (False, ["no task was run by both configurations"])


def test_refused_column():
    rows = [{"task": "a", "config": "devin", "resolved": False, "refused": 2,
             "credits": 0.0, "minutes": 0.7},
            {"task": "a", "config": "devin", "resolved": True, "credits": 1.0,
             "minutes": 10}]
    [s] = es.summarize(rows, k=3)
    assert s.refused == 1 and s.as_dict()["refused_trials"] == 1
    # the refused trial is infra now, not folded into unresolved
    assert (s.resolved, s.unresolved, s.infra, s.unknown) == (1, 0, 1, 0)
    header, row = es.legacy_report_text([s]).splitlines()[:2]
    assert "refused" in header and row.split()[3] == "1"
    new_text = es.report_text([s])
    assert "infra-lost" in new_text
    d = s.as_dict()
    assert f"{d['infra_lost']:>10}" in new_text.splitlines()[1]


def test_records_from_before_the_cost_fields_still_load_and_gate(tmp_path):
    """evals.jsonl lines written before usd_marginal/quota_pct/install/
    account_label existed (2026-09-27) carry none of those keys; every reader
    must tolerate that (.get, never [key]) or old files would break."""
    f = tmp_path / "evals.jsonl"
    old = [
        {"task": "a", "config": "b", "trial": 1, "resolved": True, "f2p": [1, 1],
         "p2p": [1, 1], "minutes": 4.2, "credits": 0.5, "acu": 0.0, "exit": 0,
         "note": "", "refused": 0, "log": "", "ts": "2026-09-25T10:00"},
        {"task": "a", "config": "c", "trial": 1, "resolved": False, "f2p": [0, 1],
         "p2p": [1, 1], "minutes": 5.0, "credits": 0.0, "acu": 0.0, "exit": 0,
         "note": "", "refused": 0, "log": "", "ts": "2026-09-25T10:20"},
    ]
    for rec in old:
        for key in ("usd_marginal", "quota_pct", "install", "account_label"):
            assert key not in rec                     # the pre-change shape
    f.write_text("\n".join(json.dumps(r) for r in old) + "\n", encoding="utf-8")
    records = es.load(f)
    assert len(records) == 2
    [sb, sc] = es.summarize(records, k=1)
    assert (sb.config, sb.resolved) == ("b", 1) and sc.resolved == 0
    assert "credits_per_resolved" in sb.as_dict()
    ok, reasons = es.gate(records, "b", "c")
    assert isinstance(ok, bool)                       # no KeyError: the gate ran
    assert es.main(SimpleNamespace(eval_cmd="results", k=1, file=str(f),
                                   json=True)) == 0


def test_cli_results_and_gate(tmp_path, capsys):
    f = tmp_path / "evals.jsonl"
    rows = recs("b", {"a": [True] * 3}) + recs("c", {"a": [True] * 3}) + ["not json"]
    f.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows),
                 encoding="utf-8")
    assert es.main(SimpleNamespace(eval_cmd="results", k=3, file=str(f), json=False,
                                   legacy=False)) == 0
    out = capsys.readouterr().out
    assert "fair trials" in out and "pass^3" not in out
    assert es.main(SimpleNamespace(eval_cmd="results", k=3, file=str(f), json=False,
                                   legacy=True)) == 0
    assert "pass^3" in capsys.readouterr().out
    assert es.main(SimpleNamespace(eval_cmd="results", k=3, file=str(f), json=True,
                                   legacy=False)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {"fair_trials", "infra_lost", "unknown", "fair_pass@1"} <= payload[0].keys()
    assert es.main(SimpleNamespace(eval_cmd="gate", baseline="b", candidate="c",
                                   file=str(f))) == 0
    assert "gate: PASS" in capsys.readouterr().out


def test_summarize_by_role_groups_role_then_config():
    rows = [
        {"task": "a", "config": "devin", "role": "small-fix",
         "resolved": True, "refused": 0},
        {"task": "a", "config": "claude:haiku", "role": "small-fix",
         "resolved": False, "refused": 0},
        {"task": "b", "config": "devin", "role": "review-verdict",
         "resolved": True, "refused": 0},
        {"task": "b", "config": "claude:haiku", "role": "review-verdict",
         "resolved": True, "refused": 0},
        {"task": "c", "config": "devin", "resolved": True, "refused": 0},  # no role
    ]
    out = es.summarize_by_role(rows, k=1)
    assert [s.config for s in out] == [
        "feature/devin",                    # no role key -> "feature"
        "review-verdict/claude:haiku", "review-verdict/devin",
        "small-fix/claude:haiku", "small-fix/devin"]
    by_config = {s.config: s for s in out}
    assert by_config["small-fix/claude:haiku"].unresolved == 1
    assert by_config["review-verdict/devin"].resolved == 1


def test_cost_and_tokens_per_success_average_only_over_measured_trials():
    rows = [
        # "priced": every resolved trial reports usd_marginal and tokens
        {"task": "t", "config": "priced", "resolved": True, "refused": 0,
         "usd_marginal": 0.02, "tokens_in": 1000, "tokens_out": 200},
        {"task": "t", "config": "priced", "resolved": True, "refused": 0,
         "usd_marginal": 0.04, "tokens_in": 3000, "tokens_out": 400},
        # "unpriced": usd_marginal is None on every trial - unknown, never 0.0
        {"task": "t", "config": "unpriced", "resolved": True, "refused": 0},
        {"task": "t", "config": "unpriced", "resolved": True, "refused": 0},
        # "spotty": one resolved trial measured, one resolved trial not
        {"task": "t", "config": "spotty", "resolved": True, "refused": 0,
         "tokens_in": 800, "tokens_out": 200},
        {"task": "t", "config": "spotty", "resolved": True, "refused": 0},
    ]
    by = {s.config: s.as_dict() for s in es.summarize(rows, k=1)}
    assert by["priced"]["cost_per_success"] == 0.03       # (0.02+0.04)/2
    assert by["priced"]["tokens_per_success"] == 2300     # (1200+3400)/2
    assert by["unpriced"]["cost_per_success"] is None     # all-None stays None
    assert by["unpriced"]["tokens_per_success"] is None
    # the unmeasured resolved trial is not a silent zero: 1000/1, not 1000/2
    assert by["spotty"]["tokens_per_success"] == 1000


def test_by_role_flag_reaches_summarize_by_role(tmp_path, capsys, monkeypatch):
    f = tmp_path / "evals.jsonl"
    f.write_text(json.dumps({"task": "a", "config": "devin", "role": "small-fix",
                             "resolved": True, "refused": 0}) + "\n", encoding="utf-8")
    calls = []
    real = es.summarize_by_role

    def spy(records, k):
        calls.append(k)
        return real(records, k)

    monkeypatch.setattr(es, "summarize_by_role", spy)
    args = SimpleNamespace(eval_cmd="results", k=3, file=str(f), json=False,
                           legacy=False, by_role=True)
    assert es.main(args) == 0
    assert calls == [3]
    out = capsys.readouterr().out
    assert "small-fix/devin" in out and "tokens/success" in out
    # and the plain view is untouched: no flag means no by-role call
    args.by_role = False
    assert es.main(args) == 0 and calls == [3]
    assert "role/config" not in capsys.readouterr().out


def test_ctx_per_merge_joins_resolved_trials_through_the_ledger_and_dashes_when_missing():
    rows = recs("devin", {"a": [True, True, False]}) + recs("claude", {"a": [True]})
    for r, key in zip(rows, ("w1", "w2", "w3", "w4")):
        r["work_id"] = key
    ledger = {"w1": 100000, "w2": 200000, "w3": 999999}     # w3 unresolved, w4 not in it
    devin = next(s for s in es.summarize(rows, k=1, tokens=ledger.get)
                 if s.config == "devin")
    assert devin.as_dict()["ctx_per_merge"] == 150000
    header, claude_row, devin_row = es.report_text(
        es.summarize(rows, k=1, tokens=ledger.get)).splitlines()[:3]
    assert header.split()[-1] == "ctx/merge"
    assert claude_row.split()[-1] == "-" and devin_row.split()[-1] == "150k"
    assert es.report_text(es.summarize(rows, k=1)).splitlines()[1].split()[-1] == "-"
