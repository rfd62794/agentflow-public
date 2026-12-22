"""Multi-instance IDE overseer D: the hardening half -
`signal`'s per-entity rate limit (pulse.min_signal_interval_s, default 60s),
the doctor `overseer_acu_dedup` check for duplicate resident devin acp
sessions, the resident-driver-only gate on a skill-bearing session/prompt,
and functional_role on the entity audit record with its per-entity
events.jsonl projection (spec
docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md
§11/§12; directive D).
"""

import argparse
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import doctor
from agentflow_loop import leases
from agentflow_loop import overseer_driver
from agentflow_loop import overseer_entities as oe
from agentflow_loop.cli_commands import overseer as ov_cmd
from agentflow_loop.cli_commands import overseer_entities as ov_cli


def _install(tmp_path, monkeypatch, name="personal-laptop", extra=""):
    """[install] name + state_dir in AGENTFLOW_CONFIG - what enroll_overseer and
    entity_auth._audit resolve their install/state paths from."""
    state_dir = tmp_path / "state"
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(
        f'[install]\nname = "{name}"\nstate_dir = "{state_dir.as_posix()}"\n'
        + extra, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return state_dir


def _settings(tmp_path, name="tower-b", interval=60):
    return SimpleNamespace(state_dir=tmp_path / "state", name=name,
                           pulse=SimpleNamespace(min_signal_interval_s=interval))


def _args(*argv):
    ap = argparse.ArgumentParser(prog="agentflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ov_cmd.add_parser(sub)
    return ap.parse_args(["overseer", *argv])


def _session(state_dir, entity, *, auth_role="worker", install="tower-b",
             expires_in_s=300):
    now = datetime.now(timezone.utc)
    return oe.write_session(state_dir, {
        "entity": entity, "functional_role": "triage", "auth_role": auth_role,
        "actor": "devin-tower", "install": install,
        "agent_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "cursor_name": "devin-tower-g5fav",
        "hello_at": now.isoformat(timespec="seconds"),
        "lease_expires_at": (now + timedelta(seconds=expires_in_s))
                            .isoformat(timespec="seconds")})


def _pending(state_dir, entity):
    path = oe.entity_state_dir(state_dir, entity) / "pending_signals.jsonl"
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


# ---- signal rate limiting -------------------------------------------------------


def test_signal_is_rate_limited_per_entity(tmp_path, capsys):
    """One signal per entity per pulse.min_signal_interval_s: the second poke
    inside the window is a clear message and exit 0 - never an error, never a
    second lease write or pending line."""
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-tower-a1")
    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                           settings) == 0
    assert capsys.readouterr().out.strip() == "signaled"

    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1",
                                 "--reason", "again"), settings) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert "rate-limited" in out
    assert "60" in out
    assert len(_pending(settings.state_dir, "triage-tower-a1")) == 1
    assert leases.load(settings.state_dir)["entity-signal:tower-b"]["holder"] \
        == "triage-tower-a1"


def test_the_rate_limit_is_per_entity_not_per_install(tmp_path, capsys):
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-tower-a1")
    _session(settings.state_dir, "review-tower-b2")
    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                           settings) == 0
    capsys.readouterr()
    # a second ENTITY inside the same window coalesces like before - the limit
    # is on repeats from the same entity, not on first signals
    assert ov_cli.dispatch(_args("signal", "--entity", "review-tower-b2"),
                           settings) == 0
    assert "coalesced" in capsys.readouterr().out


def test_the_interval_comes_from_pulse_min_signal_interval_s(tmp_path, capsys):
    settings = _settings(tmp_path, interval=0)
    _session(settings.state_dir, "triage-tower-a1")
    for _ in range(2):
        assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                               settings) == 0
        assert "signaled" in capsys.readouterr().out


