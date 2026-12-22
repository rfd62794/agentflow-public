"""genai-prices trial (OSS_Genai_Prices_Ledger_Directive): a hand-written fixture table,
plus the pinned vendored file for the load/sha256/field checks. No network."""

import hashlib
import json
from datetime import datetime

import pytest
from agentflow_budget import genai_prices as gp
from agentflow_budget import rollup

FIXTURE = [
    {"id": "anthropic", "models": [
        {"id": "claude-sonnet-9", "match": {"or": [
            {"starts_with": "claude-sonnet-9"}, {"equals": "claude-sonnet-9-latest"}]},
         "prices": [
             {"prices": {"input_mtok": {"base": 3, "tiers": [{"start": 200000, "price": 6}]},
                         "cache_write_mtok": 3.75, "cache_write_1h_mtok": 6,
                         "cache_read_mtok": 0.3,
                         "output_mtok": {"base": 15, "tiers": [{"start": 200000, "price": 22.5}]}}},
             {"constraint": {"start_date": "2026-06-01"},
              "prices": {"input_mtok": 2, "cache_write_mtok": 2.5, "cache_write_1h_mtok": 4,
                         "cache_read_mtok": 0.2, "output_mtok": 10}},
             {"constraint": {"start_time": "01:00:00Z", "end_time": "04:00:00Z"},
              "prices": {"input_mtok": 0.01, "output_mtok": 0.01}}]},
        {"id": "claude-opus-9", "match": {"or": [
            {"equals": "claude-opus-9"}, {"regex": "^claude-opus-9-x$"},
            {"contains": "opus-nine"}]},
         "prices": {"input_mtok": 5, "cache_write_mtok": 6.25, "cache_read_mtok": 0.5,
                    "output_mtok": 25}},
    ]},
    {"id": "google", "models": [
        {"id": "gemma-x", "match": {"equals": "gemma-x"},
         "prices": {"input_mtok": 1, "output_mtok": 2}}]},
    {"id": "openrouter", "models": [
        {"id": "vendor/model-a", "match": {"equals": "vendor/model-a"},
         "prices": {"input_mtok": 1, "output_mtok": 4}}]},
]


@pytest.fixture
def table():
    return gp.PriceTable(FIXTURE)


# ---- the pinned file -------------------------------------------------------------------

def test_pinned_file_loads_and_its_sha256_matches_the_sidecar():
    raw = gp.DATA_FILE.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == gp.pinned_sha256()
    t = gp.PriceTable.load()
    assert "anthropic" in t.providers and "openrouter" in t.providers
    assert (gp.DATA_DIR / "genai_prices_v0.3.0.LICENSE").read_text(
        encoding="utf-8").startswith("The MIT License")


def test_a_tampered_copy_fails_its_pin(tmp_path):
    bad = tmp_path / "data.json"
    bad.write_bytes(gp.DATA_FILE.read_bytes() + b" ")
    with pytest.raises(gp.PricesError, match="does not match"):
        gp.PriceTable.load(bad)


def test_the_v2_json_carries_anthropic_cache_write_5m_1h_and_read():
    """Work item 1: the survey's 'not confirmed' - the JSON (not only the wheel's Python
    data) carries all three cache prices."""
    t = gp.PriceTable.load()
    _, prices = t.rates("anthropic", "claude-opus-4-5-20251101", "2026-12-01")
    assert prices["cache_write_mtok"] == 6.25 and prices["cache_write_1h_mtok"] == 10
    assert prices["cache_read_mtok"] == 0.5 and prices["input_mtok"] == 5


# ---- matching ----------------------------------------------------------------------------

def test_equals_and_suffix_checked_starts_with_match(table):
    assert table.match("anthropic", "claude-sonnet-9")["id"] == "claude-sonnet-9"
    assert table.match("anthropic", "claude-sonnet-9-20260101")["id"] == "claude-sonnet-9"
    assert table.match("anthropic", "claude-sonnet-9@2026-01-01")["id"] == "claude-sonnet-9"
    assert table.match("anthropic", "Claude-Sonnet-9-Latest")["id"] == "claude-sonnet-9"
    assert table.match("anthropic", "claude-opus-9-20260101")["id"] == "claude-opus-9"


