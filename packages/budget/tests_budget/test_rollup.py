"""Agent totals rollup (Agent_Totals_Rollup_Directive): fixture rows only."""

import pytest

from agentflow_budget import rollup
from agentflow_budget.rollup import Row

PRICES = {"claude-sonnet-4": {"input": 3.0, "cached": 0.3, "output": 15.0}}


def claude_row(session, units, *, parent="", work="", model="claude-sonnet-4",
               conf="linked", inp=0, out=0):
    return {"session_id": session, "parent_id": parent, "units": units, "model": model,
            "work_id": work, "source": "claude", "parent_confidence": conf if parent else "",
            "input_tokens": inp, "output_tokens": out}


def three_levels():
    """robert -> sess-1 (interactive) -> sess-1/subagents; devin run under robert."""
    usages = [claude_row("sess-1", 100, work="session:sess-1"),
              claude_row("sess-1", 50, parent="sess-1", work="session:sess-1"),
              claude_row("sess-2", 7, work="session:sess-2")]
    rows = rollup.claude_rows(usages, PRICES)
    # Make sess-1 itself a child of an approving actor, for a third level.
    rows = [Row(**{**r.__dict__, "parent": "robert"}) if r.agent == "sess-1" else r
            for r in rows]
    rows += rollup.devin_rows([{"file": "X.md", "started": "t1", "minutes": 30,
                                "parent_id": "robert", "work_id": "agentflow-x"}])
    return rows


def amounts(t):
    return {k: v.amount for k, v in t.by_source.items()}


def test_self_vs_incl_children_on_a_three_level_tree():
    rows = three_levels()
    own, incl = rollup.agent_totals(rows, "robert")
    assert amounts(own) == {}
    assert amounts(incl) == {"claude/units": 150, "devin/min": 30}
    own, incl = rollup.agent_totals(rows, "sess-1")
    assert amounts(own) == {"claude/units": 100}
    assert amounts(incl) == {"claude/units": 150}
    own, incl = rollup.agent_totals(rows, "sess-1/subagents")
    assert amounts(own) == amounts(incl) == {"claude/units": 50}


def test_every_row_bills_once_across_the_roots():
    rows = three_levels()
    roots = rollup.agent_roots(rows)
    assert roots == ["robert", "sess-2"]
    total: dict = {}
    for root in roots:
        for k, v in amounts(rollup.agent_totals(rows, root)[1]).items():
            total[k] = total.get(k, 0) + v
    assert total == {"claude/units": 157, "devin/min": 30}   # == the raw rows, no double count


def test_a_cycle_in_bad_data_never_loops_or_double_counts():
    rows = [Row("claude", "a", "b", "w", "units", 1), Row("claude", "b", "a", "w", "units", 2)]
    assert amounts(rollup.agent_totals(rows, "a")[1]) == {"claude/units": 3}
    assert rollup.agent_roots(rows) == ["a"]


def test_sources_and_units_never_sum_into_one_number():
    rows = three_levels()
    text = rollup.fmt_totals(rollup.agent_totals(rows, "robert")[1])
    assert "claude 150 units" in text and "devin 30 min" in text
    assert "180" not in text


def test_est_usd_is_labeled_and_unknown_models_are_not_guessed():
    usages = [claude_row("s", 1, inp=1_000_000, out=100_000),
              claude_row("s", 1, model="claude-opus-9", inp=5)]
    rows = rollup.claude_rows(usages, PRICES)
    assert rows[0].est_usd == pytest.approx(3.0 + 1.5)
    assert rows[1].est_usd is None
    text = rollup.fmt_totals(rollup.agent_totals(rows, "s")[0])
    assert "est. $4.50 (+1 unpriced)" in text
    only_unknown = rollup.claude_rows([usages[1]], PRICES)
    assert "est. n/a" in rollup.fmt_totals(rollup.agent_totals(only_unknown, "s")[0])


def test_price_lookup_strips_only_a_date_suffix():
    assert rollup.price_for("claude-sonnet-4-20250514", PRICES) is PRICES["claude-sonnet-4"]
    assert rollup.price_for("CLAUDE-SONNET-4", PRICES) is PRICES["claude-sonnet-4"]
    assert rollup.price_for("claude-sonnet-4-5", PRICES) is None       # a different model


def test_price_for_matches_the_old_per_call_table_on_a_table_of_ids():
    """The memoized lower table must answer identically to rebuilding it per
    call across exact, case-folded and date-stripped ids (Dispatch_Per_Row_Cost)."""
    prices = {"Claude-Sonnet-4": {"input": 3.0},
              "claude-opus-4-1": {"input": 15.0},
              "GEMINI-3-PRO": {"input": 1.0}}

    def old_price_for(model, table):
        if not model or not table:
            return None
        if model in table:
            return table[model]
        import re
        lower = {k.lower(): v for k, v in table.items()}
        for cand in (model.lower(), re.sub(r"-\d{8}$", "", model.lower())):
            if cand in lower:
                return lower[cand]
        return None

    for model in ("Claude-Sonnet-4", "claude-sonnet-4", "CLAUDE-SONNET-4",
                  "claude-sonnet-4-20250514", "claude-opus-4-1-20250805",
                  "Claude-Opus-4-1", "gemini-3-pro", "claude-sonnet-4-5", "",
                  "unknown"):
        assert rollup.price_for(model, prices) == old_price_for(model, prices)


