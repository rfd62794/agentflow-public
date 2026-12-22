"""routing.order + the client.ask seam (Free_Provider_Routing).

Fakes only: injected inventory docs, counts and caps dicts; the exhaustion
test marks a real limits.json under tmp_path; the ask tests use
test_client's fake-opener convention so no provider is ever called for real.
"""

import io
import json
import urllib.error
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_free import client, limits, outcomes, routing, usage

LANE = {"providers": ["openrouter", "gemini", "groq"],
        "models": {"openrouter": "or-model", "gemini": "g-model",
                   "groq": "gq-model"}}


def st(tmp_path, lane=LANE):
    return SimpleNamespace(free=lane, secrets_file=None, state_dir=tmp_path)


@pytest.fixture(autouse=True)
def no_real_keys(monkeypatch):
    for var in client.KEY_VARS.values():
        monkeypatch.delenv(var, raising=False)


def empty_inventory():
    return {}


def zero_counts():
    return {}


def zero_caps():
    return {}


def test_route_order_and_defaults(tmp_path):
    """No [free.routes]: a kind with no built-in route keeps the configured
    order, the built-in kind defaults apply, and an explicit route wins -
    with off-list entries dropped and unnamed providers kept as tail."""
    lane = {"providers": ["openrouter", "gemini", "groq"]}
    assert routing.order(lane, "ask", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps) == \
        ["openrouter", "gemini", "groq"]
    # the built-in defaults, no config needed
    assert routing.order(lane, "classify", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps) == \
        ["groq", "gemini", "openrouter"]
    assert routing.order(lane, "summarize", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps) == \
        ["gemini", "openrouter", "groq"]
    # an explicit [free.routes] entry beats the default; "bogus" drops and
    # the provider the route does not name stays as a tail fallback
    lane2 = {"providers": ["openrouter", "gemini", "groq"],
             "routes": {"classify": ["gemini", "bogus", "groq"]}}
    assert routing.order(lane2, "classify", "p", st(tmp_path, lane2),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps) == \
        ["gemini", "groq", "openrouter"]
    # and a route can never empty the list
    lane3 = {"providers": ["groq"], "routes": {"ask": ["bogus"]}}
    assert routing.order(lane3, "ask", "p", st(tmp_path, lane3),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps) == ["groq"]


def test_context_fit(tmp_path):
    """A provider whose resolved slug's inventory context is under
    tokens*1.3 (tokens = len(prompt)//4) moves to the end; a missing or
    unknown context counts as fits."""
    lane = {"providers": ["groq", "openrouter"],
            "models": {"openrouter": "big/model:free", "groq": "small/model"},
            "routes": {"ask": ["groq", "openrouter"]}}
    doc = {"providers": {
        "openrouter": {"models": [{"id": "big/model:free",
                                   "context": 1000000}]},
        "groq": {"models": [{"id": "small/model", "context": 8000}]}}}
    prompt = "x" * 40000      # ~10000 tokens; needs >= 13000 context
    assert routing.order(lane, "ask", prompt, st(tmp_path, lane),
                         load_inventory=lambda: doc,
                         counts=zero_counts, caps=zero_caps) == \
        ["openrouter", "groq"]
    # a short prompt leaves the route order alone
    assert routing.order(lane, "ask", "short", st(tmp_path, lane),
                         load_inventory=lambda: doc,
                         counts=zero_counts, caps=zero_caps) == \
        ["groq", "openrouter"]
    # a model with no context entry counts as fits and keeps its place
    doc2 = {"providers": {"groq": {"models": [{"id": "small/model"}]}}}
    assert routing.order(lane, "ask", prompt, st(tmp_path, lane),
                         load_inventory=lambda: doc2,
                         counts=zero_counts, caps=zero_caps) == \
        ["groq", "openrouter"]


