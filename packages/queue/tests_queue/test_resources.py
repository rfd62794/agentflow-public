"""D3: queue/brief/mailbox MCP resources, the app-level watch tools and the
`beat` prompt (spec 2026-09-27-mcp-entities §5; directive
MCP_Entities_D3_Resources_Directive.md).

Resource reads go through FastMCP's in-process Client so the real URI-template
routing is exercised; _poll_once is driven directly with a fake _WATCH_LOOP and
stub sessions, so the daemon poller thread never starts here. (This file is NOT
packages/loop/tests_loop/test_resources.py - that one is RAM/CPU gating, same
name by coincidence only.)
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client

from directive_queue_mcp import config, mailbox_client, resources, service
from directive_queue_mcp.server import mcp


@pytest.fixture(autouse=True)
def _watch_state(monkeypatch):
    """resources.py's watch tables are module-level mutable state - rebind them to
    fresh values per test so no session, mtime or poller flag leaks across tests."""
    monkeypatch.setattr(resources, "_WATCHED", {})
    monkeypatch.setattr(resources, "_LAST_SEEN", {})
    monkeypatch.setattr(resources, "_WATCH_LOOP", None)
    monkeypatch.setattr(resources, "_POLLER_STARTED", False)


def _repo(ws, name, filename="d.md", text=None):
    """A repo scanner.discover_repos will find: a .git marker + docs/directives/.
    The resource paths never run git, so the marker dir alone is enough."""
    r = ws / name
    (r / "docs" / "directives").mkdir(parents=True)
    (r / ".git").mkdir()
    if filename:
        (r / "docs" / "directives" / filename).write_text(
            text or f"# {name} directive\n", encoding="utf-8")
    return r


def _read(uri):
    """One in-process read_resource round-trip (template routing included)."""
    async def go():
        async with Client(mcp) as client:
            return await client.read_resource(uri)
    return asyncio.run(go())


def _as_actor(monkeypatch, actor):
    monkeypatch.setattr(service, "current_actor", lambda: actor)


def _settings(monkeypatch, **fields):
    """A stand-in for agentflow_loop.config.load() - the worktree has no
    agentflow.toml, so the real load() raises ConfigError under tests."""
    from agentflow_loop import config as loop_config
    monkeypatch.setattr(loop_config, "load", lambda *a, **k: SimpleNamespace(**fields))


# ---- agentflow://queue/{repo} ----------------------------------------------------

def test_queue_resource_is_scoped_to_one_repo(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    _repo(ws, "DemoRepo")
    _repo(ws, "OtherRepo", filename="o.md")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", ws)

    data = json.loads(_read("agentflow://queue/DemoRepo")[0].text)

    assert data["repo"] == "DemoRepo"
    assert data["count"] == 1
    assert [d["file"] for d in data["directives"]] == ["d.md"]


def test_queue_resource_includes_done_rows(tmp_path, monkeypatch):
    """The live queue view, not list_pending_directives: a Done directive still
    appears (the deliberate no-is_actionable filter)."""
    ws = tmp_path / "ws"
    _repo(ws, "DemoRepo", filename="done.md",
          text="# Finished\n\n| Status | Done |\n")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", ws)

    data = json.loads(_read("agentflow://queue/DemoRepo")[0].text)

    assert [d["file"] for d in data["directives"]] == ["done.md"]
    assert data["directives"][0]["status"] == "Done"


# ---- agentflow://session/brief ----------------------------------------------------

def test_brief_resource_placeholder_when_absent(tmp_path, monkeypatch):
    _settings(monkeypatch, brief_file=tmp_path / "brief.md")
    text = _read("agentflow://session/brief")[0].text
    assert "no session brief yet" in text


def test_brief_resource_reads_the_real_file(tmp_path, monkeypatch):
    brief = tmp_path / "brief.md"
    brief.write_text("what is going on\n", encoding="utf-8")
    _settings(monkeypatch, brief_file=brief)
    assert _read("agentflow://session/brief")[0].text == "what is going on\n"


# ---- agentflow://mailbox/{entity} ----------------------------------------------------

def test_mailbox_resource_refuses_a_different_actor(monkeypatch):
    """The Python-level refusal - whatever the wire encoding is, the function
    itself raises PermissionError before any mail is read."""
    _as_actor(monkeypatch, "devin-ide-observer")
    with pytest.raises(PermissionError):
        resources.mailbox_resource("claude-desktop")


def test_mailbox_resource_allows_the_named_entity(monkeypatch):
    _as_actor(monkeypatch, "claude-desktop")
    monkeypatch.setattr(mailbox_client, "read_new", lambda s, since=None: [])
    out = json.loads(resources.mailbox_resource("claude-desktop"))
    assert out == {"as": "claude-desktop", "messages": []}


def test_mailbox_resource_allows_a_human_actor(monkeypatch):
    _as_actor(monkeypatch, "robert-claude-laptop")      # in queue_block.HUMAN_ACTORS
    monkeypatch.setattr(mailbox_client, "read_new", lambda s, since=None: [])
    out = json.loads(resources.mailbox_resource("claude-desktop"))
    assert out["as"] == "claude-desktop"


def _recording_read_new(monkeypatch):
    seen = []

    def fake(s, since=None):
        seen.append((s.agent, since))
        return []

    monkeypatch.setattr(mailbox_client, "read_new", fake)
    return seen


def test_a_human_read_of_a_peer_inbox_does_not_advance_its_cursor(monkeypatch):
    """read_new saves the cursor only for since=None; a human peeking at another
    entity's inbox must pass the saved position explicitly so nothing is saved -
    otherwise the entity's own next mailbox_read would skip those messages."""
    _as_actor(monkeypatch, "robert-claude-laptop")
    monkeypatch.setattr(mailbox_client, "load_cursor", lambda name: 41)
    seen = _recording_read_new(monkeypatch)
    resources.mailbox_resource("claude-desktop")
    assert seen == [("claude-desktop", 41)]


