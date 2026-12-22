import asyncio
from datetime import datetime, timezone

from directive_queue_mcp import config, mailbox_client, runner, server
from directive_queue_mcp.server import mcp

EXPECTED_TOOL_NAMES = {
    "approve_directive",
    "claim_interactive",
    "collective_relay",
    "create_directive",
    "decisions",
    "doctor",
    "dispatch_directive",
    "get_directive_status",
    "hello",
    "list_pending_directives",
    "mailbox_read",
    "mailbox_send",
    "mark_done",
    "notes",
    "power",
    "runs",
    "scan_workspace_directives",
    "swarm_status",
    "unwatch_resource",
    "watch_resource",
    "whoami",
    "set_directive_status",
}

WRITE_TOOLS = {"set_directive_status", "approve_directive", "mark_done", "dispatch_directive",
               "create_directive"}


def _list_tools():
    """FastMCP renamed list_tools -> get_tools, and get_tools returns a dict keyed
    by name rather than a list. Accept either so the test survives the version the
    machine actually has installed."""
    lister = getattr(mcp, "list_tools", None) or mcp.get_tools
    tools = asyncio.run(lister())
    return list(tools.values()) if isinstance(tools, dict) else list(tools)


def test_tool_names_match_expected_set():
    tools = _list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOL_NAMES


def test_write_tools_have_no_actor_override():
    tools = {t.name: t for t in _list_tools()}
    for name in WRITE_TOOLS:
        params = tools[name].parameters.get("properties", {})
        offending = [p for p in params if "actor" in p.lower()]
        assert offending == [], f"{name} exposes actor-like parameter(s): {offending}"


def _ws(repo, tmp_path, monkeypatch):
    """A scanned workspace (the conftest repo) plus this instance's dispatch log dir."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "logs")
    (repo / "docs" / "directives" / "d.md").write_text("# D\n", encoding="utf-8")


def test_get_directive_status_includes_the_latest_run(repo, tmp_path, monkeypatch):
    """'In progress but log untouched for 40 min' — the dead-run signal, readable in one call."""
    _ws(repo, tmp_path, monkeypatch)
    log = tmp_path / "logs" / "run.log"
    runner.record_run("DemoRepo", "d.md", "devin", 4242, log)
    log.write_text("still working\n", encoding="utf-8")

    out = server.get_directive_status("DemoRepo", "d.md")

    last = out["last_run"]
    assert last["pid"] == 4242
    assert last["agent"] == "devin"
    assert last["started"]
    assert last["log"] == str(log)
    assert last["log_age_s"] is not None and last["log_age_s"] >= 0


def test_get_directive_status_omits_last_run_without_a_record(repo, tmp_path, monkeypatch):
    """No runs.jsonl on THIS instance -> no last_run key, not a guess from another server's logs."""
    _ws(repo, tmp_path, monkeypatch)
    out = server.get_directive_status("DemoRepo", "d.md")
    assert "last_run" not in out


def test_get_directive_status_last_run_age_is_none_for_a_missing_log(repo, tmp_path, monkeypatch):
    _ws(repo, tmp_path, monkeypatch)
    runner.record_run("DemoRepo", "d.md", "devin", 4242, tmp_path / "gone.log")
    out = server.get_directive_status("DemoRepo", "d.md")
    assert out["last_run"]["log_age_s"] is None


def test_collective_relay_relays_as_the_servers_actor(monkeypatch):
    """The tool is the shared client: a dispatched run relays as plain "devin"
    (current_actor's downgrade), and the peer's answer passes back unchanged."""
    from directive_queue_mcp import relay
    seen = {}

    def fake(install, command, *, channel, actor, **kw):
        seen.update(install=install, command=command, channel=channel, actor=actor)
        return {"reply": "ok", "who": "tower-b"}

    monkeypatch.setattr(relay, "relay", fake)
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")         # a delegate actor
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")          # a dispatched run's marker
    out = server.collective_relay("tower", "status")
    assert out == {"reply": "ok", "who": "tower-b"}
    assert seen == {"install": "tower", "command": "status", "channel": "mcp", "actor": "devin"}


def test_create_directive_refuses_a_bad_status(repo, tmp_path, monkeypatch):
    """The spawn verb's own rules apply through the MCP surface too: only Queued
    (or Draft for human actors) children may be created, under a live parent."""
    _ws(repo, tmp_path, monkeypatch)
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    monkeypatch.setenv("DQ_ACTOR", "devin")   # the server always runs with an actor configured
    parent = repo / "docs" / "directives" / "Parent_Directive.md"
    from directive_queue_mcp import queue_block as qb
    parent.write_text("# P\n\n" + qb.render(qb.QueueState("In progress", "devin")) + "\n",
                      encoding="utf-8")
    out = server.create_directive("DemoRepo", "x", parent="Parent_Directive.md",
                                  status="Approved", title="t", body="b", assigned_to="devin")
    assert "Queued or Draft" in out["error"]
    assert not (repo / "docs" / "directives" / "Parent__1_x_Directive.md").exists()


