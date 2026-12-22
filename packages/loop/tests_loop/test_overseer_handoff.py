"""Multi-instance IDE overseer D: the entity lifecycle verbs -
`agentflow overseer join|whoami|list|leave` plus the session-oriented
`handoff <target>` (spec
docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md
§3/§8; Multi_Instance_IDE_Overseer_Visibility_Handoff_Migration_Hardening_Directive.md).

Everything runs in-process: dispatch() gets argparse args and a SimpleNamespace
settings, and the hub half of join/whoami/list is patched at
ov_cli._hub_hello / ov_cli._hub_presence - no server, no network. The registry
stays the source of truth (entity_tokens), never the test.
"""

import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import entity_leases as el
from agentflow_loop import leases
from agentflow_loop import overseer_entities as oe
from agentflow_loop.cli_commands import overseer as ov_cmd
from agentflow_loop.cli_commands import overseer_entities as ov_cli
from directive_queue_mcp import entity_tokens

LEASE = "2099-01-01T00:00:00+00:00"


def _install(tmp_path, monkeypatch, name="personal-laptop", extra=""):
    """[install] name + state_dir in AGENTFLOW_CONFIG - the file
    enroll_overseer reads the [overseer] table and the install name out of."""
    state_dir = tmp_path / "state"
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(
        f'[install]\nname = "{name}"\nstate_dir = "{state_dir.as_posix()}"\n'
        + extra, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return state_dir


def _settings(tmp_path, name="personal-laptop"):
    return SimpleNamespace(state_dir=tmp_path / "state", name=name,
                           pulse=SimpleNamespace(min_signal_interval_s=60))


def _args(*argv):
    ap = argparse.ArgumentParser(prog="agentflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ov_cmd.add_parser(sub)
    return ap.parse_args(["overseer", *argv])


def _session(state_dir, entity, *, auth_role="worker", functional_role="triage",
             actor="devin-laptop", install="personal-laptop", expires_in_s=300):
    """A session.json in the shape a join's hello stamps."""
    now = datetime.now(timezone.utc)
    return oe.write_session(state_dir, {
        "entity": entity, "functional_role": functional_role,
        "auth_role": auth_role, "actor": actor, "install": install,
        "agent_id": "01JABCDEF",
        "cursor_name": f"{actor}-JABCDEF",
        "hello_at": now.isoformat(timespec="seconds"),
        "lease_expires_at": (now + timedelta(seconds=expires_in_s))
                            .isoformat(timespec="seconds")})


def _hubbed(monkeypatch):
    """join's hello seam as a live hub: returns a live presence row and
    records the session dict it was handed, so a test can inspect the hello."""
    seen = []

    def hello(session, settings):
        seen.append(dict(session))
        return {"entity": session["entity"], "actor": session["actor"],
                "kind": "overseer", "install": session["install"],
                "lease_expires_at": LEASE}

    monkeypatch.setattr(ov_cli, "_hub_hello", hello)
    return seen


def _joined(out: str) -> str:
    m = re.search(r"joined as (\S+)", out)
    assert m, out
    return m.group(1)


# ---- join --------------------------------------------------------------------


def test_join_enrolls_writes_session_and_hellos(tmp_path, monkeypatch, capsys):
    """`join --role triage` mints <role>-<install>-<short-id> through
    enroll_overseer, writes the full session.json shape, and hello's the hub -
    the lease_expires_at the hub granted lands in the session."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "worker"\n'
                           '[overseer.actor.triage]\nworker = "devin-laptop"\n')
    settings = _settings(tmp_path)
    seen = _hubbed(monkeypatch)

    assert ov_cli.dispatch(_args("join", "--role", "triage"), settings) == 0

    out = capsys.readouterr().out
    entity = _joined(out)
    assert re.fullmatch(r"triage-laptop-[0-9a-f]{6}", entity)
    assert "auth_role: worker" in out
    assert "actor: devin-laptop" in out
    assert re.search(r"token: \S+", out) and "shown once" in out
    assert f"presence registered until {LEASE}" in out

    session = json.loads(
        oe.entity_session_path(state, entity).read_text(encoding="utf-8"))
    assert set(session) == set(oe.SESSION_FIELDS)
    assert session["entity"] == entity
    assert session["functional_role"] == "triage"
    assert session["auth_role"] == "worker"
    assert session["actor"] == "devin-laptop"
    assert session["install"] == "personal-laptop"
    assert session["lease_expires_at"] == LEASE
    assert session["cursor_name"].startswith("devin-laptop-")

    # the registry stays the source of truth - the token resolves back to it
    registry = entity_tokens.list_entities(state)
    assert [row["entity"] for row in registry] == [entity]
    token = re.search(r"token: (\S+)", out).group(1)
    assert entity_tokens.resolve_entity(state, token)["entity"] == entity

    # the hello carried the identity, the overseer kind and the capabilities
    hello = seen[0]
    assert hello["entity"] == entity and hello["actor"] == "devin-laptop"


def test_join_mints_a_unique_suffix_per_instance(tmp_path, monkeypatch, capsys):
    """Two instances of the same role on one install can never collide on the
    registry's one-row-per-entity rule - the suffix is auto-generated."""
    _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path)
    _hubbed(monkeypatch)
    assert ov_cli.dispatch(_args("join", "--role", "triage"), settings) == 0
    first = _joined(capsys.readouterr().out)
    assert ov_cli.dispatch(_args("join", "--role", "triage"), settings) == 0
    second = _joined(capsys.readouterr().out)
    assert first != second
    assert len(entity_tokens.list_entities(settings.state_dir)) == 2


def test_join_fails_closed_to_observer_without_overseer_config(tmp_path,
                                                               monkeypatch,
                                                               capsys):
    """No [overseer] auth.<role> means read-only - the install opted into
    nothing, so nothing is granted."""
    state = _install(tmp_path, monkeypatch)
    _hubbed(monkeypatch)
    assert ov_cli.dispatch(_args("join", "--role", "review"),
                           _settings(tmp_path)) == 0
    entity = _joined(capsys.readouterr().out)
    session = json.loads(
        oe.entity_session_path(state, entity).read_text(encoding="utf-8"))
    assert session["auth_role"] == "observer"
    assert session["actor"].endswith("-observer")


def test_join_writes_the_session_even_when_the_hub_is_down(tmp_path,
                                                          monkeypatch, capsys):
    """An unreachable hub must not strand the enrollment: the token and
    session.json exist, presence simply starts empty, and the output says so."""
    state = _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path)          # no [mailbox] block, no env: no hub
    assert ov_cli.dispatch(_args("join", "--role", "triage"), settings) == 0
    out = capsys.readouterr().out
    entity = _joined(out)
    assert "presence not registered" in out
    session = json.loads(
        oe.entity_session_path(state, entity).read_text(encoding="utf-8"))
    assert session["lease_expires_at"] == ""


