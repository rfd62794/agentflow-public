"""Smart Inventory §3.3: learned caps, provider pacing, 429 exhaustion."""

import io
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_free import budget, client, limits, usage


@pytest.fixture(autouse=True)
def no_real_keys(monkeypatch):
    for var in client.KEY_VARS.values():
        monkeypatch.delenv(var, raising=False)


def st(tmp_path, lane=None):
    lane = lane or {"providers": ["openrouter"], "models": {"openrouter": "m"}}
    return SimpleNamespace(free=lane, secrets_file=None, state_dir=tmp_path)


class FakeResponse:
    def __init__(self, payload, headers=None):
        self._payload = payload
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def chat(headers=None):
    return FakeResponse({"choices": [{"message": {"content": "hi"},
                                     "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
                        headers=headers)


def http_429(detail="", headers=None):
    body = json.dumps({"error": {"code": 429, "message": detail}}).encode("utf-8")
    return urllib.error.HTTPError("http://x", 429, "err", headers or {},
                                  io.BytesIO(body))


def usage_rows(tmp_path):
    path = tmp_path / "free" / "usage.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


# ---- §4 case 4: OpenRouter /key limit is used as the cap ---------------------------------

def test_openrouter_learned_cap_gates_at_99_percent(tmp_path):
    """A measured 50/day cap gates the 50th call at 49 used (99% of measured)."""
    limits.learn_cap(tmp_path, "openrouter", 50, source="GET /api/v1/key")
    cap, source = budget.effective_cap(st(tmp_path), "openrouter")
    assert cap == 49 and source == "GET /api/v1/key"
    # 49 requests used today -> the gate refuses
    for _ in range(49):
        usage.record(tmp_path, {"ts": datetime.now().isoformat(timespec="seconds"),
                                "provider": "openrouter", "model": "m", "kind": "ask",
                                "tokens_in": 0, "tokens_out": 0, "ok": True})
    ok, why = budget.gate(st(tmp_path), "openrouter")
    assert not ok and "daily limit" in why


def test_configured_cap_wins_over_the_learned_one(tmp_path):
    limits.learn_cap(tmp_path, "openrouter", 1000, source="GET /api/v1/key")
    settings = st(tmp_path, {"providers": ["openrouter"], "models": {"openrouter": "m"},
                             "limits": {"openrouter_requests_per_day": 7}})
    assert budget.effective_cap(settings, "openrouter") == (7, "configured")


def test_openrouter_probe_refreshes_the_cap_every_50_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    key_calls = []

    def opener(req, timeout=None):
        if req.full_url.endswith("/key"):
            key_calls.append(req.full_url)
            return FakeResponse({"data": {"free_model_daily_requests": 1000}})
        return chat()

    settings = st(tmp_path)
    for _ in range(49):
        ok, _, _ = client.ask({"providers": ["openrouter"], "models": {"openrouter": "m"}},
                              "p", kind="ask", settings=settings, opener=opener)
        assert ok
    assert key_calls == []                       # not yet - the 50th call probes
    ok, _, _ = client.ask({"providers": ["openrouter"], "models": {"openrouter": "m"}},
                          "p", kind="ask", settings=settings, opener=opener)
    assert ok and len(key_calls) == 1
    assert limits.learned_cap(tmp_path, "openrouter") == 1000


# ---- §4 case 5: Groq headers are recorded and paced ----------------------------------------

GROQ_HEADERS = {"x-ratelimit-limit-requests": "30",
                "x-ratelimit-remaining-requests": "0",
                "x-ratelimit-reset-requests": "45s",
                "x-ratelimit-limit-tokens": "6000",
                "x-ratelimit-remaining-tokens": "1200",
                "x-ratelimit-reset-tokens": "0.1s"}


def test_groq_headers_land_in_usage_and_pace_the_next_call(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return chat(headers=GROQ_HEADERS)

    lane = {"providers": ["groq"], "models": {"groq": "gq-model"}}
    settings = st(tmp_path, lane)
    ok, _, _ = client.ask(lane, "p", kind="ask", settings=settings, opener=opener)
    assert ok
    # recorded on the usage row...
    [row] = usage_rows(tmp_path)
    assert row["ratelimit"]["x-ratelimit-remaining-requests"] == "0"
    # ...and paced: requests are zeroed, reset 45s out -> the next call is refused
    assert limits.pace_seconds(tmp_path, "groq") > 0
    ok, reason, meta = client.ask(lane, "p", kind="ask", settings=settings, opener=opener)
    assert not ok and "paced" in meta["last_error"]
    assert len(calls) == 1                        # the paced call never hit the wire


def test_pace_expires_after_the_reset_window(tmp_path):
    at = datetime.now().astimezone() - timedelta(seconds=120)
    limits.note_rate_headers(tmp_path, "groq",
                             {"x-ratelimit-remaining-requests": "0",
                              "x-ratelimit-reset-requests": "45s"}, now=at)
    assert limits.pace_seconds(tmp_path, "groq") == 0.0


def test_duration_strings_parse(tmp_path):
    assert limits._duration_seconds("45s") == 45.0
    assert limits._duration_seconds("2m30s") == 150.0
    assert limits._duration_seconds("100ms") == pytest.approx(0.1)


# ---- §4 case 6: a Gemini daily 429 exhausts the model until Pacific midnight ---------------

def test_gemini_daily_429_marks_exhausted_until_pacific_midnight(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    detail = "You exceeded your current quota (GenerateRequestsPerDayPerProjectAndModel)"

    def opener(req, timeout=None):
        raise http_429(detail)

    lane = {"providers": ["gemini"], "models": {"gemini": "gemini-2.5-flash"}}
    settings = st(tmp_path, lane)
    ok, _, _ = client.ask(lane, "p", kind="ask", settings=settings, opener=opener)
    assert not ok
    until = limits.exhausted_until(tmp_path, "gemini", "gemini-2.5-flash")
    assert until is not None
    utc = until.astimezone(timezone.utc)
    pacific_local = utc + limits._pacific_offset(utc)
    assert (pacific_local.hour, pacific_local.minute) == (0, 0)     # the Pacific day boundary
    # the gate refuses while the marker is live...
    ok, why = budget.gate(settings, "gemini", model="gemini-2.5-flash")
    assert not ok and "exhausted" in why
    # ...and opens again after it
    ok, _ = budget.gate(settings, "gemini", model="gemini-2.5-flash",
                        now=until + timedelta(minutes=1))
    assert ok
    # a different gemini model is NOT exhausted by this marker
    assert limits.exhausted_until(tmp_path, "gemini", "gemini-2.0-flash") is None


def test_a_minute_429_backs_off_sixty_seconds_not_the_day(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")

    def opener(req, timeout=None):
        raise http_429("rate_limit_exceeded: tokens per minute")

    lane = {"providers": ["groq"], "models": {"groq": "gq"}}
    settings = st(tmp_path, lane)
    ok, _, _ = client.ask(lane, "p", kind="ask", settings=settings, opener=opener)
    assert not ok
    until = limits.exhausted_until(tmp_path, "groq", "gq")
    assert until is not None
    assert until - datetime.now().astimezone() < timedelta(minutes=2)


def test_429_classification():
    assert limits.classify_429("GenerateRequestsPerDayPerProjectAndModel") == "daily"
    assert limits.classify_429("daily quota exceeded") == "daily"
    assert limits.classify_429("tokens per minute") == "minute"
    assert limits.classify_429("please retry after 5s") == "minute"
    assert limits.classify_429("") == "other"


# ---- fail closed: an absent [free.limits] caps at the built-in defaults --------------

def _ask_row(provider, tokens_in=0, tokens_out=0):
    return {"ts": datetime.now().isoformat(timespec="seconds"),
            "provider": provider, "model": "m", "kind": "ask",
            "tokens_in": tokens_in, "tokens_out": tokens_out, "ok": True}


def test_absent_limit_fails_closed(tmp_path):
    """No [free.limits] key -> the conservative built-in caps gate the lane."""
    settings = st(tmp_path)
    assert budget.effective_cap(settings, "openrouter") == (50, "default")
    assert budget.effective_cap(settings, "gemini") == (100, "default")
    assert budget.effective_cap(settings, "groq") == (100000, "default")
    # and the gate really refuses at the default - silence is not a free run
    for _ in range(50):
        usage.record(tmp_path, _ask_row("openrouter"))
    ok, why = budget.gate(settings, "openrouter")
    assert not ok and "50/50" in why
    usage.record(tmp_path, _ask_row("groq", tokens_in=60_000, tokens_out=40_000))
    ok, why = budget.gate(settings, "groq")
    assert not ok and "100000/100000 tokens" in why


def test_explicit_zero_is_the_only_uncapped(tmp_path):
    lane = {"providers": ["openrouter"], "models": {"openrouter": "m"},
            "limits": {"openrouter_requests_per_day": 0}}
    settings = st(tmp_path, lane)
    assert budget.effective_cap(settings, "openrouter") == (None, "uncapped")
    for _ in range(60):                          # past the 50 default: still open
        usage.record(tmp_path, _ask_row("openrouter"))
    assert budget.gate(settings, "openrouter") == (True, "")


def test_learned_cap_below_the_default_still_applies_at_99(tmp_path):
    limits.learn_cap(tmp_path, "gemini", 50, source="429")
    assert budget.effective_cap(st(tmp_path), "gemini") == (49, "429")


def test_learned_cap_above_the_default_loses_to_it(tmp_path):
    limits.learn_cap(tmp_path, "openrouter", 1000, source="GET /api/v1/key")
    assert budget.effective_cap(st(tmp_path), "openrouter") == (50, "default")


def test_a_provider_the_table_does_not_name_stays_untracked(tmp_path):
    assert budget.effective_cap(st(tmp_path), "moonshot") == (None, None)
