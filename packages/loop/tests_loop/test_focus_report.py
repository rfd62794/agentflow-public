"""test_focus_report.py - the daily report's ## Focus section builder: the
off/none/gap exits, the family-only ledger filter, the last-append "latest",
and the 7d window's blocked/throughput lines including its unparseable-`at`
and mixed-naive/aware edges. Settings are SimpleNamespaces over a real
projects.yaml board, the same shape test_daily_report.focus_settings uses."""

import json
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import agentflow_loop
from agentflow_loop import focus_report, focus_state, propel

NOW = datetime(2026, 9, 26, 12, 0)


def settings(tmp_path, focus="Fam", local=()):
    """Install settings with a board whose focus project owns folder `FamRepo`
    while project Other owns `OtherRepo` and project Extra owns `ExtraRepo`;
    focus=None means nothing focused, local=() is board_focus_local."""
    board = tmp_path / "projects.yaml"
    board.write_text(
        (f"focus: {focus}\n" if focus else "")
        + "projects:\n"
        + "  - {name: Fam, tier: active, repo: me/FamRepo}\n"
        + "  - {name: Other, tier: active, repo: me/OtherRepo}\n"
        + "  - {name: Extra, tier: active, repo: me/ExtraRepo}\n",
        encoding="utf-8")
    return SimpleNamespace(state_dir=tmp_path, board_file=board,
                           board_focus_local=local)


def outcome(repo, step, result, at, **kw):
    """One propel_outcomes.jsonl row, the shape propel._outcome appends."""
    row = {"repo": repo, "step": step, "kind": "tests", "size": "S",
           "agent": "devin", "result": result, "minutes": 30, "at": at}
    row.update(kw)
    return row


def ledger(st, *rows):
    (st.state_dir / propel.OUTCOMES_FILE).write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def run(st, now=NOW):
    gaps = []
    return focus_report.section(st, now, gaps), gaps


# --- the named gaps: section() returns None and says what it could not measure -----


def test_no_install_settings_is_a_named_gap():
    lines, gaps = run(None)
    assert lines is None
    assert gaps == ["focus section: unavailable - no install settings "
                    "(state_dir/board_file needed)"]


def test_a_missing_focus_state_module_is_a_named_gap(tmp_path, monkeypatch):
    """The lazy import is the seam that lets a pre-merge install keep building the
    report: both the package attribute and the sys.modules entry must be absent
    for `from agentflow_loop import focus_state` to raise ImportError."""
    monkeypatch.delattr(agentflow_loop, "focus_state", raising=False)
    monkeypatch.setitem(sys.modules, "agentflow_loop.focus_state", None)
    lines, gaps = run(settings(tmp_path))
    assert lines is None
    assert gaps == ["focus section: unavailable, "
                    "Focus_Levels_Admission_Directive.md not yet merged "
                    "(agentflow_loop.focus_state missing)"]


def test_a_section_that_raises_is_a_named_gap_not_a_crash(tmp_path):
    """A corrupt ledger line fails json.loads inside _lines, which the broad except
    reports as the section failing - the daily report still builds its other
    sections."""
    st = settings(tmp_path)
    (st.state_dir / propel.OUTCOMES_FILE).write_text("not json {\n",
                                                    encoding="utf-8")
    lines, gaps = run(st)
    assert lines is None
    assert len(gaps) == 1
    assert gaps[0].startswith("focus section: agentflow_loop.focus_state failed (")


def test_unavailable_names_the_same_missing_module_as_the_gap():
    """render_markdown's in-place line for a None section mirrors the gap text."""
    [line] = focus_report.UNAVAILABLE
    assert "agentflow_loop.focus_state missing" in line


# --- off: an unfocused or unreadable board is a fact, not a gap ---------------------


def test_no_board_reads_as_off(tmp_path):
    st = SimpleNamespace(state_dir=tmp_path)          # no board_file at all
    lines, gaps = run(st)
    assert lines == ("focus: off - nothing is focused",)
    assert gaps == []


def test_an_unfocused_board_reads_as_off_even_with_a_ledger(tmp_path):
    st = settings(tmp_path, focus=None)
    ledger(st, outcome("FamRepo", "M1.1", "merged", "2026-09-25T10:00:00"))
    lines, _ = run(st)
    assert lines == ("focus: off - nothing is focused",)


# --- the focus line and the empty ledger -------------------------------------------


def test_the_focus_line_names_the_current_level(tmp_path):
    st = settings(tmp_path)
    assert run(st)[0][0] == "focus: Fam (level soft)"     # focused, no level record
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    assert run(st)[0][0] == "focus: Fam (level hyper)"


def test_a_focused_family_with_no_ledger_says_so_without_a_gap(tmp_path):
    lines, gaps = run(settings(tmp_path))                 # no propel_outcomes.jsonl
    assert lines == ("focus: Fam (level soft)",
                     "no roadmap step outcomes recorded for the family")
    assert gaps == []


