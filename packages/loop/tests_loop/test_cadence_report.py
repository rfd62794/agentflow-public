"""test_cadence_report.py - the cadence shell over injected seams: the five
numbers assemble, the ledger only ever sees tmp paths and replaces the same
day's line, the render is one line, and verdict covers all four statuses."""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import cadence_report as cr

DAY = date(2026, 10, 11)
NOW = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)
BASELINE = {"window": "2026-10-10T18:04/2026-10-11T05:54 EDT", "burn_points": 31,
            "burn_hours": 11.8, "weekly_pct_start": 25, "weekly_pct_end": 56,
            "devin_reached_review": [433, 693], "devin_accepted": [339, 404],
            "failures_24h": 14, "claude_hand_actions": 60}
FIXTURES = Path(__file__).parent / "fixtures"


def _usage():
    # -04:00 stamps; NOW is UTC so the local day is UTC: the 10-10 entry is out,
    # the two 10-11 entries give a 56 -> 60 = 4-point sonnet day.
    return [
        {"ts": "2026-10-10T18:00:00-04:00", "model": "claude-fable-5-1",
         "seven_day": {"pct": 25, "resets_at": 1}},
        {"ts": "2026-10-11T05:00:00-04:00", "model": "claude-sonnet-5-5",
         "seven_day": {"pct": 56, "resets_at": 1}},
        {"ts": "2026-10-11T11:00:00-04:00", "model": "claude-sonnet-5-5",
         "seven_day": {"pct": 60, "resets_at": 1}},
    ]


def _rec(ts, actor="devin-overseer", frm="In progress", to="Review",
         note="", repo="AgentFlow", directive="A.md"):
    return {"repo": repo, "directive": directive,
            "when": datetime.strptime(ts, "%Y-%m-%d %H:%M"),
            "actor": actor, "frm": frm, "to": to, "note": note}


def _rows():
    return [
        _rec("2026-10-11 01:00", to="Review", directive="A.md"),
        _rec("2026-10-11 06:00", actor="robert", frm="Review", to="Done",
             directive="A.md"),                                 # close: 5h
        _rec("2026-10-11 02:00", to="Blocked", note="process gone",
             directive="B.md"),                                 # plumbing
        _rec("2026-10-11 03:00", to="Blocked", note="verify failed",
             directive="C.md"),                                 # tests_failed
        _rec("2026-10-11 03:30", to="killed", note="budget cap hit",
             directive="D.md"),                                 # plumbing
        _rec("2026-10-11 04:00", actor="robert-claude-laptop",
             frm="Queued", to="Approved"),                      # hand action
        _rec("2026-10-11 05:00", actor="robert-claude-tower",
             frm="Blocked", to="Queued"),                       # hand action
        _rec("2026-10-11 05:30", actor="devin-overseer",
             frm="Queued", to="Approved"),                      # not a Claude
        _rec("2026-10-10 04:00", actor="robert-claude-laptop",
             frm="Queued", to="Approved"),                      # another day
    ]


def _eval():
    return json.loads((FIXTURES / "cadence-eval-report.json")
                      .read_text(encoding="utf-8"))


def _seams(tmp_path, **over):
    seams = SimpleNamespace(read_plan_usage=_usage,
                            eval_report_json=lambda since: _eval(),
                            queue_rows=_rows, now=lambda: NOW,
                            state_dir=tmp_path)
    for k, v in over.items():
        setattr(seams, k, v)
    return seams


# --- line_for / render -------------------------------------------------------

def test_line_for_assembles_the_five_numbers(tmp_path):
    line = cr.line_for(DAY, _seams(tmp_path))
    assert line["day"] == "2026-10-11"
    assert line["burn_points"] == 4
    assert line["burn_by_model"] == {"claude-sonnet-5-5": 4}
    assert line["rows_review"] == 1
    assert line["accepted_rate"] == round(7 / 9, 3)   # pooled devin* k/n: 7/9
    assert line["review_age_h"] == 5.0
    assert line["blocks"] == 2                        # process_died + budget
    assert line["claude_hand_actions"] == 2


