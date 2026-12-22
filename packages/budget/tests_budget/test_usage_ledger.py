"""The shared usage ledger's pure core (docs/USAGE_LEDGER.md)."""

from datetime import UTC, datetime, timezone

import pytest

from agentflow_budget import genai_prices as gp
from agentflow_budget import usage_adapters as ua, usage_ledger as ul

PRICES = {"claude-sonnet-5": {"input": 3.0, "cached": 0.3, "output": 15.0}}


def _row(**kw):
    base = {"row_id": "r1", "ts": "2026-12-06T10:00:00+00:00", "agent": "a",
            "tokens_in": 10, "tokens_out": 5, "cost_usd": 1.0, "cost_basis": "api"}
    base.update(kw)
    return base


def test_normalize_row_needs_id_and_ts_and_defaults_the_rest():
    assert ul.normalize_row({"ts": "2026-12-06T10:00:00"}) is None
    assert ul.normalize_row({"row_id": "x", "ts": "not a time"}) is None
    row = ul.normalize_row({"row_id": "x", "ts": "2026-12-06T10:00:00Z", "tokens_in": "12",
                            "tokens_out": -3, "cost_usd": "", "measure": "weird"})
    assert row["tokens_in"] == 12 and row["tokens_out"] == 0
    assert row["cost_usd"] is None and row["cost_basis"] == "unknown"
    assert row["measure"] == "delta" and row["calls"] == 1 and row["v"] == ul.SCHEMA


@pytest.mark.parametrize("key", ["api_key", "token", "Authorization", "password"])
def test_a_credential_shaped_key_refuses_the_whole_record(key):
    assert ul.normalize_row(_row(**{key: "sk-whatever"})) is None
    assert ul.normalize_moment({"ts": "2026-12-06T10:00:00", "kind": "note",
                                key: "x"}) is None


def test_latest_by_id_keeps_the_newest_copy_of_each_row():
    rows = [_row(cost_usd=1.0), _row(ts="2026-12-06T11:00:00+00:00", cost_usd=3.0),
            _row(row_id="r2", cost_usd=2.0)]
    out = {r["row_id"]: r["cost_usd"] for r in ul.latest_by_id(rows)}
    assert out == {"r1": 3.0, "r2": 2.0}


def test_compact_keeps_the_points_of_a_cumulative_series():
    rows = [_row(measure="cumulative", cost_usd=1.0),
            _row(measure="cumulative", ts="2026-12-06T11:00:00+00:00", cost_usd=4.0),
            _row(measure="cumulative", ts="2026-12-06T11:00:00+00:00", cost_usd=4.0),
            _row(row_id="d", cost_usd=1.0),
            _row(row_id="d", ts="2026-12-06T12:00:00+00:00", cost_usd=2.0)]
    out = ul.compact(rows)
    assert [r["cost_usd"] for r in out if r["row_id"] == "r1"] == [1.0, 4.0]
    assert [r["cost_usd"] for r in out if r["row_id"] == "d"] == [2.0]


def test_subagents_inherit_job_and_lane_and_roll_up_to_the_root():
    rows = [_row(row_id="p", session="S", job="Fix_Thing", lane="sonnet", cost_usd=2.0),
            _row(row_id="c", session="S/agent-1", parent="S", cost_usd=1.0),
            _row(row_id="g", session="S/agent-2", parent="S/agent-1", cost_usd=0.5)]
    resolved = {r["row_id"]: r for r in ul.resolve_lineage(ul.latest_by_id(rows))}
    assert resolved["g"]["job"] == "Fix_Thing" and resolved["g"]["lane"] == "sonnet"
    assert resolved["g"]["root"] == "S" and resolved["p"]["root"] == "S"
    by_job = ul.rollup(rows, by=("job",))
    assert len(by_job) == 1
    assert by_job[0]["job"] == "Fix_Thing" and by_job[0]["cost_usd"] == 3.5
    assert ul.rollup(rows, by=("root",))[0]["rows"] == 3


def test_lineage_walk_survives_a_cycle():
    rows = [_row(row_id="a", session="A", parent="B"), _row(row_id="b", session="B",
                                                             parent="A")]
    out = ul.resolve_lineage(ul.latest_by_id(rows))
    assert {r["job"] for r in out} == {""}


