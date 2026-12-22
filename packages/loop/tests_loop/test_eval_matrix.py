"""Eval matrix report: model x role cells over evals.jsonl + free_outcomes
rows, the spec-section-5 promote/hold/demote recommendation, and the
rendered markdown. Synthetic rows with known answers - fakes only, no
provider calls."""

import json
from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import eval_matrix as em
from agentflow_loop.cli_commands import eval_matrix_cmd


def rec(task, config, resolved, role="small-fix", refused=0, minutes=10.0,
        usd=None, ts="2026-10-05T10:00", code=0, note="", **extra):
    row = {"task": task, "config": config, "trial": 1, "resolved": resolved,
           "role": role, "refused": refused, "minutes": minutes,
           "usd_marginal": usd, "exit": code, "note": note, "ts": ts}
    row.update(extra)
    return row


def trials(task, config, c, n, **kw):
    """c resolved + (n-c) unresolved fair trials of one task."""
    return [rec(task, config, True, **kw) for _ in range(c)] + \
           [rec(task, config, False, **kw) for _ in range(n - c)]


def controls(config, green=True):
    """A control pair that grader_sanity scores green (or not)."""
    return trials("control-always-pass", config, 2 if green else 1, 2,
                  role="control") + \
        [rec("known-fail-inverted", config, False, role="control")]


def out(workload, model, outcome, key, at="2026-10-05T10:00"):
    """An already-joined free_outcomes row (resolved() shape)."""
    return {"workload": workload, "id": f"{workload}:{key}",
            "prediction": "X", "outcome": outcome, "model": model,
            "provider": "gemini", "at": at}


def outcomes(workload, model, correct, wrong):
    return [out(workload, model, "correct", i) for i in range(correct)] + \
           [out(workload, model, "wrong", f"w{i}") for i in range(wrong)]


# ---- cells ---------------------------------------------------------------------------

def test_code_cell_fair_metrics_and_cost():
    rows = controls("aider:g/x") + trials("t1", "aider:g/x", 2, 3, usd=0.0) \
        + trials("t2", "aider:g/x", 1, 3, usd=0.5) \
        + [rec("t3", "aider:g/x", False, refused=2),          # infra-lost
           rec("t3", "aider:g/x", False, minutes=0.5)]        # fair unresolved
    m = em.build_matrix(rows, [], {})
    cell = m.cell("aider:g/x", "small-fix")
    assert cell is not None and cell.kind == "code"
    assert (cell.fair, cell.resolved, cell.infra_lost) == (7, 3, 1)
    assert cell.score() == 3 / 7
    lo, hi = cell.interval()
    assert lo < 3 / 7 < hi
    assert cell.usd_per_passed == round(0.5 / 3, 6)   # resolved trials only
    assert cell.median_minutes == 10.0
    assert m.cell("aider:g/x", "control") is None      # controls are not a cell
    assert cell.control_green is True
    assert m.controls["aider:g/x"]["ok"] is True


def test_under_three_fair_trials_means_dash_and_no_recommendation():
    rows = trials("t1", "devin:x", 1, 2)
    m = em.build_matrix(rows, [], {})
    cell = m.cell("devin:x", "small-fix")
    assert cell.fair == 2
    (r,) = em.recommend(m)
    assert r["action"] == "insufficient"
    assert "-" in em.render_markdown(m)


def test_outcome_cell_scores_verdicts_like_the_ramp():
    rows = outcomes("review-triage", "gemini-3.8-flash", 9, 1)
    m = em.build_matrix([], rows, {})
    cell = m.cell("gemini-3.8-flash", "review-triage")
    assert cell.kind == "outcome" and cell.fair == 10 and cell.resolved == 9
    assert cell.score() == 0.9                       # 9 correct / 10 scored
    assert cell.usd_per_passed == 0.0                # the free lane is $0