def test_a_ledger_of_only_other_repos_records_nothing_for_the_family(tmp_path):
    st = settings(tmp_path)
    ledger(st, outcome("OtherRepo", "M9.1", "merged", "2026-09-25T10:00:00"))
    assert run(st)[0] == ("focus: Fam (level soft)",
                          "no roadmap step outcomes recorded for the family")


# --- the family filter and the latest/blocked/throughput lines ---------------------


def test_only_the_focused_familys_rows_reach_a_line(tmp_path):
    st = settings(tmp_path)
    ledger(st,
           outcome("FamRepo", "M1.1", "merged", "2026-09-25T10:00:00"),
           outcome("OtherRepo", "M9.1", "merged", "2026-09-25T11:00:00"),
           outcome("FamRepo", "M1.2", "blocked", "2026-09-24T10:00:00"),
           outcome("OtherRepo", "M9.2", "circuit-broken", "2026-09-25T12:00:00"))
    assert run(st)[0] == (
        "focus: Fam (level soft)",
        "FamRepo: latest step M1.2 blocked (2026-09-24)",
        "blocked: FamRepo step M1.2 blocked (2026-09-24)",
        "throughput (7d): 2 step outcome(s), 1 merged")


def test_board_focus_local_widens_the_family(tmp_path):
    st = settings(tmp_path, local=("Extra",))
    ledger(st,
           outcome("ExtraRepo", "X1.1", "merged", "2026-09-25T11:00:00"),
           outcome("OtherRepo", "M9.1", "merged", "2026-09-25T12:00:00"))
    assert run(st)[0] == (
        "focus: Fam (level soft)",
        "ExtraRepo: latest step X1.1 merged (2026-09-25)",
        "throughput (7d): 1 step outcome(s), 1 merged")


def test_the_repo_match_is_case_insensitive(tmp_path):
    st = settings(tmp_path)
    ledger(st, outcome("famrepo", "M1.1", "merged", "2026-09-25T10:00:00"))
    lines, _ = run(st)
    # the match lowercases; the line keeps the ledger's own casing
    assert "famrepo: latest step M1.1 merged (2026-09-25)" in lines
    assert lines[-1] == "throughput (7d): 1 step outcome(s), 1 merged"


def test_latest_lines_sort_by_repo_not_append_order(tmp_path):
    st = settings(tmp_path, local=("Extra",))
    ledger(st,
           outcome("FamRepo", "M1.1", "merged", "2026-09-25T10:00:00"),
           outcome("ExtraRepo", "X1.1", "merged", "2026-09-25T11:00:00"))
    lines, _ = run(st)
    assert lines[1] == "ExtraRepo: latest step X1.1 merged (2026-09-25)"
    assert lines[2] == "FamRepo: latest step M1.1 merged (2026-09-25)"


# --- the 7d window -------------------------------------------------------------------


def test_blocked_lines_name_only_the_windows_failures(tmp_path):
    """A blocked row older than the window earns no blocked line and no throughput
    count; the last-append row still wins "latest" however it ended."""
    st = settings(tmp_path)
    ledger(st,
           outcome("FamRepo", "M1.0", "blocked", "2026-09-10T10:00:00"),
           outcome("FamRepo", "M1.1", "circuit-broken", "2026-09-25T10:00:00"),
           outcome("FamRepo", "M1.2", "merged", "2026-09-26T10:00:00"))
    lines, _ = run(st)
    assert lines == (
        "focus: Fam (level soft)",
        "FamRepo: latest step M1.2 merged (2026-09-26)",
        "blocked: FamRepo step M1.1 circuit-broken (2026-09-25)",
        "throughput (7d): 2 step outcome(s), 1 merged")


def test_the_seven_day_window_is_inclusive_at_its_edge(tmp_path):
    st = settings(tmp_path)
    ledger(st,
           outcome("FamRepo", "M1.0", "merged",
                   (NOW - timedelta(days=7, seconds=1)).isoformat()),
           outcome("FamRepo", "M1.1", "merged",
                   (NOW - timedelta(days=7)).isoformat()))
    lines, _ = run(st)
    assert lines[-1] == "throughput (7d): 1 step outcome(s), 1 merged"


def test_an_unparseable_at_stays_out_of_the_week_but_still_wins_latest(tmp_path):
    st = settings(tmp_path)
    ledger(st,
           outcome("FamRepo", "M1.1", "merged", "2026-09-25T10:00:00"),
           outcome("FamRepo", "M1.2", "blocked", "not a timestamp"))
    lines, _ = run(st)
    assert lines == (
        "focus: Fam (level soft)",
        # the latest line shows the raw `at` prefix, unparseable or not
        "FamRepo: latest step M1.2 blocked (not a time)",
        "throughput (7d): 1 step outcome(s), 1 merged")


def test_an_aware_at_compares_against_a_naive_now(tmp_path):
    """A tz-aware `at` and a naive `now` would raise TypeError in a bare >=;
    _in_window drops both sides to naive local rather than losing the row."""
    st = settings(tmp_path)
    ledger(st, outcome("FamRepo", "M1.1", "merged", "2026-09-25T10:00:00+00:00"))
    lines, _ = run(st)
    assert lines[-1] == "throughput (7d): 1 step outcome(s), 1 merged"