def test_a_signal_after_the_interval_is_allowed(tmp_path, capsys):
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-tower-a1")
    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                           settings) == 0
    capsys.readouterr()
    # age the last pending line past the window instead of sleeping
    path = oe.entity_state_dir(settings.state_dir, "triage-tower-a1") \
        / "pending_signals.jsonl"
    rec = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    rec["ts"] = (datetime.now(timezone.utc)
                 - timedelta(seconds=120)).isoformat(timespec="seconds")
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")

    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                           settings) == 0
    assert capsys.readouterr().out.strip() == "signaled"
    assert len(_pending(settings.state_dir, "triage-tower-a1")) == 2


def test_a_foreign_pending_line_never_rate_limits(tmp_path, capsys):
    """A pending-signals line with no parseable ts (hand-written, a different
    schema) cannot strand the entity - the limit only counts known signals."""
    settings = _settings(tmp_path)
    _session(settings.state_dir, "triage-tower-a1")
    path = oe.entity_state_dir(settings.state_dir, "triage-tower-a1") \
        / "pending_signals.jsonl"
    path.write_text('{"n": 1}\n', encoding="utf-8")
    assert ov_cli.dispatch(_args("signal", "--entity", "triage-tower-a1"),
                           settings) == 0
    assert capsys.readouterr().out.strip() == "signaled"


# ---- doctor: overseer_acu_dedup -------------------------------------------------


def test_doctor_flags_two_overseer_acp_sessions_on_one_install(tmp_path):
    """A `devin acp` child of the overseer-driver plus a second devin acp whose
    env shows the overseer actor means two beat loops on one install - a warn
    naming both pids."""
    rows = [
        ("pythonw.exe", "pythonw -m agentflow_loop.cli overseer-driver", 100, 1),
        ("devin.exe", "devin.exe acp", 101, 100),
        ("devin.exe", "devin.exe acp", 102, 999,
         "DQ_ACTOR=devin-overseer AGENTFLOW_AGENT=devin-tower-overseer"),
    ]
    out = doctor.overseer_acu_dedup_checks(SimpleNamespace(name="tower-b"),
                                           lister=lambda: rows)
    assert any(not ok and "2 devin acp overseer sessions" in msg
               and "101" in msg and "102" in msg for ok, msg in out)


def test_doctor_is_quiet_with_one_overseer_acp_session(tmp_path):
    rows = [
        ("pythonw.exe", "pythonw -m agentflow_loop.cli overseer-driver", 100, 1),
        ("devin.exe", "devin.exe acp", 101, 100),
        ("devin.exe", "devin.exe -p review", 105, 999),      # not an acp session
    ]
    out = doctor.overseer_acu_dedup_checks(SimpleNamespace(name="tower-b"),
                                         lister=lambda: rows)
    assert out == [(True, "overseer acu: one resident overseer session")]


def test_doctor_ignores_a_plain_devin_acp_session(tmp_path):
    """A `devin acp` with no overseer marker and no overseer-driver parent is a
    human's own pane - not the resident driver, not a duplicate."""
    rows = [("devin.exe", "devin.exe acp", 101, 999)]
    out = doctor.overseer_acu_dedup_checks(SimpleNamespace(name="tower-b"),
                                         lister=lambda: rows)
    assert out == [(True, "overseer acu: no devin acp overseer session seen")]


def test_doctor_groups_overseer_sessions_per_install(tmp_path):
    """Two sessions each carrying a DIFFERENT install's marker are one apiece -
    the duplicate is per install."""
    rows = [
        ("devin.exe", "devin.exe acp", 101, 1,
         "AGENTFLOW_AGENT=devin-tower-overseer"),
        ("devin.exe", "devin.exe acp", 102, 1,
         "AGENTFLOW_AGENT=devin-laptop-overseer"),
    ]
    out = doctor.overseer_acu_dedup_checks(SimpleNamespace(name="tower-b"),
                                         lister=lambda: rows)
    assert all(ok for ok, _msg in out)


