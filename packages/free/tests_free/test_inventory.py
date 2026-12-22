"""Smart Inventory §3.1-3.2: per-provider list parsing, free marking, non-chat
exclusion, deterministic picks, the snapshot file, and resolve/vanished."""

import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

from agentflow_free import client, inventory


@pytest.fixture(autouse=True)
def no_real_keys(monkeypatch):
    for var in client.KEY_VARS.values():
        monkeypatch.delenv(var, raising=False)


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


OPENROUTER_PAYLOAD = {"data": [
    {"id": "google/gemini-2.0-flash-exp:free", "context_length": 1000000,
     "pricing": {"prompt": "0", "completion": "0"},
     "architecture": {"modality": "text->text",
                      "input_modalities": ["text"], "output_modalities": ["text"]},
     "supported_parameters": ["tools"], "created": 1738000000},
    {"id": "deepseek/deepseek-chat:free", "context_length": 64000,
     "pricing": {"prompt": "0", "completion": "0"}, "created": 1740000000},
    {"id": "openai/gpt-4o", "context_length": 128000,
     "pricing": {"prompt": "2.50", "completion": "10.00"}, "created": 1730000000},
    {"id": "google/lyria-2", "pricing": {"prompt": "0", "completion": "0"},
     "architecture": {"output_modalities": ["audio"]}},
    {"id": "meta-llama/llama-guard-3-11b", "context_length": 128000,
     "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "openai/dall-e-3", "pricing": {"prompt": "0", "completion": "0"},
     "architecture": {"modality": "text->image"}},
    {"id": "thenlper/gte-large", "pricing": {"prompt": "0", "completion": "0"},
     "architecture": {"modality": "text->embeddings"}},
]}

GROQ_PAYLOAD = {"data": [
    {"id": "llama-3.3-70b-versatile", "owned_by": "Meta", "context_window": 131072,
     "created": 1730000000},
    {"id": "whisper-large-v3", "owned_by": "OpenAI"},
    {"id": "llama-prompt-guard-2-86m", "owned_by": "Meta"},
    {"id": "playai-tts", "owned_by": "PlayAI"},
]}

GEMINI_PAYLOAD = {"models": [
    {"name": "models/gemini-2.5-flash", "inputTokenLimit": 1048576,
     "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-2.5-flash-tts",
     "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-embedding-001",
     "supportedGenerationMethods": ["embedContent"]},
]}


# ---- §4 case 1: parse each provider's shape, mark free, drop non-chat ------------------

def test_openrouter_parse_marks_only_double_zero_free_and_drops_non_chat():
    models = inventory._parse_openrouter(OPENROUTER_PAYLOAD)
    by_id = {m["id"]: m for m in models}
    assert by_id["google/gemini-2.0-flash-exp:free"]["free"] is True
    assert by_id["google/gemini-2.0-flash-exp:free"]["tools"] is True
    assert by_id["deepseek/deepseek-chat:free"]["free"] is True
    assert by_id["openai/gpt-4o"]["free"] is False
    # audio-out, guard classifier, image-out, embeddings - all dropped
    for gone in ("google/lyria-2", "meta-llama/llama-guard-3-11b",
                 "openai/dall-e-3", "thenlper/gte-large"):
        assert gone not in by_id


def test_groq_parse_marks_all_free_and_drops_audio_and_guard():
    models = inventory._parse_groq(GROQ_PAYLOAD)
    by_id = {m["id"]: m for m in models}
    assert by_id == {"llama-3.3-70b-versatile": by_id["llama-3.3-70b-versatile"]}
    assert by_id["llama-3.3-70b-versatile"]["free"] is True
    assert by_id["llama-3.3-70b-versatile"]["context"] == 131072


def test_gemini_parse_requires_generatecontent_and_marks_free_tier():
    models = inventory._parse_gemini(GEMINI_PAYLOAD)
    ids = [m["id"] for m in models]
    assert ids == ["gemini-2.5-flash"]          # tts and embeddings drop out
    assert models[0]["free"] is True and models[0]["context"] == 1048576


def test_vercel_parse_marks_only_zero_priced_free():
    payload = {"data": [
        {"id": "v/free-chat", "pricing": {"input": "0", "output": "0"}},
        {"id": "v/paid-chat", "pricing": {"input": "0.5", "output": "1.5"}},
    ]}
    by_id = {m["id"]: m for m in inventory._parse_vercel(payload)}
    assert by_id["v/free-chat"]["free"] is True
    assert by_id["v/paid-chat"]["free"] is False


# ---- §4 case 2: picks are deterministic for a fixture -----------------------------------

def test_picks_are_deterministic_for_a_fixed_list():
    models = inventory._parse_openrouter(OPENROUTER_PAYLOAD)
    picks1 = inventory.picks_for(models)
    picks2 = inventory.picks_for(list(reversed(models)))
    assert picks1 == picks2
    for kind in inventory.KINDS:
        assert picks1[kind] in {m["id"] for m in models if m["free"]}
    # the big-context tool-capable google slug beats the small one on review
    assert picks1["review"] == "google/gemini-2.0-flash-exp:free"


def test_picks_read_the_scorecard():
    models = [{"id": "a/x", "context": 1000, "free": True, "tools": False},
              {"id": "b/y", "context": 1000, "free": True, "tools": False}]
    picks = inventory.picks_for(models, card={"a/x": {"pass": 4, "fail": 1},
                                              "b/y": {"pass": 0, "fail": 3}},
                                vendors=frozenset())
    assert all(p == "a/x" for p in picks.values())


# ---- refresh writes the §3.1 schema ------------------------------------------------------

def lane():
    return {"providers": ["openrouter", "groq", "gemini"],
            "models": {"openrouter": "old/gone:free"}}