def _power_install(tmp_path, monkeypatch, setters=()):
    """An agentflow.toml the loop side can load, with a `[power] setters` row -
    the MCP tool and `agentflow power` both read it through AGENTFLOW_CONFIG."""
    ws = tmp_path / "ws"
    ws.mkdir()
    rows = "".join(f'"{a}", ' for a in setters)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[budget]
claude_roots = []
devin_sessions_db = "{(tmp_path / 'no-such-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-such-modelcatalog.db').as_posix()}"
[power]
setters = [{rows}]
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.delenv("AGENTFLOW_DISPATCHED", raising=False)
    monkeypatch.delenv("AGENTFLOW_AGENT", raising=False)   # DQ_ACTOR drives both doors below
    return tmp_path / "state"


def test_mcp_and_cli_power_apply_one_rule(tmp_path, monkeypatch, capsys):
    """Power_Authority_Parity: the MCP `power` tool and `agentflow power` used to
    check different authority lists - the MCP refused an actor the CLI let
    through. Both now consult power.may_set via set_checked, so one table of
    (actor, reason) decides both doors' outcomes identically."""
    import json
    from agentflow_loop import cli
    state = _power_install(tmp_path, monkeypatch, setters=["devin-tower-b"])
    cases = [   # actor, reason, allowed?
        ("robert-claude", "", True),                        # a human at a keyboard
        ("devin-tower-b", "", False),                    # listed, but no quoted reason
        ("devin-tower-b", "Robert 15:02: low", True),    # the delegated setter
        ("some-agent", "Robert 15:02: low", False),         # unlisted stays refused
    ]
    for actor, reason, allowed in cases:
        monkeypatch.setenv("DQ_ACTOR", actor)               # current_actor and cli_actor
        mcp_out = server.power("low", reason=reason)
        cli_rc = cli.main(["power", "low"] + (["--reason", reason] if reason else []))
        capsys.readouterr()
        assert ("error" in mcp_out) == (not allowed), (actor, mcp_out)
        assert (cli_rc == 0) == allowed, (actor, cli_rc)
    data = json.loads((state / "power.json").read_text(encoding="utf-8"))
    assert data["set_by"] == "cli" and data["set_by_actor"] == "devin-tower-b"


def test_mcp_power_records_the_actor_beside_the_door(tmp_path, monkeypatch):
    state = _power_install(tmp_path, monkeypatch)
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    out = server.power("low", reason="")
    assert "error" not in out
    import json
    data = json.loads((state / "power.json").read_text(encoding="utf-8"))
    assert data["set_by"] == "mcp:robert-claude"
    assert data["set_by_actor"] == "robert-claude"
def test_swarm_status_serves_the_structured_peer_errors(tmp_path, monkeypatch):
    """The tool's peer entries come from collective.peer_statuses - `error` with
    `detail` and `last_seen`, never peers.cached's bare "not reachable"."""
    from types import SimpleNamespace
    from agentflow_loop import collective
    from agentflow_loop import config as loop_config
    st = SimpleNamespace(name="laptop-b", state_dir=tmp_path / "state")
    entry = {"install": "tower-b", "doc": None, "error": "no_status_published",
             "detail": collective.PEER_ERROR_HINTS["no_status_published"],
             "last_seen": "2026-09-28T07:04:00", "tried": ["fastpath", "git"],
             "fetched_at": "x"}
    monkeypatch.setattr(loop_config, "load", lambda *a, **k: st)
    monkeypatch.setattr(collective, "build", lambda s, now: {"install": "laptop-b"})
    monkeypatch.setattr(collective, "peer_statuses", lambda s, now: [entry])
    out = server.swarm_status()
    [peer] = out["peers"]["items"]
    assert peer["error"] == "no_status_published"
    assert peer["detail"] == collective.PEER_ERROR_HINTS["no_status_published"]
    assert peer["last_seen"] == "2026-09-28T07:04:00"


def test_read_mode_triage_does_not_move_the_cursor(tmp_path, monkeypatch):
    """mode="triage" is a view like digest: needs_action plus the counts over the
    whole unread set, and the shared cursor never moves - the next plain read
    still pages the same mail."""
    from directive_queue_mcp import mailbox_client as mc
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret", encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[mailbox]\nhub_url = "http://b:8789"\n'
                   f'token_file = "{tok.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    at = "2026-10-12T10:00:00+00:00"
    inbox = [{"id": i, "mid": f"01TRI{i:07d}-x", "at": at, "from": "tobor",
              "to": "devin-overseer", "text": f"news {i}", "kind": "fyi"}
             for i in range(1, 6)]
    inbox += [{"id": 90, "mid": "01ZZZ0000090-x", "at": at, "from": "tobor",
               "to": "devin-overseer", "text": "act on this", "kind": "request"}]

    def fake(hub, tok_, method, path, body, timeout):   # one fake hub, filter-blind
        return {"messages": list(inbox)}
    monkeypatch.setattr(mc, "_request", fake)
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read(mode="triage")
    assert out["mode"] == "triage"
    assert [m["id"] for m in out["triage"]["needs_action"]] == [90]
    assert out["triage"]["fyi_count"] == 5
    assert mc.load_cursor("devin-overseer") == (0, "")
    again = server.mailbox_read()                       # the cursor never moved
    assert [m["id"] for m in again["messages"]] == [1, 2, 3, 4, 5, 90]