def test_quota_fill_balance_and_soft_ceiling(tmp_path):
    """balance kinds (draft, summarize) go to the provider with the lowest
    used fraction - ties keep route order - while other kinds hold route
    order and demote a provider at or above soft_ceiling."""
    lane = {"providers": ["openrouter", "gemini", "groq"],
            "routes": {"draft": ["openrouter", "gemini", "groq"]}}
    counts = lambda: {"openrouter": 800, "gemini": 50, "groq": 50}
    caps = lambda: {"openrouter": 1000, "gemini": 250, "groq": 500}
    # fractions .8 / .2 / .1 -> groq first, openrouter last
    assert routing.order(lane, "draft", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=counts, caps=caps) == \
        ["groq", "gemini", "openrouter"]
    # a tie breaks by route order: gemini and groq both at .2, gemini was
    # ahead of groq in the route
    tied = lambda: {"openrouter": 800, "gemini": 50, "groq": 100}
    assert routing.order(lane, "draft", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=tied, caps=caps) == \
        ["gemini", "groq", "openrouter"]
    # verify is not a balance kind: route order holds but .95 >= .9 demotes
    counts2 = lambda: {"openrouter": 950, "gemini": 0, "groq": 0}
    assert routing.order(LANE, "verify", "p", st(tmp_path),
                         load_inventory=empty_inventory,
                         counts=counts2, caps=caps) == \
        ["gemini", "groq", "openrouter"]
    # under the ceiling the order is untouched; a provider with no known cap
    # counts as fraction 0.0
    counts3 = lambda: {"openrouter": 800, "gemini": 0}
    assert routing.order(LANE, "verify", "p", st(tmp_path),
                         load_inventory=empty_inventory,
                         counts=counts3, caps=caps) == \
        ["openrouter", "gemini", "groq"]
    # a configured soft_ceiling tightens the demotion
    lane4 = {"providers": ["openrouter", "gemini"],
             "routes": {"soft_ceiling": 0.5}}
    counts4 = lambda: {"openrouter": 60}
    caps4 = lambda: {"openrouter": 100}
    assert routing.order(lane4, "verify", "p", st(tmp_path, lane4),
                         load_inventory=empty_inventory,
                         counts=counts4, caps=caps4) == \
        ["gemini", "openrouter"]


def test_quality_reorders_measured_providers(tmp_path):
    """Rule 4: above the sample floor a provider with worse measured
    precision for the kind is demoted behind the better one - a reorder of
    the slots measured providers held, never a removal; below-floor and
    tied providers keep the quota-fill order."""
    lane = {"providers": ["openrouter", "gemini", "groq"]}
    qmap = {"openrouter": {"review": {"samples": 12, "precision": 0.4}},
            "gemini": {"review": {"samples": 15, "precision": 0.9}}}
    # groq is unmeasured: the measured pair swaps the slots it held and
    # groq keeps its tail slot untouched
    assert routing.order(lane, "review", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps,
                         quality=lambda: qmap) == \
        ["gemini", "openrouter", "groq"]
    # below the default floor (10) the order is byte-identical to today's
    thin = {"openrouter": {"review": {"samples": 9, "precision": 0.4}},
            "gemini": {"review": {"samples": 15, "precision": 0.9}}}
    assert routing.order(lane, "review", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps,
                         quality=lambda: thin) == \
        ["openrouter", "gemini", "groq"]
    # a tie on measured precision keeps the incoming order
    tied = {"openrouter": {"review": {"samples": 12, "precision": 0.5}},
            "gemini": {"review": {"samples": 12, "precision": 0.5}}}
    assert routing.order(lane, "review", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps,
                         quality=lambda: tied) == \
        ["openrouter", "gemini", "groq"]
    # [free.routes] gates: a configured floor lowers it, weight 0 disables
    lane2 = {"providers": ["openrouter", "gemini"],
             "routes": {"quality_min_samples": 3}}
    low = {"openrouter": {"review": {"samples": 3, "precision": 0.1}},
           "gemini": {"review": {"samples": 5, "precision": 0.9}}}
    assert routing.order(lane2, "review", "p", st(tmp_path, lane2),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps,
                         quality=lambda: low) == ["gemini", "openrouter"]
    lane3 = {"providers": ["openrouter", "gemini"],
             "routes": {"quality_weight": 0}}
    assert routing.order(lane3, "review", "p", st(tmp_path, lane3),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps,
                         quality=lambda: low) == ["openrouter", "gemini"]


def test_quality_sits_after_quota_before_exhaustion(tmp_path):
    """The term slots between the two existing reorderings: a balance kind
    sorts by quota fill first and quality reorders the measured slots after;
    a promoted provider carrying a live exhaustion marker still ends last."""
    lane = {"providers": ["openrouter", "gemini", "groq"],
            "routes": {"draft": ["openrouter", "gemini", "groq"]}}
    counts = lambda: {"openrouter": 800, "gemini": 200, "groq": 100}
    caps = lambda: {"openrouter": 1000, "gemini": 1000, "groq": 1000}
    # quota fill alone -> groq, gemini, openrouter; quality then demotes
    # groq (0.3) behind openrouter (0.95) among the slots they held
    qmap = {"openrouter": {"draft": {"samples": 12, "precision": 0.95}},
            "groq": {"draft": {"samples": 12, "precision": 0.3}}}
    assert routing.order(lane, "draft", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=counts, caps=caps,
                         quality=lambda: qmap) == \
        ["openrouter", "gemini", "groq"]
    # and exhaustion still lands last even on the quality winner
    now = datetime.now().astimezone()
    limits.mark_exhausted(tmp_path, "openrouter", now + timedelta(hours=2),
                          "test marker")
    qmap2 = {"openrouter": {"review": {"samples": 12, "precision": 0.95}},
             "gemini": {"review": {"samples": 12, "precision": 0.4}}}
    assert routing.order(LANE, "review", "p", st(tmp_path), now=now,
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps,
                         quality=lambda: qmap2) == \
        ["gemini", "groq", "openrouter"]


