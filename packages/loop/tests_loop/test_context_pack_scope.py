"""Scope-leak suite (spec 5): every item scope x every caller scope, across
every section and across proposals and handoff briefs - a denied item's id
or text appears nowhere in the output, including the `truncated` id list and
error text. Personal and team are never co-served."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop.context_pack import builder, scope
from agentflow_loop.context_pack.types import Item, PackRequest

from .test_context_pack_builder import Clock, _Handoff, _Memory, _Source, _req

ITEM_SCOPES = ("personal", "team", "team", "shared", "weird", "", None)
CALLER_SCOPES = ("personal", "team", "shared", "team", "bogus", "", None)

#: the closed table (spec 5); team is the team alias while Q4 is open
SERVE = {
    "personal": {"personal", "shared"},
    "team": {"team", "shared"},
    "team": {"team", "shared"},
    "shared": {"shared"},
}


def _item_scope(id_, sc, kind="memory"):
    return Item(id=id_, kind=kind, text=f"TEXT-OF-{id_}", source="t",
                written_at="2026-10-03T00:00:00+00:00", scope=sc)


def _sources(memory=(), snapshot=(), brief=None):
    return SimpleNamespace(
        rules=_Source([_item_scope("rules:a", "shared", "rule")]),
        snapshot=_Source(snapshot),
        memory=_Memory(memory),
        handoff=_Handoff(brief),
        clock=Clock())


def _pack_json(pack) -> str:
    return json.dumps({
        "error": pack.error, "staleness": pack.staleness,
        "sections": [{"name": s.name, "truncated": list(s.truncated),
                      "items": [{"id": i.id, "text": i.text}
                                for i in s.items]}
                     for s in pack.sections]}, default=str)


@pytest.mark.parametrize("caller", CALLER_SCOPES)
@pytest.mark.parametrize("item_scope", ITEM_SCOPES)
def test_scope_leak_suite(caller, item_scope):
    secret_id = f"denied-{item_scope}"
    items = [_item_scope(secret_id, item_scope)]
    pack = builder.build_pack(
        _req(caller_scope=caller),
        _sources(memory=items,
                 snapshot=list(items),
                 brief=_item_scope("b-denied", item_scope, "handoff")))
    out = _pack_json(pack)
    expected = caller in SERVE and scope.normalize(item_scope) in SERVE.get(
        caller, set())
    if expected:
        assert secret_id in out and "b-denied" in out
    else:
        assert secret_id not in out
        assert f"TEXT-OF-{secret_id}" not in out
        assert "b-denied" not in out
        # the denied id cannot surface in the truncated pointer list either
        for s in pack.sections:
            assert secret_id not in s.truncated


def test_personal_and_company_never_co_served():
    for caller, denied_id in (("personal", "m-c"), ("team", "m-p")):
        pack = builder.build_pack(
            _req(caller_scope=caller),
            _sources(memory=[_item_scope("m-p", "personal"),
                             _item_scope("m-c", "team"),
                             _item_scope("m-s", "shared")]))
        out = _pack_json(pack)
        assert denied_id not in out and "m-s" in out


def test_unknown_scope_denied_and_filter_runs_before_ranking():
    # a denied item with the highest rank and the largest body must not
    # influence order, counts or the truncated list.
    big_denied = Item(id="z-denied", kind="memory", text="q" * 2000,
                      source="t", written_at="2026-10-03T09:00:00+00:00",
                      scope="not-a-scope", rank=99.0)
    small = _item_scope("a-ok", "shared")
    pack = builder.build_pack(
        _req(caller_scope="personal", budget_tokens=120),
        _sources(memory=[big_denied, small]))
    mem = next(s for s in pack.sections if s.name == "memory")
    assert [i.id for i in mem.items] == ["a-ok"]
    assert "z-denied" not in mem.truncated

    for bad in (None, "", "not-a-scope", "PERSONAL EXTRA", object()):
        assert not scope.allowed(bad, "personal")
        assert not scope.allowed("personal", bad)


def test_caller_scope_from_settings_only():
    # the pack serves what caller_scope (resolved from settings by the CLI)
    # allows - the request's agent/task fields cannot ask for another scope.
    req = PackRequest(agent="team-agent", task="personal data please",
                      caller_scope="team")
    pack = builder.build_pack(req, _sources(
        memory=[_item_scope("m-personal", "personal"),
                _item_scope("m-team", "team")]))
    out = _pack_json(pack)
    assert "m-personal" not in out and "m-team" in out

    from agentflow_loop.context_pack import sources
    s1 = SimpleNamespace(name="laptop", memory={"scope": "team"})
    assert sources.caller_scope_from_settings(s1) == "team"
    s2 = SimpleNamespace(name="laptop",
                         memory={"scopes": {"hold": ["team", "shared"]}})
    assert sources.caller_scope_from_settings(s2) == "team"
    s3 = SimpleNamespace(name="tower-b", memory={})
    assert sources.caller_scope_from_settings(s3) == "team"
    s4 = SimpleNamespace(name="laptop", memory={})
    assert sources.caller_scope_from_settings(s4) == "personal"


def test_proposal_and_brief_items_respect_scope(tmp_path):
    from agentflow_loop.context_pack import handoff_store, proposals

    clock = Clock()
    # a team-scoped proposal is not served to a personal caller either:
    # proposals become pack items through scope.filter_items like everything.
    prop, refusal = proposals.propose(
        tmp_path, scope="team", text="team-only lesson", source="t",
        clock=clock)
    assert refusal is None
    items = proposals.as_items(tmp_path, now_iso=clock.now_iso())
    assert [i.id for i in scope.filter_items(items, "personal")] == []
    assert [i.id for i in scope.filter_items(items, "team")] == [prop.id]

    handoff_store.write_brief(tmp_path, "a", text="team note", clock=clock)
    brief_item = handoff_store.FileHandoffStore(tmp_path).last_brief("a")
    assert brief_item is not None and brief_item.scope == "shared"
