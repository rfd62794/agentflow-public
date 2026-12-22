"""Eval phase 1: attempts parsed from real-shaped queue logs, scored with Wilson intervals."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import scorecard as sc
from directive_queue_mcp import config as qconfig
from directive_queue_mcp import queue_block as qb

DISPATCH = ("2026-09-22 21:56 · dispatcher · Approved → In progress — dispatched devin on "
            "personal-laptop in C:\\wt; lane=cheap; model=swe-1.5; type=builder")


def test_one_attempt_to_review_then_done_is_accepted_with_its_time():
    [a] = sc.attempts("R", "A.md", [
        "2026-09-22 21:50 · devin-overseer (delegated) · Queued → Approved",
        DISPATCH,
        "2026-09-22 22:17 · devin-overseer · In progress → Review — tests 1323->1341",
        "2026-09-22 23:15 · devin-overseer (delegated) · Review → Done",
    ])
    assert (a.agent, a.install, a.model, a.agent_type) == ("devin", "personal-laptop",
                                                           "swe-1.5", "builder")
    assert (a.outcome, a.accepted, a.minutes) == ("review", True, 21.0)


def test_a_free_fallback_note_scores_as_the_free_model_and_fallback_lane():
    """service._dispatch's paid-default / free-fallback launch rebuilds the
    note's head; the first lane= / model= match must be the substitute, not
    the paused paid slug the note still mentions."""
    [a] = sc.attempts("R", "A.md", [
        "2026-09-22 21:56 · dispatcher · Approved → In progress — dispatched devin on "
        "personal-laptop in C:\\wt; lane=free-fallback; model=swe-2-lite; "
        "paid lane paused (was claude-paid-9); perm=auto",
    ])
    assert (a.model, a.lane) == ("swe-2-lite", "free-fallback")


def test_blocked_then_requeued_then_review_sent_back_are_three_verdicts():
    log = [
        DISPATCH,
        "2026-09-22 22:10 · devin-overseer · In progress → Blocked — resume cap reached (2/2)",
        "2026-09-22 22:30 · robert-claude · Blocked → Queued — retry",
        "2026-09-22 22:31 · dispatcher · Approved → In progress — dispatched claude on tower-b",
        "2026-09-22 23:00 · claude · In progress → Review — done",
        "2026-09-22 23:30 · robert-claude-laptop · Review → Blocked — conflicts in test_x.py",
        "2026-09-23 · robert-claude · Blocked → Queued",
        "2026-09-23 10:00 · dispatcher · Approved → In progress — dispatched claude on tower-b",
    ]
    first, second, third = sc.attempts("R", "A.md", log)
    assert (first.outcome, first.cause) == ("blocked", "resume_cap")
    assert (second.agent, second.outcome, second.accepted) == ("claude", "review", False)
    assert (third.outcome, third.model) == ("open", "default")


def test_causes_bucket_the_notes_the_harness_writes():
    assert sc.cause_of("rejected a tool call that requires confirmation") == "refused"
    assert sc.cause_of("run died at laptop pause 17:03 (pid 36436 dead)") == "process_died"
    assert sc.cause_of("reported; no check marker in the directive") == "unverified_report"
    assert sc.cause_of("something new") == sc.OTHER
    assert sc.cause_of("a tool call was rejected: uv run x; resume cap reached") == "refused"
    assert sc.cause_of("process gone while In progress; resume cap 2/2") == "process_died"
    assert sc.cause_of("resume cap reached (2/2)") == "resume_cap"


def test_wilson_is_bounded_and_honest_at_small_n():
    lo, hi = sc.wilson(20, 20)
    assert hi == 1.0 and 0.8 < lo < 0.85          # 20/20 is not "certainly 100%"
    lo, hi = sc.wilson(0, 2)
    assert lo == 0.0 and 0.6 < hi < 0.7
    assert sc.wilson(0, 0) is None


def test_score_groups_and_leaves_open_and_superseded_out_of_the_rates():
    runs = [sc.Attempt("R", f"{i}.md", "devin", "laptop", "m", "-", "2026-09-24 10:00",
                       outcome=o, cause=c, accepted=acc, minutes=mins)
            for i, (o, c, acc, mins) in enumerate([
                ("review", "", True, 10.0), ("review", "", False, 30.0),
                ("blocked", "refused", None, None), ("open", "", None, None),
                ("superseded", "", None, None)])]
    [row] = sc.score(runs, "agent")
    d = row.as_dict()
    assert (d["attempts"], d["finished"]) == (5, 3)
    assert d["review_rate"]["k"] == 2 and d["review_rate"]["n"] == 3
    assert d["accept_rate"]["k"] == 1 and d["accept_rate"]["n"] == 2
    assert d["median_minutes_to_review"] == 20 and d["causes"] == {"refused": 1}
    assert sc.score(runs, "agent", since="2026-09-25") == []
    text = sc.report_text([row], "agent")
    assert "2/3 67% [" in text and "refused 1" in text


def test_the_failure_bank_is_newest_first_and_filters_by_cause():
    runs = [sc.Attempt("R", "a.md", "devin", "-", "m", "-", "2026-09-23 10:00",
                       outcome="blocked", cause="refused", note="refused git cherry-pick"),
            sc.Attempt("R", "b.md", "devin", "-", "m", "-", "2026-09-24 10:00",
                       outcome="blocked", cause="resume_cap", note="resume cap"),
            sc.Attempt("R", "c.md", "devin", "-", "m", "-", "2026-09-24 11:00",
                       outcome="review")]
    assert [a.directive for a in sc.failures(runs)] == ["b.md", "a.md"]
    assert [a.directive for a in sc.failures(runs, cause="refused")] == ["a.md"]
    assert "refused git cherry-pick" in sc.failures_text(runs[:1])


def test_collect_reads_the_workspace_and_never_a_protected_repo(tmp_path, monkeypatch):
    for name in ("Open", "Secret"):
        d = tmp_path / name / "docs" / "directives"
        d.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
        st = qb.QueueState("Review", "devin", log=(
            DISPATCH, "2026-09-22 22:17 · devin · In progress → Review — ok"))
        (d / "X_Directive.md").write_text("# X\n\n" + qb.render(st) + "\n", encoding="utf-8")
    got = sc.collect(tmp_path, frozenset({"Secret"}))
    assert [(a.repo, a.outcome) for a in got] == [("Open", "review")]

    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", tmp_path)
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset({"Secret"}))
    out = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a))))
    args = SimpleNamespace(eval_cmd="report", by="install", since=None, json=False)
    assert sc.workspace() == tmp_path and sc.workspace("/x") == Path("/x")
    assert sc.main(None, args) == 0
    assert "personal-laptop" in "\n".join(out) and "Secret" not in "\n".join(out)


@pytest.mark.parametrize("by", sorted(sc.GROUPS))
def test_every_grouping_renders(by):
    runs = [sc.Attempt("R", "a.md", "devin", "i", "m", "t", "2026-09-24 10:00",
                       outcome="review", accepted=True, minutes=5.0)]
    assert sc.report_text(sc.score(runs, by), by).splitlines()[1].split()[0]