def test_quality_default_seam_reads_the_ledgers(tmp_path):
    """No injected seam: order() joins usage.jsonl to free_outcomes.jsonl
    itself - the wiring every client.ask caller gets by default."""
    lane = {"providers": ["openrouter", "gemini", "groq"],
            "routes": {"quality_min_samples": 2}}
    now = datetime(2026, 10, 9, 12, 0, 0)
    path = tmp_path / "free" / outcomes.OUTCOMES_FILE
    for i in range(2):
        for provider, model, verdict in (("openrouter", "or", "wrong"),
                                         ("groq", "gq", "correct")):
            usage.record(tmp_path, {"ts": now.isoformat(timespec="seconds"),
                                    "provider": provider, "model": model,
                                    "kind": "review", "tokens_in": 1,
                                    "tokens_out": 1, "ok": True})
            outcomes.record_prediction(path, workload="w",
                                       id=f"{provider}-{i}", prediction="p",
                                       provider=provider, model=model, at=now)
            outcomes.record_outcome(path, workload="w",
                                    id=f"{provider}-{i}", outcome=verdict,
                                    at=now)
    # gemini is unmeasured and holds its slot; openrouter demotes behind it
    assert routing.order(lane, "review", "p", st(tmp_path, lane),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps) == \
        ["groq", "gemini", "openrouter"]


def test_exhausted_provider_last(tmp_path):
    """A live limits.exhausted_until marker orders the provider last; once it
    lapses the route order returns."""
    lane = {"providers": ["openrouter", "gemini", "groq"],
            "routes": {"review": ["gemini", "openrouter", "groq"]}}
    now = datetime.now().astimezone()
    limits.mark_exhausted(tmp_path, "gemini", now + timedelta(hours=2),
                          "test marker")
    assert routing.order(lane, "review", "p", st(tmp_path, lane), now=now,
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps) == \
        ["openrouter", "groq", "gemini"]
    assert routing.order(lane, "review", "p", st(tmp_path, lane),
                         now=now + timedelta(hours=3),
                         load_inventory=empty_inventory,
                         counts=zero_counts, caps=zero_caps) == \
        ["gemini", "openrouter", "groq"]


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def chat(text="hi"):
    return FakeResponse({"choices": [{"message": {"content": text},
                                      "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 3, "completion_tokens": 4}})


def http_error(code, payload=None):
    body = json.dumps(payload or {}).encode("utf-8")
    return urllib.error.HTTPError("http://x", code, "err", {}, io.BytesIO(body))


def test_ask_uses_route_and_falls_through(tmp_path, monkeypatch):
    """ask tries providers in the routed order, records meta["route"], falls
    through on a 429, and a routing.order exception keeps the configured
    order."""
    monkeypatch.setenv("GROQ_API_KEY", "k-gq")
    monkeypatch.setenv("GEMINI_API_KEY", "k-g")
    lane = {"providers": ["openrouter", "gemini", "groq"],
            "models": {"openrouter": "or", "gemini": "g", "groq": "gq"},
            "routes": {"verify": ["groq", "gemini", "openrouter"]}}
    calls = []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        if "groq" in req.full_url:
            raise http_error(429, {"error": {"message": "rate_limit_exceeded"}})
        return chat("via gemini")

    ok, text, meta = client.ask(lane, "p", kind="verify",
                                settings=st(tmp_path, lane), opener=opener)
    assert ok and text == "via gemini"
    # groq was tried first (the route's pick), the 429 fell through to gemini;
    # openrouter - no key - never left the list
    assert calls == ["https://api.groq.com/openai/v1/chat/completions",
                     "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"]
    assert meta["route"] == ["groq", "gemini", "openrouter"]
    assert meta["provider"] == "gemini"
    rows = [json.loads(l) for l in
            (tmp_path / "free" / "usage.jsonl").read_text(
                encoding="utf-8").splitlines()]
    assert [(r["provider"], r["ok"]) for r in rows] == \
        [("groq", False), ("gemini", True)]

    # an exception inside routing.order keeps the configured order
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-or")

    def boom(*args, **kwargs):
        raise RuntimeError("routing blew up")

    monkeypatch.setattr(routing, "order", boom)
    calls.clear()

    def opener2(req, timeout=None):
        calls.append(req.full_url)
        return chat("first provider wins")

    ok, text, meta = client.ask(lane, "p", kind="verify",
                                settings=st(tmp_path, lane), opener=opener2)
    assert ok and meta["provider"] == "openrouter"
    assert calls == ["https://openrouter.ai/api/v1/chat/completions"]
    assert meta["route"] == ["openrouter", "gemini", "groq"]
