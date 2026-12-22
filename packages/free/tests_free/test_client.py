import io
import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_free import call_meta, client, model_limits, usage

LANE = {"providers": ["openrouter", "gemini", "groq"],
        "models": {"openrouter": "or-model", "gemini": "g-model", "groq": "gq-model"}}


def st(tmp_path, lane=LANE, secrets_file=None):
    return SimpleNamespace(free=lane, secrets_file=secrets_file, state_dir=tmp_path)


@pytest.fixture(autouse=True)
def no_real_keys(monkeypatch):
    """No test may see a real key from the shell environment."""
    for var in client.KEY_VARS.values():
        monkeypatch.delenv(var, raising=False)


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def chat(text="hi", tokens_in=3, tokens_out=4, finish="stop", cost=None):
    payload = {"choices": [{"message": {"content": text}, "finish_reason": finish}],
               "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out}}
    if cost is not None:
        payload["usage"]["cost"] = cost
    return FakeResponse(payload)


def http_error(code, payload=None):
    body = json.dumps(payload or {}).encode("utf-8")
    return urllib.error.HTTPError("http://x", code, "err", {}, io.BytesIO(body))


def no_network(req, timeout=None):
    raise AssertionError("the test reached the network")


def usage_rows(tmp_path):
    path = tmp_path / "free" / "usage.jsonl"
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]


