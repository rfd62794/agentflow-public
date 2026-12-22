"""D1: enrolled bearer tokens for the queue MCP's Streamable HTTP endpoint.

spec docs/superpowers/specs/2026-09-27-mcp-entities.md §2/D1 - the acceptance
shape is: a tailnet client holding a `worker` token can call `whoami` and get
the token's actor back; an `observer` token is refused on every write tool; an
unknown token is refused before any tool runs. The registry lives at
<state_dir>/identity/entities.json - token hashes only, file mode 0600.
"""

import asyncio
import errno
import json
import os
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import config, entity_tokens, server, service
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp.entity_auth import (
    EntityGuardMiddleware,
    EntityTokenVerifier,
    WRITE_TOOLS,
)


def _install(tmp_path, monkeypatch, name="personal-laptop", extra=""):
    """A minimal install: [install].name + [install].state_dir in AGENTFLOW_CONFIG,
    plus `extra` TOML (an [overseer] block, say) appended verbatim."""
    state_dir = tmp_path / "state"
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(
        f'[install]\nname = "{name}"\nstate_dir = "{state_dir.as_posix()}"\n' + extra,
        encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return state_dir


def _as_token(record):
    """The fastmcp AccessToken EntityTokenVerifier mints for a record - claims
    carry the whole row, which is what current_actor()/observer_denied() read."""
    from fastmcp.server.auth import AccessToken
    return AccessToken(token="unused", client_id=record["entity"],
                       scopes=[record["role"]], claims=record)


def _auth_as(record):
    """Set the SDK auth context var the way AuthContextMiddleware leaves it for a
    tool call; returns a reset() callable."""
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    marker = auth_context_var.set(AuthenticatedUser(_as_token(record)))
    return lambda: auth_context_var.reset(marker)


# ---- the registry ------------------------------------------------------------

def test_enroll_then_resolve_roundtrips_the_record(tmp_path):
    state = tmp_path / "state"
    token = entity_tokens.enroll(state, "devin-obs", "observer")

    rec = entity_tokens.resolve(state, token)

    assert rec is not None
    assert rec["entity"] == "devin-obs"
    assert rec["actor"] == "devin-obs-observer"
    assert rec["role"] == "observer"
    assert rec["created_at"]


def test_the_registry_stores_only_the_tokens_hash(tmp_path):
    state = tmp_path / "state"
    token = entity_tokens.enroll(state, "devin-ide", "worker")

    text = (state / "identity" / "entities.json").read_text(encoding="utf-8")

    assert token not in text                        # the bearer is never stored
    assert len(json.loads(text)) == 1               # one record, keyed by hash


def test_the_registry_file_is_user_only(tmp_path):
    state = tmp_path / "state"
    entity_tokens.enroll(state, "devin-ide", "worker")
    path = state / "identity" / "entities.json"
    assert path.exists()
    # Windows os.stat reports no real POSIX permission bits, so the mode check
    # is POSIX-only; the file is written through the same O_CREAT|0o600 path on
    # every platform.
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


def test_enroll_refuses_a_second_enroll_for_the_same_entity(tmp_path):
    state = tmp_path / "state"
    entity_tokens.enroll(state, "devin-ide", "worker")
    with pytest.raises(entity_tokens.EntityTokenError, match="already enrolled"):
        entity_tokens.enroll(state, "devin-ide", "observer")


def test_enroll_validation(tmp_path):
    state = tmp_path / "state"
    with pytest.raises(entity_tokens.EntityTokenError):
        entity_tokens.enroll(state, "Bad Name!", "worker")
    with pytest.raises(entity_tokens.EntityTokenError, match="role"):
        entity_tokens.enroll(state, "devin-ide", "root")


def test_revoke_kills_the_token_immediately(tmp_path):
    state = tmp_path / "state"
    token = entity_tokens.enroll(state, "devin-ide", "worker")

    assert entity_tokens.revoke(state, "devin-ide") is True
    assert entity_tokens.resolve(state, token) is None
    assert entity_tokens.revoke(state, "devin-ide") is False


def test_rotate_revokes_the_old_token_and_keeps_the_record(tmp_path):
    state = tmp_path / "state"
    old = entity_tokens.enroll(state, "devin-ide", "worker")

    new = entity_tokens.rotate(state, "devin-ide")

    assert new != old
    assert entity_tokens.resolve(state, old) is None
    rec = entity_tokens.resolve(state, new)
    assert rec["entity"] == "devin-ide" and rec["role"] == "worker"
    with pytest.raises(entity_tokens.EntityTokenError, match="not enrolled"):
        entity_tokens.rotate(state, "ghost")


def test_resolve_fails_closed_on_missing_and_malformed_state(tmp_path):
    state = tmp_path / "state"
    assert entity_tokens.resolve(state, "anything") is None        # no registry at all
    token = entity_tokens.enroll(state, "devin-ide", "worker")
    assert entity_tokens.resolve(state, token + "x") is None       # unknown token
    (state / "identity" / "entities.json").write_text("{not json", encoding="utf-8")
    assert entity_tokens.resolve(state, token) is None             # malformed file


def test_observer_actor_never_lands_in_an_authority_set(tmp_path, monkeypatch):
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    token = entity_tokens.enroll(state, "devin-obs", "observer")
    actor = entity_tokens.resolve(state, token)["actor"]
    assert actor == "devin-obs-observer"
    assert actor not in qb.HUMAN_ACTORS | qb.DELEGATE_ACTORS | qb.DISPATCH_ACTORS
    with pytest.raises(entity_tokens.EntityTokenError, match="observer"):
        entity_tokens.enroll(state, "other-obs", "observer", install="tower-b")


def test_actor_scopes_to_the_install_like_human_actor(tmp_path, monkeypatch):
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    token = entity_tokens.enroll(state, "devin-ide", "worker")
    assert entity_tokens.resolve(state, token)["actor"] == "devin-ide-laptop"


def test_install_claim_only_when_the_actor_is_roberts(tmp_path, monkeypatch):
    """--install is honored only when the actor it derives is one of Robert's own
    names: the approver path. Anything else is refused outright."""
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    with pytest.raises(entity_tokens.EntityTokenError, match="install"):
        entity_tokens.enroll(state, "devin-ide", "worker", install="tower-b")
    token = entity_tokens.enroll(state, "robert-claude", "approver",
                                 install="tower-b")
    assert entity_tokens.resolve(state, token)["actor"] == "robert-claude-tower"


def test_enroll_refuses_robert_claude_as_a_worker(tmp_path, monkeypatch):
    """The finding: config.human_actor ignores role entirely, so
    `robert-claude --role worker` used to derive robert-claude-laptop (a
    HUMAN_ACTORS member) and hand a "worker" token full Robert authority.
    Both the suffixed-collision shape (install configured) and the bare
    shape (no install configured at all, so human_actor returns the entity
    unchanged) must refuse - for every role that isn't approver."""
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    for role in ("worker", "delegate"):
        with pytest.raises(entity_tokens.EntityTokenError, match="reserved"):
            entity_tokens.enroll(state / role, "robert-claude", role)

    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)   # no install configured at all
    for role in ("worker", "delegate"):
        with pytest.raises(entity_tokens.EntityTokenError, match="reserved"):
            entity_tokens.enroll(tmp_path / f"bare-{role}", "robert-claude", role)