# ---- mailbox_read's history digest (Mailbox_History_Digest) --------------------
#
# The hub keeps <state>/mailbox-history/<name>.json (the manager's loop slot
# refreshes it over unread_soft) and serves it at GET /history/<name>. A plain
# read over the soft limit gains a history_digest ref - never the file itself;
# mode="digest" serves the file as "history"; the first-read guard carries the
# ref. test_mailbox_window.py owns the byte-identical-below-the-limit half.

AT = "2026-10-08T10:00:00+00:00"


def _mailbox_env(tmp_path, monkeypatch):
    from directive_queue_mcp import mailbox_client as mc
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret", encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[mailbox]\nhub_url = "http://b:8789"\n'
                   f'token_file = "{tok.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return mc


def _msgs(n, start=1):
    return [{"id": i, "mid": f"01AAA{i:07d}-x", "at": AT, "from": "tobor",
             "to": "devin-overseer", "text": f"m{i}"} for i in range(start, start + n)]


def _history_file(actions=2):
    return {"recipient": "devin-overseer",
            "updated_at": "2026-10-14T11:00:00+00:00",
            "through_seq": 40, "through_mid": "01AAA0000040-x",
            "needs_action": [{"id": i, "kind": "request", "text": f"act {i}"}
                             for i in range(1, actions + 1)],
            "by_topic_latest": [], "counts": {"total": 40, "stale": 0}, "days": []}


class _HistHub:
    """The fake pair-mode transport plus the real hub's GET /history/<name>."""

    def __init__(self, inbox=(), history=None):
        self.inbox, self.history = list(inbox), history

    def __call__(self, hub, tok, method, path, body, timeout):
        if path.startswith("/history/"):
            if self.history is None:
                raise mailbox_client.MailboxError("hub refused (404): no history")
            return {"history": self.history}
        params = dict(p.split("=", 1) for p in path.split("?", 1)[-1].split("&"))
        since = int(params.get("since") or 0)
        key = params.get("key")
        if key is None:
            return {"messages": [m for m in self.inbox if m["id"] > since]}
        return {"messages": [m for m in self.inbox
                             if (m["mid"] > key if m.get("mid") else m["id"] > since)]}


def test_read_above_soft_limit_carries_history_digest_ref_only(tmp_path, monkeypatch):
    """Over [mailbox.manager] unread_soft the normal reply gains history_digest:
    ref + through_seq/updated_at/needs_action counts and a one-line hint - the
    file itself is never embedded in a normal reply."""
    mc = _mailbox_env(tmp_path, monkeypatch)
    monkeypatch.setattr(mc, "_request", _HistHub(inbox=_msgs(35),
                                                 history=_history_file(3)))
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read(limit=50)
    ref = out["history_digest"]
    assert ref["ref"] == "/history/devin-overseer"
    assert ref["through_seq"] == 40 and ref["updated_at"] == "2026-10-14T11:00:00+00:00"
    assert ref["needs_action"] == 3 and ref["unread"] == 35
    assert isinstance(ref["hint"], str) and ref["hint"]
    assert "history" not in out                            # the file stays on the hub


def test_mode_digest_serves_history_when_present_and_not_when_absent(tmp_path,
                                                                     monkeypatch):
    """mode="digest" keeps today's digest key and adds the stored file as
    "history" when the hub has one; without a file the reply is today's."""
    mc = _mailbox_env(tmp_path, monkeypatch)
    monkeypatch.setattr(mc, "_request", _HistHub(inbox=_msgs(35),
                                                 history=_history_file()))
    mc.save_cursor("devin-overseer", (0, ""))
    out = server.mailbox_read(mode="digest")
    assert out["history"] == _history_file()               # the whole stored file
    assert out["mode"] == "digest" and out["digest"]["total"] == 35
    monkeypatch.setattr(mc, "_request", _HistHub(inbox=_msgs(35), history=None))
    out = server.mailbox_read(mode="digest")
    assert "history" not in out and "history_digest" not in out
    assert out["mode"] == "digest" and out["digest"]["total"] == 35


def test_first_read_guard_includes_ref_when_file_exists(tmp_path, monkeypatch):
    """The first-read guard (fresh cursor name, digest + the last day) carries
    the same history_digest ref when the file exists - still a ref, not the
    file; the rest of the guard's reply is unchanged."""
    mc = _mailbox_env(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    inbox = _msgs(300) + [{"id": 900, "mid": "01ZZZ0000900-x", "at": now,
                           "from": "tobor", "to": "devin-overseer", "text": "new"}]
    monkeypatch.setattr(mc, "_request", _HistHub(inbox=inbox,
                                                 history=_history_file(4)))
    out = server.mailbox_read()                            # no cursor -> first read
    assert out["first_read"] is True and out["mode"] == "digest"
    ref = out["history_digest"]
    assert ref["ref"] == "/history/devin-overseer" and ref["needs_action"] == 4
    assert "history" not in out                            # a ref, never the file