def test_raw_ledger_rows_join_verdict_to_prediction():
    """A prediction line plus its later verdict line count once, keyed on
    (workload, id) - the same join outcomes.resolved does on disk."""
    rows = [
        {"workload": "mail-draft", "id": "md:1", "prediction": "body",
         "outcome": None, "model": "gemma", "provider": "gemini",
         "at": "2026-10-05T09:00"},
        {"workload": "mail-draft", "id": "md:1", "prediction": None,
         "outcome": "partial", "at": "2026-10-05T10:00"},
        # a bare verdict with no prediction never counts by itself
        {"workload": "mail-draft", "id": "md:2", "prediction": None,
         "outcome": "correct", "at": "2026-10-05T10:00"},
    ]
    m = em.build_matrix([], rows, {})
    cell = m.cell("gemma", "mail-draft")
    assert cell.fair == 1 and cell.score() == 0.5     # partial = 0.5


def test_shadow_replay_rows_never_form_a_cell():
    """`shadow: true` rows are the lane's parallel ledger - the in-memory
    join skips them exactly like outcomes.resolved's live view, and a shadow
    verdict never resolves a live prediction's key either."""
    shadow_pair = [
        {"workload": "death-class", "id": "dc:1", "prediction": "q",
         "outcome": None, "model": "gemma", "shadow": True,
         "at": "2026-10-05T09:00"},
        {"workload": "death-class", "id": "dc:1", "prediction": None,
         "outcome": "correct", "shadow": True, "at": "2026-10-05T10:00"},
        # an already-joined shadow row (resolved(shadow=True) shape)
        {"workload": "review-triage", "id": "rt:9", "prediction": "X",
         "outcome": "correct", "model": "gemma", "shadow": True,
         "at": "2026-10-05T10:00"},
        # a shadow verdict must not resolve the live key below
        {"workload": "mail-draft", "id": "md:1", "prediction": None,
         "outcome": "correct", "shadow": True, "at": "2026-10-05T10:00"},
    ]
    live = [{"workload": "mail-draft", "id": "md:1", "prediction": "body",
             "outcome": None, "model": "gemma", "provider": "gemini",
             "at": "2026-10-05T09:00"}]
    m = em.build_matrix([], shadow_pair, {})
    assert m.cells == []                              # shadow rows alone: none
    m = em.build_matrix([], shadow_pair + live, {})
    # The live prediction stayed unresolved (its only verdict was shadow),
    # so mail-draft still forms no cell.
    assert m.cells == []


def test_a_repredicted_key_counts_once_with_the_verdicts_stamp():
    """outcomes.resolved()'s latest-wins rule, in-memory: a rerun appends a
    second prediction row for the same (workload, id) but the join still
    yields ONE scored row - and its `resolved_at` overlay is the verdict
    row's stamp, not the newer prediction's."""
    rows = [
        {"workload": "mail-draft", "id": "md:1", "prediction": "first",
         "outcome": None, "model": "m1", "provider": "gemini",
         "at": "2026-10-05T09:00"},
        {"workload": "mail-draft", "id": "md:1", "prediction": None,
         "outcome": "correct", "at": "2026-10-05T10:00"},
        # the replay re-predicts the same key - the older prediction row
        # is history, not a second sample
        {"workload": "mail-draft", "id": "md:1", "prediction": "second",
         "outcome": None, "model": "m2", "provider": "gemini",
         "at": "2026-10-05T11:00"},
    ]
    got = em._resolved_outcomes(rows)
    assert len(got) == 1
    assert got[0]["prediction"] == "second" and got[0]["model"] == "m2"
    assert got[0]["resolved_at"] == "2026-10-05T10:00"
    m = em.build_matrix([], rows, {})
    cell = m.cell("m2", "mail-draft")
    assert cell.fair == 1
    assert cell.scored == [("2026-10-05T10:00", 1.0)]   # the verdict's stamp


# ---- recommend: advisory -> gated ---------------------------------------------------

def test_outcome_promotion_clears_at_ten_samples_and_the_precision_bar():
    rows = outcomes("review-triage", "gemini-3.8-flash", 9, 1)
    m = em.build_matrix([], rows, {})
    (r,) = em.recommend(m)
    assert r["action"] == "promote" and r["to"] == "gated"


