"""The Smart Context Manager (Context_Budget_Directive 1b/3.6b): tagged items,
per-step needs, tiered assembly under a budget, and the interactive half - the
one-line nudge and the over-hard listing that read the context-latest.json sidecar.
"""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import context
from agentflow_loop.config import Context


def _settings(tmp_path, **ctx_kw):
    return SimpleNamespace(state_dir=tmp_path, context=Context(**ctx_kw))


def _sidecar(tmp_path, slug, ctx_tokens, session="s1", model="claude-sonnet-4"):
    (tmp_path / context.LATEST_FILE).write_text(json.dumps(
        {slug: {"session": session, "context": ctx_tokens, "model": model,
                "ts": "2026-09-21T13:00:00"}}), encoding="utf-8")


# ---- the nudge ------------------------------------------------------------------

def test_nudge_is_absent_below_the_soft_line(tmp_path):
    _sidecar(tmp_path, "proj", 119000)
    assert context.nudge(_settings(tmp_path), "proj") is None


def test_nudge_is_one_line_past_soft(tmp_path):
    _sidecar(tmp_path, "proj", 150000)
    line = context.nudge(_settings(tmp_path), "proj")
    assert line is not None and "\n" not in line
    assert line.startswith("context 150k (window unknown; fixed line):")
    assert "handoff --resume-brief" in line


def test_nudge_names_the_hard_line_past_it(tmp_path):
    _sidecar(tmp_path, "proj", 200000)
    line = context.nudge(_settings(tmp_path), "proj")
    assert line == ("context 200k is over the hard line (180k) "
                    "(window unknown; fixed line): `/compact` or "
                    "`agentflow handoff --resume-brief` writes the resume brief")


def test_nudge_off_silences_the_line_and_a_missing_sidecar_says_nothing(tmp_path):
    _sidecar(tmp_path, "proj", 500000)
    assert context.nudge(_settings(tmp_path, nudge=False), "proj") is None
    assert context.nudge(_settings(tmp_path), "absent-slug") is None
    assert context.nudge(_settings(tmp_path / "empty"), "proj") is None
    (tmp_path / context.LATEST_FILE).write_text("{nope", encoding="utf-8")
    assert context.nudge(_settings(tmp_path), "proj") is None


def test_nudge_uses_the_configured_soft_line(tmp_path):
    _sidecar(tmp_path, "proj", 90000)
    assert context.nudge(_settings(tmp_path, session_soft=80000,
                                   session_hard=100000), "proj") is not None
    assert context.nudge(_settings(tmp_path), "proj") is None


# ---- over_hard --------------------------------------------------------------------

def test_over_hard_lists_only_sessions_past_the_line(tmp_path):
    (tmp_path / context.LATEST_FILE).write_text(json.dumps({
        "big": {"session": "s1", "context": 190000},
        "small": {"session": "s2", "context": 50000},
        "bad": {"session": "s3", "context": "junk"}}), encoding="utf-8")
    out = context.over_hard(_settings(tmp_path))
    assert out == [{"slug": "big", "session": "s1", "context": 190000}]


# ---- the needs table ----------------------------------------------------------------

def test_needs_table_reads_the_repo_template():
    table = context.needs_table()
    assert table["build"] == ("directive", "floor", "trajectory", "cold:note")
    assert table["beat"] == ("mail", "queue", "decision")
    assert table["review"] == ("directive", "test_output", "decision", "cold:mail")
    assert table["verify"] == ("floor", "test_output", "cold:trajectory")


def test_needs_table_falls_back_on_a_missing_or_bad_file(tmp_path):
    assert context.needs_table(tmp_path / "nope.toml")["build"] == \
        ("directive", "floor", "trajectory")
    bad = tmp_path / "bad.toml"
    bad.write_text("{ not toml", encoding="utf-8")
    assert context.needs_table(bad)["verify"] == ("floor", "test_output")


def test_needs_table_drops_unknown_tags_and_unknown_kinds(tmp_path):
    p = tmp_path / "needs.toml"
    p.write_text('[custom]\nneeds = ["mail", "smuggled"]\ncold = ["note", "x"]\n',
                 encoding="utf-8")
    table = context.needs_table(p)
    assert table["custom"] == ("mail", "cold:note")
    assert context.needs("never-heard-of-it", table) == ()


# ---- assemble ------------------------------------------------------------------------

def _i(tag, text, **kw):
    return context.Item(tag=tag, text=text, **kw)