def test_join_auth_override_needs_an_approver(tmp_path, monkeypatch, capsys):
    """--auth above the [overseer] default is self-promotion unless the calling
    actor is an approver. The refusal is enroll_overseer's own - the CLI must
    never route around it."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "observer"\n')
    settings = _settings(tmp_path)
    _hubbed(monkeypatch)

    monkeypatch.setenv("DQ_ACTOR", "devin-ide-laptop")   # not an approver
    assert ov_cli.dispatch(_args("join", "--role", "triage",
                                 "--auth", "worker"), settings) == 1
    assert "approver" in capsys.readouterr().err
    assert entity_tokens.list_entities(state) == []       # nothing enrolled

    monkeypatch.setenv("DQ_ACTOR", "robert-claude")       # scopes to a HUMAN actor
    assert ov_cli.dispatch(_args("join", "--role", "triage",
                                 "--auth", "worker"), settings) == 0
    entity = _joined(capsys.readouterr().out)
    session = json.loads(
        oe.entity_session_path(state, entity).read_text(encoding="utf-8"))
    assert session["auth_role"] == "worker"


# ---- whoami --------------------------------------------------------------------


def test_whoami_prints_the_six_field_record(tmp_path, monkeypatch, capsys):
    state = _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path)
    _hubbed(monkeypatch)
    assert ov_cli.dispatch(_args("join", "--role", "triage"), settings) == 0
    entity = _joined(capsys.readouterr().out)

    monkeypatch.setattr(ov_cli, "_hub_presence",
                        lambda s: [{"entity": entity, "install": "personal-laptop",
                                    "actor": "triage-laptop-x",
                                    "lease_expires_at": LEASE}])
    assert ov_cli.dispatch(_args("whoami"), settings) == 0
    out = capsys.readouterr().out
    for field in ("entity", "functional_role", "auth_role", "actor", "install"):
        assert f"{field}: " in out
    assert f"entity: {entity}" in out
    assert "functional_role: triage" in out
    assert "auth_role: observer" in out
    assert f"lease_expires_at: {LEASE}" in out     # the hub row is authoritative
    assert "present: yes" in out


def test_whoami_resolves_flag_env_then_single_session(tmp_path, monkeypatch,
                                                      capsys):
    state = _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path)
    _session(state, "triage-laptop-a1")
    _session(state, "review-laptop-b2", functional_role="review",
             actor="devin-laptop")
    monkeypatch.setattr(ov_cli, "_hub_presence", lambda s: [])

    # two sessions: no flag and no env resolves to nobody
    assert ov_cli.dispatch(_args("whoami"), settings) == 1
    assert "no entity resolved" in capsys.readouterr().err
    # --entity wins
    assert ov_cli.dispatch(_args("whoami", "--entity", "review-laptop-b2"),
                           settings) == 0
    assert "entity: review-laptop-b2" in capsys.readouterr().out
    # AGENTFLOW_ENTITY is what an IDE pane stamps into its shell
    monkeypatch.setenv("AGENTFLOW_ENTITY", "triage-laptop-a1")
    assert ov_cli.dispatch(_args("whoami"), settings) == 0
    out = capsys.readouterr().out
    assert "entity: triage-laptop-a1" in out
    assert "present: no hub row" in out


# ---- list ----------------------------------------------------------------------


def test_list_merges_hub_sessions_and_lease_holders(tmp_path, monkeypatch,
                                                  capsys):
    """`overseer list` shows the hub presence table (the multi-install view)
    plus this install's local sessions and entity-lease holders (the view that
    works while the hub is down)."""
    _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-laptop-a1")
    assert el.claim_entity_row(settings.state_dir, "review-laptop-b2",
                               "DemoRepo", "D.md")
    monkeypatch.setattr(ov_cli, "_hub_presence", lambda s: [
        {"entity": "watch-tower-e4", "actor": "claude-tower", "kind": "overseer",
         "install": "tower-b", "lease_expires_at": LEASE}])

    assert ov_cli.dispatch(_args("list"), settings) == 0
    out = capsys.readouterr().out
    assert "triage-laptop-a1" in out           # a local session
    assert "review-laptop-b2" in out           # a lease holder with no session
    assert "entity-row:DemoRepo/D.md" in out
    assert "watch-tower-e4" in out             # the hub row
    assert "present" in out


def test_list_filters_by_install(tmp_path, monkeypatch, capsys):
    _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-laptop-a1")
    monkeypatch.setattr(ov_cli, "_hub_presence", lambda s: [
        {"entity": "watch-tower-e4", "actor": "claude-tower", "kind": "overseer",
         "install": "tower-b", "lease_expires_at": LEASE}])

    assert ov_cli.dispatch(_args("list", "--install", "tower-b"),
                           settings) == 0
    out = capsys.readouterr().out
    assert "watch-tower-e4" in out
    assert "triage-laptop-a1" not in out

    # the short suffix names the same install
    assert ov_cli.dispatch(_args("list", "--install", "laptop"),
                           settings) == 0
    out = capsys.readouterr().out
    assert "triage-laptop-a1" in out
    assert "watch-tower-e4" not in out


# ---- leave ---------------------------------------------------------------------


def test_leave_ends_presence_and_releases_leases(tmp_path, monkeypatch, capsys):
    """leave is one locked pass over claims.json: every entity-* lease the
    entity held is gone, the resident driver's driver-signal is untouched, and
    session.json's presence stamp is dead - a signal afterwards is refused."""
    _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path)
    entity = "triage-laptop-a1"
    _session(settings.state_dir, entity)
    assert el.claim_entity_row(settings.state_dir, entity, "DemoRepo", "D.md")
    assert el.claim_entity_signal(settings.state_dir, entity, "personal-laptop")
    leases.save(settings.state_dir, {**leases.load(settings.state_dir),
                "driver-signal:personal-laptop": {
                    "kind": "driver-signal", "key": "personal-laptop",
                    "holder": "devin-overseer", "ttl_s": 60,
                    "claimed_at": 1, "expires_at": datetime.now().timestamp() + 60}})

    assert ov_cli.dispatch(_args("leave", "--entity", entity), settings) == 0
    assert "released 2 lease(s)" in capsys.readouterr().out

    held = leases.load(settings.state_dir)
    assert "entity-row:DemoRepo/D.md" not in held
    assert "entity-signal:personal-laptop" not in held
    assert held["driver-signal:personal-laptop"]["holder"] == "devin-overseer"

    session = json.loads(
        oe.entity_session_path(settings.state_dir, entity)
        .read_text(encoding="utf-8"))
    assert datetime.fromisoformat(session["lease_expires_at"]).timestamp() \
        <= datetime.now(timezone.utc).timestamp()
    # a departed entity cannot signal
    assert ov_cli.dispatch(_args("signal", "--entity", entity), settings) == 1