def test_price_for_builds_the_lower_table_once_per_prices_object():
    prices = dict(PRICES)
    assert rollup._lowered_prices(prices) is rollup._lowered_prices(prices)
    assert rollup._lowered_prices(dict(prices)) is not \
        rollup._lowered_prices(dict(prices))


def test_prices_come_from_the_catalog_shape():
    cat = {"families": [{"variants": [
        {"id": "m1", "input_per_mtok": 1.0, "output_per_mtok": 2.0, "cached_per_mtok": None},
        {"id": "m2", "free": True},
        {"id": "m3", "input_per_mtok": 1.0}]}]}
    prices = rollup.prices_from_catalog(cat)
    assert prices == {"m1": {"input": 1.0, "cached": 1.0, "output": 2.0},
                      "m2": {"input": 0.0, "cached": 0.0, "output": 0.0}}


def test_inferred_links_can_be_excluded_without_losing_units():
    usages = [claude_row("sess", 10), claude_row("agent-old", 4, parent="sess", conf="inferred")]
    linked = rollup.claude_rows(usages)
    assert amounts(rollup.agent_totals(linked, "sess")[1]) == {"claude/units": 14}
    strict = rollup.claude_rows(usages, include_inferred=False)
    assert amounts(rollup.agent_totals(strict, "sess")[1]) == {"claude/units": 10}
    assert sorted(rollup.agent_roots(strict)) == ["agent-old", "sess"]


def work_fixture():
    rows = rollup.claude_rows([
        claude_row("run-a", 100, work="agentflow-parent"),
        claude_row("run-a", 20, parent="run-a", work="agentflow-parent"),
        claude_row("run-b", 40, work="agentflow-child"),
        claude_row("chat", 999, work="session:chat")], PRICES)
    rows += rollup.devin_rows([
        {"file": "Parent.md", "started": "t1", "minutes": 10, "work_id": "agentflow-parent"},
        {"file": "Parent.md", "started": "t2", "minutes": 5, "work_id": "agentflow-parent"}])
    return rows, {"agentflow-child": "agentflow-parent"}


def test_a_directive_total_includes_retries_subagents_and_child_directives():
    rows, parents = work_fixture()
    own, incl = rollup.work_totals(rows, "agentflow-parent", parents)
    assert amounts(own) == {"claude/units": 120, "devin/min": 15}      # both retries
    assert amounts(incl) == {"claude/units": 160, "devin/min": 15}
    assert amounts(rollup.work_totals(rows, "agentflow-child", parents)[1]) == {"claude/units": 40}


def test_spent_line_content_on_a_fixture_tree():
    rows, parents = work_fixture()
    assert rollup.spent_line(rows, "agentflow-parent", parents) == \
        "spent: claude 160 units est. $0.00; devin 15 min est. n/a"
    assert rollup.spent_line([], "nothing", {}) == "spent: nothing recorded"


def test_directive_view_lists_directive_work_only():
    rows, parents = work_fixture()
    lines = rollup.directive_lines(rows, parents)
    assert lines[0] == "agentflow-parent" and "agentflow-child" in lines
    assert not any("session:chat" in l for l in lines)
    assert rollup.directive_lines(rows, parents, only="session:chat")[0] == "session:chat"


def test_tree_view_shows_self_and_incl_children():
    lines = rollup.tree_lines(three_levels())
    assert lines[0] == "robert"
    assert any("incl. children: claude 150 units" in l for l in lines)
    assert "  sess-1" in lines and "    sess-1/subagents" in lines


def test_remaining_math_and_the_uncapped_absent_case():
    rem = rollup.remaining({"cloud-claude": 250, "devin": 100},
                           {"cloud-claude": 40.5, "devin": None})
    by = {r.actor: r for r in rem}
    assert by["cloud-claude"].remaining_usd == pytest.approx(209.5)
    assert by["cloud-claude"].line() == \
        "cloud-claude: remaining $209.50 of $250.00 (accrued est. $40.50)"
    assert by["devin"].remaining_usd is None and "accrued unknown" in by["devin"].line()
    assert rollup.remaining({}, {"tobor": 3.0}) == []                  # absent = uncapped
    assert "over budget" in rollup.remaining({"x": 1}, {"x": 2})[0].line()


def test_agent_table_rows_for_the_web_page():
    table = rollup.agent_table(three_levels())
    assert [t["agent"] for t in table] == ["robert", "sess-2"]
    robert = table[0]
    assert robert["self"] == "nothing recorded" and robert["children"] == 2
    assert robert["incl_by_source"]["claude/units"]["amount"] == 150
    assert robert["incl_by_source"]["devin/min"]["est_usd"] is None     # unpriced, not $0