def test_assemble_stops_at_the_budget_and_drops_untagged_items():
    items = [
        _i("directive", "D" * 40, weight=2),          # hot, 40 chars + 1
        _i("floor", "F" * 40, weight=1),              # hot
        _i("trajectory", "T" * 40, ts=5),             # warm
        _i("mail", "M" * 40),                         # not in build's needs: dropped
        _i("note", "N" * 40),                         # cold, named by [build] cold
    ]
    # budget 30 tokens = 120 chars: directive (41) + floor (41) fit; the warm
    # trajectory row (41) does not, so the cold note never gets reached either.
    out = context.assemble(items, "build", 30)
    assert out == "D" * 40 + "\n" + "F" * 40
    assert "M" not in out and "T" not in out and "N" not in out
    # a bigger budget pulls the warm entry in, then the cold fetch last
    out2 = context.assemble(items, "build", 45)
    assert out2 == "D" * 40 + "\n" + "F" * 40 + "\n" + "T" * 40 + "\n" + "N" * 40


def test_assemble_orders_hot_by_weight_then_warm_newest_first():
    items = [
        _i("floor", "lo", weight=1),
        _i("directive", "hi", weight=9),
        _i("trajectory", "old", ts=1),
        _i("trajectory", "new", ts=2),
    ]
    assert context.assemble(items, "build", 100) == "hi\nlo\nnew\nold"


def test_assemble_an_oversized_item_never_starves_the_rest():
    items = [_i("directive", "D" * 400), _i("floor", "fits")]
    assert context.assemble(items, "build", 30) == "fits"


def test_assemble_a_step_needs_nothing_says_nothing():
    assert context.assemble([_i("mail", "m")], "unknown-kind", 100) == ""


def test_assemble_smart_size_overrides_the_budget():
    items = [_i("directive", "D" * 40), _i("floor", "F" * 40)]
    # configured 30 tokens fits both; the ledger says (model, build) gets 11
    smart = {("claude-sonnet-4", "build"): 11}
    assert context.assemble(items, "build", 30, model="claude-sonnet-4",
                            smart=smart) == "D" * 40
    # a (model, kind) the ledger never measured keeps the configured budget
    assert context.assemble(items, "build", 30, model="other",
                            smart=smart) == "D" * 40 + "\n" + "F" * 40


# ---- subagent_turns ---------------------------------------------------------------------

def test_subagent_turns_is_budget_over_5k_with_a_floor_of_8(tmp_path):
    assert context.subagent_turns(_settings(tmp_path)) == 12            # 60000 // 5000
    assert context.subagent_turns(_settings(tmp_path, subagent_max=6000)) == 8
    assert context.subagent_turns(_settings(tmp_path, subagent_max=100000)) == 20
    # a settings object with no [context] at all gets the default 60000 -> 12
    assert context.subagent_turns(SimpleNamespace(state_dir=tmp_path)) == 12


def test_subagent_turns_smart_size_tightens_never_loosens(tmp_path):
    """[context] smart_size: the ledger's measured ceiling for (model, step)
    tightens the configured cap; a higher or unknown one leaves it alone, and
    the tightening reports itself before it acts."""
    st = _settings(tmp_path, subagent_max=60000, smart_size=True)
    smart = {("claude-sonnet-4", "review"): 45000}
    report = []
    # the launcher says "sonnet"; the transcript said "claude-sonnet-4" - the
    # loose (model, step) match finds it
    assert context.subagent_turns(st, model="sonnet", step="review",
                                  smart=smart, report=report) == 9     # 45000 // 5000
    assert len(report) == 1 and "45000" in report[0] and "--max-turns 9" in report[0]
    # a ceiling above the configured cap never loosens it
    assert context.subagent_turns(st, model="sonnet", step="review",
                                  smart={("claude-sonnet-4", "review"): 90000}) == 12
    # a (model, step) the ledger never measured keeps the configured number
    assert context.subagent_turns(st, model="sonnet", step="audit", smart=smart) == 12
    # smart_size off: the same ceilings change nothing and report nothing
    report.clear()
    assert context.subagent_turns(_settings(tmp_path, subagent_max=60000),
                                  model="sonnet", step="review",
                                  smart=smart, report=report) == 12
    assert report == []


def test_nudge_prefers_the_hooks_own_session_and_falls_back_to_the_project(tmp_path):
    (tmp_path / context.LATEST_FILE).write_text(json.dumps({
        "proj": {"session": "newest", "context": 150000},
        "session:mine": {"session": "mine", "context": 1000}}), encoding="utf-8")
    assert context.nudge(_settings(tmp_path), "proj", "mine") is None
    assert context.nudge(_settings(tmp_path), "proj", "nope").startswith("context 150k")
    assert context.nudge(_settings(tmp_path), "proj").startswith("context 150k")