def test_enroll_refuses_devin_overseer_as_a_worker(tmp_path, monkeypatch):
    """Same bug, the delegate side: on an install with no [install].name at
    all, config.human_actor("devin-overseer") returns it unchanged - the
    literal DELEGATE_ACTORS member - and used to mint worker-role tokens
    carrying delegate authority. (The observer role is unaffected: it always
    gets the structural -observer suffix, which never collides.)"""
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    with pytest.raises(entity_tokens.EntityTokenError, match="reserved"):
        entity_tokens.enroll(tmp_path, "devin-overseer", "worker")


def test_enroll_approver_with_explicit_install_still_succeeds(tmp_path, monkeypatch):
    """The one legitimate edge _actor_is_properly_reserved must not close:
    Robert minting his own approver token for a named install."""
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    token = entity_tokens.enroll(state, "robert-claude", "approver", install="tower-b")
    rec = entity_tokens.resolve(state, token)
    assert rec["actor"] == "robert-claude-tower"
    assert rec["role"] == "approver"


def test_resolve_fails_closed_on_a_hand_edited_reserved_actor(tmp_path):
    """A registry record enroll() would now refuse to create (a pre-fix
    leftover, or someone hand-editing entities.json) must not resolve just
    because it is already sitting in the file - resolve() re-checks the same
    invariant and audits the denial."""
    state = tmp_path / "state"
    token = "hand-crafted-token"
    registry = {
        entity_tokens._hash(token): {
            "entity": "robert-claude", "actor": "robert-claude", "role": "worker",
            "install": "", "created_at": "2026-01-01T00:00:00+00:00",
        }
    }
    entity_tokens._save(state, registry)

    assert entity_tokens.resolve(state, token) is None

    audit = (state / "entities-audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(audit) == 1
    row = json.loads(audit[0])
    assert row["entity"] == "robert-claude"
    assert row["actor"] == "robert-claude"
    assert row["role"] == "worker"
    assert row["denied"] == "reserved-actor-role-mismatch"


def test_resolve_still_honours_a_properly_reserved_record(tmp_path):
    """The flip side: an approver-role record that legitimately holds a
    HUMAN_ACTORS name, or a delegate-role record holding devin-overseer,
    still resolves - the defence-in-depth check is role-aware, not a blanket
    ban on reserved actors."""
    state = tmp_path / "state"
    approver_token, delegate_token = "approver-tok", "delegate-tok"
    registry = {
        entity_tokens._hash(approver_token): {
            "entity": "robert-claude", "actor": "robert-claude-tower",
            "role": "approver", "install": "tower-b", "created_at": "2026-01-01",
        },
        entity_tokens._hash(delegate_token): {
            "entity": "devin-overseer", "actor": "devin-overseer",
            "role": "delegate", "install": "", "created_at": "2026-01-01",
        },
    }
    entity_tokens._save(state, registry)

    assert entity_tokens.resolve(state, approver_token)["actor"] == "robert-claude-tower"
    assert entity_tokens.resolve(state, delegate_token)["actor"] == "devin-overseer"


def test_list_shows_entity_role_install_created_never_a_token(tmp_path):
    state = tmp_path / "state"
    token = entity_tokens.enroll(state, "devin-ide", "worker", install=None)
    rows = entity_tokens.list_entities(state)
    assert rows == [{"entity": "devin-ide", "role": "worker",
                     "install": "", "created_at": rows[0]["created_at"]}]
    assert token not in json.dumps(rows)             # and never the hash either
    assert entity_tokens.list_entities(tmp_path / "empty") == []


# ---- overseer functional-role enrollment (multi-instance IDE overseer A) ---------

def test_enroll_overseer_generates_a_namespaced_entity(tmp_path, monkeypatch):
    """entity = <functional_role>-<install label>-<short id>; the caller never
    picks it. With no [overseer] config the auth role fails closed to observer
    and the actor takes the structural <entity>-observer shape."""
    state = _install(tmp_path, monkeypatch, "personal-laptop")

    token, entity = entity_tokens.enroll_overseer(state, "triage", "personal-laptop")

    assert re.fullmatch(r"triage-laptop-[0-9a-f]{6}", entity)
    rec = entity_tokens.resolve_entity(state, token)
    assert rec["entity"] == entity
    assert rec["functional_role"] == "triage"
    assert rec["role"] == "observer"
    assert rec["actor"] == f"{entity}-observer"
    assert rec["install"] == "personal-laptop"


def test_enroll_overseer_entities_are_unique_per_instance(tmp_path, monkeypatch):
    """Two IDE instances of the same role on one install get different
    entities - the auto-generated suffix is the whole point."""
    state = _install(tmp_path, monkeypatch)
    _t1, e1 = entity_tokens.enroll_overseer(state, "triage", "personal-laptop")
    _t2, e2 = entity_tokens.enroll_overseer(state, "triage", "personal-laptop")
    assert e1 != e2


def test_enroll_overseer_reads_auth_and_actor_from_overseer_config(tmp_path, monkeypatch):
    """[overseer] auth.<functional_role> supplies the default auth_role and
    [overseer] actor.<functional_role>.<auth_role> supplies the stable queue
    actor the token logs as."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "worker"\n'
                           '[overseer.actor.triage]\nworker = "devin-laptop"\n')

    token, entity = entity_tokens.enroll_overseer(state, "triage", "personal-laptop")

    rec = entity_tokens.resolve_entity(state, token)
    assert re.fullmatch(r"triage-laptop-[0-9a-f]{6}", entity)
    assert rec["role"] == "worker"
    assert rec["actor"] == "devin-laptop"
    assert rec["functional_role"] == "triage"
    assert rec["install"] == "personal-laptop"


def test_enroll_overseer_actor_map_falls_back_to_the_plain_derivation(tmp_path, monkeypatch):
    """No actor row for the (functional_role, auth_role) pair -> _actor_for's
    entity-scoped derivation, exactly as a hand-enrolled token would get."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "worker"\n')

    token, entity = entity_tokens.enroll_overseer(state, "triage", "personal-laptop")

    rec = entity_tokens.resolve_entity(state, token)
    assert rec["actor"] == f"{entity}-laptop"
    assert rec["role"] == "worker"
    assert rec["install"] == "personal-laptop"


def test_enroll_overseer_a_delegate_map_entry_works_for_a_delegate_role(tmp_path, monkeypatch):
    """The legitimate edge: (triage, delegate) -> devin-overseer is the spec's
    'act like the resident driver, still attributed as triage-*' shape."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "delegate"\n'
                           '[overseer.actor.triage]\ndelegate = "devin-overseer"\n')

    token, _entity = entity_tokens.enroll_overseer(state, "triage", "personal-laptop")

    rec = entity_tokens.resolve_entity(state, token)
    assert rec["actor"] == "devin-overseer"
    assert rec["role"] == "delegate"
    assert rec["functional_role"] == "triage"


def test_enroll_overseer_configured_actor_still_passes_the_reserved_check(
        tmp_path, monkeypatch):
    """A [overseer] actor map naming a reserved actor is honored only for the
    role allowed to hold it - a map typo must not mint a worker token that
    carries devin-overseer's delegate name."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "worker"\n'
                           '[overseer.actor.triage]\nworker = "devin-overseer"\n')
    with pytest.raises(entity_tokens.EntityTokenError, match="reserved"):
        entity_tokens.enroll_overseer(state, "triage", "personal-laptop")