def responder(routes):
    calls = []

    def opener(req, timeout=None):
        url = req.full_url
        calls.append(url)
        for frag, payload in routes.items():
            if frag in url:
                return FakeResponse(payload)
        raise AssertionError(f"unrouted fetch {url}")
    opener.calls = calls
    return opener


def test_refresh_writes_the_schema_and_learns_openrouter_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-secret-key")
    monkeypatch.setenv("GROQ_API_KEY", "gq-secret-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-secret-key")
    opener = responder({
        "openrouter.ai/api/v1/models": OPENROUTER_PAYLOAD,
        "openrouter.ai/api/v1/key": {"data": {"free_model_daily_requests": 1000,
                                              "limit_remaining": 980}},
        "api.groq.com": GROQ_PAYLOAD,
        "generativelanguage.googleapis.com/v1beta/models": GEMINI_PAYLOAD,
    })
    doc = inventory.refresh(lane(), tmp_path, settings=st(tmp_path), opener=opener)
    raw = json.loads((tmp_path / "free" / "inventory.json").read_text())
    assert raw["fetched_at"] and sorted(doc["providers"]) == ["gemini", "groq",
                                                            "openrouter"]
    prov = raw["providers"]
    assert set(prov) == {"openrouter", "groq", "gemini"}
    assert all("id" in m and "free" in m for e in prov.values()
               for m in e["models"])
    assert prov["openrouter"]["limits"]["requests_per_day"] == 1000
    assert prov["openrouter"]["limits"]["source"] == "GET /api/v1/key"
    assert set(prov["groq"]["picks"]) == {"review", "summarize", "classify"}
    # keys never reach the file
    written = (tmp_path / "free" / "inventory.json").read_text()
    for secret in ("or-secret-key", "gq-secret-key", "gm-secret-key"):
        assert secret not in written
    # the openrouter /key fetch happened
    assert any("api/v1/key" in u for u in opener.calls)
    # ...and its cap landed in the limits store (§3.3)
    from agentflow_free import limits
    assert limits.learned_cap(tmp_path, "openrouter") == 1000


def st(tmp_path, lane_cfg=None):
    return SimpleNamespace(free=lane_cfg or lane(), secrets_file=None, state_dir=tmp_path)


def test_a_provider_error_lands_in_errors_not_in_other_providers(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("GROQ_API_KEY", "k")

    def opener(req, timeout=None):
        if "openrouter" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 500, "err", {},
                                         io.BytesIO(b"{}"))
        return FakeResponse(GROQ_PAYLOAD)

    doc = inventory.refresh({"providers": ["openrouter", "groq"]}, tmp_path,
                            settings=st(tmp_path), opener=opener)
    assert "openrouter" not in doc["providers"]
    assert "groq" in doc["providers"]
    assert any("openrouter: HTTP 500" == e for e in doc["errors"])


# ---- §3.4 routing: per-kind config, pick fallback, vanished -------------------------------

def write_inventory(tmp_path):
    doc = {"fetched_at": "2026-09-28T10:00:00",
           "providers": {"openrouter": {
               "models": [{"id": "live/review-model:free", "free": True},
                          {"id": "live/other:free", "free": True}],
               "picks": {"review": "live/review-model:free",
                         "summarize": "live/other:free",
                         "classify": "live/other:free"},
               "limits": {}}}}
    folder = tmp_path / "free"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "inventory.json").write_text(json.dumps(doc), encoding="utf-8")


def test_resolve_uses_the_configured_slug_when_it_is_in_the_inventory(tmp_path):
    write_inventory(tmp_path)
    lane_cfg = {"providers": ["openrouter"],
                "models": {"openrouter": "live/review-model:free"}}
    slug, fell_back = inventory.resolve(lane_cfg, "openrouter", "review", tmp_path)
    assert slug == "live/review-model:free" and fell_back is False


def test_resolve_falls_back_to_the_kind_pick_when_the_slug_vanished(tmp_path):
    write_inventory(tmp_path)
    lane_cfg = {"providers": ["openrouter"],
                "models": {"openrouter": "old/gone:free"}}
    slug, fell_back = inventory.resolve(lane_cfg, "openrouter", "review", tmp_path)
    assert slug == "live/review-model:free" and fell_back is True
    # a different kind takes its own pick
    slug, _ = inventory.resolve(lane_cfg, "openrouter", "classify", tmp_path)
    assert slug == "live/other:free"


def test_resolve_per_kind_config_entry_wins_over_the_pick(tmp_path):
    write_inventory(tmp_path)
    lane_cfg = {"providers": ["openrouter"],
                "models": {"openrouter": {"review": "live/other:free",
                                          "default": "live/review-model:free"}}}
    slug, fell_back = inventory.resolve(lane_cfg, "openrouter", "review", tmp_path)
    assert slug == "live/other:free" and fell_back is False
    slug, _ = inventory.resolve(lane_cfg, "openrouter", "summarize", tmp_path)
    assert slug == "live/review-model:free"


def test_no_inventory_means_the_configured_slug_stands(tmp_path):
    lane_cfg = {"providers": ["openrouter"], "models": {"openrouter": "any/slug"}}
    slug, fell_back = inventory.resolve(lane_cfg, "openrouter", "review", tmp_path)
    assert slug == "any/slug" and fell_back is False


def test_vanished_lists_only_dead_slugs(tmp_path):
    write_inventory(tmp_path)
    lane_cfg = {"providers": ["openrouter"],
                "models": {"openrouter": {"default": "old/gone:free",
                                          "review": "live/review-model:free"}}}
    gone = inventory.vanished(lane_cfg, tmp_path)
    assert gone == [("openrouter", "old/gone:free", "live/review-model:free")]