def test_over_hard_skips_per_session_sidecar_entries(tmp_path):
    (tmp_path / context.LATEST_FILE).write_text(json.dumps({
        "proj": {"session": "s", "context": 200000},
        "session:s": {"session": "s", "context": 200000}}), encoding="utf-8")
    assert [r["slug"] for r in context.over_hard(_settings(tmp_path))] == ["proj"]


# ---- the real-window percentage (Context_Hook_Real_Window_Directive) -----------


def _sidecar_win(tmp_path, slug, tokens, *, window=None, used_pct=None,
                 win_ts="fresh", model="claude-sonnet-5-5"):
    from datetime import datetime, timedelta
    rec = {"session": "s1", "context": tokens, "model": model,
           "ts": "2026-10-04T12:00:00"}
    if window is not None:
        rec["window"] = window
        rec["win_ts"] = (datetime.now().astimezone().isoformat(timespec="seconds")
                         if win_ts == "fresh" else
                         (datetime.now().astimezone() - timedelta(days=2))
                         .isoformat(timespec="seconds"))
    if used_pct is not None:
        rec["used_pct"] = used_pct
    (tmp_path / context.LATEST_FILE).write_text(json.dumps({slug: rec}),
                                                encoding="utf-8")


def test_242k_on_1m_window_is_quiet(tmp_path):
    _sidecar_win(tmp_path, "proj", 242000, window=1000000)
    assert context.nudge(_settings(tmp_path), "proj") is None   # 24%, no band


def test_warns_at_pct_with_percent_and_window_in_message(tmp_path):
    _sidecar_win(tmp_path, "proj", 850000, window=1000000)
    line = context.nudge(_settings(tmp_path), "proj")
    assert "850k of 1.0M (85%)" in line and "past 80%" in line
    assert "handoff --resume-brief" in line


def test_pct_thresholds_configurable(tmp_path):
    _sidecar_win(tmp_path, "proj", 242000, window=1000000)      # 24.2%
    soft = context.nudge(_settings(tmp_path, warn_pct=90, soft_pct=20), "proj")
    assert soft is not None and "(24%)" in soft and "past" not in soft
    hard = context.nudge(_settings(tmp_path, warn_pct=20, soft_pct=10), "proj")
    assert "is past 20% of the window" in hard


def test_unknown_window_falls_back_to_fixed_line(tmp_path):
    _sidecar_win(tmp_path, "proj", 200000)                      # no window at all
    line = context.nudge(_settings(tmp_path), "proj")
    assert "over the hard line" in line and "(window unknown; fixed line)" in line


def test_windows_map_and_stale_window(tmp_path):
    # the [context.windows] prefix map supplies the window the sidecar lacks
    _sidecar_win(tmp_path, "proj", 850000, model="claude-opus-5-5")
    st = _settings(tmp_path, windows={"claude-opus": 1000000})
    line = context.nudge(st, "proj")
    assert "850k of 1.0M (85%)" in line
    # a window older than 24h counts as unknown: the map (or the fixed line)
    # decides instead
    _sidecar_win(tmp_path, "proj", 850000, window=1000000, win_ts="stale",
                 model="nomatch")
    line = context.nudge(st, "proj")         # map doesn't match "nomatch"
    assert "over the hard line" in line and "window unknown" in line
    _sidecar_win(tmp_path, "proj", 850000, window=50000, win_ts="stale",
                 model="claude-opus-5-5")
    line = context.nudge(st, "proj")         # stale window ignored, map wins
    assert "850k of 1.0M (85%)" in line


def test_over_hard_uses_pct_level(tmp_path):
    _sidecar_win(tmp_path, "big", 850000, window=1000000)
    import json as _j
    data = _j.loads((tmp_path / context.LATEST_FILE).read_text())
    data["mild"] = {"session": "s2", "context": 100000, "window": 1000000,
                    "win_ts": data["big"]["win_ts"], "model": "m"}
    data["fixed"] = {"session": "s3", "context": 200000}
    (tmp_path / context.LATEST_FILE).write_text(_j.dumps(data))
    slugs = [r["slug"] for r in context.over_hard(_settings(tmp_path))]
    assert slugs == ["big", "fixed"]          # 10% on 1M is fine; 200k fixed is not


def test_nudge_failure_is_silent(tmp_path):
    st = _settings(tmp_path)
    st.state_dir = tmp_path / "nope" / "deeper"     # unreadable sidecar dir
    assert context.nudge(st, "proj") is None
    _sidecar_win(tmp_path, "proj", "junk", window=1000000)
    assert context.nudge(_settings(tmp_path), "proj") is None
    (tmp_path / context.LATEST_FILE).write_text("{corrupt")
    assert context.nudge(_settings(tmp_path), "proj") is None