def test_enroll_overseer_refuses_self_promotion(tmp_path, monkeypatch):
    """An explicit auth_role different from the configured default is an
    override - only an approver actor may mint it. A worker-actor caller and a
    delegate-actor caller are both refused outright."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "observer"\n')
    for caller in ("devin-ide-laptop", "devin-overseer"):
        monkeypatch.setenv("DQ_ACTOR", caller)
        with pytest.raises(entity_tokens.EntityTokenError, match="approver"):
            entity_tokens.enroll_overseer(state / caller, "triage",
                                          "personal-laptop", auth_role="worker")


def test_enroll_overseer_honours_an_approvers_override(tmp_path, monkeypatch):
    """Robert (DQ_ACTOR=robert-claude, scoped to the HUMAN_ACTORS member
    robert-claude-laptop on this install) may override the configured auth
    default."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "observer"\n')
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")

    token, entity = entity_tokens.enroll_overseer(state, "triage",
                                                  "personal-laptop", auth_role="worker")

    rec = entity_tokens.resolve_entity(state, token)
    assert rec["role"] == "worker"
    assert re.fullmatch(r"triage-laptop-[0-9a-f]{6}", entity)


def test_enroll_overseer_matching_the_default_needs_no_approver(tmp_path, monkeypatch):
    """Passing the same auth_role the config already defaults to is not an
    override - no approver stamp required."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "worker"\n')
    monkeypatch.setenv("DQ_ACTOR", "devin-ide-laptop")

    token, _entity = entity_tokens.enroll_overseer(state, "triage",
                                                   "personal-laptop", auth_role="worker")

    assert entity_tokens.resolve_entity(state, token)["role"] == "worker"


def test_enroll_overseer_an_invalid_configured_auth_role_is_a_config_error(
        tmp_path, monkeypatch):
    """auth.<functional_role> naming a role outside ROLES is a mistake to
    surface, not something to silently demote to observer."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "superuser"\n')
    with pytest.raises(entity_tokens.EntityTokenError, match="auth.triage"):
        entity_tokens.enroll_overseer(state, "triage", "personal-laptop")


