"""The OpenRouter paid-then-free pick (mail #853181): account balance above
the $0.50 floor serves the configured paid slug; at/below it - or on any
unreadable balance - the resolved `:free` slug serves instead. The HTTP seam
is faked everywhere; no test reaches the network.
"""

import json
import urllib.error
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_free import budget, inventory, usage

CREDITS_URL = "https://openrouter.ai/api/v1/credits"
SECRET = "or-test-key-that-must-not-leak"


@pytest.fixture(autouse=True)
def no_real_openrouter_key(monkeypatch):
    """No test may see a real OpenRouter key or the real install's toml -
    both are key sources the gate honours."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)


def st(tmp_path, free=None, secrets_file=None):
    return SimpleNamespace(free=free if free is not None else {},
                           secrets_file=secrets_file, state_dir=tmp_path)


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def credits(total_credits, total_usage):
    """The account endpoint's shape: {"data": {total_credits, total_usage}}."""
    return FakeResponse({"data": {"total_credits": total_credits,
                                  "total_usage": total_usage}})


def credits_row(total_credits, total_usage, minutes_ago=0):
    """A recorded reading as usage.record_credits writes it."""
    return {"ts": (datetime.now() - timedelta(minutes=minutes_ago)
                   ).isoformat(timespec="seconds"),
            "provider": "openrouter", "model": "", "kind": "credits",
            "tokens_in": 0, "tokens_out": 0, "ok": True,
            "balance": "", "total_used": "",
            "total_credits": str(total_credits),
            "total_usage": str(total_usage)}


def lane(**extra):
    cfg = {"providers": ["openrouter"],
           "models": {"openrouter": "nvidia/x:free"},
           "paid_models": {"openrouter": "openai/gpt-5"}}
    cfg.update(extra)
    return cfg


# ---- the gate itself ---------------------------------------------------------------