def test_first_provider_success_returns_text_and_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
    seen = {}

    def opener(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return chat("hello there")

    ok, text, meta = client.ask(LANE, "say hi", kind="ask",
                                settings=st(tmp_path), opener=opener)
    assert ok and text == "hello there"
    assert meta == {"provider": "openrouter", "model": "or-model",
                    "tokens_in": 3, "tokens_out": 4, "cached_in": None,
                    "finish_reason": "stop", "max_tokens_used": 2000,
                    "attempts": 1,
                    "route": ["openrouter", "gemini", "groq"]}
    assert seen["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert seen["auth"] == "Bearer test-or-key"
    assert seen["body"] == {"model": "or-model",
                            "messages": [{"role": "user", "content": "say hi"}],
                            "max_tokens": 2000, "usage": {"include": True}}
    [ev] = usage_rows(tmp_path)
    assert ev["provider"] == "openrouter" and ev["model"] == "or-model"
    assert ev["kind"] == "ask" and ev["tokens_in"] == 3 and ev["tokens_out"] == 4
    assert ev["ok"] is True


def test_a_429_falls_through_to_the_next_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        if "openrouter" in req.full_url:
            raise http_error(429, {"error": {"code": "rate_limit_exceeded"}})
        return chat("from gemini")

    ok, text, meta = client.ask(LANE, "p", kind="verify",
                                settings=st(tmp_path), opener=opener)
    assert ok and text == "from gemini" and meta["provider"] == "gemini"
    assert calls == ["https://openrouter.ai/api/v1/chat/completions",
                     "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"]
    # the failed attempt is in the usage record too
    assert [(r["provider"], r["ok"]) for r in usage_rows(tmp_path)] == [
        ("openrouter", False), ("gemini", True)]


def test_every_provider_failing_returns_false_and_never_raises(tmp_path, monkeypatch):
    for var in client.KEY_VARS.values():
        monkeypatch.setenv(var, "k")

    def opener(req, timeout=None):
        raise urllib.error.URLError("down")

    ok, reason, meta = client.ask(LANE, "p", kind="ask",
                                  settings=st(tmp_path), opener=opener)
    assert not ok and reason == "every free provider exhausted"
    assert meta["provider"] == "groq"                  # the last tried
    assert meta["model"] == "gq-model"
    assert "down" in meta["last_error"]


def test_a_provider_without_a_key_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")        # openrouter and groq have none
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return chat("g")

    ok, text, meta = client.ask(LANE, "p", kind="research",
                                settings=st(tmp_path), opener=opener)
    assert ok and meta["provider"] == "gemini"
    assert calls == ["https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"]
    # no key -> no call -> no usage row for the skipped providers
    assert [r["provider"] for r in usage_rows(tmp_path)] == ["gemini"]


def test_the_key_can_come_from_the_secrets_file(tmp_path, monkeypatch):
    from agentflow_loop import doctor               # the caller injects its reader
    secrets = tmp_path / "secrets.env"
    secrets.write_text("OTHER=x\nGROQ_API_KEY=test-groq-key\n", encoding="utf-8")
    lane = {"providers": ["groq"], "models": {"groq": "gq-model"}}
    seen = {}

    def opener(req, timeout=None):
        seen["auth"] = req.get_header("Authorization")
        return chat("gq")

    ok, text, meta = client.ask(lane, "p", kind="ask",
                                settings=st(tmp_path, lane, secrets_file=secrets),
                                opener=opener, read_secret=doctor.read_secret)
    assert ok and seen["auth"] == "Bearer test-groq-key"


def test_settings_fallback_never_imports_agentflow_loop(monkeypatch):
    """The bare lane namespace is all a missing `settings=` gets - the old code
    reached back into agentflow_loop.config for a real Settings, which is the
    import edge the architecture baseline had to grandfather (Small_Fixes_5 (g))."""
    monkeypatch.delitem(sys.modules, "agentflow_loop", raising=False)
    monkeypatch.delitem(sys.modules, "agentflow_loop.config", raising=False)
    got = client._settings({})
    assert "agentflow_loop" not in sys.modules
    assert vars(got) == {"free": {}, "secrets_file": None, "state_dir": None}


def test_key_with_no_read_secret_seam_is_env_only(tmp_path):
    """Without the injected reader the secrets-file path is skipped entirely -
    a settings that names a secrets_file still resolves env-only, and returns
    None rather than ever raising."""
    secrets = tmp_path / "secrets.env"
    secrets.write_text("GROQ_API_KEY=never-read\n", encoding="utf-8")
    settings = st(tmp_path, secrets_file=secrets)
    assert client._key(settings, "groq") is None
    assert client._key(settings, "groq", read_secret=None) is None


def test_a_budget_refusal_skips_the_provider_before_any_call(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    lane = {"providers": ["openrouter", "gemini"],
            "models": {"openrouter": "or", "gemini": "g"},
            "limits": {"openrouter_requests_per_day": 1}}
    # the day is spent: 0 would mean UNCAPPED now, not refused
    usage.record(tmp_path, {"ts": datetime.now().isoformat(timespec="seconds"),
                            "provider": "openrouter", "model": "or",
                            "kind": "ask", "tokens_in": 0, "tokens_out": 0,
                            "ok": True})
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return chat("g")

    ok, text, meta = client.ask(lane, "p", kind="ask",
                                settings=st(tmp_path, lane), opener=opener)
    assert ok and meta["provider"] == "gemini"
    assert calls == ["https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"]


def test_an_unconfigured_lane_is_a_clean_false(tmp_path):
    ok, reason, meta = client.ask({}, "p", kind="ask",
                                  settings=st(tmp_path), opener=no_network)
    assert not ok and "not configured" in reason
    assert meta == {"provider": None, "model": None}


def test_a_malformed_response_falls_through(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k-gq")

    def opener(req, timeout=None):
        return FakeResponse({"unexpected": True})

    ok, reason, meta = client.ask({"providers": ["groq"], "models": {"groq": "gq"}},
                                  "p", kind="ask", settings=st(tmp_path), opener=opener)
    assert not ok and reason == "every free provider exhausted"
    assert "malformed" in meta["last_error"]


def test_a_response_without_usage_records_zero_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k-gq")

    def opener(req, timeout=None):
        return FakeResponse({"choices": [{"message": {"content": "ok"},
                                         "finish_reason": "stop"}]})

    ok, text, meta = client.ask({"providers": ["groq"], "models": {"groq": "gq"}},
                                "p", kind="ask", settings=st(tmp_path), opener=opener)
    assert ok and meta["tokens_in"] == 0 and meta["tokens_out"] == 0


def write_inventory(tmp_path, provider="openrouter",
                    ids=("live/pick:free",),
                    picks=None):
    doc = {"fetched_at": "2026-09-28T10:00:00",
           "providers": {provider: {
               "models": [{"id": i, "free": True} for i in ids],
               "picks": picks or {"review": ids[0], "summarize": ids[0],
                                  "classify": ids[0]},
               "limits": {}}}}
    folder = tmp_path / "free"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "inventory.json").write_text(json.dumps(doc), encoding="utf-8")


def test_a_vanished_configured_slug_falls_back_to_the_pick(tmp_path, monkeypatch):
    """§3.2/§4 case 3 (router half): a slug the live inventory no longer lists
    routes to the provider's pick for that kind - it must not silently call a
    model the provider stopped serving."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    write_inventory(tmp_path)
    seen = {}

    def opener(req, timeout=None):
        seen["model"] = json.loads(req.data.decode("utf-8"))["model"]
        return chat("via pick")

    lane = {"providers": ["openrouter"], "models": {"openrouter": "gone/slug"}}
    ok, text, meta = client.ask(lane, "p", kind="review",
                                settings=st(tmp_path, lane), opener=opener)
    assert ok and meta["model"] == "live/pick:free" and meta["pick_fallback"] is True
    assert seen["model"] == "live/pick:free"


def test_a_per_kind_models_table_routes_each_kind(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    seen = []

    def opener(req, timeout=None):
        seen.append(json.loads(req.data.decode("utf-8"))["model"])
        return chat("x")

    lane = {"providers": ["groq"],
            "models": {"groq": {"review": "gq-review", "default": "gq-default"}}}
    settings = st(tmp_path, lane)
    client.ask(lane, "p", kind="review", settings=settings, opener=opener)
    client.ask(lane, "p", kind="ask", settings=settings, opener=opener)
    assert seen == ["gq-review", "gq-default"]


def test_an_unknown_kind_falls_to_the_default_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    seen = []

    def opener(req, timeout=None):
        seen.append(json.loads(req.data.decode("utf-8"))["model"])
        return chat("x")

    lane = {"providers": ["groq"],
            "models": {"groq": {"default": "gq-default"}}}
    client.ask(lane, "p", kind="summarize", settings=st(tmp_path, lane), opener=opener)
    assert seen == ["gq-default"]


def test_a_vercel_request_goes_to_the_gateway_with_its_bearer_key(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test-vercel-key")
    seen = {}

    def opener(req, timeout=None):
        if req.full_url.endswith("/credits"):
            # the dollar guard reads the balance before the chat call
            return FakeResponse({"balance": "5", "total_used": "0.25"})
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return chat("from vercel")

    lane = {"providers": ["vercel"], "models": {"vercel": "openai/gpt-5-nano"}}
    ok, text, meta = client.ask(lane, "p", kind="ask",
                                settings=st(tmp_path), opener=opener)
    assert ok and text == "from vercel" and meta["provider"] == "vercel"
    assert seen["url"] == "https://ai-gateway.vercel.sh/v1/chat/completions"
    assert seen["auth"] == "Bearer test-vercel-key"
    assert seen["body"] == {"model": "openai/gpt-5-nano",
                            "messages": [{"role": "user", "content": "p"}],
                            "max_tokens": 2000}


def test_vercel_is_never_called_unless_it_is_in_providers(tmp_path, monkeypatch):
    """A configured gateway key alone is not enough - the provider only runs
    when [free] providers lists it."""
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test-vercel-key")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return chat("g")

    ok, text, meta = client.ask(LANE, "p", kind="ask",
                                settings=st(tmp_path), opener=opener)
    assert ok and meta["provider"] == "groq"
    assert calls == ["https://api.groq.com/openai/v1/chat/completions"]
    assert all("vercel" not in url for url in calls)


def test_request_carries_user_agent_for_groq_and_openrouter(tmp_path, monkeypatch):
    """Cloudflare-fronted providers 403 (1010) urllib's default User-Agent."""
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
    seen = {}

    def opener(req, timeout=None):
        seen[req.full_url] = req.get_header("User-agent")
        return chat("x")

    for provider in ("groq", "openrouter"):
        lane = {"providers": [provider], "models": {provider: "m"}}
        ok, _, _ = client.ask(lane, "p", kind="ask", settings=st(tmp_path), opener=opener)
        assert ok
    assert len(seen) == 2
    assert set(seen.values()) == {client.USER_AGENT}


def test_ask_refuses_when_no_egress_hook(tmp_path, monkeypatch):
    """Fail closed: nothing reaches a provider while no scrub hook is
    registered - the refusal happens before the opener is even touched."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    client.set_egress(None)
    ok, reason, meta = client.ask(LANE, "p", kind="ask",
                                  settings=st(tmp_path), opener=no_network)
    assert not ok and reason == "egress scrub not registered"
    assert meta == {"provider": None, "model": None}
    assert usage_rows(tmp_path) == []           # the refusal writes no usage row


def test_ask_refuses_when_the_hook_raises(tmp_path, monkeypatch):
    """A raising hook is the same refusal - the raw prompt never falls
    through to a provider as a fallback."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")

    def boom(text, settings=None):
        raise RuntimeError("scrub exploded")

    client.set_egress(boom)
    ok, reason, meta = client.ask(LANE, "p", kind="ask",
                                  settings=st(tmp_path), opener=no_network)
    assert not ok and reason == "egress scrub not registered"
    assert meta == {"provider": None, "model": None}


def test_ask_sends_the_hooked_prompt_not_the_raw_one(tmp_path, monkeypatch):
    """The hook's output is the only text the provider - and routing.order -
    ever sees; the raw prompt never leaves the process."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    client.set_egress(lambda text, settings=None: text.replace("SECRET-TEXT", "[x]"))
    from agentflow_free import routing
    routed = []
    real_order = routing.order

    def spy_order(lane_cfg, kind, prompt, settings, **kw):
        routed.append(prompt)
        return real_order(lane_cfg, kind, prompt, settings, **kw)

    monkeypatch.setattr(routing, "order", spy_order)
    seen = {}

    def opener(req, timeout=None):
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return chat("hi")

    ok, text, meta = client.ask(LANE, "the SECRET-TEXT here", kind="ask",
                                settings=st(tmp_path), opener=opener)
    assert ok
    sent = seen["body"]["messages"][0]["content"]
    assert sent == "the [x] here" and "SECRET-TEXT" not in sent
    assert routed == ["the [x] here"]


def test_a_free_slug_truncation_is_retried_at_the_raised_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "reasoner/model:free"}}
    bodies = []
    responses = [chat(None, finish="length"), chat("finished")]

    def opener(req, timeout=None):
        bodies.append(json.loads(req.data.decode("utf-8")))
        return responses.pop(0)

    ok, text, meta = client.ask(lane, "p", kind="review",
                                settings=st(tmp_path, lane), opener=opener)
    assert ok and text == "finished"
    assert [body["max_tokens"] for body in bodies] == [2000, 3000]
    assert meta["max_tokens_used"] == 3000
    assert meta["attempts"] == 2
    key = model_limits.key_for("openrouter", "reasoner/model:free", "review")
    assert model_limits.load_store(tmp_path)[key]["max_tokens"] == 3000


def test_a_free_slug_still_truncated_after_two_retries_is_a_limits_event(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "reasoner/model:free"}}
    calls = []

    def opener(req, timeout=None):
        calls.append(json.loads(req.data.decode("utf-8"))["max_tokens"])
        return chat(None, finish="length")

    ok, reason, meta = client.ask(lane, "p", kind="review",
                                  settings=st(tmp_path, lane), opener=opener)
    assert not ok and reason == "truncated after retries"
    assert calls == [2000, 3000, 4500]
    assert meta["limits_event"] == "truncated"
    assert meta["attempts"] == 3
    key = model_limits.key_for("openrouter", "reasoner/model:free", "review")
    assert model_limits.load_store(tmp_path)[key]["max_tokens"] == 6750


def test_a_paid_slug_truncates_once_and_does_not_raise_the_persisted_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "paid/model"}}
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return chat("partial", finish="length")

    ok, reason, meta = client.ask(lane, "p", kind="review",
                                  settings=st(tmp_path, lane), opener=opener)
    assert not ok and reason == "truncated; paid model not retried"
    assert len(calls) == 1
    assert meta["limits_event"] == "truncated"
    key = model_limits.key_for("openrouter", "paid/model", "review")
    stored = model_limits.load_store(tmp_path)[key]
    assert stored["max_tokens"] == 2000 and stored["truncations"] == 1


def test_a_model_in_backoff_is_skipped_to_the_next_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    key = model_limits.key_for("openrouter", "or-model", "ask")
    held = model_limits.default_entry()
    held["backoff_until"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    model_limits.save_store(tmp_path, {key: held})
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return chat("gemini answer")

    ok, text, meta = client.ask(LANE, "p", kind="ask",
                                settings=st(tmp_path), opener=opener)
    assert ok and text == "gemini answer" and meta["provider"] == "gemini"
    assert calls == ["https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"]


def test_a_model_inside_min_interval_is_skipped_to_the_next_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    key = model_limits.key_for("openrouter", "or-model", "ask")
    held = model_limits.default_entry()
    held["min_interval_s"] = 30
    held["last_update"] = datetime.now(timezone.utc).isoformat()
    model_limits.save_store(tmp_path, {key: held})
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return chat("gemini answer")

    ok, _, meta = client.ask(LANE, "p", kind="ask",
                             settings=st(tmp_path), opener=opener)
    assert ok and meta["provider"] == "gemini"
    assert calls == ["https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"]


def test_empty_and_error_outcomes_return_false_as_limits_events(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "m"}}
    for kind, payload, event in (
            ("ask", chat("  ", finish="stop"), "empty"),
            ("review", chat("answer", finish="unknown"), "error")):
        ok, _, meta = client.ask(lane, "p", kind=kind,
                                 settings=st(tmp_path, lane),
                                 opener=lambda req, timeout=None: payload)
        assert not ok and meta["limits_event"] == event


def test_openrouter_cost_and_finish_reason_land_in_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")

    def opener(req, timeout=None):
        return chat("costed", cost=0.00125)

    ok, _, meta = client.ask({"providers": ["openrouter"], "models": {"openrouter": "m"}},
                             "p", kind="ask", settings=st(tmp_path), opener=opener)
    assert ok
    assert meta["finish_reason"] == "stop"
    assert meta["cost_usd"] == pytest.approx(0.00125)
    assert meta["max_tokens_used"] == 2000


def test_no_state_dir_keeps_the_old_body_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    seen = {}
    lane = {"providers": ["groq"], "models": {"groq": "m"}}
    settings = SimpleNamespace(free=lane, secrets_file=None, state_dir=None)

    def opener(req, timeout=None):
        seen["timeout"] = timeout
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return chat("hi")

    ok, _, _ = client.ask(lane, "p", kind="ask", settings=settings, opener=opener)
    assert ok
    assert seen["timeout"] == client.TIMEOUT_S
    assert seen["body"] == {"model": "m", "messages": [{"role": "user", "content": "p"}]}
    assert not (tmp_path / "free" / "model_limits.json").exists()


def test_an_owner_pin_is_sent_and_never_adapted(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "pinned/model:free"},
            "limits": {"models": {"pinned/model:free": {"max_tokens": 1400, "timeout_s": 90}}}}
    seen = {}

    def opener(req, timeout=None):
        seen["timeout"] = timeout
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return chat(None, finish="length")

    ok, reason, _ = client.ask(lane, "p", kind="review",
                               settings=st(tmp_path, lane), opener=opener)
    assert not ok and reason == "truncated after retries"
    assert seen["timeout"] == 90
    assert seen["body"]["max_tokens"] == 1400
    key = model_limits.key_for("openrouter", "pinned/model:free", "review")
    assert model_limits.load_store(tmp_path)[key]["max_tokens"] == 1400
    ledger = (tmp_path / "free" / "model_limits.jsonl").read_text(encoding="utf-8")
    assert '"reason": "pinned"' in ledger


def test_a_timeout_outcome_raises_the_model_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    lane = {"providers": ["groq"], "models": {"groq": "m"}}

    def opener(req, timeout=None):
        raise TimeoutError("too slow")

    ok, _, meta = client.ask(lane, "p", kind="ask",
                             settings=st(tmp_path, lane), opener=opener)
    assert not ok and meta["limits_event"] == "timeout"
    key = model_limits.key_for("groq", "m", "ask")
    assert model_limits.load_store(tmp_path)[key]["timeout_s"] == pytest.approx(90)


def test_reasoning_effort_is_sent_only_for_openrouter(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    for provider, slug in (("openrouter", "or-model"), ("gemini", "g-model")):
        key = model_limits.key_for(provider, slug, "ask")
        entry = model_limits.default_entry()
        entry["reasoning_effort"] = "low"
        existing = model_limits.load_store(tmp_path)
        existing[key] = entry
        model_limits.save_store(tmp_path, existing)
    bodies = {}

    def opener(req, timeout=None):
        bodies["openrouter" if "openrouter" in req.full_url else "gemini"] = \
            json.loads(req.data.decode("utf-8"))
        if "openrouter" in req.full_url:
            raise urllib.error.URLError("skip to gemini")
        return chat("gemini")

    ok, _, _ = client.ask({"providers": ["openrouter", "gemini"],
                           "models": {"openrouter": "or-model", "gemini": "g-model"}},
                          "p", kind="ask", settings=st(tmp_path), opener=opener)
    assert ok
    assert bodies["openrouter"]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in bodies["gemini"]


def test_no_key_prompt_or_answer_text_enters_the_limits_stores(tmp_path, monkeypatch):
    secret = "sk" + "-or-testsecret-123456"  # built in two parts: not a token-shaped literal
    monkeypatch.setenv("OPENROUTER_API_KEY", secret)

    def opener(req, timeout=None):
        assert req.get_header("Authorization") == f"Bearer {secret}"
        return chat("ANSWER-TEXT")

    lane = {"providers": ["openrouter"], "models": {"openrouter": "m"}}
    ok, _, _ = client.ask(lane, "PROMPT-TEXT", kind="ask",
                          settings=st(tmp_path, lane), opener=opener)
    assert ok
    for name in ("model_limits.json", "model_limits.jsonl"):
        path = tmp_path / "free" / name
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        assert secret not in text
        assert "PROMPT-TEXT" not in text and "ANSWER-TEXT" not in text


def test_a_wrapped_urlerror_timeout_is_classified_as_a_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    lane = {"providers": ["groq"], "models": {"groq": "m"}}

    def opener(req, timeout=None):
        raise urllib.error.URLError(TimeoutError("connect timed out"))

    ok, _, meta = client.ask(lane, "p", kind="ask",
                             settings=st(tmp_path, lane), opener=opener)
    assert not ok and meta["limits_event"] == "timeout"
    key = model_limits.key_for("groq", "m", "ask")
    assert model_limits.load_store(tmp_path)[key]["timeout_s"] == pytest.approx(90)


def test_a_429_is_never_retried_it_backs_off_and_moves_to_the_next_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        if "openrouter" in req.full_url:
            raise http_error(429, {"error": {"message": "slow down"}})
        return chat("gemini answer")

    ok, text, meta = client.ask(LANE, "p", kind="ask", settings=st(tmp_path), opener=opener)
    assert ok and text == "gemini answer"
    assert len(calls) == 2 and "openrouter" in calls[0] and "generativelanguage" in calls[1]
    stored = model_limits.load_store(tmp_path)[model_limits.key_for("openrouter", "or-model", "ask")]
    assert stored["backoff_until"] and stored["_rate_limited_streak"] == 1


def test_an_unavailable_503_is_recorded_and_not_retried(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    lane = {"providers": ["groq"], "models": {"groq": "m"}}
    calls = []

    def opener(req, timeout=None):
        calls.append(1)
        raise http_error(503)

    ok, _, meta = client.ask(lane, "p", kind="ask", settings=st(tmp_path, lane), opener=opener)
    assert not ok and calls == [1] and meta["limits_event"] == "unavailable"


def test_a_truncated_answer_never_reaches_the_usage_ok_count(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "paid/model"}}
    ok, _, _ = client.ask(lane, "p", kind="review", settings=st(tmp_path, lane),
                          opener=lambda req, timeout=None: chat("cut off", finish="length"))
    assert not ok
    assert [row["ok"] for row in usage_rows(tmp_path)] == [False]


def test_a_free_slug_at_the_hard_ceiling_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "reasoner/model:free"}}
    held = model_limits.default_entry()
    held["max_tokens"] = model_limits.HARD_CEILING
    model_limits.save_store(
        tmp_path, {model_limits.key_for("openrouter", "reasoner/model:free", "review"): held})
    calls = []

    def opener(req, timeout=None):
        calls.append(json.loads(req.data.decode("utf-8"))["max_tokens"])
        return chat(None, finish="length")

    ok, reason, meta = client.ask(lane, "p", kind="review", settings=st(tmp_path, lane),
                                  opener=opener)
    assert not ok and reason == "truncated after retries"
    assert calls == [model_limits.HARD_CEILING]
    assert meta["limits_event"] == "truncated"


def test_the_catalog_output_cap_bounds_the_raise(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "reasoner/model:free"}}
    monkeypatch.setattr(client, "_catalog_caps",
                        lambda row: {"max_output": 2500}, raising=True)
    calls = []

    def opener(req, timeout=None):
        calls.append(json.loads(req.data.decode("utf-8"))["max_tokens"])
        return chat(None, finish="length")

    client.ask(lane, "p", kind="review", settings=st(tmp_path, lane), opener=opener)
    assert calls == [2000, 2500]


def test_retries_respect_the_provider_request_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    lane = {"providers": ["openrouter"], "models": {"openrouter": "reasoner/model:free"},
            "limits": {"openrouter_requests_per_day": 1}}
    calls = []

    def opener(req, timeout=None):
        calls.append(1)
        return chat(None, finish="length")

    ok, reason, meta = client.ask(lane, "p", kind="review",
                                  settings=st(tmp_path, lane), opener=opener)
    assert not ok and reason == "truncated after retries"
    assert len(calls) == 1 and meta["limits_event"] == "truncated"


def test_a_groq_slug_adapts_with_no_inventory(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    lane = {"providers": ["groq"], "models": {"groq": "plain-model"}}
    assert not (tmp_path / "free" / "inventory.json").exists()
    bodies = []
    responses = [chat(None, finish="length"), chat("done")]

    def opener(req, timeout=None):
        bodies.append(json.loads(req.data.decode("utf-8"))["max_tokens"])
        return responses.pop(0)

    ok, text, _ = client.ask(lane, "p", kind="review", settings=st(tmp_path, lane), opener=opener)
    assert ok and text == "done" and bodies == [2000, 3000]


def test_a_truncating_provider_does_not_starve_the_next_one(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")

    def opener(req, timeout=None):
        if "openrouter" in req.full_url:
            return chat("cut", finish="length")
        return chat("gemini answer")

    lane = {"providers": ["openrouter", "gemini"],
            "models": {"openrouter": "paid/model", "gemini": "g-model"}}
    ok, text, meta = client.ask(lane, "p", kind="ask", settings=st(tmp_path, lane), opener=opener)
    assert ok and text == "gemini answer" and meta["provider"] == "gemini"


def test_every_provider_failing_keeps_the_truncation_as_the_final_message(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")

    def opener(req, timeout=None):
        if "openrouter" in req.full_url:
            return chat("cut", finish="length")
        raise http_error(500)

    lane = {"providers": ["openrouter", "gemini"],
            "models": {"openrouter": "paid/model", "gemini": "g-model"}}
    ok, reason, meta = client.ask(lane, "p", kind="ask", settings=st(tmp_path, lane), opener=opener)
    assert not ok and reason == "truncated; paid model not retried"
    assert meta["limits_event"] == "truncated" and meta["provider"] == "openrouter"


def test_an_unwritable_store_still_carries_the_raised_limit_into_the_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    lane = {"providers": ["groq"], "models": {"groq": "m"}}

    def no_save(state_dir, data):
        raise OSError("read-only")

    monkeypatch.setattr(model_limits, "save_store", no_save)
    bodies = []

    def opener(req, timeout=None):
        bodies.append(json.loads(req.data.decode("utf-8"))["max_tokens"])
        return chat(None, finish="length")

    ok, reason, _ = client.ask(lane, "p", kind="review", settings=st(tmp_path, lane), opener=opener)
    assert not ok and reason == "truncated after retries"
    assert bodies == [2000, 3000, 4500]


# ---- usage-row failure detail and attribution -----------------------------------

@pytest.mark.parametrize("code,klass", [
    (400, "bad_request"), (401, "auth"), (403, "auth"), (404, "not_found"),
    (408, "timeout"), (429, "rate_limit"), (500, "server"), (503, "server"),
])
def test_an_http_failure_row_carries_class_and_status_only(tmp_path, monkeypatch, code, klass):
    """A failing row gets error_class/http_status/caller/repo - and the raw
    file never holds the provider's message, the prompt or the key."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")

    def opener(req, timeout=None):
        raise http_error(code, {"error": {"message": "User not found (user_abc123def)"}})

    ok, _, _ = client.ask(LANE, "PROMPT-BODY", kind="ask",
                          settings=st(tmp_path), opener=opener,
                          repo="OpenRepo", caller="unit.step")
    assert not ok
    row = usage_rows(tmp_path)[0]
    assert row["ok"] is False
    assert row["error_class"] == klass and row["http_status"] == code
    assert row["caller"] == "unit.step" and row["repo"] == "OpenRepo"
    raw = (tmp_path / "free" / "usage.jsonl").read_text(encoding="utf-8")
    for secret in ("PROMPT-BODY", "user_abc123def", "test-or-key", "User not found"):
        assert secret not in raw


def test_a_429s_persisted_detail_is_redacted(tmp_path, monkeypatch):
    """limits.on_429 persists the provider's message - account-shaped ids in
    it are masked before they land in limits.json."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")

    def opener(req, timeout=None):
        raise http_error(429, {"error": {"message": "User not found (user_abc123def)"}})

    client.ask(LANE, "p", kind="ask", settings=st(tmp_path), opener=opener)
    limits_file = tmp_path / "free" / "limits.json"
    assert limits_file.exists()
    text = limits_file.read_text(encoding="utf-8")
    assert "user_abc123def" not in text and "user_[redacted]" in text


def test_a_non_http_failure_is_classed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")

    def opener(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    ok, _, _ = client.ask(LANE, "p", kind="ask", settings=st(tmp_path), opener=opener)
    assert not ok
    [row] = usage_rows(tmp_path)
    assert row["error_class"] == "network" and "http_status" not in row


def test_a_timeout_failure_is_classed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")

    def opener(req, timeout=None):
        raise TimeoutError("timed out")

    ok, _, _ = client.ask(LANE, "p", kind="ask", settings=st(tmp_path), opener=opener)
    assert not ok
    [row] = usage_rows(tmp_path)
    assert row["error_class"] == "timeout"


def test_an_empty_200_records_the_limits_event_class(tmp_path, monkeypatch):
    """A 200 with null content and no reasoning classifies as `empty` - the
    row's error_class, not a raw body."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")

    def opener(req, timeout=None):
        return FakeResponse({"choices": [{"message": {"content": None},
                                          "finish_reason": "stop"}]})

    ok, _, _ = client.ask(LANE, "p", kind="ask", settings=st(tmp_path), opener=opener)
    assert not ok
    [row] = usage_rows(tmp_path)
    assert row["error_class"] in ("empty", "null_content") and row["ok"] is False


def test_the_repo_label_comes_from_the_scope_when_no_kwarg(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    with call_meta.repo_scope("ScopedRepo"):
        ok, _, _ = client.ask(LANE, "p", kind="ask",
                              settings=st(tmp_path), opener=lambda req, timeout=None: chat())
    assert ok
    [row] = usage_rows(tmp_path)
    assert row["repo"] == "ScopedRepo"


def test_an_explicit_repo_kwarg_beats_the_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    with call_meta.repo_scope("ScopedRepo"):
        client.ask(LANE, "p", kind="ask", settings=st(tmp_path),
                   opener=lambda req, timeout=None: chat(), repo="KwargRepo")
    [row] = usage_rows(tmp_path)
    assert row["repo"] == "KwargRepo"


def test_the_default_caller_is_the_calling_module_dot_function(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    client.ask(LANE, "p", kind="ask", settings=st(tmp_path),
               opener=lambda req, timeout=None: chat())
    [row] = usage_rows(tmp_path)
    assert row["caller"].startswith("test_client.")


def test_a_successful_row_carries_no_error_detail(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    ok, _, _ = client.ask(LANE, "p", kind="ask", settings=st(tmp_path),
                          opener=lambda req, timeout=None: chat())
    assert ok
    [row] = usage_rows(tmp_path)
    assert "error_class" not in row and "http_status" not in row
