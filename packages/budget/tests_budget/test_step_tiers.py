"""Step tiers on the usage ledger and the weekly share that reaches Claude or Devin
(docs/STEP_TIERS.md)."""

from datetime import UTC, datetime

import pytest
from agentflow_budget import step_tiers as st
from agentflow_budget import usage_ledger as ul


def _row(row_id, ts="2026-12-07T10:00:00+00:00", **kw):
    return ul.normalize_row({"row_id": row_id, "ts": ts, **kw})


@pytest.mark.parametrize("fields, tier", [
    ({"provider": "gcp", "model": "e2-standard-4"}, "a"),
    ({"provider": "steward"}, "a"),
    ({"provider": "openrouter", "model": "qwen/qwen3-coder:free"}, "b"),
    ({"provider": "ollama", "model": "qwen2.5-coder:3b"}, "b"),
    ({"provider": "anthropic", "model": "claude-haiku-5-5"}, "b"),
    ({"agent": "devin-laptop", "provider": "devin", "lane": "cheap"}, "b"),
    ({"agent": "claude", "cost_basis": "free"}, "b"),
    ({"agent": "aider-tower"}, "b"),
    ({"agent": "opencode"}, "b"),
    ({"agent": "agyle"}, "unknown"),
    ({"lane": "deterministic"}, "a"),
    ({"provider": "openai", "model": "gpt-5-mini"}, "b"),
    ({"provider": "vertex", "model": "gemini-flash-lite"}, "b"),
    ({"provider": "vertex", "model": "claude-sonnet-5"}, "c"),
    ({"provider": "anthropic", "model": "claude-opus-5-5", "lane": "cheap"}, "c"),
    ({"agent": "claude-code", "model": "claude-opus-5-5", "cost_basis": "free"}, "c"),
    ({"provider": "openrouter", "model": "anthropic/claude-opus-4"}, "c"),
    ({"provider": "bedrock", "model": "us.anthropic.claude-sonnet-4"}, "c"),
    ({"model": "anthropic/claude-haiku-4"}, "b"),
    ({"provider": "anthropic"}, "c"),
    ({"provider": "anthropic", "model": "claude-opus-5-5"}, "c"),
    ({"model": "claude-sonnet-5"}, "c"),
    ({"provider": "devin"}, "c"),
    ({"agent": "devin-tower"}, "c"),
    ({"agent": "claude-duet-overseer"}, "c"),
    ({"agent": "someone"}, "unknown"),
    ({}, "unknown"),
])
def test_tier_of(fields, tier):
    assert st.tier_of(_row("x", **fields)) == tier


def test_moment_tier_counts_program_actors_only():
    assert st.moment_tier({"kind": "merge", "actor": "steward"}) == "a"
    assert st.moment_tier({"kind": "test_run", "actor": "mh-verify"}) == "a"
    assert st.moment_tier({"kind": "merge", "actor": "claude-duet-overseer"}) is None
    assert st.moment_tier({"kind": "credit_reading", "actor": "steward"}) is None
    assert st.moment_tier({"kind": "note", "actor": "script"}) is None


def test_week_of_is_iso_week():
    assert st.week_of(datetime(2026, 12, 13, 23, tzinfo=UTC)) == "2026-W50"
    assert st.week_of(datetime(2026, 12, 14, 1, tzinfo=UTC)) == "2026-W51"


def test_week_start_is_monday_utc():
    now = datetime(2026, 12, 13, 23, tzinfo=UTC)          # a Sunday
    assert st.week_start(now) == datetime(2026, 12, 7, tzinfo=UTC)
    assert st.week_start(now, weeks_back=3) == datetime(2026, 11, 16, tzinfo=UTC)


def test_an_opus_child_under_a_cheap_lane_parent_stays_tier_c():
    rows = [_row("p", agent="devin-laptop", provider="devin", lane="cheap", session="s1"),
            _row("k", agent="claude", provider="anthropic", model="claude-opus-5-5",
                 session="s2", parent="s1", cost_usd=5.0)]
    week = st.tier_report(rows)[0]
    assert week["tiers"]["c"]["cost_usd"] == 5.0 and week["tiers"]["b"]["steps"] == 1


def test_a_cumulative_series_counts_its_calls_once():
    rows = [_row("series", ts=f"2026-12-07T1{i}:00:00Z", provider="anthropic",
                 model="claude-opus-5-5", measure="cumulative", session="cloud",
                 cost_usd=float(i + 1)) for i in range(5)]
    week = st.tier_report(rows)[0]
    assert week["tiers"]["c"]["steps"] == 1
    assert week["tiers"]["c"]["cost_usd"] == 5.0


def test_dollars_split_by_basis():
    rows = [_row("c1", provider="anthropic", model="claude-opus-5-5", cost_usd=2.0,
                 cost_basis="subscription"),
            _row("c2", provider="devin", cost_usd=1.0, cost_basis="credits")]
    c = st.tier_report(rows)[0]["tiers"]["c"]
    assert c["by_basis"] == {"credits": 1.0, "subscription": 2.0}


def test_tier_report_shares_by_week():
    rows = [
        _row("c1", provider="anthropic", model="claude-opus-5-5", calls=3, cost_usd=6.0),
        _row("b1", provider="openrouter", model="m:free", calls=4, cost_usd=0.0,
             cost_basis="free"),
        _row("a1", provider="gcp", model="e2", calls=1, cost_usd=0.04),
        _row("u1", agent="mystery", cost_usd=1.0),
        _row("c2", ts="2026-12-14T10:00:00+00:00", provider="devin", cost_usd=None),
    ]
    moments = [ul.normalize_moment({"ts": "2026-12-07T11:00:00Z", "kind": "merge",
                                    "actor": "steward", "ref": "PR-1"}),
               ul.normalize_moment({"ts": "2026-12-07T11:05:00Z", "kind": "merge",
                                    "actor": "claude-duet-overseer", "ref": "PR-2"})]
    weeks = st.tier_report(rows, moments)
    assert [w["week"] for w in weeks] == ["2026-W50", "2026-W51"]
    w50 = weeks[0]
    assert w50["tiers"]["c"]["steps"] == 3
    assert w50["tiers"]["b"]["steps"] == 4
    assert w50["tiers"]["a"]["steps"] == 2          # the gcp row and the steward merge
    assert w50["unknown_steps"] == 1
    assert w50["share_c_steps"] == round(3 / 9, 4)  # unknown left out of the denominator
    assert w50["share_c_usd"] == round(6.0 / 6.04, 4)
    w51 = weeks[1]
    assert w51["tiers"]["c"]["unpriced"] == 1
    assert w51["share_c_steps"] == 1.0 and w51["share_c_usd"] is None


def test_tier_report_window_and_text():
    rows = [_row("old", ts="2026-11-01T00:00:00Z", provider="devin"),
            _row("new", provider="anthropic", model="claude-opus-5-5", cost_usd=2.0)]
    weeks = st.tier_report(rows, since=datetime(2026, 12, 1, tzinfo=UTC))
    assert len(weeks) == 1 and weeks[0]["steps"] == 1
    text = st.tier_report_text(weeks)
    assert "2026-W50" in text and "100%" in text
    assert st.tier_report_text([]).startswith("no usage rows")


def test_rollup_groups_by_tier():
    rows = [_row("c1", provider="anthropic", model="claude-opus-5-5", cost_usd=2.0),
            _row("a1", provider="gcp", cost_usd=0.5)]
    groups = {g["tier"]: g for g in ul.rollup(rows, by=("tier",))}
    assert groups["c"]["cost_usd"] == 2.0 and groups["a"]["cost_usd"] == 0.5
