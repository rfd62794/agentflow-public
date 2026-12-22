"""Eval horizon: the logistic 50% point over ln(human_minutes), degenerate
data's honest notes, the task-clustered bootstrap interval."""

import math

from types import SimpleNamespace

from agentflow_loop import eval_horizon as eh


def rec(task, config="devin:x", resolved=True, refused=0, minutes=10.0,
        ts="2026-10-01T10:00"):
    return {"task": task, "config": config, "trial": 1, "resolved": resolved,
            "refused": refused, "minutes": minutes, "exit": 0, "note": "",
            "ts": ts}


TASKS = {"tiny": {"human_minutes": 5}, "small": {"human_minutes": 10},
         "mid": {"human_minutes": 30}, "big": {"human_minutes": 90},
         "huge": {"human_minutes": 200}}


def test_fit_logistic_recovers_the_50_percent_point():
    # p = sigmoid(4 - 2x): 50% at x = 2 -> t = e^2 = 7.39 minutes
    pairs = []
    import random
    rng = random.Random(1)
    for _ in range(400):
        x = rng.uniform(0, 4)
        p = 1 / (1 + math.exp(-(4 - 2 * x)))
        pairs.append((x, rng.random() < p))
    fit = eh.fit_logistic(pairs)
    assert fit is not None and fit[1] < 0
    assert abs(eh.horizon_of(fit) - math.exp(2)) < 1.0


def test_separable_data_still_yields_a_horizon_between_the_groups():
    # every short task resolved, every long one failed: the 50% point sits
    # between ln(10) and ln(90) -> horizon in (10, 90)
    pairs = [(math.log(5), True), (math.log(10), True),
             (math.log(90), False), (math.log(200), False)]
    fit = eh.fit_logistic(pairs)
    h = eh.horizon_of(fit)
    assert h is not None and 10 < h < 90


def test_one_outcome_or_one_length_never_fits():
    assert eh.fit_logistic([(1.0, True), (2.0, True)]) is None
    assert eh.fit_logistic([(1.0, False), (2.0, False)]) is None
    assert eh.fit_logistic([(1.0, True), (1.0, False)]) is None
    assert eh.fit_logistic([]) is None


def test_horizon_of_refuses_a_non_declining_fit():
    assert eh.horizon_of(None) is None
    assert eh.horizon_of((0.0, 0.0)) is None     # flat
    assert eh.horizon_of((-1.0, 0.5)) is None    # rising with length


def test_per_config_notes_the_degenerate_cases():
    rows = eh.per_config(
        [rec("tiny", resolved=True), rec("small", resolved=True),
         rec("mid", resolved=True)],
        TASKS)
    assert rows[0]["note"] == "resolved at every length seen"
    assert rows[0]["horizon_minutes"] is None

    rows = eh.per_config(
        [rec("tiny", resolved=False), rec("big", resolved=False),
         rec("huge", resolved=False)],
        TASKS)
    assert rows[0]["note"] == "unresolved at every length seen"

    rows = eh.per_config([rec("tiny", resolved=True), rec("big", resolved=False)],
                         TASKS)
    assert "too few fair trials" in rows[0]["note"]


def test_infra_and_unknown_trials_never_reach_the_fit():
    rows = eh.per_config(
        [rec("tiny", resolved=False, refused=2),                 # infra: refused
         rec("small", resolved=True), rec("big", resolved=False)],
        TASKS)
    assert rows[0]["fair_trials"] == 2


def test_tasks_without_human_minutes_contribute_no_point():
    tasks = {"tiny": {"human_minutes": 5}, "zero": {"human_minutes": 0},
             "none": {}}
    rows = eh.per_config(
        [rec("tiny", resolved=True), rec("zero", resolved=False),
         rec("none", resolved=False), rec("missing", resolved=False)],
        tasks)
    assert rows[0]["tasks"] == 1 and rows[0]["fair_trials"] == 1


def test_per_config_returns_a_ci_when_draws_produce_one():
    records = []
    for task, resolved in (("tiny", True), ("small", True), ("mid", True),
                           ("mid", False), ("big", False), ("huge", False)):
        records.append(rec(task, resolved=resolved))
    rows = eh.per_config(records, TASKS, draws=60, seed=3)
    assert rows[0]["horizon_minutes"] is not None
    assert rows[0]["horizon_minutes"] > 5        # past the always-resolved end


def test_report_text_and_empty_state(capsys):
    assert "no eval trials" in eh.report_text([])
    rows = [{"config": "devin:x", "tasks": 4, "fair_trials": 6,
             "horizon_minutes": 42.0, "ci95": [18.0, 90.0], "note": ""},
            {"config": "aider:y", "tasks": 2, "fair_trials": 2,
             "horizon_minutes": None, "ci95": None,
             "note": "too few fair trials (2 < 3)"}]
    text = eh.report_text(rows)
    assert "42 [18-90]" in text and "too few" in text and "METR" in text


def test_main_on_an_empty_ledger(tmp_path, capsys):
    f = tmp_path / "evals.jsonl"
    f.write_text("", encoding="utf-8")
    args = SimpleNamespace(file=str(f), json=False, draws=None)
    assert eh.main(args) == 0
    assert "no eval trials" in capsys.readouterr().out
