"""Anomaly signals (Agent_Totals_Gates_Directive T8): fixture rows only."""

from agentflow_budget import anomalies, rollup
from agentflow_budget.rollup import Row


def claude(session, units, parent="", agent=None):
    r = {"session_id": session, "parent_id": parent, "units": units, "source": "claude"}
    if agent:
        r["agent"] = agent
    return r


def test_fan_out_fires_past_twice_the_parents_own_spend():
    rows = rollup.claude_rows([claude("s", 10), claude("s", 25, parent="s", agent="agent-a")])
    found = anomalies.fan_out(rows)
    assert [a.key for a in found] == ["fan-out:s:claude/units"]
    assert "2.5x" in found[0].text
    calm = rollup.claude_rows([claude("s", 10), claude("s", 20, parent="s", agent="agent-a")])
    assert anomalies.fan_out(calm) == []                                   # exactly 2x


def test_fan_out_skips_agents_with_no_spend_of_their_own():
    rows = [Row("devin", "run", "robert-claude", "w", "min", 90.0)]
    assert anomalies.fan_out(rows) == []


def test_a_dominant_subagent_fires_and_the_legacy_bucket_never_does():
    rows = rollup.claude_rows([claude("s", 50), claude("s", 45, parent="s", agent="agent-big"),
                               claude("s", 5, parent="s", agent="agent-small")])
    found = anomalies.dominant_subagent(rows)
    assert [a.key for a in found] == ["subagent:s/agent-big:claude/units"]
    assert "45%" in found[0].text
    legacy = rollup.claude_rows([claude("s", 10), claude("s", 90, parent="s")])
    assert anomalies.dominant_subagent(legacy) == []


def test_retries_fire_on_live_directives_past_the_floor():
    rows = [Row("devin", f"d{i}", "", "slug", "min", 5.0) for i in range(5)]
    found = anomalies.retries(rows, {"slug": "In progress"}, floor=3)
    assert [a.key for a in found] == ["retries:slug"] and "4 retries" in found[0].text
    assert anomalies.retries(rows, {"slug": "Done"}, floor=3) == []
    assert anomalies.retries(rows, {"slug": "In progress"}, floor=4) == []
    assert anomalies.retries(rows, {}, floor=0) == []                      # unknown directive


def test_each_condition_fires_once_and_again_only_after_clearing():
    a = anomalies.Anomaly("k", "fan-out", "t")
    new, fired = anomalies.fresh([a], [])
    assert new == [a] and fired == ["k"]
    new, fired = anomalies.fresh([a], fired)
    assert new == [] and fired == ["k"]                                    # still holds: silent
    new, fired = anomalies.fresh([], fired)
    assert fired == []                                                     # cleared: forgotten
    new, _ = anomalies.fresh([a], fired)
    assert new == [a]                                                      # recurrence is news