def test_above_the_floor_picks_the_paid_model(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        assert req.get_header("Authorization") == f"Bearer {SECRET}"
        return credits(10, 0.6)                      # $9.40 left > $0.50

    slug, why = budget.paid_pick(st(tmp_path), "openai/gpt-5",
                                 "nvidia/x:free", opener=opener)
    assert (slug, why) == ("openai/gpt-5", "")
    assert calls == [CREDITS_URL]
    # the account reading was cached to the lane's usage store
    assert usage.latest_credits(tmp_path, "openrouter")["total_usage"] == "0.6"


def test_at_the_floor_picks_free(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    slug, why = budget.paid_pick(
        st(tmp_path), "openai/gpt-5", "nvidia/x:free",
        opener=lambda req, timeout=None: credits(10, 9.50))   # $0.50 left
    assert slug == "nvidia/x:free" and "floor" in why


def test_below_the_floor_picks_free(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    slug, why = budget.paid_pick(
        st(tmp_path), "openai/gpt-5", "nvidia/x:free",
        opener=lambda req, timeout=None: credits(10, 9.90))   # $0.10 left
    assert slug == "nvidia/x:free" and "$0.10" in why and "floor" in why


def test_an_unreachable_endpoint_fails_closed_to_free(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)

    def opener(req, timeout=None):
        raise urllib.error.URLError("endpoint down")

    slug, why = budget.paid_pick(st(tmp_path), "openai/gpt-5",
                                 "nvidia/x:free", opener=opener)
    assert slug == "nvidia/x:free" and "holding :free" in why


def test_an_unreadable_answer_fails_closed_to_free(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    bad = FakeResponse({"data": ["not", "a", "dict"]})
    slug, why = budget.paid_pick(
        st(tmp_path), "openai/gpt-5", "nvidia/x:free",
        opener=lambda req, timeout=None: bad)
    assert slug == "nvidia/x:free" and "holding :free" in why


def test_a_balance_shape_without_the_numbers_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    bad = FakeResponse({"data": {"total_credits": "loads"}})
    slug, why = budget.paid_pick(
        st(tmp_path), "openai/gpt-5", "nvidia/x:free",
        opener=lambda req, timeout=None: bad)
    assert slug == "nvidia/x:free" and "unreadable" in why


def test_no_key_fails_closed_before_any_credits_call(tmp_path):
    def opener(req, timeout=None):
        raise AssertionError("credits was called with no key")

    slug, why = budget.paid_pick(st(tmp_path), "openai/gpt-5",
                                 "nvidia/x:free", opener=opener)
    assert slug == "nvidia/x:free" and "OPENROUTER_API_KEY" in why


def test_no_paid_model_configured_is_a_passthrough(tmp_path):
    slug, why = budget.paid_pick(st(tmp_path), None, "nvidia/x:free")
    assert (slug, why) == ("nvidia/x:free", "")


def test_the_reading_is_cached_for_the_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return credits(10, 0.6)

    settings = st(tmp_path)
    assert budget.paid_pick(settings, "openai/gpt-5", "nvidia/x:free",
                            opener=opener)[0] == "openai/gpt-5"
    assert budget.paid_pick(settings, "openai/gpt-5", "nvidia/x:free",
                            opener=opener)[0] == "openai/gpt-5"
    assert calls == [CREDITS_URL]                  # the second pick used the cache
    # a reading older than the TTL is re-fetched
    usage.record(tmp_path, credits_row(10, 9.99, minutes_ago=11))
    slug, _ = budget.paid_pick(settings, "openai/gpt-5", "nvidia/x:free",
                               opener=opener)
    assert slug == "openai/gpt-5" and calls == [CREDITS_URL] * 2


def test_a_fresh_cached_row_never_fetches(tmp_path):
    usage.record(tmp_path, credits_row(10, 9.99))   # $0.01 left, fresh

    def opener(req, timeout=None):
        raise AssertionError("a fresh reading should not refetch")

    slug, why = budget.paid_pick(st(tmp_path), "openai/gpt-5",
                                 "nvidia/x:free", opener=opener)
    assert slug == "nvidia/x:free" and "$0.01" in why


def test_the_floor_is_configurable_and_unreadable_keeps_the_default(tmp_path):
    usage.record(tmp_path, credits_row(10, 9.40))   # $0.60 left

    def opener(req, timeout=None):
        raise AssertionError("a fresh reading should not refetch")

    settings = st(tmp_path, free={"openrouter_paid_floor_usd": 0.25})
    slug, _ = budget.paid_pick(settings, "openai/gpt-5", "nvidia/x:free",
                               opener=opener)
    assert slug == "openai/gpt-5"                  # $0.60 > $0.25 floor
    settings = st(tmp_path, free={"limits": {"openrouter_paid_floor_usd": "oops"}})
    slug, why = budget.paid_pick(settings, "openai/gpt-5", "nvidia/x:free",
                                 opener=opener)
    assert slug == "openai/gpt-5"                  # mistyped -> 0.50 default


def test_a_pool_declaring_free_only_holds_the_free_model(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    settings = st(tmp_path, free={"pool": {"paid_budget_usd": 0}})

    def opener(req, timeout=None):
        raise AssertionError("a free-only pool never reads the endpoint")

    slug, why = budget.paid_pick(settings, "openai/gpt-5",
                                 "nvidia/x:free", opener=opener)
    assert slug == "nvidia/x:free" and "free only" in why


def test_a_spent_pool_budget_holds_the_free_model(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    settings = st(tmp_path, free={"pool": {"paid_budget_usd": 1.00}})
    usage.record(tmp_path, credits_row(10, 0.40))          # first reading today
    usage.record(tmp_path, credits_row(10, 1.55))          # $1.15 spent today
    slug, why = budget.paid_pick(settings, "openai/gpt-5",
                                 "nvidia/x:free",
                                 opener=lambda req, timeout=None: credits(10, 1.55))
    assert slug == "nvidia/x:free" and "budget" in why


def test_a_held_pick_with_no_free_model_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    slug, why = budget.paid_pick(
        st(tmp_path), "openai/gpt-5", None,
        opener=lambda req, timeout=None: credits(10, 9.99))
    assert slug is None and "holding :free" in why


# ---- resolve() integration: the pick inside the lane's model choice ------------------

def test_resolve_serves_the_paid_slug_above_the_floor(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    slug, fell_back = inventory.resolve(
        lane(), "openrouter", "review", tmp_path,
        opener=lambda req, timeout=None: credits(10, 0.6))
    assert slug == "openai/gpt-5" and fell_back is False


def test_resolve_holds_the_free_slug_at_the_floor(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    slug, _ = inventory.resolve(
        lane(), "openrouter", "review", tmp_path,
        opener=lambda req, timeout=None: credits(10, 9.50))
    assert slug == "nvidia/x:free"


def test_resolve_fails_closed_when_the_endpoint_is_down(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)

    def opener(req, timeout=None):
        raise urllib.error.URLError("down")

    slug, _ = inventory.resolve(lane(), "openrouter", "review", tmp_path,
                                opener=opener)
    assert slug == "nvidia/x:free"


def test_resolve_without_paid_models_is_unchanged(tmp_path):
    """No [free.paid_models] entry -> the resolve is byte-identical to the
    old behaviour and the endpoint is never touched."""
    cfg = lane()
    del cfg["paid_models"]

    def opener(req, timeout=None):
        raise AssertionError("no paid model means no balance read")

    slug, fell_back = inventory.resolve(cfg, "openrouter", "review",
                                        tmp_path, opener=opener)
    assert slug == "nvidia/x:free" and fell_back is False


def test_resolve_per_kind_paid_entry_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    cfg = lane(paid_models={"openrouter": {"review": "openai/gpt-5",
                                           "default": "openai/gpt-4o"}})
    slug, _ = inventory.resolve(cfg, "openrouter", "review", tmp_path,
                                opener=lambda req, timeout=None: credits(10, 0.6))
    assert slug == "openai/gpt-5"
    slug, _ = inventory.resolve(cfg, "openrouter", "summarize", tmp_path,
                                opener=lambda req, timeout=None: credits(10, 0.6))
    assert slug == "openai/gpt-4o"


def test_resolve_secrets_file_key_when_env_is_absent(tmp_path, monkeypatch):
    """The key's second source: [install] secrets_file via the injected
    reader - the env var stays unset on purpose."""
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"OPENROUTER_API_KEY={SECRET}\n", encoding="utf-8")
    seen = []

    def reader(path, names):
        seen.append((path, names))
        return SECRET

    def opener(req, timeout=None):
        assert req.get_header("Authorization") == f"Bearer {SECRET}"
        return credits(10, 0.6)

    settings = st(tmp_path, secrets_file=secrets)
    slug, _ = inventory.resolve(lane(), "openrouter", "review", tmp_path,
                                settings=settings, opener=opener,
                                read_secret=reader)
    assert slug == "openai/gpt-5"
    assert seen == [(secrets, {"OPENROUTER_API_KEY"})]


def test_resolve_finds_the_key_via_agentflow_config(tmp_path, monkeypatch):
    """The seam-less path client.ask takes (resolve called positionally,
    settings=None): the install's toml through AGENTFLOW_CONFIG - the channel
    dispatched runs export - locates [install] secrets_file, and the built-in
    dotenv reader (read_secret=None) pulls the key."""
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"OPENROUTER_API_KEY={SECRET}\n", encoding="utf-8")
    toml = tmp_path / "agentflow.toml"
    toml.write_text(f'[install]\nsecrets_file = "{secrets.as_posix()}"\n',
                    encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(toml))

    def opener(req, timeout=None):
        assert req.get_header("Authorization") == f"Bearer {SECRET}"
        return credits(10, 0.6)

    slug, _ = inventory.resolve(lane(), "openrouter", "review", tmp_path,
                                opener=opener)   # no settings, no read_secret
    assert slug == "openai/gpt-5"


def test_a_missing_agentflow_config_key_still_fails_closed(tmp_path,
                                                           monkeypatch):
    """AGENTFLOW_CONFIG names a toml without [install] secrets_file -> no
    key -> hold :free, and no fetch happens."""
    toml = tmp_path / "agentflow.toml"
    toml.write_text("[install]\nstate_dir = \"/somewhere\"\n",
                    encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(toml))

    def opener(req, timeout=None):
        raise AssertionError("credits was called with no key")

    slug, _ = inventory.resolve(lane(), "openrouter", "review", tmp_path,
                                opener=opener)
    assert slug == "nvidia/x:free"


# ---- the usage ledger carries cost_usd ------------------------------------------------

def write_priced_inventory(tmp_path):
    doc = {"fetched_at": "2026-12-09T10:00:00",
           "providers": {"openrouter": {
               "models": [
                   {"id": "openai/gpt-5", "free": False,
                    "pricing": {"prompt": 0.00000125,
                                "completion": 0.00001}},
                   {"id": "nvidia/x:free", "free": True,
                    "pricing": {"prompt": 0.0, "completion": 0.0}}],
               "picks": {"review": "nvidia/x:free"}, "limits": {}}}}
    folder = tmp_path / "free"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "inventory.json").write_text(json.dumps(doc), encoding="utf-8")


def call_row(model, tokens_in=0, tokens_out=0):
    return {"ts": datetime.now().isoformat(timespec="seconds"),
            "provider": "openrouter", "model": model, "kind": "ask",
            "tokens_in": tokens_in, "tokens_out": tokens_out, "ok": True}


def test_a_paid_call_row_records_cost_usd(tmp_path):
    write_priced_inventory(tmp_path)
    usage.record(tmp_path, call_row("openai/gpt-5", tokens_in=2000,
                                    tokens_out=500))
    row = usage.rows(tmp_path)[-1]
    assert row["cost_usd"] == pytest.approx(2000 * 0.00000125
                                            + 500 * 0.00001)


def test_a_free_call_row_records_zero_cost(tmp_path):
    write_priced_inventory(tmp_path)
    usage.record(tmp_path, call_row("nvidia/x:free", tokens_in=2000,
                                    tokens_out=500))
    assert usage.rows(tmp_path)[-1]["cost_usd"] == 0.0


def test_a_caller_supplied_cost_usd_wins_over_the_estimate(tmp_path):
    write_priced_inventory(tmp_path)
    usage.record(tmp_path, dict(call_row("openai/gpt-5", 2000, 500),
                                cost_usd=0.0042))
    assert usage.rows(tmp_path)[-1]["cost_usd"] == pytest.approx(0.0042)


def test_an_unpriced_model_leaves_cost_usd_absent(tmp_path):
    write_priced_inventory(tmp_path)
    usage.record(tmp_path, call_row("acme/not-inventory", 10, 10))
    assert "cost_usd" not in usage.rows(tmp_path)[-1]


def test_credits_rows_carry_no_cost_usd(tmp_path):
    write_priced_inventory(tmp_path)
    usage.record_credits(tmp_path, "openrouter",
                         {"total_credits": 10, "total_usage": 0.6})
    assert "cost_usd" not in usage.latest_credits(tmp_path, "openrouter")


def test_parse_stores_the_catalog_pricing():
    row = inventory._parse_openrouter({"data": [
        {"id": "openai/gpt-5", "context_length": 128000,
         "pricing": {"prompt": "0.00000125", "completion": "0.00001"},
         "architecture": {"modality": "text->text"}},
    ]})[0]
    assert row["pricing"] == {"prompt": 0.00000125, "completion": 0.00001}


# ---- the status line -----------------------------------------------------------------

def test_the_status_line_shows_paid_and_the_balance(tmp_path):
    settings = st(tmp_path, free={"paid_models": {"openrouter": "openai/gpt-5"}})
    usage.record(tmp_path, credits_row(10, 0.60))
    assert budget.status_line(settings) == (
        "openrouter: $9.40 left - paid openai/gpt-5 above the $0.50 floor")


def test_the_status_line_shows_the_free_hold_and_spent_today(tmp_path):
    settings = st(tmp_path, free={"paid_models": {"openrouter": "openai/gpt-5"}})
    usage.record(tmp_path, credits_row(10, 0.40))
    usage.record(tmp_path, credits_row(10, 9.75))   # $0.25 left, $9.35 spent
    assert budget.status_line(settings) == (
        "openrouter: $0.25 left, $9.35 spent today - :free "
        "at/below the $0.50 floor")


def test_the_status_line_is_none_without_a_paid_model(tmp_path):
    settings = st(tmp_path, free={"providers": ["openrouter"]})
    usage.record(tmp_path, credits_row(10, 0.60))
    assert budget.status_line(settings) is None


def test_the_status_line_marks_an_unreadable_balance(tmp_path):
    settings = st(tmp_path, free={"paid_models": {"openrouter": "openai/gpt-5"}})
    line = budget.status_line(settings)             # no reading, no key
    assert "unreadable" in line and ":free" in line