def test_outcome_hold_below_min_samples_and_below_the_bar():
    few = em.recommend(em.build_matrix(
        [], outcomes("review-triage", "m", 5, 0), {}))[0]
    assert few["action"] == "hold"
    assert "min_samples" in few["reasons"][0]
    weak = em.recommend(em.build_matrix(
        [], outcomes("review-triage", "m", 8, 4), {}))[0]
    assert weak["action"] == "hold"
    assert "promote_at" in weak["reasons"][0]


def test_code_promotion_needs_pass3_its_interval_and_green_controls():
    rows = controls("aider:g/x") \
        + trials("t1", "aider:g/x", 3, 3) + trials("t2", "aider:g/x", 3, 3) \
        + trials("t3", "aider:g/x", 3, 3) + trials("t4", "aider:g/x", 3, 4)
    m = em.build_matrix(rows, [], {})
    cell = m.cell("aider:g/x", "small-fix")
    assert cell.fair == 13 and round(cell.score(), 3) == round(12 / 13, 3)
    assert cell.pass_hat() == 0.8125                  # (1+1+1+0.25)/4
    (r,) = em.recommend(m)
    assert r["action"] == "promote" and r["to"] == "gated"


def test_code_hold_when_the_pass3_lower_bound_is_too_soft():
    """pass@1 clears (9/10) and pass^3 clears (0.75) but the estimate's own
    Wilson lower bound sits under 0.2 - two tasks is not proof."""
    rows = controls("aider:g/x") + trials("t1", "aider:g/x", 4, 4) \
        + trials("t2", "aider:g/x", 5, 6)
    m = em.build_matrix(rows, [], {})
    cell = m.cell("aider:g/x", "small-fix")
    assert cell.pass_hat() == 0.75                    # (1.0 + 0.5)/2
    assert cell.pass_hat_interval()[0] <= 0.2
    (r,) = em.recommend(m)
    assert r["action"] == "hold"
    assert any("Wilson lower bound" in x for x in r["reasons"])


def test_code_hold_when_controls_are_not_green():
    rows = controls("aider:g/x", green=False) \
        + trials("t1", "aider:g/x", 3, 3) + trials("t2", "aider:g/x", 3, 3) \
        + trials("t3", "aider:g/x", 3, 3) + trials("t4", "aider:g/x", 3, 4)
    m = em.build_matrix(rows, [], {})
    cell = m.cell("aider:g/x", "small-fix")
    assert cell.control_green is False
    (r,) = em.recommend(m)
    assert r["action"] == "hold"
    assert any("control" in x for x in r["reasons"])


# ---- recommend: gated -> autonomous, demote, caps, cooldown ---------------------------

def test_gated_to_autonomous_needs_the_full_window_and_flags_the_unseen():
    ramp = {"workloads": {"review-triage": {"stage": "gated"}}}
    m = em.build_matrix([], outcomes("review-triage", "m", 30, 0), ramp)
    (r,) = em.recommend(m)
    assert r["action"] == "promote" and r["to"] == "autonomous"
    assert any("unverified" in x for x in r["reasons"])
    short = em.build_matrix([], outcomes("review-triage", "m", 25, 0), ramp)
    (r2,) = em.recommend(short)
    assert r2["action"] == "hold" and "window" in r2["reasons"][0]


def test_demote_below_the_sixty_line_one_step_back():
    ramp = {"workloads": {"review-triage": {"stage": "gated"}}}
    m = em.build_matrix([], outcomes("review-triage", "m", 4, 6), ramp)
    (r,) = em.recommend(m)
    assert r["action"] == "demote" and r["to"] == "advisory"


def test_max_stage_cap_holds_a_promotion():
    ramp = {"workloads": {"review-triage": {"stage": "gated"}},
            "cfg": {"workloads": {"review-triage": {"max_stage": "gated"}}}}
    m = em.build_matrix([], outcomes("review-triage", "m", 30, 0), ramp)
    (r,) = em.recommend(m)
    assert r["action"] == "hold"
    assert any("max_stage" in x for x in r["reasons"])