def test_doctor_acu_check_never_runs_a_process_list_itself(tmp_path):
    """The seam contract: an unreadable/unavailable lister is the honest
    "skipped" row, not a crash and not a live probe in tests."""
    def boom():
        raise OSError("no process list")

    out = doctor.overseer_acu_dedup_checks(SimpleNamespace(name="tower-b"),
                                         lister=boom)
    assert out == [(True, "overseer acu: process list unreadable or empty - skipped")]


def test_doctor_recognizes_the_recorded_acp_pid(tmp_path):
    """Even with no env/cmdline marker visible, overseer-driver.json's acp_pid
    attributes the resident session - and a second identical acp is the dup."""
    settings = SimpleNamespace(name="tower-b", state_dir=tmp_path / "state")
    settings.state_dir.mkdir(parents=True)
    (settings.state_dir / "overseer-driver.json").write_text(
        '{"acp_pid": 101}', encoding="utf-8")
    rows = [("devin.exe", "devin.exe acp", 101, 1),
            ("devin.exe", "devin.exe acp", 102, 1,
             "DQ_ACTOR=devin-overseer")]
    out = doctor.overseer_acu_dedup_checks(settings, lister=lambda: rows)
    assert any(not ok for ok, _msg in out)


# ---- session/prompt ownership ----------------------------------------------------


def test_only_the_resident_driver_may_send_the_skill_prompt():
    """guard_skill_prompt is the one gate: the overseer-loop skill IS the beat
    budget, so a non-driver caller carrying it is refused with the legal route
    named; the resident driver and skill-free prompts pass."""
    skill = "the overseer-loop skill body"
    with pytest.raises(overseer_driver.OverseerSkillError, match="resident"):
        overseer_driver.guard_skill_prompt(skill, caller="triage-laptop-a1")
    overseer_driver.guard_skill_prompt(skill, caller=overseer_driver.WORKER)
    overseer_driver.guard_skill_prompt("an ordinary prompt",
                                       caller="triage-laptop-a1")


