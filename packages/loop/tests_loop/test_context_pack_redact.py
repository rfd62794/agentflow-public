"""Redaction suite (spec 8): the shared scanner refuses or replaces
secret-shaped spans while never flagging prose that merely mentions a
secret. SENTINEL is a shape-valid fake token - it must appear in no
captured output, no file and no refusal message."""

from __future__ import annotations

import json

from agentflow_loop.context_pack import proposals, redact

from .test_context_pack_builder import Clock, _Memory, _Source, _req, _sources
from agentflow_loop.context_pack import builder

SENTINEL = "ghp_" + "T3stS3nt1nel" * 3          # ghp_ + 36 token chars
SENTINEL_BEARER = "Bearer " + "Bx" * 20


def _all_text(pack) -> str:
    return json.dumps(
        {"error": pack.error,
         "sections": [{"items": [{"id": i.id, "text": i.text}
                                 for i in s.items]}
                      for s in pack.sections]})


def test_sentinel_never_leaks_and_prose_not_flagged(tmp_path):
    # scan/redact: the span is replaced, the pattern is named, the value is not
    hits = redact.scan(f"key is {SENTINEL} ok")
    assert [h.pattern for h in hits] == ["ghp-token"]
    out = redact.redact(f"key is {SENTINEL} ok")
    assert SENTINEL not in out and "[redacted]" in out
    out2 = redact.redact(f"auth: {SENTINEL_BEARER}")
    assert "Bx" * 20 not in out2

    # prose that merely mentions a secret is not flagged (spec 2)
    for prose in ("remember to rotate the token each quarter",
                  "the ghp_ prefix marks a github token",
                  "store the key= value in the env file",
                  "Bearer is an auth scheme"):
        assert redact.scan(prose) == [], prose

    # serve path: a memory item carrying the sentinel is redacted on the way
    # out and the pack counts the redaction.
    sources = _sources(memory=[_req_item_sentinel()])
    pack = builder.build_pack(_req(), sources)
    text = _all_text(pack)
    assert SENTINEL not in text
    assert "[redacted]" in text and pack.redactions >= 1

    # handoff write path redacts on write - the file itself holds no value.
    from agentflow_loop.context_pack import handoff_store
    handoff_store.write_brief(tmp_path, "a", text=f"token was {SENTINEL}",
                              clock=Clock())
    stored = (tmp_path / "context" / "briefs" / "a.jsonl").read_text(
        encoding="utf-8")
    assert SENTINEL not in stored and "[redacted]" in stored


def _req_item_sentinel():
    from agentflow_loop.context_pack.types import Item
    return Item(id="m-secret", kind="memory", text=f"the key was {SENTINEL}",
                source="test", written_at="2026-10-03T00:00:00+00:00",
                scope="shared")


def test_proposal_with_secret_refused_without_value(tmp_path):
    proposal, refusal = proposals.propose(
        tmp_path, scope="shared", text=f"my key is {SENTINEL}", source="t",
        clock=Clock())
    assert proposal is None and refusal
    assert "ghp-token" in refusal            # the pattern NAME
    assert SENTINEL not in refusal           # never the value
    path = tmp_path / "context" / "proposals.jsonl"
    assert not path.exists() or SENTINEL not in path.read_text(encoding="utf-8")


def test_prefix_needs_the_length_floor():
    # `ghp_` alone, `sk-` alone, a short run after them - none is a credential.
    for text in ("ghp_ is a prefix", "sk- short", "see xoxb-1-2 docs"):
        assert redact.scan(text) == [], text


def test_round3_bare_shapes_name_their_pattern():
    # PR #813 privacy review round 3: the new no-hint shapes each name
    # themselves in scan() - a Hit names the pattern, never the value.
    cases = {
        "sk-proj-" + "aB3" * 8: "sk-openai-token",
        "ghu_" + "u" * 24: "gh-token",
        "xoxa-" + "1234-" + "a" * 20: "xox-token",
        "ASIA" + "AB12CD34EF56GH78": "aws-temp-key",
        "eyJ" + "a" * 12 + "." + "b" * 15 + "." + "c" * 13: "jwt",
    }
    for token, name in cases.items():
        hits = redact.scan(f"key {token} ok")
        assert [h.pattern for h in hits] == [name], token
        assert token not in redact.redact(f"key {token} ok")


def test_round3_lookalikes_stay_prose():
    # the lookbehind-bound shapes never fire inside a longer word or on a
    # bare mention
    for text in ("the ask-proj-" + "z" * 24 + " tool",
                 "sloughs_" + "s" * 24 + " went by",
                 "e.g. eyJ", "ASIA-PACIFIC-REGION-01"):
        assert redact.scan(text) == [], text