def test_enroll_overseer_validation(tmp_path):
    state = tmp_path / "state"
    with pytest.raises(entity_tokens.EntityTokenError, match="functional_role"):
        entity_tokens.enroll_overseer(state, "Bad Role!", "personal-laptop")
    with pytest.raises(entity_tokens.EntityTokenError, match="install"):
        entity_tokens.enroll_overseer(state, "triage", "")
    with pytest.raises(entity_tokens.EntityTokenError, match="auth_role"):
        entity_tokens.enroll_overseer(state, "triage", "personal-laptop",
                                      auth_role="root")


def test_rotate_preserves_functional_role(tmp_path, monkeypatch):
    """A rotated overseer token keeps the record's functional_role, actor and
    role - the instance identity survives rotation exactly like a plain
    entity's does."""
    state = _install(tmp_path, monkeypatch,
                     extra='[overseer.auth]\ntriage = "worker"\n')
    token, entity = entity_tokens.enroll_overseer(state, "triage", "personal-laptop")

    new = entity_tokens.rotate(state, entity)

    assert entity_tokens.resolve(state, token) is None
    rec = entity_tokens.resolve_entity(state, new)
    assert rec["functional_role"] == "triage"
    assert rec["role"] == "worker"


def test_resolve_entity_reports_an_empty_functional_role_for_legacy_records(tmp_path):
    """A record enrolled before functional_role existed resolves with "" for
    the field, never a KeyError."""
    state = tmp_path / "state"
    token = "legacy-token"
    entity_tokens._save(state, {
        entity_tokens._hash(token): {
            "entity": "devin-ide", "actor": "devin-ide-laptop", "role": "worker",
            "install": "personal-laptop", "created_at": "2026-01-01",
        }
    })
    rec = entity_tokens.resolve_entity(state, token)
    assert rec["functional_role"] == ""
    assert entity_tokens.resolve_entity(state, "no-such-token") is None


# ---- the verifier --------------------------------------------------------------

def _verified(state, token):
    return asyncio.run(EntityTokenVerifier().verify_token(token))


def test_verifier_mints_an_access_token_with_the_record_as_claims(
        tmp_path, monkeypatch):
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    token = entity_tokens.enroll(state, "devin-ide", "worker")

    at = _verified(state, token)

    assert at is not None
    assert at.client_id == "devin-ide"
    assert at.scopes == ["worker"]
    assert at.claims["actor"] == "devin-ide-laptop"


def test_verifier_refuses_unknown_revoked_and_unconfigured(tmp_path, monkeypatch):
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    token = entity_tokens.enroll(state, "devin-ide", "worker")

    assert _verified(state, "not-a-token") is None
    entity_tokens.revoke(state, "devin-ide")
    assert _verified(state, token) is None
    monkeypatch.delenv("AGENTFLOW_CONFIG")           # no state dir at all
    assert _verified(state, token) is None


# ---- current_actor --------------------------------------------------------------