def test_line_for_empty_inputs(tmp_path):
    seams = _seams(tmp_path, read_plan_usage=lambda: [],
                   eval_report_json=lambda since: [], queue_rows=lambda: [])
    line = cr.line_for(DAY, seams)
    assert line["burn_points"] == 0 and line["burn_by_model"] == {}
    assert line["accepted_rate"] is None and line["review_age_h"] is None
    assert line["rows_review"] == 0 and line["blocks"] == 0
    assert line["claude_hand_actions"] == 0


def test_render_one_line_with_baseline_beside(tmp_path):
    line = {"day": "2026-10-11", "burn_points": 4,
            "burn_by_model": {"claude-sonnet-5-5": 4}, "rows_review": 1,
            "accepted_rate": 0.778, "review_age_h": 5.0, "blocks": 2,
            "claude_hand_actions": 2}
    out = cr.render(line, BASELINE)
    assert "\n" not in out
    for piece in ("2026-10-11", "burn 4pts", "claude-sonnet-5-5 4",
                  "review 1", "accept 78%", "age 5h", "blocks 2", "hand 2",
                  "31pts", "84%"):
        assert piece in out
    # Unmeasured numbers render as a dash, never a crash.
    thin = {**line, "accepted_rate": None, "review_age_h": None,
            "burn_by_model": {}}
    out2 = cr.render(thin, {})
    assert "accept -" in out2 and "age -" in out2


# --- append / load_lines -----------------------------------------------------

def test_append_replaces_same_day_never_duplicates(tmp_path):
    path = tmp_path / "cadence.jsonl"
    l1 = {"day": "2026-10-10", "burn_points": 5}
    l1b = {"day": "2026-10-10", "burn_points": 9}      # a same-day re-run
    l2 = {"day": "2026-10-11", "burn_points": 3}
    cr.append(l1, path)
    cr.append(l2, path)
    cr.append(l1b, path)
    rows = cr.load_lines(path)
    assert [r["day"] for r in rows] == ["2026-10-10", "2026-10-11"]
    assert rows[0]["burn_points"] == 9


def test_load_lines_skips_garbage_and_missing_files(tmp_path):
    path = tmp_path / "cadence.jsonl"
    path.write_text('{"day": "2026-10-10"}\nnot json\n[1, 2]\n'
                    '{"day": "2026-10-11"}\n', encoding="utf-8")
    assert [r["day"] for r in cr.load_lines(path)] == \
        ["2026-10-10", "2026-10-11"]
    assert cr.load_lines(tmp_path / "missing.jsonl") == []


# --- verdict -----------------------------------------------------------------

def _line(day, **over):
    line = {"day": day, "burn_points": 2.0, "accepted_rate": 0.84,
            "review_age_h": 2.0, "blocks": 0, "claude_hand_actions": 5}
    line.update(over)
    return line


def _week(**over):
    return [_line(f"2026-10-{d:02d}", **over) for d in range(4, 11)]


def test_verdict_insufficient_under_seven_days():
    v = cr.verdict([_line("2026-10-10"), _line("2026-10-11")], BASELINE)
    assert v.status == "insufficient" and v.reasons


def test_verdict_pass_after_seven_clean_days():
    assert cr.verdict(_week(), BASELINE).status == "pass"


def test_verdict_fail_cost_streak_fires_before_seven_days():
    lines = [_line(f"2026-10-{d:02d}", burn_points=9.0) for d in (8, 9, 10)]
    v = cr.verdict(lines, BASELINE)
    assert v.status == "fail-cost" and v.reasons


def test_verdict_fail_cost_average_over_four():
    v = cr.verdict(_week(burn_points=6.0), BASELINE)
    assert v.status == "fail-cost"


def test_verdict_fail_work_acceptance_ten_points_below():
    v = cr.verdict(_week(accepted_rate=0.70), BASELINE)
    assert v.status == "fail-work"


def test_verdict_fail_work_review_age_growing_five_days():
    lines = [_line(f"2026-10-{d:02d}", review_age_h=float(i))
             for i, d in enumerate(range(4, 11))]
    assert cr.verdict(lines, BASELINE).status == "fail-work"


def test_verdict_fail_work_too_many_hand_actions():
    v = cr.verdict(_week(claude_hand_actions=20), BASELINE)
    assert v.status == "fail-work"
