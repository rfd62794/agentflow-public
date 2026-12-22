"""Multi-instance IDE overseer C: `agentflow overseer signal` - the cheap
lease+file write an IDE/CLI entity uses to ask the resident driver for a beat,
plus the hub hello's acceptance of the "overseer-signal"/"overseer-read"
capability strings (spec
docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md §6/§9/§11;
directive Multi_Instance_IDE_Overseer_Skill_IDE_Integration_Directive.md).

The verb never opens a `devin acp` session: nothing here spawns a process at
all - dispatch() is driven in-process exactly like test_entity_leases' CLI
round-trip.
"""

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import leases
from agentflow_loop import overseer_entities as oe
from agentflow_loop.cli_commands import overseer as ov_cmd
from agentflow_loop.cli_commands import overseer_entities as ov_cli

AGENT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"      # a well-formed ULID


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", name="tower-b")


def _session(state_dir, entity, *, auth_role="worker", functional_role="triage",
             actor="devin-tower", agent_id=AGENT_ID, expires_in_s=300):
    """A session.json in the shape the entity's hello stamps (same fields
    test_entity_leases._session writes)."""
    now = datetime.now(timezone.utc)
    return oe.write_session(state_dir, {
        "entity": entity, "functional_role": functional_role,
        "auth_role": auth_role, "actor": actor, "install": "tower-b",
        "agent_id": agent_id,
        "cursor_name": f"{actor}-{agent_id[-6:].lower()}" if agent_id else actor,
        "hello_at": now.isoformat(timespec="seconds"),
        "lease_expires_at": (now + timedelta(seconds=expires_in_s))
                            .isoformat(timespec="seconds")})


def _args(*argv):
    ap = argparse.ArgumentParser(prog="agentflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ov_cmd.add_parser(sub)
    return ap.parse_args(["overseer", *argv])


def _pending(state_dir, entity):
    path = oe.entity_state_dir(state_dir, entity) / "pending_signals.jsonl"
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def test_signal_claims_the_lease_and_appends_a_pending_line(tmp_path, capsys):
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-tower-a1")
    args = _args("signal", "--entity", "triage-tower-a1", "--reason", "queue moved")
    assert ov_cli.dispatch(args, settings) == 0
    assert capsys.readouterr().out.strip() == "signaled"
    held = leases.load(settings.state_dir)
    assert held["entity-signal:tower-b"]["holder"] == "triage-tower-a1"
    lines = _pending(settings.state_dir, "triage-tower-a1")
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["entity"] == "triage-tower-a1"
    assert rec["functional_role"] == "triage"
    assert rec["reason"] == "queue moved"
    assert rec["ts"]


def test_a_second_entitys_signal_coalesces_into_the_first(tmp_path, capsys):
    """entity-signal:<install> is one slot - the loser gets the spec's coalesced
    message, exit 0, and still records its own ask in its own entity dir."""
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-tower-a1")
    _session(settings.state_dir, "review-tower-b2", functional_role="review")
    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                           settings) == 0
    capsys.readouterr()
    assert ov_cli.dispatch(_args("signal", "--entity", "review-tower-b2",
                                 "--reason", "review pile grew"),
                           settings) == 0
    assert "coalesced into signal from triage-tower-a1" in \
        capsys.readouterr().out
    held = leases.load(settings.state_dir)
    assert held["entity-signal:tower-b"]["holder"] == "triage-tower-a1"
    lines = _pending(settings.state_dir, "review-tower-b2")
    assert json.loads(lines[-1])["entity"] == "review-tower-b2"
    assert json.loads(lines[-1])["reason"] == "review pile grew"


def test_observer_auth_role_is_refused(tmp_path, capsys):
    settings = _settings(tmp_path)
    _session(settings.state_dir, "watch-tower-o1", auth_role="observer")
    assert ov_cli.dispatch(_args("signal", "--entity", "watch-tower-o1"),
                           settings) == 1
    assert "observer" in capsys.readouterr().err
    assert "entity-signal:tower-b" not in leases.load(settings.state_dir)
    assert _pending(settings.state_dir, "watch-tower-o1") == []


def test_delegate_and_approver_roles_may_signal(tmp_path):
    for role in ("delegate", "approver"):
        settings = _settings(tmp_path / role)
        entity = f"review-tower-{role[0]}1"
        _session(settings.state_dir, entity, auth_role=role)
        assert ov_cli.dispatch(_args("signal", "--entity", entity),
                               settings) == 0
        held = leases.load(settings.state_dir)
        assert held["entity-signal:tower-b"]["holder"] == entity


def test_a_lapsed_presence_lease_is_refused(tmp_path, capsys):
    settings = _settings(tmp_path)
    _session(settings.state_dir, "stale-tower-s1", expires_in_s=-5)
    assert ov_cli.dispatch(_args("signal", "--entity", "stale-tower-s1"),
                           settings) == 1
    assert "presence" in capsys.readouterr().err
    assert "entity-signal:tower-b" not in leases.load(settings.state_dir)
    assert _pending(settings.state_dir, "stale-tower-s1") == []


def test_an_entity_that_never_helloed_cannot_signal(tmp_path, capsys):
    settings = _settings(tmp_path)
    assert ov_cli.dispatch(_args("signal", "--entity", "ghost-tower-zz"),
                           settings) == 1
    assert "session" in capsys.readouterr().err


def test_pending_signals_stays_bounded_to_50_lines(tmp_path):
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-tower-a1")
    path = oe.entity_state_dir(settings.state_dir, "triage-tower-a1") / \
        "pending_signals.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f'{{"n": {i}}}\n' for i in range(60)),
                    encoding="utf-8")
    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                           settings) == 0
    lines = _pending(settings.state_dir, "triage-tower-a1")
    assert len(lines) == 50
    assert json.loads(lines[-1])["entity"] == "triage-tower-a1"


def test_signal_stamps_the_entitys_mailbox_identity_for_the_cursor(tmp_path):
    """spec §6: the entity's mailbox rides the existing mailbox_client per-agent
    cursor machinery - AGENTFLOW_AGENT (the stable actor) + AGENTFLOW_AGENT_ID
    (the session's ULID) resolve the cursor named in session.json; no custom
    mail_since store."""
    from directive_queue_mcp import mailbox_client
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-tower-a1")
    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                           settings) == 0
    assert os.environ["AGENTFLOW_AGENT"] == "devin-tower"
    assert os.environ["AGENTFLOW_AGENT_ID"] == AGENT_ID
    s = mailbox_client.settings(actor="someone-else")
    assert s.agent == "devin-tower" and s.agent_id == AGENT_ID
    session = json.loads(oe.entity_session_path(settings.state_dir,
                                                "triage-tower-a1")
                         .read_text(encoding="utf-8"))
    assert s.cursor_name == session["cursor_name"] == "devin-tower-9g5fav"


def test_hello_presence_accepts_the_ide_capability_strings(tmp_path):
    """mailbox.py validates capabilities only as a list of strings (each
    truncated at CAPABILITY_MAX_CHARS) - "overseer-signal" and "overseer-read"
    pass through untouched: the no-op confirmation the directive asks for."""
    from agentflow_loop import mailbox
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    row = store.upsert_presence({"entity": "devin-ide", "actor": "devin-ide-laptop",
                                 "kind": "worker", "install": "personal-laptop",
                                 "capabilities": ["overseer-signal",
                                                  "overseer-read"]})
    assert row["capabilities"] == ["overseer-signal", "overseer-read"]
    assert store.presence()[0]["capabilities"] == ["overseer-signal",
                                                   "overseer-read"]