def test_a_bearer_claim_beats_the_hub_processes_own_env_actor(monkeypatch):
    """The hub is one process serving many callers: its own DQ_ACTOR describes
    the process, never a remote caller, so a request that carries a bearer claim
    is that claim's actor even when the env names Robert (cleanroom review,
    laptop mail #875). Without a claim (stdio) DQ_ACTOR decides exactly as before."""
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    reset = _auth_as({"entity": "devin-ide", "actor": "devin-ide-laptop",
                      "role": "worker"})
    try:
        assert service.current_actor() == "devin-ide-laptop"
        assert server.whoami()["actor"] == "devin-ide-laptop"
    finally:
        reset()
    assert service.current_actor() == "robert-claude"      # stdio path: env still decides


def test_serve_refuses_to_start_with_dq_actor_in_the_env(tmp_path, monkeypatch):
    """`mailbox serve` with DQ_ACTOR set would hand that actor to every caller the
    verifier lets in; it refuses before binding anything, naming the variable."""
    from agentflow_loop import mailbox_cli, mailbox_mcp
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "absent.toml"))
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    served = []
    monkeypatch.setattr(mailbox_cli, "serve", lambda *a, **kw: served.append(1))
    monkeypatch.setattr(mailbox_mcp, "start", lambda *a, **kw: served.append(2))
    rc = mailbox_cli.main(SimpleNamespace(
        mailbox_cmd="serve", token_file=str(tok), store=str(tmp_path / "m.jsonl"),
        bind="127.0.0.1", port=8789, wait=0, mcp_port=None, hub=None, as_=None))
    assert rc != 0
    assert served == []                      # neither the hub nor the MCP thread started


def test_bearer_claims_supply_the_actor_when_no_env_actor(monkeypatch):
    reset = _auth_as({"entity": "devin-ide", "actor": "devin-ide-laptop",
                      "role": "worker"})
    try:
        assert service.current_actor() == "devin-ide-laptop"
        assert server.whoami()["actor"] == "devin-ide-laptop"
    finally:
        reset()
    monkeypatch.delenv("DQ_ACTOR", raising=False)
    assert service.current_actor() == "unknown"


def test_a_delegate_token_downgrades_inside_a_dispatched_run(monkeypatch):
    """The token's actor goes through _scoped_actor exactly like DQ_ACTOR does -
    a delegate in a dispatched run is plain devin, never a Robert stamp."""
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    reset = _auth_as({"entity": "ovr", "actor": "devin-overseer",
                      "role": "delegate"})
    try:
        assert service.current_actor() == "devin"
    finally:
        reset()


# ---- the observer sweep ------------------------------------------------------------

def _queued_directive(repo, monkeypatch, assigned_to="robert"):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    path = repo / "docs" / "directives" / "d.md"
    path.write_text("# D\n\n" + qb.render(qb.QueueState("Queued", assigned_to)) + "\n",
                    encoding="utf-8")
    return path


def test_observer_is_refused_on_every_write_tool(repo, tmp_path, monkeypatch):
    """The spec's read-only client: the -observer actor is in no authority set,
    so the existing gates refuse it everywhere - and the three write paths that
    had no membership gate (create_directive, mailbox_send, collective_relay)
    plus set_status carry the one narrow claim check added for D1."""
    _queued_directive(repo, monkeypatch)
    reset = _auth_as({"entity": "devin-obs", "actor": "devin-obs-observer",
                      "role": "observer"})
    try:
        refused = {
            "set_directive_status": server.set_directive_status(
                "DemoRepo", "d.md", "Blocked", "Queued", note="x"),
            "approve_directive": server.approve_directive("DemoRepo", "d.md"),
            "mark_done": server.mark_done("DemoRepo", "d.md"),
            "dispatch_directive": server.dispatch_directive("DemoRepo", "d.md"),
            "create_directive": server.create_directive(
                "DemoRepo", "x", parent="d.md", status="Queued", title="t",
                body="b", assigned_to="devin"),
            "mailbox_send": server.mailbox_send("claude-tower", "hi"),
            "collective_relay": server.collective_relay("tower", "status"),
            "power": server.power(mode="paused"),
        }
    finally:
        reset()
    assert WRITE_TOOLS <= set(refused)     # the sweep covers every classified write
    for tool, out in refused.items():
        assert "error" in out, f"{tool} did not refuse an observer: {out}"


def test_set_directive_status_and_create_refuse_the_observer_directly(
        repo, tmp_path, monkeypatch):
    """The added guards refuse on the observer claim itself, not by accident of a
    later gate - the message names read-only."""
    _queued_directive(repo, monkeypatch)
    reset = _auth_as({"entity": "devin-obs", "actor": "devin-obs-observer",
                      "role": "observer"})
    try:
        out = server.set_directive_status("DemoRepo", "d.md", "Blocked", "Queued",
                                          note="x")
        assert "read-only" in out["error"]
        out = server.create_directive("DemoRepo", "x", parent="d.md",
                                      status="Queued", title="t", body="b",
                                      assigned_to="devin")
        assert "read-only" in out["error"]
    finally:
        reset()


