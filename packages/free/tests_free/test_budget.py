import json
import urllib.error
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_free import budget, usage


@pytest.fixture(autouse=True)
def no_real_gateway_key(monkeypatch):
    """No test may see a real gateway key from the shell environment."""
    monkeypatch.delenv("AI_GATEWAY_API_KEY", raising=False)


def st(tmp_path, limits=None):
    return SimpleNamespace(free={"limits": limits or {}}, state_dir=tmp_path)


def event(provider, tokens_in=0, tokens_out=0, ts=None):
    return {"ts": ts or datetime.now().isoformat(timespec="seconds"),
            "provider": provider, "model": "m", "kind": "ask",
            "tokens_in": tokens_in, "tokens_out": tokens_out, "ok": True}


def test_no_limit_configured_uses_the_default_cap(tmp_path):
    """Absent [free.limits] fails closed on the conservative defaults: still
    open under them, refused at them (test_limits.test_absent_limit_fails_closed
    covers the refusal)."""
    settings = st(tmp_path)
    assert budget.effective_cap(settings, "groq") == (100000, "default")
    assert budget.effective_cap(settings, "openrouter") == (50, "default")
    assert budget.gate(settings, "groq") == (True, "")
    assert budget.gate(settings, "openrouter") == (True, "")


def test_request_cap_trips_at_the_daily_count(tmp_path):
    settings = st(tmp_path, {"openrouter_requests_per_day": 2})
    usage.record(tmp_path, event("openrouter"))
    assert budget.gate(settings, "openrouter") == (True, "")
    usage.record(tmp_path, event("openrouter"))
    ok, reason = budget.gate(settings, "openrouter")
    assert not ok and "openrouter" in reason and "2/2" in reason


def test_groq_is_counted_in_tokens_not_requests(tmp_path):
    settings = st(tmp_path, {"groq_tokens_per_day": 10})
    usage.record(tmp_path, event("groq", tokens_in=4, tokens_out=4))
    assert budget.gate(settings, "groq") == (True, "")
    usage.record(tmp_path, event("groq", tokens_in=1, tokens_out=1))
    ok, reason = budget.gate(settings, "groq")
    assert not ok and "10/10 tokens" in reason


def test_a_cap_on_one_provider_does_not_gate_another(tmp_path):
    settings = st(tmp_path, {"openrouter_requests_per_day": 1})
    usage.record(tmp_path, event("openrouter"))
    assert budget.gate(settings, "gemini") == (True, "")


def test_yesterdays_rows_do_not_count(tmp_path):
    settings = st(tmp_path, {"gemini_requests_per_day": 1})
    usage.record(tmp_path, event("gemini",
                                 ts=(datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")))
    assert budget.gate(settings, "gemini") == (True, "")


def test_an_unreadable_cap_falls_back_to_the_default(tmp_path):
    """A mistyped [free.limits] value never opens the lane: it falls through
    to learned/default like an absent key."""
    settings = st(tmp_path, {"groq_tokens_per_day": "lots"})
    assert budget.effective_cap(settings, "groq") == (100000, "default")
    assert budget.gate(settings, "groq") == (True, "")


# --- vercel: the dollar guard over the gateway's own /credits ----------------

BASE = "https://ai-gateway.vercel.sh/v1"


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def credits(total_used, balance="5"):
    return FakeResponse({"balance": balance, "total_used": str(total_used)})


def credits_row(total_used, minutes_ago=0):
    return {"ts": (datetime.now() - timedelta(minutes=minutes_ago)
                   ).isoformat(timespec="seconds"),
            "provider": "vercel", "model": "", "kind": "credits",
            "tokens_in": 0, "tokens_out": 0, "ok": True,
            "balance": "5", "total_used": str(total_used)}


def test_vercel_passes_under_the_spend_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "vk")
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        assert req.get_header("Authorization") == "Bearer vk"
        return credits("1.25")

    ok, why = budget.gate(st(tmp_path), "vercel", opener=opener, base_url=BASE)
    assert (ok, why) == (True, "")
    assert calls == [f"{BASE}/credits"]
    # the reading was cached to the lane's usage store
    assert usage.latest_credits(tmp_path, "vercel")["total_used"] == "1.25"


def test_vercel_refuses_at_the_spend_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "vk")
    settings = st(tmp_path)
    settings.free["vercel_max_spend_usd"] = 4.00

    def opener(req, timeout=None):
        return credits("4.00")

    ok, why = budget.gate(settings, "vercel", opener=opener, base_url=BASE)
    assert not ok and "vercel" in why and "$4.00" in why


def test_vercel_uses_the_default_cap_and_the_limits_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "vk")
    # default 4.00: 4.10 used refuses with no cap configured at all
    ok, _ = budget.gate(st(tmp_path), "vercel",
                        opener=lambda req, timeout=None: credits("4.10"),
                        base_url=BASE)
    assert not ok
    # the same key read from [free.limits] also caps
    settings = st(tmp_path, {"vercel_max_spend_usd": 2.00})
    ok, why = budget.gate(settings, "vercel",
                          opener=lambda req, timeout=None: credits("2.50"),
                          base_url=BASE)
    assert not ok and "$2.00" in why


def test_a_failed_credits_call_refuses_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "vk")

    def opener(req, timeout=None):
        raise urllib.error.URLError("gateway down")

    ok, why = budget.gate(st(tmp_path), "vercel", opener=opener, base_url=BASE)
    assert not ok and "vercel" in why and "refusing" in why


def test_no_gateway_key_refuses_before_any_credits_call(tmp_path):
    def opener(req, timeout=None):
        raise AssertionError("credits was called with no key")

    ok, why = budget.gate(st(tmp_path), "vercel", opener=opener, base_url=BASE)
    assert not ok and "AI_GATEWAY_API_KEY" in why


def test_the_credits_read_is_cached_for_ten_minutes(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "vk")
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return credits("0.50")

    settings = st(tmp_path)
    assert budget.gate(settings, "vercel", opener=opener, base_url=BASE) == (True, "")
    assert budget.gate(settings, "vercel", opener=opener, base_url=BASE) == (True, "")
    assert calls == [f"{BASE}/credits"]          # the second gate used the cache
    # a reading older than the TTL is re-fetched, even when it would have refused
    usage.record(tmp_path, credits_row("9.99", minutes_ago=11))
    ok, _ = budget.gate(settings, "vercel", opener=opener, base_url=BASE)
    assert ok and calls == [f"{BASE}/credits"] * 2


def test_the_credit_status_line_reads_the_cached_balance(tmp_path):
    settings = st(tmp_path)
    settings.free["providers"] = ["vercel"]
    usage.record(tmp_path, credits_row("1.25"))
    assert budget.status_line(settings) == "vercel: $1.25 used of $4.00 cap"
    settings.free["vercel_max_spend_usd"] = 2.50
    assert budget.status_line(settings) == "vercel: $1.25 used of $2.50 cap"


def test_the_status_line_is_none_when_vercel_is_not_a_provider(tmp_path):
    settings = st(tmp_path)
    usage.record(tmp_path, credits_row("1.25"))
    assert budget.status_line(settings) is None