def test_a_starts_with_family_near_miss_stays_unmatched(table):
    for model in ("claude-sonnet-9-1", "claude-sonnet-9-turbo", "claude-sonnet-90",
                  "claude-sonnet-9.5"):
        assert table.match("anthropic", model) is None, model


def test_regex_contains_and_unknown_providers_are_not_honoured(table):
    assert table.match("anthropic", "claude-opus-9-x") is None        # regex clause
    assert table.match("anthropic", "my-opus-nine") is None           # contains clause
    assert table.match("vercel", "vendor/model-a") is None
    assert table.match("gemini", "gemma-x")["id"] == "gemma-x"         # provider alias


# ---- rates: cache, history, tiers --------------------------------------------------------

def test_cache_write_5m_1h_and_cache_read_are_priced(table):
    p = gp.price(table, "anthropic", "claude-opus-9", "2026-12-01T10:00:00+00:00",
                 input_tokens=1_000_000, cache_write_tokens=1_000_000,
                 cache_read_tokens=1_000_000, output_tokens=1_000_000, single_request=True)
    assert p.usd == pytest.approx(5 + 6.25 + 0.5 + 25)
    p = gp.price(table, "anthropic", "claude-sonnet-9", "2026-12-01",
                 cache_write_1h_tokens=1_000_000, single_request=True)
    assert p.usd == pytest.approx(4.0)
    # the opus entry publishes no 1 hour rate: unpriced, never a guess
    assert gp.price(table, "anthropic", "claude-opus-9", "2026-12-01",
                    cache_write_1h_tokens=10) is None
    assert gp.cache_write_rate(table, "claude-opus-9", "2026-12-01") == 6.25
    assert gp.cache_write_rate(table, "claude-opus-9", "2026-12-01", one_hour=True) is None


def test_the_historic_price_is_picked_by_ts(table):
    before = gp.price(table, "anthropic", "claude-sonnet-9", "2026-05-31T23:00:00",
                      input_tokens=1_000_000)
    after = gp.price(table, "anthropic", "claude-sonnet-9", "2026-06-01T00:00:00",
                     input_tokens=1_000_000)
    assert before.usd == pytest.approx(3.0) and after.usd == pytest.approx(2.0)
    # an offset ts is read on its UTC date
    assert gp.price(table, "anthropic", "claude-sonnet-9", "2026-05-31T22:00:00-04:00",
                    input_tokens=1_000_000).usd == pytest.approx(2.0)
    # the time-of-day entry is never applied; no readable ts is unpriced
    assert gp.price(table, "anthropic", "claude-sonnet-9", "garbage", input_tokens=1) is None


def test_a_tier_applies_to_one_request_but_not_to_a_bucket(table):
    kw = {"input_tokens": 250_000, "output_tokens": 1_000}
    one = gp.price(table, "anthropic", "claude-sonnet-9", "2026-01-15", single_request=True, **kw)
    bucket = gp.price(table, "anthropic", "claude-sonnet-9", "2026-01-15", **kw)
    assert one.usd == pytest.approx(250_000 * 6 / 1e6 + 1_000 * 22.5 / 1e6)
    assert one.quality == "computed"
    assert bucket.usd == pytest.approx(250_000 * 3 / 1e6 + 1_000 * 15 / 1e6)
    assert bucket.quality == "estimated"
    small = gp.price(table, "anthropic", "claude-sonnet-9", "2026-01-15",
                     input_tokens=200_000, single_request=True)
    assert small.usd == pytest.approx(0.6)                 # tier starts *above* 200k


# ---- rollup.claude_est_usd: the cache-write rate -----------------------------------------

PRICES = {"claude-opus-9": {"input": 5.0, "cached": 0.5, "output": 25.0}}


def usage(**kw):
    row = {"ts": "2026-12-01T10:00:00+00:00", "session_id": "s", "model": "claude-opus-9",
           "units": 10, "source": "claude", "input_tokens": 100,
           "cache_creation_input_tokens": 1_000_000, "cache_read_input_tokens": 2_000,
           "output_tokens": 300}
    row.update(kw)
    return row