# ---- the guard middleware: rate limits + audit --------------------------------------

async def _call(mw, tool, arguments=None, result=None):
    """Drive EntityGuardMiddleware.on_call_tool with a stub next-handler."""
    from fastmcp.server.middleware import MiddlewareContext

    async def call_next(_ctx):
        return result if result is not None else {"ok": True}

    ctx = MiddlewareContext(
        message=SimpleNamespace(name=tool, arguments=arguments or {}))
    return await mw.on_call_tool(ctx, call_next)


def _observer_ctx():
    return _auth_as({"entity": "devin-obs", "actor": "devin-obs-observer",
                     "role": "observer"})


def test_write_and_read_windows_are_per_entity_and_per_kind(monkeypatch):
    from fastmcp.exceptions import ToolError
    mw = EntityGuardMiddleware(write_limit=2, read_limit=2)
    rec = {"entity": "devin-ide", "actor": "devin-ide-laptop", "role": "worker"}
    reset = _auth_as(rec)
    try:
        asyncio.run(_call(mw, "whoami"))
        asyncio.run(_call(mw, "whoami"))
        with pytest.raises(ToolError, match="rate limit"):
            asyncio.run(_call(mw, "whoami"))           # reads exhausted
        asyncio.run(_call(mw, "mailbox_send"))         # writes still open
        asyncio.run(_call(mw, "mark_done"))
        with pytest.raises(ToolError, match="rate limit"):
            asyncio.run(_call(mw, "power"))            # writes exhausted
    finally:
        reset()
    # A different entity has its own windows.
    reset = _auth_as({"entity": "claude-desktop", "actor": "claude-desktop-laptop",
                      "role": "worker"})
    try:
        asyncio.run(_call(mw, "whoami"))
        asyncio.run(_call(mw, "mark_done"))
    finally:
        reset()


def test_stdio_calls_bypass_the_guard_entirely():
    """No authenticated token means stdio-style: the middleware passes through
    without touching the rate windows."""
    mw = EntityGuardMiddleware(write_limit=0, read_limit=0)
    for _ in range(3):
        assert asyncio.run(_call(mw, "mailbox_send")) == {"ok": True}


def test_a_successful_write_audit_lines_and_a_refusal_does_not(
        tmp_path, monkeypatch):
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    audit = state / "entities-audit.jsonl"
    mw = EntityGuardMiddleware()
    reset = _observer_ctx()                              # role does not matter here
    try:
        asyncio.run(_call(mw, "mark_done",
                          {"repo": "DemoRepo", "filename": "d.md",
                           "secret-body": "kept out"},
                          result={"status": "Done"}))
        asyncio.run(_call(mw, "mark_done", {"repo": "DemoRepo"},
                          result={"error": "refused"}))          # refused: no line
        asyncio.run(_call(mw, "whoami", result={"actor": "x"}))  # read: no line
    finally:
        reset()

    lines = audit.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["entity"] == "devin-obs"
    assert row["actor"] == "devin-obs-observer"
    assert row["role"] == "observer"
    assert row["tool"] == "mark_done"
    assert row["args_summary"] == {"repo": "DemoRepo", "filename": "d.md"}
    assert "secret-body" not in lines[0]


# ---- the tailnet Host/Origin guard ---------------------------------------------------

def test_allowed_hosts_is_the_tailnet_ip_and_this_hostname(monkeypatch):
    from agentflow_loop import mailbox_mcp
    monkeypatch.setattr(mailbox_mcp.socket, "gethostname", lambda: "the-laptop")

    assert mailbox_mcp._allowed_hosts("100.64.1.2") == ["100.64.1.2", "the-laptop"]

    # A hostname lookup failure narrows the list rather than raising.
    def _boom():
        raise OSError("no hostname")
    monkeypatch.setattr(mailbox_mcp.socket, "gethostname", _boom)
    assert mailbox_mcp._allowed_hosts("100.64.1.2") == ["100.64.1.2"]


def test_run_passes_allowed_hosts_to_the_queue_mcp(monkeypatch):
    """Without an explicit allowed_hosts, FastMCP's HostOriginGuardMiddleware
    only auto-validates Host/Origin for a loopback bind - this endpoint binds
    the tailnet IP on purpose, so `_run` must pass allowed_hosts itself or DNS-
    rebinding protection is silently off for every real deployment."""
    from agentflow_loop import mailbox_mcp
    from directive_queue_mcp import server as queue_server
    monkeypatch.setattr(mailbox_mcp.socket, "gethostname", lambda: "the-laptop")
    seen = {}
    monkeypatch.setattr(queue_server.mcp, "run", lambda **kw: seen.update(kw))

    mailbox_mcp._run("100.64.1.2", 8790)

    assert seen["allowed_hosts"] == ["100.64.1.2", "the-laptop"]
    assert seen["host"] == "100.64.1.2" and seen["port"] == 8790