def test_cooldown_holds_an_earned_move():
    ramp = {"workloads": {"review-triage": {
        "stage": "gated", "moved_at": datetime.now().isoformat()}}}
    m = em.build_matrix([], outcomes("review-triage", "m", 30, 0), ramp)
    (r,) = em.recommend(m)
    assert r["action"] == "hold"
    assert any("cooldown" in x for x in r["reasons"])


def test_ramp_stage_keys_model_role_then_role():
    ramp = {"review-triage": "gated"}
    m = em.build_matrix([], outcomes("review-triage", "m", 4, 6), ramp)
    assert m.cell("m", "review-triage").stage == "gated"
    assert em.recommend(m)[0]["action"] == "demote"


# ---- render + cli ------------------------------------------------------------------------

def test_render_markdown_has_the_pivot_detail_and_recommendations():
    rows = controls("aider:g/x") + trials("t1", "aider:g/x", 3, 3) \
        + trials("t2", "aider:g/x", 3, 3) + trials("t3", "aider:g/x", 3, 3) \
        + trials("t4", "aider:g/x", 3, 4)
    rows += trials("t5", "devin:y", 0, 2)             # an under-floor cell
    m = em.build_matrix(rows, outcomes("review-triage", "m", 9, 1), {})
    text = em.render_markdown(m)
    assert text.startswith(em.HEAD_MARK)
    assert "| model | review-triage | small-fix |" in text
    assert "92% [" in text                           # 12/13 fair, pivot + detail
    assert "| devin:y | - |" in text                 # under-floor cell shows -
    assert "promote -> gated" in text
    assert "insufficient" in text
    assert "a report, not a policy" in text


def test_render_empty_matrix_says_why():
    assert "no eval trials or free outcomes" in em.render_markdown(
        em.build_matrix([], [], {}))


def test_cli_json_and_write(tmp_path, capsys, monkeypatch):
    f = tmp_path / "evals.jsonl"
    rows = controls("aider:g/x") + trials("t1", "aider:g/x", 1, 2)
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n",
                 encoding="utf-8")
    monkeypatch.setattr("agentflow_loop.eval_run._settings",
                        lambda: SimpleNamespace(state_dir=tmp_path, free={}))
    args = SimpleNamespace(file=str(f), outcomes=None, k=3, json=True,
                           write=None)
    assert eval_matrix_cmd.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"floors", "controls", "cells", "recommendations"}
    assert payload["cells"][0]["model"] == "aider:g/x"
    assert payload["recommendations"][0]["action"] == "insufficient"

    target = tmp_path / "Eval_Matrix.md"
    args = SimpleNamespace(file=str(f), outcomes=None, k=3, json=False,
                           write=str(target))
    assert eval_matrix_cmd.main(args) == 0
    text = capsys.readouterr().out
    assert "wrote" in text and target.read_text(
        encoding="utf-8").startswith(em.HEAD_MARK)
    assert eval_matrix_cmd.main(args) == 0           # its own file: rewritable
    foreign = tmp_path / "foreign.md"
    foreign.write_text("# not ours\n", encoding="utf-8")
    args = SimpleNamespace(file=str(f), outcomes=None, k=3, json=False,
                           write=str(foreign))
    assert eval_matrix_cmd.main(args) == 1           # a foreign file is refused
    assert "not produced by this command" in capsys.readouterr().out


def test_sample_table_for_the_report(capsys):
    """Renders the fixture table the directive's report pastes - run this test
    with -s to see it."""
    rows = controls("aider:gemini/gemini-3.8-flash") \
        + trials("small-fix-a", "aider:gemini/gemini-3.8-flash", 3, 3) \
        + trials("small-fix-b", "aider:gemini/gemini-3.8-flash", 3, 3) \
        + trials("small-fix-c", "aider:gemini/gemini-3.8-flash", 2, 3) \
        + [rec("t1", "devin:swe-2-high", False, refused=1),
           rec("t2", "devin:swe-2-high", False, minutes=0.5)]
    m = em.build_matrix(rows, outcomes("review-triage", "gemma-4", 9, 1), {})
    text = em.render_markdown(m)
    print(text)
    assert "| aider:gemini/gemini-3.8-flash |" in text
