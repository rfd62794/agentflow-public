"""`eval template suggest` reporting, pinned against literal ledger rows.

Every call passes an explicit now, sections and tools, so no live template
or server is read. The window comes from template_candidates.WINDOW_DAYS.
"""

from datetime import datetime, timedelta

from agentflow_loop import template_candidates as tc
from agentflow_loop import template_suggest as tsg

NOW = datetime(2026, 12, 1)
IN = (NOW - timedelta(days=tc.WINDOW_DAYS - 1)).isoformat()
EDGE = (NOW - timedelta(days=tc.WINDOW_DAYS)).isoformat()
OUT = (NOW - timedelta(days=400)).isoformat()
SECTIONS = ["Scope", "Queue", "Next phase"]


def test_sections_numbering_and_parens():
    text = ("## 2. Scope\n## 5. Next phase (self-progression)\n"
            "## 10. Tenth\n## 7.Tight\n## 4. Rules (v2) and more\n"
            "### 3. Not a section\n# Title\n")
    assert tsg._sections(text) == ["Scope", "Next phase", "Tenth", "Tight",
                                   "Rules (v2) and more"]


def test_sections_drop_duplicates_empties_and_queue_block():
    text = ("## 1. Intro\n"
            "<!-- queue:start -->\n## Queue\n- x\n<!-- queue:end -->\n"
            "## Intro\n## (draft)\n## 2. Scope\n")
    assert tsg._sections(text) == ["Intro", "Scope"]


def test_row_dt_key_order_and_fallthrough():
    assert tsg._row_dt({"at": "2026-11-05T09:00", "ts": "2026-11-01T00:00"}) \
        == datetime(2026, 11, 5, 9, 0)
    assert tsg._row_dt({"at": "", "ts": "2026-11-02T03:04:05"}) \
        == datetime(2026, 11, 2, 3, 4, 5)
    assert tsg._row_dt({"at": "garbage", "started": "2026-11-03"}) \
        == datetime(2026, 11, 3)
    assert tsg._row_dt({"ended": "2026-11-04T06:00", "started": "2026-11-03T01:00"}) \
        == datetime(2026, 11, 3, 1, 0)
    assert tsg._row_dt({"date": "2026-11-07"}) == datetime(2026, 11, 7)
    assert tsg._row_dt({"at": "  2026-11-06T12:00  "}) == datetime(2026, 11, 6, 12, 0)


def test_row_dt_strips_tz_and_rejects_invalid():
    dt = tsg._row_dt({"at": "2026-11-02T10:00:00+05:00"})
    assert dt == datetime(2026, 11, 2, 10, 0) and dt.tzinfo is None
    assert tsg._row_dt({"at": "2026-11-02T10:00:00Z"}) == datetime(2026, 11, 2, 10, 0)
    assert tsg._row_dt({}) is None
    assert tsg._row_dt({"at": None, "ts": None}) is None
    assert tsg._row_dt({"at": "garbage"}) is None


def test_row_text_joins_string_values_only():
    assert tsg._row_text({"a": "x", "n": 3, "b": "y", "c": None, "d": True}) == "x y"
    assert tsg._row_text({}) == ""


def test_suggest_two_strike_rule():
    deaths = [
        {"directive": "A", "at": IN, "note": "Scope"},
        {"directive": "A", "at": IN, "note": "Scope"},
        {"directive": "B", "at": IN, "note": "Queue"},
        {"file": "C.md", "at": IN, "note": "Queue"},
        {"file": "C.md", "at": IN, "note": "Queue"},
        {"directive": "D", "at": OUT, "note": "Next phase"},
        {"directive": "D", "at": OUT, "note": "Next phase"},
        {"directive": "E", "at": IN, "note": "Next phase"},
        {"directive": "E", "at": OUT, "note": "Next phase"},
    ]
    assert tsg.suggest(deaths, [], [], sections=SECTIONS, now=NOW) == [
        {"section": "Queue", "count": 2, "deaths": 2, "judge": 0, "human": 0},
        {"section": "Scope", "count": 2, "deaths": 2, "judge": 0, "human": 0},
    ]