def test_run_retries_a_transient_bind_failure_then_succeeds(monkeypatch):
    """The tailnet address not being up yet is the same OSError class
    mailbox.serve() already retries a bind around. A one-shot `_run` used to
    let this beat the hub's own bind race and die forever the moment it lost
    it; it must hold the daemon thread open and try again instead."""
    from agentflow_loop import mailbox_mcp
    from directive_queue_mcp import server as queue_server
    monkeypatch.setattr(mailbox_mcp.socket, "gethostname", lambda: "the-laptop")
    calls = []

    def flaky(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise OSError(errno.EADDRNOTAVAIL, "cannot assign requested address")
    monkeypatch.setattr(queue_server.mcp, "run", flaky)
    slept = []

    mailbox_mcp._run("100.64.1.2", 8790, wait=5, sleep=slept.append)

    assert len(calls) == 2                     # the second bind attempt succeeded
    assert slept and slept[0] > 0               # backed off before retrying


_AGENTFLOW_TOML = """
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
"""


def _agentflow_config(tmp_path, monkeypatch) -> Path:
    """A full, valid agentflow_loop.config.load() install - the one _log()
    reads state_dir/log_file from (mirroring mailbox_cli._timed's own
    best-effort config.load() call)."""
    ws, sd = tmp_path / "ws", tmp_path / "state"
    ws.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(_AGENTFLOW_TOML.format(ws=ws.as_posix(), sd=sd.as_posix()),
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return sd


def test_run_gives_up_and_logs_once_the_wait_is_exhausted(tmp_path, monkeypatch, capsys):
    """stderr is invisible under the pythonw the mailbox task actually runs
    as - agentflow.log is the one sink a silent death can't take away."""
    from agentflow_loop import mailbox_mcp
    from directive_queue_mcp import server as queue_server
    state_dir = _agentflow_config(tmp_path, monkeypatch)
    monkeypatch.setattr(mailbox_mcp.socket, "gethostname", lambda: "the-laptop")

    def boom(**kw):
        raise OSError(errno.EADDRNOTAVAIL, "cannot assign requested address")
    monkeypatch.setattr(queue_server.mcp, "run", boom)

    mailbox_mcp._run("100.64.1.2", 8790, wait=0)

    err = capsys.readouterr().err
    assert "queue MCP on http://100.64.1.2:8790/mcp stopped" in err
    log_text = (state_dir / "agentflow.log").read_text(encoding="utf-8")
    assert "queue MCP on http://100.64.1.2:8790/mcp stopped" in log_text


def test_run_does_not_retry_a_non_transient_error(monkeypatch, capsys):
    """A real bug in the listener (not a startup race) fails once and says
    so - retrying it forever would just hide it."""
    from agentflow_loop import mailbox_mcp
    from directive_queue_mcp import server as queue_server
    monkeypatch.setattr(mailbox_mcp.socket, "gethostname", lambda: "the-laptop")
    calls = []

    def boom(**kw):
        calls.append(kw)
        raise ValueError("boom")
    monkeypatch.setattr(queue_server.mcp, "run", boom)

    mailbox_mcp._run("100.64.1.2", 8790, wait=30)

    assert len(calls) == 1
    assert "stopped: boom" in capsys.readouterr().err


# ---- the mailbox serve branch + the CLI ----------------------------------------------

def test_serve_starts_the_mcp_listener_in_the_same_process(tmp_path, monkeypatch):
    """`mailbox serve` runs the hub AND the queue MCP's HTTP endpoint in one
    process: the MCP thread gets the same bind and --mcp-port (default
    [mailbox] mcp_port, else port + 1)."""
    from agentflow_loop import mailbox_cli, mailbox_mcp

    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "absent.toml"))

    started = threading.Event()
    seen = {}

    def fake_mcp(host, port):
        seen.update(host=host, port=port)
        started.set()

    fake_hub = SimpleNamespace(serve_forever=lambda: None)
    monkeypatch.setattr(mailbox_mcp, "_run", fake_mcp)
    monkeypatch.setattr(mailbox_cli, "serve", lambda *a, **kw: fake_hub)

    rc = mailbox_cli.main(SimpleNamespace(
        mailbox_cmd="serve", token_file=str(tok), store=str(tmp_path / "m.jsonl"),
        bind="127.0.0.1", port=8789, wait=0, mcp_port=None,
        hub=None, as_=None))

    assert rc == 0
    assert started.wait(timeout=5)
    assert seen == {"host": "127.0.0.1", "port": 8790}   # --port + 1 default


def test_serve_honours_an_explicit_mcp_port(tmp_path, monkeypatch):
    from agentflow_loop import mailbox_cli, mailbox_mcp
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "absent.toml"))
    started = threading.Event()
    seen = {}
    monkeypatch.setattr(mailbox_mcp, "_run",
                        lambda h, p: (seen.update(host=h, port=p), started.set()))
    monkeypatch.setattr(mailbox_cli, "serve",
                        lambda *a, **kw: SimpleNamespace(serve_forever=lambda: None))
    mailbox_cli.main(SimpleNamespace(
        mailbox_cmd="serve", token_file=str(tok), store=str(tmp_path / "m.jsonl"),
        bind="127.0.0.1", port=8789, wait=0, mcp_port=9100, hub=None, as_=None))
    assert started.wait(timeout=5)
    assert seen["port"] == 9100