def test_rollup_splits_cost_by_basis_counts_unpriced_and_filters_by_time():
    rows = [_row(row_id="1", cost_usd=1.0, cost_basis="api"),
            _row(row_id="2", cost_usd=2.0, cost_basis="subscription"),
            _row(row_id="3", cost_usd=None),
            _row(row_id="4", ts="2026-12-01T00:00:00+00:00", cost_usd=50.0)]
    since = datetime(2026, 12, 5, tzinfo=timezone.utc)
    [g] = ul.rollup(rows, by=("agent",), since=since)
    assert g["rows"] == 3 and g["cost_usd"] == 3.0 and g["unpriced"] == 1
    assert g["by_basis"] == {"api": 1.0, "subscription": 2.0}
    assert "unpriced" in ul.rollup_text([g], ("agent",))
    with pytest.raises(ValueError):
        ul.rollup(rows, by=("nonsense",))


def test_rollup_by_day_uses_the_utc_date():
    [g] = ul.rollup([_row(ts="2026-12-06T23:30:00-05:00")], by=("day",))
    assert g["day"] == "2026-12-07"


def test_claude_usages_bucket_per_agent_model_job_hour_and_price_at_catalog_rates():
    base = {"model": "claude-sonnet-5", "session_id": "S", "kind": "dispatched",
            "work_id": "Fix_Thing", "input_tokens": 1000, "output_tokens": 100,
            "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 0}
    usages = [{**base, "msg_id": "m1", "ts": "2026-12-06T10:05:00+00:00"},
              {**base, "msg_id": "m2", "ts": "2026-12-06T10:40:00+00:00"},
              {**base, "msg_id": "m3", "ts": "2026-12-06T11:01:00+00:00"},
              {**base, "msg_id": "m4", "ts": "2026-12-06T10:10:00+00:00",
               "parent_id": "S", "agent": "agent-9", "kind": "subagent"}]
    rows = ua.from_claude_usages(usages, "laptop", PRICES, {"Fix_Thing": "sonnet"})
    by_id = {r["row_id"]: r for r in rows}
    hour10 = by_id["claude:laptop:S:claude-sonnet-5:Fix_Thing:2026-12-06T10"]
    assert hour10["tokens_in"] == 2000 and hour10["calls"] == 2
    assert hour10["ts"] == "2026-12-06T10:40:00+00:00" and hour10["lane"] == "sonnet"
    assert hour10["agent_kind"] == "lane" and hour10["cost_basis"] == "subscription"
    # (1000*3 + 10000*0.3 + 100*15) / 1e6 per message, twice
    assert hour10["cost_usd"] == pytest.approx(2 * 7500 / 1e6)
    sub = by_id["claude:laptop:S/agent-9:claude-sonnet-5:Fix_Thing:2026-12-06T10"]
    assert sub["parent"] == "S" and sub["agent_kind"] == "subagent"
    assert len(rows) == 3


def test_an_unpriced_model_has_no_cost_not_a_guess():
    [row] = ua.from_claude_usages([{"msg_id": "m", "ts": "2026-12-06T10:00:00",
                                    "model": "mystery-1", "input_tokens": 5}], "x", PRICES)
    assert row["cost_usd"] is None


def test_free_usage_skips_probes_and_marks_paid_calls_as_credits():
    entries = [
        {"ts": "2026-12-06T10:00:00", "provider": "openrouter", "model": "m", "kind": "ask",
         "tokens_in": 10, "tokens_out": 2, "ok": True, "cost_usd": 0.01},
        {"ts": "2026-12-06T10:20:00", "provider": "openrouter", "model": "m", "kind": "ask",
         "tokens_in": 5, "tokens_out": 1, "ok": True},
        {"ts": "2026-12-06T10:30:00", "provider": "groq", "model": "g", "kind": "ask",
         "tokens_in": 7, "tokens_out": 1, "ok": True},
        {"ts": "2026-12-06T10:31:00", "provider": "openrouter", "kind": "credits"}]
    rows = {r["provider"]: r for r in ua.from_free_usage(entries, "tower")}
    assert set(rows) == {"openrouter", "groq"}
    assert rows["openrouter"]["calls"] == 2 and rows["openrouter"]["tokens_in"] == 15
    assert rows["openrouter"]["cost_basis"] == "credits"
    assert rows["openrouter"]["cost_usd"] == pytest.approx(0.01)
    assert rows["groq"]["cost_basis"] == "free" and rows["groq"]["lane"] == "free"


def test_headless_ledger_rows_keep_cost_and_basis():
    [row] = ua.from_headless_ledger([{"ts": "2026-12-06T10:00:00", "provider": "anthropic",
                                      "model": "claude-haiku-5", "agent": "reviewer",
                                      "task": "PR-12", "tokens_in": 100, "tokens_out": 9,
                                      "cost_usd": 0.02, "cost_basis": "subscription"}], "lap")
    assert row["agent_kind"] == "review" and row["job"] == "PR-12"
    assert row["cost_usd"] == 0.02 and row["cost_basis"] == "subscription"


def test_dispatch_costs_give_lane_moments_and_a_minutes_row():
    entries = [{"repo": "AgentFlow", "file": "Fix_Thing_Directive.md", "agent": "devin",
                "model": "swe-1", "lane": "devin:paid", "started": "2026-12-06T10:00:00",
                "ended": "2026-12-06T10:30:00", "wall_minutes": 30.0, "outcome": "Review"}]
    rows, moments = ua.from_dispatch_costs(entries, "tower")
    assert [m["kind"] for m in moments] == ["lane_start", "lane_end"]
    assert moments[0]["job"] == "Fix_Thing" and moments[1]["note"] == "Review"
    assert rows[0]["minutes"] == 30.0 and rows[0]["provider"] == "devin"
    assert ua.lanes_from_runs(entries) == {"Fix_Thing": "devin:paid"}
    [g] = ul.rollup(rows, by=("lane",))
    assert g["minutes"] == 30.0 and g["unpriced"] == 1


def test_credit_csv_readings_are_stamped_in_eastern_time():
    text = ("timestamp_et,left_usd,week_budget_usd\n"
            "2000-01-01 14:36,100.00,200\n"
            "bad line,,\n"
            "2000-01-01 14:40,90.00,200\n")
    readings = ul.credit_csv_moments(text)
    assert [m["value"] for m in readings] == [100.0, 90.0]
    assert ul.parse_ts(readings[0]["ts"]) == datetime(2000, 1, 1, 19, 36,
                                                      tzinfo=timezone.utc)


def test_reconcile_windows_burn_moments_and_cumulative_session_spend():
    readings = [{"ts": "2026-12-06T19:00:00+00:00", "kind": "credit_reading", "value": 300},
                {"ts": "2026-12-06T20:00:00+00:00", "kind": "credit_reading", "value": 240},
                {"ts": "2026-12-06T21:00:00+00:00", "kind": "credit_reading", "value": 500}]
    moments = readings + [{"ts": "2026-12-06T19:30:00+00:00", "kind": "lane_start",
                           "actor": "devin", "job": "X"},
                          {"ts": "2026-12-06T22:00:00+00:00", "kind": "merge"}]
    rows = [
        # a session's running total: 10 before the window, 35 inside -> 25 spent
        _row(row_id="duet:s1", measure="cumulative", cost_basis="promo-credit",
             ts="2026-12-06T18:50:00+00:00", cost_usd=10.0),
        _row(row_id="duet:s1", measure="cumulative", cost_basis="promo-credit",
             ts="2026-12-06T19:55:00+00:00", cost_usd=35.0),
        # first seen inside the window: no baseline, adds nothing
        _row(row_id="duet:s2", measure="cumulative", cost_basis="promo-credit",
             ts="2026-12-06T19:40:00+00:00", cost_usd=99.0),
        _row(row_id="d1", cost_basis="promo-credit", ts="2026-12-06T19:10:00+00:00",
             cost_usd=5.0),
        _row(row_id="other", cost_basis="api", ts="2026-12-06T19:10:00+00:00",
             cost_usd=7.0)]
    w1, w2 = ul.reconcile(moments, rows, moments)
    assert w1["used_usd"] == 60.0 and w1["usd_per_hour"] == 60.0
    assert w1["ledger_usd"] == 30.0
    assert [m["kind"] for m in w1["moments"]] == ["lane_start"]
    assert w2["used_usd"] is None and w2["note"] == "reset or top-up"


def test_rollup_counts_a_running_total_by_its_growth():
    snaps = [{"row_id": "duet:s1", "ts": "2026-11-01T12:00:00Z", "cost_usd": 50.0,
              "measure": "cumulative", "cost_basis": "promo-credit"},
             {"row_id": "duet:s1", "ts": "2026-12-06T12:00:00Z", "cost_usd": 52.0,
              "measure": "cumulative", "cost_basis": "promo-credit"}]
    since = datetime(2026, 12, 6, tzinfo=timezone.utc)
    (recent,) = ul.rollup(snaps, by=("agent",), since=since)
    assert recent["cost_usd"] == 2.0
    (whole,) = ul.rollup(snaps, by=("agent",))
    assert whole["cost_usd"] == 52.0


def test_naive_store_times_are_read_as_local_time():
    naive = datetime(2026, 12, 6, 22, 30)
    expect = naive.astimezone().astimezone(timezone.utc)
    assert ul.parse_ts(ul.local_ts(naive.isoformat())) == expect
    assert ul.local_ts("2026-12-06T22:30:00+00:00") == "2026-12-06T22:30:00+00:00"


def test_credit_csv_follows_daylight_saving():
    text = ("timestamp_et,left_usd\n2026-07-01 12:00,100\n2026-12-01 12:00,90\n")
    summer, winter = ul.credit_csv_moments(text)
    assert summer["ts"].endswith("-04:00") and winter["ts"].endswith("-05:00")


def test_new_york_rule_without_a_tz_database_matches_daylight_saving():
    eastern = ul._USEastern()
    cases = {datetime(2026, 3, 8, 1, 59): -5, datetime(2026, 3, 8, 3, 0): -4,
             datetime(2026, 7, 1, 12): -4, datetime(2026, 11, 1, 1, 0): -4,
             datetime(2026, 11, 1, 2, 0): -5, datetime(2026, 12, 6, 14, 52): -5}
    for naive, hours in cases.items():
        assert naive.replace(tzinfo=eastern).utcoffset().total_seconds() == hours * 3600


def test_zone_falls_back_when_the_tz_database_is_missing(monkeypatch):
    import zoneinfo

    def missing(name):
        raise zoneinfo.ZoneInfoNotFoundError(name)

    monkeypatch.setattr(zoneinfo, "ZoneInfo", missing)
    assert isinstance(ul.zone("America/New_York"), ul._USEastern)
    with pytest.raises(ValueError):
        ul.zone("Europe/Paris")
    summer, = ul.credit_csv_moments("timestamp_et,left_usd\n2026-07-01 12:00,100\n")
    assert summer["ts"].endswith("-04:00")


def test_estimated_rows_stay_apart_from_measured():
    rows = [{"row_id": "a", "ts": "2026-12-06T12:00:00Z", "cost_usd": 3.0, "job": "j"},
            {"row_id": "b", "ts": "2026-12-06T13:00:00Z", "cost_usd": 2.0, "job": "j",
             "quality": "estimated", "source": "backfill"},
            {"row_id": "c", "ts": "2026-12-06T13:00:00Z", "cost_usd": 1.0, "quality": "guess"}]
    assert ul.normalize_row(rows[2])["quality"] == "measured"
    (g,) = [x for x in ul.rollup(rows, by=("job",)) if x["job"] == "j"]
    assert g["cost_usd"] == 5.0 and g["estimated_usd"] == 2.0
    by_q = {x["quality"]: x["cost_usd"] for x in ul.rollup(rows, by=("quality",))}
    assert by_q == {"measured": 4.0, "estimated": 2.0}
    assert "est. 2.00" in ul.rollup_text(ul.rollup(rows, by=("job",)), ("job",))


def _snap(hour: int, **kw):
    return _row(row_id="cloud:s", measure="cumulative", cost_usd=None,
                ts=f"2026-12-06T{hour:02d}:00:00+00:00", **kw)


def test_a_cumulative_series_without_cost_counts_each_token_once():
    """Review finding: the token deltas were taken only when both points carried a
    cost, so a cost-less running total of 100, 150, 200 rolled up to 450."""
    snaps = [_snap(10, tokens_in=100, tokens_out=10), _snap(11, tokens_in=150, tokens_out=15),
             _snap(12, tokens_in=200, tokens_out=30)]
    incs = ul.as_increments(snaps)
    assert [r["tokens_in"] for r in incs] == [100, 50, 50]
    assert [r["tokens_out"] for r in incs] == [10, 5, 15]
    assert all(r["cost_usd"] is None for r in incs)
    (g,) = ul.rollup(snaps, by=("agent",))
    assert g["tokens_in"] == 200 and g["tokens_out"] == 30 and g["unpriced"] == 3
    since = datetime(2026, 12, 6, 10, 30, tzinfo=UTC)
    (recent,) = ul.rollup(snaps, by=("agent",), since=since)
    assert recent["tokens_in"] == 100


def test_a_cost_less_counter_reset_starts_a_new_series():
    snaps = [_snap(10, tokens_in=100), _snap(11, tokens_in=150),
             _snap(12, tokens_in=40), _snap(13, tokens_in=90)]
    assert [r["tokens_in"] for r in ul.as_increments(snaps)] == [100, 50, 40, 50]
    (g,) = ul.rollup(snaps, by=("agent",))
    assert g["tokens_in"] == 240


def test_tokens_are_differenced_when_only_one_point_carries_a_cost():
    snaps = [_snap(10, tokens_in=100), _snap(11, tokens_in=150).copy()]
    snaps[1]["cost_usd"] = 2.0
    incs = ul.as_increments(snaps)
    assert [r["tokens_in"] for r in incs] == [100, 50]
    assert incs[1]["cost_usd"] == 2.0     # the first cost reading keeps its whole value


def test_a_cost_gap_in_a_series_is_bridged_by_the_last_cost():
    """Review finding: a point with no cost broke the cost difference, so costs None, 5,
    None, 7 rolled up to 12 instead of 7."""
    snaps = [_snap(h, tokens_in=100 * (h - 9)) for h in (10, 11, 12, 13)]
    for s, cost in zip(snaps, (None, 5.0, None, 7.0)):
        s["cost_usd"] = cost
    incs = ul.as_increments(snaps)
    assert [r["cost_usd"] for r in incs] == [None, 5.0, None, 2.0]
    (g,) = ul.rollup(snaps, by=("agent",))
    assert g["cost_usd"] == 7.0 and g["tokens_in"] == 400


# ---- genai-prices fill (OSS_Genai_Prices_Ledger_Directive, step 6 "merged" path) ----------


GENAI = gp.PriceTable([
    {"id": "anthropic", "models": [
        {"id": "claude-sonnet-5", "match": {"equals": "claude-sonnet-5"},
         "prices": {"input_mtok": 3, "cache_write_mtok": 3.75, "cache_write_1h_mtok": 6,
                    "cache_read_mtok": 0.3, "output_mtok": 15}},
        {"id": "claude-sonnet-9", "match": {"starts_with": "claude-sonnet-9"},
         "prices": [
             {"prices": {"input_mtok": {"base": 3, "tiers": [{"start": 200000, "price": 6}]},
                         "cache_write_mtok": 3.75, "cache_read_mtok": 0.3,
                         "output_mtok": 15}},
             {"constraint": {"start_date": "2026-06-01"},
              "prices": {"input_mtok": {"base": 2, "tiers": [{"start": 200000, "price": 4}]},
                         "cache_write_mtok": 2.5, "cache_read_mtok": 0.2,
                         "output_mtok": 10}}]}]},
    {"id": "openrouter", "models": [
        {"id": "vendor/model-a", "match": {"equals": "vendor/model-a"},
         "prices": {"input_mtok": {"base": 1, "tiers": [{"start": 1000, "price": 2}]},
                    "output_mtok": 4}}]},
])
TAG = "genai-prices@0.3.0"


def _claude(model, ts="2026-12-06T10:00:00+00:00", **kw):
    return {"msg_id": "m", "ts": ts, "model": model, "session_id": "S", "kind": "dispatched",
            "input_tokens": 1000, "output_tokens": 100, **kw}


def test_genai_off_leaves_every_adapter_byte_identical():
    usages = [_claude("claude-sonnet-5", cache_creation_input_tokens=1000),
              _claude("claude-sonnet-9")]
    headless = [{"ts": "2026-12-06T10:00:00", "provider": "openrouter",
                 "model": "vendor/model-a", "tokens_in": 10, "tokens_out": 1}]
    free = [{"ts": "2026-12-06T10:00:00", "provider": "openrouter", "model": "vendor/model-a",
             "kind": "ask", "tokens_in": 10, "tokens_out": 1}]
    assert ua.from_claude_usages(usages, "x", PRICES, genai=None) == \
        ua.from_claude_usages(usages, "x", PRICES)
    assert ua.from_headless_ledger(headless, "x", PRICES, genai=None) == \
        ua.from_headless_ledger(headless, "x")
    assert ua.from_free_usage(free, "x", genai=None) == ua.from_free_usage(free, "x")
    for row in (ua.from_claude_usages(usages, "x", PRICES) + ua.from_headless_ledger(
            headless, "x") + ua.from_free_usage(free, "x")):
        assert "cost_source" not in row


def test_genai_fills_a_claude_model_the_catalog_does_not_price_at_base_tier():
    # 300k input is past the 200k tier, but an hourly bucket is many requests: base tier.
    [row] = ua.from_claude_usages([_claude("claude-sonnet-9-20261001", input_tokens=300_000,
                                           cache_read_input_tokens=1_000_000)],
                                  "x", PRICES, genai=GENAI)
    assert row["cost_usd"] == pytest.approx((300_000 * 2 + 1_000_000 * 0.2 + 100 * 10) / 1e6)
    assert row["cost_source"] == TAG and row["quality"] == "estimated"
    assert row["cost_basis"] == "subscription"           # cost_basis is never changed


def test_genai_never_reprices_a_catalog_row_without_cache_writes():
    usage = _claude("claude-sonnet-5", cache_read_input_tokens=10_000)
    assert ua.from_claude_usages([usage], "x", PRICES, genai=GENAI) == \
        ua.from_claude_usages([usage], "x", PRICES)


def test_genai_fills_only_the_catalogs_empty_cache_write_rate():
    usage = _claude("claude-sonnet-5", cache_creation_input_tokens=1_000_000)
    [off] = ua.from_claude_usages([usage], "x", PRICES)
    [on] = ua.from_claude_usages([usage], "x", PRICES, genai=GENAI)
    # catalog: writes at the 3.00 input rate; genai-prices: the 3.75 5 minute write rate
    assert on["cost_usd"] - off["cost_usd"] == pytest.approx(0.75)
    assert on["cost_source"] == TAG and on["quality"] == "measured"


def test_genai_uses_the_rate_in_force_at_the_rows_ts():
    early, late = (ua.from_claude_usages([_claude("claude-sonnet-9", ts=ts)], "x", PRICES,
                                         genai=GENAI)[0]["cost_usd"]
                   for ts in ("2026-01-15T10:00:00+00:00", "2026-12-06T10:00:00+00:00"))
    assert early == pytest.approx((1000 * 3 + 100 * 15) / 1e6)
    assert late == pytest.approx((1000 * 2 + 100 * 10) / 1e6)


def test_a_family_near_miss_stays_unpriced():
    [row] = ua.from_claude_usages([_claude("claude-sonnet-9x")], "x", PRICES, genai=GENAI)
    assert row["cost_usd"] is None and "cost_source" not in row
    [row] = ua.from_claude_usages([_claude("claude-sonnet-9-extended")], "x", PRICES,
                                  genai=GENAI)
    assert row["cost_usd"] is None


def test_headless_keeps_a_reported_cost_and_fills_only_an_empty_one():
    base = {"ts": "2026-12-06T10:00:00", "agent": "reviewer", "task": "PR-1",
            "tokens_out": 100, "cost_basis": "subscription"}
    entries = [
        {**base, "provider": "anthropic", "model": "claude-sonnet-9", "tokens_in": 1000,
         "cost_usd": 0.5},
        {**base, "provider": "anthropic", "model": "claude-sonnet-9", "tokens_in": 1000,
         "cost_usd": 0.0},                       # usage_from's 0.0: reads as set, kept
        {**base, "provider": "anthropic", "model": "claude-sonnet-9", "tokens_in": 1000},
        {**base, "provider": "anthropic", "model": "claude-sonnet-9", "tokens_in": 11_000,
         "cache_read": 10_000, "cache_write": 0},
        {**base, "provider": "openrouter", "model": "vendor/model-a", "tokens_in": 5000}]
    rows = ua.from_headless_ledger(entries, "x", PRICES, genai=GENAI)
    assert [r["cost_usd"] for r in rows[:2]] == [0.5, 0.0]
    assert "cost_source" not in rows[0] and "cost_source" not in rows[1]
    # folded cache, no split: pricing it all at the input rate would overcount
    assert rows[2]["cost_usd"] is None
    assert rows[3]["cost_usd"] == pytest.approx((1000 * 2 + 10_000 * 0.2 + 100 * 10) / 1e6)
    # a whole run is many requests: base tier (5000 > 1000 tier start), estimated
    assert rows[4]["cost_usd"] == pytest.approx((5000 * 1 + 100 * 4) / 1e6)
    for r in rows[3:]:
        assert r["cost_source"] == TAG and r["quality"] == "estimated"
    assert all(r["cost_basis"] == "subscription" for r in rows)


def test_headless_prefers_the_catalog_over_genai_for_an_empty_cost():
    [row] = ua.from_headless_ledger([{"ts": "2026-12-06T10:00:00", "provider": "anthropic",
                                      "model": "claude-sonnet-5", "tokens_in": 1000,
                                      "cache_read": 0, "tokens_out": 100}],
                                    "x", PRICES, genai=GENAI)
    assert row["cost_usd"] == pytest.approx((1000 * 3 + 100 * 15) / 1e6)
    assert row["quality"] == "estimated" and row["cost_source"] == TAG


def test_free_usage_fills_empty_calls_per_request_with_tiers_and_keeps_the_basis():
    entries = [
        {"ts": "2026-12-06T10:00:00", "provider": "openrouter", "model": "vendor/model-a",
         "kind": "ask", "tokens_in": 2000, "tokens_out": 10},     # past the 1000 tier
        {"ts": "2026-12-06T10:10:00", "provider": "openrouter", "model": "vendor/model-a",
         "kind": "ask", "tokens_in": 500, "tokens_out": 10},
        {"ts": "2026-12-06T10:20:00", "provider": "groq", "model": "unknown-g",
         "kind": "ask", "tokens_in": 7, "tokens_out": 1}]
    rows = {r["provider"]: r for r in ua.from_free_usage(entries, "x", genai=GENAI)}
    a = rows["openrouter"]
    # free tier: actual spend stays $0; the genai-prices figure is list value only
    assert a["cost_usd"] == 0.0
    assert a["list_value_usd"] == pytest.approx((2000 * 2 + 10 * 4 + 500 * 1 + 10 * 4) / 1e6)
    assert a["cost_source"] == TAG and a["quality"] == "measured"
    assert a["cost_basis"] == "free"             # a filled estimate is not money drawn
    assert rows["groq"]["cost_usd"] == 0.0 and "cost_source" not in rows["groq"]
    assert "list_value_usd" not in rows["groq"]


def test_list_value_rolls_up_apart_from_spend_and_is_absent_when_unset():
    groups = ul.rollup([_row(row_id="a", cost_usd=0.0, cost_basis="free",
                             list_value_usd=0.25),
                        _row(row_id="b", cost_usd=1.0)], by=("cost_basis",))
    by = {g["cost_basis"]: g for g in groups}
    assert by["free"]["cost_usd"] == 0.0 and by["free"]["list_value_usd"] == 0.25
    assert "list_value_usd" not in by[_row()["cost_basis"]]
    assert "free, list 0.25" in ul.rollup_text(groups, ("cost_basis",))
    assert "list_value_usd" not in ul.normalize_row(_row(list_value_usd=0))


def test_free_usage_never_overwrites_a_reported_cost():
    entries = [
        {"ts": "2026-12-06T10:00:00", "provider": "openrouter", "model": "vendor/model-a",
         "kind": "ask", "tokens_in": 2000, "tokens_out": 10, "cost_usd": 0.01},
        {"ts": "2026-12-06T10:05:00", "provider": "openrouter", "model": "vendor/model-a",
         "kind": "ask", "tokens_in": 2000, "tokens_out": 10, "cost_usd": 0.0}]
    [row] = ua.from_free_usage(entries, "x", genai=GENAI)
    assert row["cost_usd"] == pytest.approx(0.01) and row["cost_basis"] == "credits"
    assert "cost_source" not in row


def test_cost_source_survives_normalizing_and_is_a_rollup_key():
    assert ul.normalize_row(_row(cost_source=TAG))["cost_source"] == TAG
    assert "cost_source" not in ul.normalize_row(_row(cost_source=TAG, cost_usd=None))
    groups = ul.rollup([_row(row_id="a", cost_source=TAG, cost_usd=2.0),
                        _row(row_id="b", cost_usd=1.0)], by=("cost_source",))
    assert {g["cost_source"]: g["cost_usd"] for g in groups} == {TAG: 2.0, "": 1.0}
