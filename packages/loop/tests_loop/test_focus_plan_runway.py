"""focus --plan's runway line (Focus_Command_Directive §3d): pending steps
price at S 0.25h / M 0.75h / L 2h over a 6-hour Devin-day, rounded to the half
day and labelled estimate; propel_outcomes.jsonl medians per kind replace the
size table when the repo has outcome data."""

import json

from agentflow_loop.focus_plan import runway


def _steps():
    return [
        {"id": "M1.1", "size": "S", "kind": "docs", "status": "pending", "directive": ""},
        {"id": "M1.2", "size": "S", "kind": "docs", "status": "pending", "directive": ""},
        {"id": "M1.3", "size": "S", "kind": "docs", "status": "pending", "directive": ""},
        {"id": "M1.4", "size": "S", "kind": "docs", "status": "pending", "directive": ""},
        {"id": "M1.5", "size": "M", "kind": "feature", "status": "pending",
         "directive": "DemoRepo_Wire_Directive.md"},
        {"id": "M1.6", "size": "M", "kind": "feature", "status": "pending", "directive": ""},
        {"id": "M1.7", "size": "L", "kind": "docs", "status": "done", "directive": ""},
    ]


def test_runway_counts_and_estimates(tmp_path):
    merged = [{"id": "M1", "title": "m", "status": "active", "steps": _steps()}]
    line = runway.report(1, merged, None, None, "DemoRepo")
    # pending: 4S + 2M = 1.0 + 1.5 = 2.5h / 6h -> ~0.5 day; 5 undirected.
    assert "1 Draft directive(s)" in line
    assert "5 undirected step(s)" in line
    assert "~0.5 Devin-day(s)" in line
    assert "estimate" in line and "propel" not in line
    # The same step objects work on Step dataclasses via _row's object branch.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    rows = [
        {"v": 1, "ts": "2026-10-10T12:00:00", "repo": "DemoRepo", "step": "M1.1",
         "kind": "docs", "size": "S", "result": "merged", "minutes": 120},
        {"v": 1, "ts": "2026-10-10T13:00:00", "repo": "DemoRepo", "step": "M1.2",
         "kind": "docs", "size": "S", "result": "merged", "minutes": 300},
        {"v": 1, "ts": "2026-10-10T14:00:00", "repo": "DemoRepo", "step": "M1.3",
         "kind": "docs", "size": "S", "result": "blocked", "minutes": 999},
        {"v": 1, "ts": "2026-10-10T15:00:00", "repo": "OtherRepo", "step": "M1.1",
         "kind": "docs", "size": "S", "result": "merged", "minutes": 1},
    ]
    (state_dir / "propel_outcomes.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    medians = runway.kind_minutes(state_dir, "DemoRepo")
    assert medians == {"docs": 210.0}          # merged rows only, this repo only
    line = runway.report(0, merged, None, state_dir, "DemoRepo")
    # docs steps price at 210min = 3.5h each; features keep the M default.
    # total = 4*3.5 + 2*0.75 = 15.5h / 6 = 2.58 -> ~2.5 days.
    assert "propel --stats medians" in line
    assert "~2.5 Devin-day(s)" in line