def test_suggest_judge_counts_only_crept_in_window():
    judge = [
        {"scope": "crept", "at": IN, "why": "Scope creep"},
        {"scope": "ok", "at": IN, "why": "Scope fine"},
        {"scope": "crept", "at": OUT, "why": "Queue"},
        {"at": IN, "why": "Queue"},
    ]
    assert tsg.suggest([], judge, [], sections=SECTIONS, now=NOW) == [
        {"section": "Scope", "count": 1, "deaths": 0, "judge": 1, "human": 0},
    ]


def test_suggest_human_any_in_window_row_including_edge_and_undated():
    human = [
        {"at": IN, "comment": "Next phase wrong"},
        {"comment": "Next phase undated"},
        {"at": OUT, "comment": "Queue"},
        {"at": EDGE, "comment": "Queue"},
    ]
    assert tsg.suggest([], [], human, sections=SECTIONS, now=NOW) == [
        {"section": "Next phase", "count": 2, "deaths": 0, "judge": 0, "human": 2},
        {"section": "Queue", "count": 1, "deaths": 0, "judge": 0, "human": 1},
    ]


def test_suggest_matches_whole_words_case_insensitively():
    human = [
        {"at": IN, "c": "the SCOPE is wide"},
        {"at": IN, "c": "Scopes differ"},
        {"at": IN, "c": "next phase"},
        {"at": IN, "c": "Queue Scope", "d": "Scope"},
    ]
    assert tsg.suggest([], [], human, sections=SECTIONS, now=NOW) == [
        {"section": "Scope", "count": 2, "deaths": 0, "judge": 0, "human": 2},
        {"section": "Next phase", "count": 1, "deaths": 0, "judge": 0, "human": 1},
        {"section": "Queue", "count": 1, "deaths": 0, "judge": 0, "human": 1},
    ]


def test_suggest_k_cap_and_name_ties():
    human = [{"at": IN, "c": "Mid"}, {"at": IN, "c": "Mid"},
             {"at": IN, "c": "Zeta"}, {"at": IN, "c": "Alpha"},
             {"at": IN, "c": "Low"}]
    sections = ["Zeta", "Alpha", "Mid", "Low"]
    names = [d["section"] for d in tsg.suggest([], [], human, sections=sections, now=NOW)]
    assert names == ["Mid", "Alpha", "Low"]
    assert [d["section"] for d in tsg.suggest([], [], human, sections=sections,
                                              now=NOW, k=1)] == ["Mid"]
    assert len(tsg.suggest([], [], human, sections=sections, now=NOW, k=10)) == 4


def test_suggest_empty_and_unmatched_sections():
    human = [{"at": IN, "c": "Scope"}]
    assert tsg.suggest([], [], human, sections=[], now=NOW) == []
    assert tsg.suggest([], [], human, sections=["Ghost"], now=NOW) == []


def test_suggest_is_reexported_from_template_candidates():
    assert tc.suggest is tsg.suggest and tc.suggest_tools is tsg.suggest_tools


TOOL_ROWS = [
    {"tool": "devin_run", "at": IN},
    {"tool": "devin_run", "ts": IN},
    {"tool": " devin_run ", "at": IN},
    {"tool": None, "at": IN},
    {"tool": "   ", "at": IN},
    "junk", None, 7,
    {"tool": "old_tool", "at": OUT},
    {"tool": "queue_add", "at": "not-a-date"},
    {"tool": "alpha_tool", "at": IN},
]


def test_suggest_tools_skips_bad_rows_and_applies_window():
    assert tsg.suggest_tools(TOOL_ROWS, tools={}, now=NOW) == [
        {"tool": "devin_run", "count": 3, "doc": ""},
        {"tool": "alpha_tool", "count": 1, "doc": ""},
        {"tool": "queue_add", "count": 1, "doc": ""},
    ]


def test_suggest_tools_fills_and_strips_docs():
    tools = {"devin_run": "  Run a devin session.  ", "queue_add": "Add a directive."}
    assert tsg.suggest_tools(TOOL_ROWS, tools=tools, now=NOW) == [
        {"tool": "devin_run", "count": 3, "doc": "Run a devin session."},
        {"tool": "alpha_tool", "count": 1, "doc": ""},
        {"tool": "queue_add", "count": 1, "doc": "Add a directive."},
    ]
    assert tsg.suggest_tools([{"tool": "x", "at": IN}], now=NOW) == [
        {"tool": "x", "count": 1, "doc": ""},
    ]