def test_the_entity_reading_its_own_inbox_advances_its_cursor(monkeypatch):
    _as_actor(monkeypatch, "claude-desktop")
    seen = _recording_read_new(monkeypatch)
    resources.mailbox_resource("claude-desktop")
    assert seen == [("claude-desktop", None)]        # since=None -> read_new saves


# ---- watch_resource / unwatch_resource / _poll_once ------------------------------

def test_watch_resource_refuses_an_unpollable_uri():
    ctx = SimpleNamespace(session_id="s1")
    out = resources.watch_resource("agentflow://notes/x.md", ctx)
    assert "error" in out
    assert resources._WATCHED == {}


def test_watch_resource_registers_the_session_and_starts_the_poller(monkeypatch):
    """The lazy poller start: mailbox_mcp._run serves HTTP without ever reaching
    main(), so the first real watch is what starts the thread there."""
    started = []
    monkeypatch.setattr(resources, "_start_poller", lambda: started.append(True))
    resources._WATCH_LOOP = object()          # a captured loop - get_running_loop is skipped
    ctx = SimpleNamespace(session_id="s1")

    assert resources.watch_resource("agentflow://queue/DemoRepo", ctx) == \
        {"watching": "agentflow://queue/DemoRepo"}
    assert resources._WATCHED["agentflow://queue/DemoRepo"]["s1"] is ctx
    assert started == [True]


def test_watch_resource_seeds_last_seen_so_the_first_poll_is_quiet(tmp_path, monkeypatch):
    """N1: a fresh watch baselines the file's mtime, so the poller's first pass
    pushes nothing - only a change AFTER the watch notifies."""
    ws = tmp_path / "ws"
    r = _repo(ws, "DemoRepo")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(resources, "_start_poller", lambda: None)
    resources._WATCH_LOOP = object()
    uri = "agentflow://queue/DemoRepo"
    sent = []

    async def ok(arg):
        sent.append(arg)

    ctx = SimpleNamespace(session_id="s1",
                          session=SimpleNamespace(send_resource_updated=ok))
    assert resources.watch_resource(uri, ctx) == {"watching": uri}
    expected = (r / "docs" / "directives" / "d.md").stat().st_mtime
    assert resources._LAST_SEEN[uri] == expected

    async def run():
        resources._WATCH_LOOP = asyncio.get_running_loop()
        await asyncio.to_thread(resources._poll_once)

    asyncio.run(run())
    assert sent == []                                  # nothing changed since the watch