def test_claude_est_uses_the_genai_cache_write_rate_when_on(table):
    off = rollup.claude_est_usd(usage(), PRICES)
    on = rollup.claude_est_usd(usage(), PRICES, table)
    assert off == pytest.approx((1_000_100 * 5 + 2_000 * 0.5 + 300 * 25) / 1e6)
    assert on == pytest.approx((100 * 5 + 1_000_000 * 6.25 + 2_000 * 0.5 + 300 * 25) / 1e6)
    assert on - off == pytest.approx(1.25)                 # the 1.25x undercount closed
    rows = rollup.claude_rows([usage()], PRICES, genai=table)
    assert rows[0].cost_source == gp.SOURCE_TAG


def test_a_1h_split_prices_at_the_1h_rate_and_a_missing_rate_changes_nothing(table):
    prices = {"claude-sonnet-9": {"input": 2.0, "cached": 0.2, "output": 10.0}}
    split = usage(model="claude-sonnet-9", input_tokens=0, cache_read_input_tokens=0,
                  output_tokens=0, cache_creation={"ephemeral_5m_input_tokens": 400_000,
                                                   "ephemeral_1h_input_tokens": 600_000})
    assert rollup.claude_est_usd(split, prices, table) == pytest.approx(
        (400_000 * 2.5 + 600_000 * 4) / 1e6)
    # opus-9 has no 1 hour rate: the row keeps the catalog formula, untagged
    opus = usage(cache_creation={"ephemeral_1h_input_tokens": 10})
    assert rollup.claude_est_usd(opus, PRICES, table) == rollup.claude_est_usd(opus, PRICES)
    assert rollup.claude_rows([opus], PRICES, genai=table)[0].cost_source == ""


def test_genai_never_prices_a_model_the_catalog_does_not(table):
    assert rollup.claude_est_usd(usage(model="claude-sonnet-9"), PRICES, table) is None


def test_key_off_means_byte_identical_output(table):
    usages = [usage(), usage(model="claude-sonnet-9"), usage(cache_creation_input_tokens=0)]
    base = rollup.claude_rows(usages, PRICES)
    off = rollup.claude_rows(usages, PRICES, genai=gp.table_if_enabled({}))
    assert repr(base) == repr(off)
    t_base, t_off = rollup.Totals(), rollup.Totals()
    for r in base:
        t_base.add(r)
    for r in off:
        t_off.add(r)
    assert json.dumps(t_base.to_dict()) == json.dumps(t_off.to_dict())
    assert rollup.fmt_totals(t_base) == rollup.fmt_totals(t_off)
    # no cache writes: on and off agree too
    assert rollup.claude_est_usd(usages[2], PRICES, table) == \
        rollup.claude_est_usd(usages[2], PRICES)


def test_on_by_default_and_only_an_explicit_false_turns_it_off():
    # owner, 2026-12-13: "We want the usage pricing piece turned on entirely"
    for cfg in (None, {}, {"genai_prices": True}, {"genai_prices": "true"},
                {"genai_prices": 1}, "not a table"):
        assert gp.enabled(cfg) is True
        assert isinstance(gp.table_if_enabled(cfg), gp.PriceTable)
    assert gp.enabled({"genai_prices": False}) is False
    assert gp.table_if_enabled({"genai_prices": False}) is None


# ---- free-lane fill and the read-only measure -------------------------------------------

def test_fill_order_never_overwrites_a_cost(table):
    reported = {"ts": "2026-12-01T10:00:00", "provider": "openrouter",
                "model": "vendor/model-a", "tokens_in": 1000, "tokens_out": 10,
                "cost_usd": 0.5}
    assert gp.fill_free_row(table, reported) is reported
    zero = {**reported, "cost_usd": 0.0}                   # a reported $0 is a cost
    assert gp.fill_free_row(table, zero) is zero
    empty = {k: v for k, v in reported.items() if k != "cost_usd"}
    filled = gp.fill_free_row(table, empty)
    assert filled["cost_usd"] == pytest.approx((1000 * 1 + 10 * 4) / 1e6)
    assert filled["cost_source"] == "genai-prices@0.3.0" and filled["quality"] == "computed"
    assert "cost_usd" not in empty                         # input left untouched
    credits = {"ts": "2026-12-01", "provider": "openrouter", "kind": "credits"}
    assert gp.fill_free_row(table, credits) is credits