def test_identity_token_cli_roundtrip(tmp_path, monkeypatch, capsys):
    """enroll prints the token exactly once; list shows the record without it;
    revoke kills it - the whole lifecycle through the CLI's dispatch helper."""
    _install(tmp_path, monkeypatch, "personal-laptop")   # actor scoping source
    from agentflow_loop import cli
    settings = SimpleNamespace(state_dir=tmp_path / "state", name="personal-laptop")

    args = SimpleNamespace(token_cmd="enroll", entity="devin-ide",
                           role="worker", install=None)
    assert cli._identity_token(args, settings, entity_tokens) == 0
    out = capsys.readouterr().out
    token = out.splitlines()[0]
    assert out.count(token) == 1                          # printed exactly once
    assert entity_tokens.resolve(settings.state_dir, token)["actor"] == "devin-ide-laptop"

    assert cli._identity_token(SimpleNamespace(token_cmd="list"),
                               settings, entity_tokens) == 0
    listing = capsys.readouterr().out
    assert "devin-ide" in listing and "worker" in listing
    assert token not in listing                           # list never shows it

    args = SimpleNamespace(token_cmd="revoke", entity="devin-ide",
                           role=None, install=None)
    assert cli._identity_token(args, settings, entity_tokens) == 0
    assert entity_tokens.resolve(settings.state_dir, token) is None

    # And a validation refusal raises EntityTokenError for the dispatch wrapper
    # to turn into a clean exit-1, never a traceback.
    with pytest.raises(entity_tokens.EntityTokenError):
        cli._identity_token(
            SimpleNamespace(token_cmd="enroll", entity="bad name",
                            role="worker", install=None),
            settings, entity_tokens)


# ---- protocol level: a real Streamable HTTP exchange ---------------------------------

def _wait_for_port(port, deadline=15.0):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def test_streamable_http_end_to_end(repo, tmp_path, monkeypatch):
    """A real listener, a real FastMCP client: a worker token's whoami returns
    its own actor, an observer token is refused on a write, an unknown token
    never reaches a tool. This is also the check that mcp.run(transport='http',
    host=..., port=...) works directly - no http_app()+uvicorn fallback."""
    state = _install(tmp_path, monkeypatch, "personal-laptop")
    _queued_directive(repo, monkeypatch)
    worker = entity_tokens.enroll(state, "devin-ide", "worker")
    observer = entity_tokens.enroll(state, "devin-obs", "observer")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    threading.Thread(
        target=lambda: server.mcp.run(transport="http", host="127.0.0.1",
                                      port=port, sockets=[sock],
                                      show_banner=False, log_level="error"),
        daemon=True, name="test-queue-mcp").start()
    assert _wait_for_port(port), "the MCP listener never came up"

    from fastmcp import Client
    url = f"http://127.0.0.1:{port}/mcp"

    async def exercise():
        # An unknown token is refused before any tool runs.
        refused = False
        try:
            async with Client(url, auth="not-an-enrolled-token") as bad:
                await bad.call_tool("whoami", {})
        except Exception:
            refused = True
        assert refused, "an unknown token reached the MCP endpoint"

        async with Client(url, auth=worker) as good:
            out = await good.call_tool("whoami", {})
            payload = out.structured_content or out.data
            assert payload["actor"] == "devin-ide-laptop"

        async with Client(url, auth=observer) as ro:
            out = await ro.call_tool("whoami", {})
            payload = out.structured_content or out.data
            assert payload["actor"] == "devin-obs-observer"
            out = await ro.call_tool(
                "approve_directive",
                {"repo": "DemoRepo", "filename": "d.md"})
            payload = out.structured_content or out.data
            assert "error" in payload

    asyncio.run(exercise())


def test_run_survives_pythonw_none_std_streams(monkeypatch):
    """The scheduled task runs pythonw, where sys.stdout/sys.stderr are None;
    uvicorn's logging setup raised "Unable to configure formatter 'default'"
    on them and the listener died on every start. _run must give it real
    streams before the MCP starts."""
    from agentflow_loop import mailbox_mcp
    from directive_queue_mcp import server as queue_server
    monkeypatch.setattr(mailbox_mcp.socket, "gethostname", lambda: "the-laptop")
    monkeypatch.setattr(mailbox_mcp.sys, "stdout", None)
    monkeypatch.setattr(mailbox_mcp.sys, "stderr", None)
    seen = {}

    def run(**kw):
        seen["stdout"], seen["stderr"] = mailbox_mcp.sys.stdout, mailbox_mcp.sys.stderr
    monkeypatch.setattr(queue_server.mcp, "run", run)

    mailbox_mcp._run("100.64.1.2", 8790, wait=0)

    assert seen["stdout"] is not None and seen["stderr"] is not None