def test_leave_without_an_entity_is_a_clean_error(tmp_path, capsys):
    settings = _settings(tmp_path)
    assert ov_cli.dispatch(_args("leave"), settings) == 1
    assert "no entity resolved" in capsys.readouterr().err


# ---- handoff ---------------------------------------------------------------------


def test_handoff_target_only_moves_the_current_entitys_leases(tmp_path,
                                                              monkeypatch,
                                                              capsys):
    """`handoff <target>` is the session form: the source is this install's
    current entity (AGENTFLOW_ENTITY), the leases still move in one locked pass
    and only to a target with a live presence lease."""
    _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-laptop-a1")
    _session(settings.state_dir, "review-laptop-b2", functional_role="review")
    assert el.claim_entity_row(settings.state_dir, "triage-laptop-a1",
                               "DemoRepo", "D.md")
    assert el.claim_entity_child(settings.state_dir, "triage-laptop-a1",
                                 "DemoRepo", "C.md")
    monkeypatch.setenv("AGENTFLOW_ENTITY", "triage-laptop-a1")

    assert ov_cli.dispatch(_args("handoff", "review-laptop-b2"),
                           settings) == 0
    assert "handed off 2 lease(s): triage-laptop-a1 -> review-laptop-b2" \
        in capsys.readouterr().out
    held = leases.load(settings.state_dir)
    assert held["entity-row:DemoRepo/D.md"]["holder"] == "review-laptop-b2"
    assert held["entity-child:DemoRepo/C.md"]["holder"] == "review-laptop-b2"


def test_handoff_target_only_needs_a_resolvable_source(tmp_path, capsys):
    """Two sessions and no --entity/env leaves the source ambiguous - a clean
    refusal, never a guess at whose leases move."""
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-laptop-a1")
    _session(settings.state_dir, "review-laptop-b2", functional_role="review")
    assert ov_cli.dispatch(_args("handoff", "review-laptop-b2"),
                           settings) == 1
    assert "no source entity" in capsys.readouterr().err


def test_handoff_still_refuses_a_target_without_live_presence(tmp_path,
                                                              monkeypatch,
                                                              capsys):
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-laptop-a1")
    _session(settings.state_dir, "stale-laptop-b2", expires_in_s=-5)
    assert el.claim_entity_row(settings.state_dir, "triage-laptop-a1",
                               "DemoRepo", "D.md")
    monkeypatch.setenv("AGENTFLOW_ENTITY", "triage-laptop-a1")
    assert ov_cli.dispatch(_args("handoff", "stale-laptop-b2"), settings) == 1
    assert "presence" in capsys.readouterr().err
    assert leases.load(settings.state_dir)["entity-row:DemoRepo/D.md"]["holder"] \
        == "triage-laptop-a1"