def test_no_entity_verb_opens_a_process(tmp_path, monkeypatch):
    """Entities observe, signal and lease - they never spawn `devin acp` (that
    would be a second beat). Popen is trapped: the only permitted subprocess is
    git lock-root bookkeeping; anything else (devin.exe, acp, shell) fails."""
    import subprocess
    real_popen = subprocess.Popen

    def _trap(argv, *a, **k):
        cmd = argv[0] if isinstance(argv, (list, tuple)) else str(argv)
        assert Path(str(cmd)).stem.lower() == "git", \
            f"entity verb spawned a non-git process: {argv!r}"
        return real_popen(argv, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", _trap)
    _install(tmp_path, monkeypatch)
    settings = _settings(tmp_path, name="personal-laptop")
    _session(settings.state_dir, "triage-tower-a1", install="personal-laptop")
    _session(settings.state_dir, "review-tower-b2", install="personal-laptop")
    monkeypatch.setenv("AGENTFLOW_ENTITY", "triage-tower-a1")
    monkeypatch.setattr(ov_cli, "_hub_presence", lambda s: [])
    monkeypatch.setattr(ov_cli, "_hub_hello",
                        lambda session, s: {"lease_expires_at": ""})
    for argv in (("join", "--role", "triage"),
                 ("whoami", "--entity", "triage-tower-a1"),
                 ("list",),
                 ("signal", "--entity", "triage-tower-a1"),
                 ("claim", "row", "DemoRepo/D.md", "--entity", "triage-tower-a1"),
                 ("handoff", "review-tower-b2"),
                 ("leave", "--entity", "triage-tower-a1")):
        assert ov_cli.dispatch(_args(*argv), settings) == 0


# ---- audit: functional_role + per-entity events projection ------------------------


def _auth_as(record):
    """The SDK auth context var the way AuthContextMiddleware leaves it."""
    from fastmcp.server.auth import AccessToken
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    token = AccessToken(token="unused", client_id=record["entity"],
                        scopes=[record["role"]], claims=record)
    marker = auth_context_var.set(AuthenticatedUser(token))
    return lambda: auth_context_var.reset(marker)


async def _call(mw, tool, arguments=None, result=None):
    """Drive EntityGuardMiddleware.on_call_tool with a stub next-handler."""
    from fastmcp.server.middleware import MiddlewareContext

    async def call_next(_ctx):
        return result if result is not None else {"ok": True}

    ctx = MiddlewareContext(
        message=SimpleNamespace(name=tool, arguments=arguments or {}))
    return await mw.on_call_tool(ctx, call_next)


def test_audit_lines_carry_functional_role(tmp_path, monkeypatch):
    """An HTTP write's audit line names both the exact entity instance and the
    job it enrolled for - the spec's two-axis attribution."""
    from directive_queue_mcp import entity_auth, entity_tokens
    state = _install(tmp_path, monkeypatch)
    token, entity = entity_tokens.enroll_overseer(state, "triage",
                                                  "personal-laptop")
    rec = entity_tokens.resolve_entity(state, token)
    reset = _auth_as(rec)
    try:
        asyncio.run(_call(entity_auth.EntityGuardMiddleware(), "mark_done",
                          {"repo": "DemoRepo", "filename": "D.md"}))
    finally:
        reset()
    line = (state / "entities-audit.jsonl").read_text(
        encoding="utf-8").splitlines()[0]
    row = json.loads(line)
    assert row["entity"] == entity
    assert row["functional_role"] == "triage"
    assert row["role"] == rec["role"]
    assert row["tool"] == "mark_done"


def test_events_jsonl_is_a_projection_of_the_authoritative_audit(tmp_path,
                                                                 monkeypatch):
    """entities/<entity>/events.jsonl is derived from entities-audit.jsonl,
    rebuilt wholesale - it never becomes a second, competing log."""
    state = _install(tmp_path, monkeypatch)
    audit = state / "entities-audit.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    l1 = json.dumps({"ts": "2026-10-08T00:00:00+00:00", "entity": "triage-laptop-a1",
                     "actor": "devin-laptop", "role": "worker",
                     "functional_role": "triage", "tool": "mark_done",
                     "args_summary": {}})
    l2 = json.dumps({"ts": "2026-10-08T00:00:01+00:00", "entity": "review-laptop-b2",
                     "actor": "devin-laptop", "role": "worker",
                     "functional_role": "review", "tool": "mailbox_send",
                     "args_summary": {}})
    audit.write_text(l1 + "\n" + l2 + "\n" + "not json\n"
                     + json.dumps({"ts": "x", "tool": "whoami"}) + "\n",
                     encoding="utf-8")

    counts = oe.project_events(state)

    assert counts == {"triage-laptop-a1": 1, "review-laptop-b2": 1}
    p1 = oe.entity_events_path(state, "triage-laptop-a1")
    p2 = oe.entity_events_path(state, "review-laptop-b2")
    assert p1.read_text(encoding="utf-8") == l1 + "\n"
    assert p2.read_text(encoding="utf-8") == l2 + "\n"


def test_events_projection_truncates_when_the_audit_loses_rows(tmp_path,
                                                               monkeypatch):
    """A projection reflects its source: rewrite the audit without the entity
    and its events.jsonl empties rather than keeping stale lines."""
    state = _install(tmp_path, monkeypatch)
    audit = state / "entities-audit.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": "t", "entity": "triage-laptop-a1", "tool": "x"})
    audit.write_text(line + "\n", encoding="utf-8")
    oe.project_events(state)
    assert oe.entity_events_path(state, "triage-laptop-a1").is_file()

    audit.write_text("", encoding="utf-8")
    counts = oe.project_events(state)
    assert oe.entity_events_path(state, "triage-laptop-a1").read_text(
        encoding="utf-8") == ""
    assert counts.get("triage-laptop-a1") == 0 or "triage-laptop-a1" not in counts