def test_measure_counts_unpriced_before_and_after_and_writes_nothing(table):
    now = datetime(2026, 12, 8, 12, 0, 0)
    free = [
        {"ts": "2026-12-07T10:00:00", "provider": "openrouter", "model": "vendor/model-a",
         "tokens_in": 1_000_000, "tokens_out": 0},
        {"ts": "2026-12-07T10:00:00", "provider": "groq", "model": "llama-z",
         "tokens_in": 5, "tokens_out": 5},
        {"ts": "2026-12-07T10:00:00", "provider": "openrouter", "model": "vendor/model-a",
         "tokens_in": 5, "tokens_out": 5, "cost_usd": 0.01},
        {"ts": "2026-11-01T10:00:00", "provider": "openrouter", "model": "vendor/model-a",
         "tokens_in": 5, "tokens_out": 5},                  # older than 7 days
    ]
    ledger = [{"ts": "2026-12-07T10:00:00", "provider": "anthropic", "tokens_in": 40_000,
               "tokens_out": 10, "cost_usd": 0.0},
              {"ts": "2026-12-07T10:00:00", "provider": "anthropic", "tokens_in": 1,
               "tokens_out": 1, "cost_usd": 0.02}]
    usages = [usage(ts="2026-12-07T10:00:00", msg_id="m1"),
              usage(ts="2026-12-07T10:00:00", model="claude-unknown", msg_id="m2")]
    before = json.dumps([free, ledger, usages])
    m = gp.measure(table, usages=usages, free_rows=free, ledger_rows=ledger,
                   catalog_prices=PRICES, now=now)
    assert json.dumps([free, ledger, usages]) == before
    assert m["free"] == {"rows": 3, "unpriced_before": 2, "unpriced_after": 1,
                         "usd_added": pytest.approx(1.0), "unmatched": {"groq/llama-z": 1}}
    assert m["claude"]["cache_write_gap_usd"] == pytest.approx(1.25)
    assert m["claude"]["cache_write_gap_vs_genai_input_usd"] == pytest.approx(1.25)
    assert m["claude"]["unmatched"] == {"claude-unknown": 1}
    assert m["ledger"] == {"rows": 2, "tokens_but_zero_cost": 1}
    # the usage ledger's own rows, key off vs on (usage_adapters)
    assert m["usage_ledger"]["claude"] == {"rows": 2, "unpriced_before": 1,
                                           "unpriced_after": 1, "filled_rows": 1,
                                           "usd_added": pytest.approx(1.25),
                                           "list_value_added": 0.0}
    assert m["usage_ledger"]["headless"] == {"rows": 2, "unpriced_before": 0,
                                             "unpriced_after": 0, "filled_rows": 0,
                                             "usd_added": 0.0, "list_value_added": 0.0}
    # free tier: actual spend stays $0, the fill is list value only
    assert m["usage_ledger"]["free"] == {"rows": 2, "unpriced_before": 0,
                                         "unpriced_after": 0, "filled_rows": 1,
                                         "usd_added": 0.0,
                                         "list_value_added": pytest.approx(1.0)}


def test_genai_prices_false_is_byte_identical_to_before_the_fill():
    """`[usage] genai_prices = false` must give exactly the pre-genai output (key order too):
    the golden file holds origin/main's adapters and rollup output from before the fill."""
    import json
    from pathlib import Path

    from agentflow_budget import genai_prices, usage_adapters, usage_ledger
    gold = json.loads((Path(__file__).parent / "fixtures"
                       / "usage_ledger_genai_off_golden.json").read_text())
    genai = genai_prices.table_if_enabled({"genai_prices": False})
    assert genai is None
    inp, exp = gold["inputs"], gold["expected"]
    install = exp["claude"][0]["install"]
    got = {
        "claude": usage_adapters.from_claude_usages(inp["claude"], install, inp["prices"],
                                                    genai=genai),
        "headless": usage_adapters.from_headless_ledger(inp["headless"], install,
                                                        inp["prices"], genai=genai),
        "free": usage_adapters.from_free_usage(inp["free"], install, genai=genai),
    }
    for key in ("claude", "headless", "free"):
        assert json.dumps(got[key]) == json.dumps(exp[key]), key
    rows = [usage_ledger.normalize_row(r) for k in ("claude", "headless", "free")
            for r in got[k]]
    groups = usage_ledger.rollup(rows, by=tuple(gold["rollup_by"]))
    assert json.dumps(groups) == json.dumps(exp["rollup"])
    assert usage_ledger.rollup_text(groups, tuple(gold["rollup_by"])) == exp["rollup_text"]
