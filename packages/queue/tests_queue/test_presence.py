"""D2: hello() presence leases and swarm visibility.

spec docs/superpowers/specs/2026-09-27-mcp-entities.md §4/D2 - the acceptance
shape is: two simultaneous tokens (one worker, one observer) both show up in
swarm_status's connected_entities, and a lapsed lease drops the entity within
one TTL window (the lapse half lives in tests_loop/test_mailbox.py, beside the
store it exercises). `hello` is visibility, not authority: every enrolled role
including observer may call it - it mutates no queue or mail state, so it is
deliberately absent from entity_auth.WRITE_TOOLS and carries no
observer_denied() gate.
"""

import threading
from types import SimpleNamespace

import pytest

from agentflow_loop import mailbox, oversight
from directive_queue_mcp import mailbox_client, server
from tests_queue.test_entity_tokens import _as_token, _auth_as, _install


@pytest.fixture
def hub(tmp_path):
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    httpd = mailbox.serve(store, "s3cret", "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def _mailbox_env(tmp_path, monkeypatch, hub):
    """This install's own mailbox wiring pointed at `hub` (a URL string - it only
    has to resolve, not answer, when mailbox_client.hello is stubbed)."""
    _install(tmp_path, monkeypatch, "personal-laptop")
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_MAILBOX_HUB", hub)
    monkeypatch.setenv("AGENTFLOW_MAILBOX_TOKEN_FILE", str(tok))
    monkeypatch.setenv("AGENTFLOW_AGENT", "devin-overseer")


def test_hello_tool_upserts_a_presence_row_the_hub_returns(tmp_path, monkeypatch):
    _mailbox_env(tmp_path, monkeypatch, "http://127.0.0.1:9")
    seen = {}

    def fake_hello(hubs, tok, rec, *, transport=None):
        seen.update(rec)
        return {**rec, "lease_expires_at": "2026-09-28T00:05:00+00:00"}

    monkeypatch.setattr(mailbox_client, "hello", fake_hello)
    reset = _auth_as({"entity": "devin-ide", "actor": "devin-ide-laptop",
                      "role": "worker", "install": "personal-laptop"})
    try:
        out = server.hello(kind="worker", capabilities=["queue"])
    finally:
        reset()
    assert seen == {"entity": "devin-ide", "actor": "devin-ide-laptop",
                    "kind": "worker", "install": "personal-laptop",
                    "capabilities": ["queue"]}
    # Additive drift fields (Overseer_Loop_Hardening_Directive) ride alongside
    # the hub row - test_code_drift.py owns their values; either may be
    # None/unknown off a git checkout.
    out.pop("code_commit"), out.pop("code_drift")
    assert out == {"entity": "devin-ide", "actor": "devin-ide-laptop",
                   "kind": "worker", "lease_expires_at": "2026-09-28T00:05:00+00:00"}


def test_hello_refuses_an_unknown_kind(tmp_path):
    """kind is a fixed vocabulary (KIND_VALUES) - `rogue` never reaches a row."""
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    with pytest.raises(mailbox.MailboxError, match="kind must be one of"):
        store.upsert_presence({"entity": "devin-ide", "actor": "devin-ide-laptop",
                               "kind": "rogue"})
    assert store.presence() == []


def test_observer_role_can_call_hello(tmp_path, monkeypatch):
    """The direct test of the §3.5 decision: an observer token hellos like every
    other enrolled role - an observer hello refused could never be visible, and
    the spec's D2 acceptance needs exactly that."""
    _mailbox_env(tmp_path, monkeypatch, "http://127.0.0.1:9")
    monkeypatch.setattr(
        mailbox_client, "hello",
        lambda hubs, tok, rec, *, transport=None:
            {**rec, "lease_expires_at": "2026-09-28T00:05:00+00:00"})
    reset = _auth_as({"entity": "devin-obs", "actor": "devin-obs-observer",
                      "role": "observer", "install": "personal-laptop"})
    try:
        out = server.hello(kind="client")
    finally:
        reset()
    assert "error" not in out
    assert out["entity"] == "devin-obs" and out["actor"] == "devin-obs-observer"


def test_swarm_status_lists_two_simultaneous_entities(hub, tmp_path, monkeypatch):
    """The spec's D2 acceptance, first half: two simultaneous tokens - one
    worker, one observer (a read-mostly console; its presence kind is `client`,
    `observer` being a token role, not a KIND_VALUES kind) - both show up in
    swarm_status's connected_entities."""
    _mailbox_env(tmp_path, monkeypatch, hub)
    mailbox_client.hello(hub, "s3cret",
                         {"entity": "devin-ide", "actor": "devin-ide-laptop",
                          "kind": "worker", "install": "personal-laptop",
                          "capabilities": ["queue"]})
    mailbox_client.hello(hub, "s3cret",
                         {"entity": "devin-obs", "actor": "devin-obs-observer",
                          "kind": "client", "install": "personal-laptop",
                          "capabilities": []})
    out = oversight.swarm_status(
        SimpleNamespace(name="personal-laptop"),
        build=lambda s, now: {"install": "personal-laptop"},
        peers_cached=lambda s, now: [])
    rows = out["connected_entities"]["items"]
    assert {r["entity"] for r in rows} == {"devin-ide", "devin-obs"}
    assert {r["entity"]: r["kind"] for r in rows} == {"devin-ide": "worker",
                                                    "devin-obs": "client"}


def test_swarm_status_never_raises_when_the_hub_is_unreachable(tmp_path, monkeypatch):
    """A dead hub narrows connected_entities to {"items": [], "error": ...} - it
    never raises and never blanks out self/peers with it."""
    _mailbox_env(tmp_path, monkeypatch, "http://127.0.0.1:9")
    out = oversight.swarm_status(
        SimpleNamespace(name="personal-laptop"),
        build=lambda s, now: {"install": "personal-laptop", "head": "h"},
        peers_cached=lambda s, now: [{"install": "tower"}])
    conn = out["connected_entities"]
    assert conn["items"] == [] and isinstance(conn["error"], str) and conn["error"]
    assert out["self"]["head"] == "h"
    assert out["peers"]["items"][0]["install"] == "tower"