def test_unwatch_resource_removes_the_session_and_no_ops_otherwise():
    ctx = SimpleNamespace(session_id="s1")
    resources._WATCHED["agentflow://queue/DemoRepo"] = {"s1": ctx}
    assert resources.unwatch_resource("agentflow://queue/DemoRepo", ctx) == \
        {"watching": False, "uri": "agentflow://queue/DemoRepo"}
    assert resources._WATCHED["agentflow://queue/DemoRepo"] == {}
    # a session that never watched
    assert resources.unwatch_resource("agentflow://queue/DemoRepo",
                                   SimpleNamespace(session_id="s2")) == \
        {"watching": False, "uri": "agentflow://queue/DemoRepo"}


def test_poll_once_notifies_a_changed_queue_and_drops_a_dead_session(
        tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    _repo(ws, "DemoRepo")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", ws)
    uri = "agentflow://queue/DemoRepo"
    sent = []

    async def ok(arg):
        sent.append(arg)

    async def dead(arg):
        raise RuntimeError("session is gone")

    resources._WATCHED[uri] = {
        "ok": SimpleNamespace(session=SimpleNamespace(send_resource_updated=ok)),
        "dead": SimpleNamespace(session=SimpleNamespace(send_resource_updated=dead)),
    }
    resources._LAST_SEEN[uri] = 1.0           # stale - the directive file's mtime is newer

    async def run():
        resources._WATCH_LOOP = asyncio.get_running_loop()
        # _poll_once blocks on fut.result(); to_thread keeps this loop free to
        # actually run the send_resource_updated coroutines it schedules here.
        await asyncio.to_thread(resources._poll_once)

    asyncio.run(run())

    assert sent == [uri]
    assert "ok" in resources._WATCHED[uri]
    assert "dead" not in resources._WATCHED[uri]
    assert resources._LAST_SEEN[uri] > 1.0


# ---- the beat prompt ----------------------------------------------------------------

def test_beat_prompt_names_the_install(monkeypatch):
    _settings(monkeypatch, name="test-install")
    text = resources.beat()
    assert "test-install" in text
    # the catalog round-trip held: overseer.md's body and overseer-beat.yaml's
    # rendered steps both made it into the prompt text.
    assert "You are overseer" in text
    assert "overseer-beat" in text


def test_beat_prompt_never_raises_on_a_bad_catalog(monkeypatch):
    _settings(monkeypatch, name="test-install")
    from agentflow_agents import catalog

    def boom(roots):
        raise RuntimeError("defs dir unreadable")

    monkeypatch.setattr(catalog, "scan", boom)
    text = resources.beat()
    assert "test-install" in text
    assert "could not load" in text


def test_overseer_persona_skill_and_beat_resources(monkeypatch):
    _settings(monkeypatch, name="test-install")
    persona_text = _read("agentflow://overseer/persona")[0].text
    assert "You are overseer" in persona_text
    assert "overseer terminal" in persona_text

    skill_text = _read("agentflow://overseer/skill")[0].text
    assert "# /agy-loop" in skill_text
    assert not skill_text.startswith("---")

    beat_text = _read("agentflow://overseer/beat")[0].text
    assert "test-install" in beat_text
    assert "overseer-beat" in beat_text


def test_overseer_persona_resource_never_raises_on_bad_catalog(monkeypatch):
    from agentflow_agents import catalog

    def boom(roots):
        raise RuntimeError("defs dir unreadable")

    monkeypatch.setattr(catalog, "scan", boom)
    text = resources.overseer_persona_resource()
    assert "could not load" in text
