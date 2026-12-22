import dataclasses
import io
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agentflow_loop import agent_gate, config, power
from agentflow_budget import leases as leases_mod


def _fresh_picture():
    return {
        "agents": [{"agent": "claude",
                    "ledgers": {"five_hour": {"pct": 10}, "seven_day": {"pct": 10}}}],
    }


@pytest.fixture(autouse=True)
def _hermetic_budget_and_ram(monkeypatch):
    """The gate reads the live spend picture, the machine's free RAM, and the
    queue's live dispatched-run lane counts. Left real, a loaded machine (four
    Devin runs, 2026-09-26) held the spawn and failed the test, and reading the
    real ledgers made one test take minutes. Tests that need a specific
    picture, RAM figure or lane count patch again on top of this."""
    monkeypatch.setattr("agentflow_loop.spend.latest", lambda _s, **_kw: _fresh_picture())
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 16.0)
    try:
        from directive_queue_mcp import runner as queue_runner
        monkeypatch.setattr(queue_runner, "claude_lane_counts", lambda: {})
    except ImportError:
        pass


def _write_config(tmp_path, monkeypatch, **allowance):
    ws = tmp_path / "ws"
    ws.mkdir()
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
[allowance]
{''.join(f'{k} = {v!r}\n' for k, v in allowance.items())}
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return config.load()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    return _write_config(tmp_path, monkeypatch)


def _payload(**extra):
    base = {
        "session_id": "sess-1", "prompt_id": "p1", "transcript_path": "/t",
        "cwd": "/c", "scratchpad_dir": "/s", "permission_mode": "default",
        "effort": "medium", "hook_event_name": "PreToolUse",
    }
    base.update(extra)
    return base


def _set_stdin(monkeypatch, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))


def test_controller_spawn_sonnet_is_allowed_and_writes_pending(tmp_path, monkeypatch, settings):
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))
    agent_gate.agent_gate()
    now = datetime.now().astimezone()
    state = leases_mod.read(settings.agent_leases_file, now)
    assert len(state["pending"]) == 1
    assert state["pending"][0]["parent"] == "controller"
    assert state["pending"][0]["parent_depth"] == 0
    assert state["pending"][0]["model"] == "sonnet"


def test_agent_start_turns_pending_into_lease(tmp_path, monkeypatch, settings):
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))
    agent_gate.agent_gate()
    _set_stdin(monkeypatch, {
        "session_id": "sess-1", "prompt_id": "p3", "transcript_path": "/t",
        "cwd": "/c", "scratchpad_dir": "/s", "permission_mode": "default",
        "effort": "medium", "hook_event_name": "SubagentStart",
        "agent_id": "a-sonnet-1", "agent_type": "general-purpose"})
    agent_gate.agent_start()
    now = datetime.now().astimezone()
    state = leases_mod.read(settings.agent_leases_file, now)
    assert "a-sonnet-1" in state["leases"]
    assert state["leases"]["a-sonnet-1"]["depth"] == 1
    assert state["leases"]["a-sonnet-1"]["model"] == "sonnet"


def test_sonnet_child_spawns_haiku(tmp_path, monkeypatch, settings):
    now = datetime.now().astimezone()
    # Seed a sonnet lease as if SubagentStart already ran.
    leases_mod.add_pending(settings.agent_leases_file, now,
                           session_id="sess-1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(settings.agent_leases_file, now,
                     session_id="sess-1", agent_id="a-sonnet-1",
                     agent_type="general-purpose")
    _set_stdin(monkeypatch, _payload(
        agent_id="a-sonnet-1", agent_type="general-purpose",
        tool_name="Agent",
        tool_input={"subagent_type": "haiku", "model": "haiku",
                    "description": "sweep", "prompt": "..."}))
    agent_gate.agent_gate()
    state = leases_mod.read(settings.agent_leases_file, now)
    assert len(state["pending"]) == 1
    assert state["pending"][0]["parent"] == "a-sonnet-1"
    assert state["pending"][0]["parent_depth"] == 1
    assert state["pending"][0]["model"] == "haiku"


def test_haiku_grandchild_cannot_spawn_anything(tmp_path, monkeypatch, settings, capsys):
    now = datetime.now().astimezone()
    # controller -> sonnet -> haiku
    leases_mod.add_pending(settings.agent_leases_file, now,
                           session_id="sess-1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(settings.agent_leases_file, now,
                     session_id="sess-1", agent_id="a-sonnet-1",
                     agent_type="general-purpose")
    leases_mod.add_pending(settings.agent_leases_file, now,
                           session_id="sess-1", parent="a-sonnet-1",
                           parent_depth=1, model="haiku")
    leases_mod.start(settings.agent_leases_file, now,
                     session_id="sess-1", agent_id="a-haiku-2",
                     agent_type="general-purpose")
    _set_stdin(monkeypatch, _payload(
        agent_id="a-haiku-2", agent_type="general-purpose",
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "may spawn nothing only" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_depth_over_max_depth_is_denied(tmp_path, monkeypatch, settings, capsys):
    now = datetime.now().astimezone()
    leases_mod.add_pending(settings.agent_leases_file, now,
                           session_id="sess-1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(settings.agent_leases_file, now,
                     session_id="sess-1", agent_id="a-sonnet-1",
                     agent_type="general-purpose")
    _set_stdin(monkeypatch, _payload(
        agent_id="a-sonnet-1", agent_type="general-purpose",
        tool_name="Agent",
        tool_input={"subagent_type": "haiku", "model": "haiku",
                    "description": "sweep", "prompt": "..."}))
    # Lower max_depth so the depth-1 caller would exceed it.
    restricted = dataclasses.replace(settings, allowance={"max_depth": 1})
    monkeypatch.setattr("agentflow_loop.config.load", lambda: restricted)
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert "exceeds max_depth" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_tier_full_denies_sonnet(tmp_path, monkeypatch, settings, capsys):
    monkeypatch.setattr("agentflow_loop.spend.latest", lambda _s, **_kw: _fresh_picture())
    now = datetime.now().astimezone()
    # Pre-populate three sonnet leases.
    for i in range(3):
        leases_mod.add_pending(settings.agent_leases_file, now,
                               session_id=f"s{i}", parent="controller",
                               parent_depth=0, model="sonnet")
        leases_mod.start(settings.agent_leases_file, now,
                         session_id=f"s{i}", agent_id=f"a-sonnet-{i}",
                         agent_type="general-purpose")
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert "held: sonnet full" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("model", ["opus", "fable"])
def test_opus_and_fable_are_denied(tmp_path, monkeypatch, settings, capsys, model):
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": model,
                    "description": "review", "prompt": "..."}))
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == \
        "name a model (sonnet or haiku)"


def test_missing_model_key_is_denied(tmp_path, monkeypatch, settings, capsys):
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose",
                    "description": "review", "prompt": "..."}))
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert "name a model (sonnet or haiku)" in out["hookSpecificOutput"]["permissionDecisionReason"]


# --- the lease's resource watcher (Agent_Resource_Tracking item 2c) -------------
#
# agent-start spawns one detached sampler keyed `lease-<agent_id>` on the
# session's process tree; agent-release drops the stop file it polls. Evidence
# only: a failed spawn must never touch the session or the lease.


def _subagent_start_payload(agent_id="a-sonnet-1"):
    return {"session_id": "sess-1", "prompt_id": "p3", "transcript_path": "/t",
            "cwd": "/c", "scratchpad_dir": "/s", "permission_mode": "default",
            "effort": "medium", "hook_event_name": "SubagentStart",
            "agent_id": agent_id, "agent_type": "general-purpose"}


def test_agent_start_spawns_the_lease_sampler_on_the_session_tree(
        tmp_path, monkeypatch, settings):
    from agentflow_loop import resource_sampler
    leases_mod.add_pending(settings.agent_leases_file, datetime.now().astimezone(),
                           session_id="sess-1", parent="controller",
                           parent_depth=0, model="sonnet")
    seen = {}
    monkeypatch.setattr(resource_sampler, "session_root_pid", lambda pid: 555)
    monkeypatch.setattr(resource_sampler, "spawn",
                        lambda pid, **kw: seen.update(pid=pid, kw=kw) or True)
    _set_stdin(monkeypatch, _subagent_start_payload())
    agent_gate.agent_start()
    assert seen["pid"] == 555                        # the session root, not the hook's ppid
    kw = seen["kw"]
    assert kw["agent_kind"] == "claude-subagent"
    assert kw["key"] == "lease-a-sonnet-1"
    assert kw["file"] == "a-sonnet-1"
    assert kw["state_dir"] == settings.state_dir
    assert kw["stop_file"] == resource_sampler.stop_path(
        settings.state_dir, "a-sonnet-1")
    assert kw["max_seconds"] > 0                     # TTL + grace, never unbounded


def test_a_failed_sampler_spawn_never_touches_the_lease(
        tmp_path, monkeypatch, settings):
    from agentflow_loop import resource_sampler
    leases_mod.add_pending(settings.agent_leases_file, datetime.now().astimezone(),
                           session_id="sess-1", parent="controller",
                           parent_depth=0, model="sonnet")
    monkeypatch.setattr(resource_sampler, "spawn", lambda *a, **kw: 1 / 0)
    monkeypatch.setattr(resource_sampler, "session_root_pid", lambda pid: 1 / 0)
    _set_stdin(monkeypatch, _subagent_start_payload())
    agent_gate.agent_start()
    state = leases_mod.read(settings.agent_leases_file, datetime.now().astimezone())
    assert "a-sonnet-1" in state["leases"]           # the lease still landed


def test_agent_release_drops_the_watchers_stop_file(tmp_path, monkeypatch, settings):
    now = datetime.now().astimezone()
    leases_mod.add_pending(settings.agent_leases_file, now,
                           session_id="sess-1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(settings.agent_leases_file, now,
                     session_id="sess-1", agent_id="a-sonnet-1",
                     agent_type="general-purpose")
    _set_stdin(monkeypatch, {
        "session_id": "sess-1", "prompt_id": "p4", "transcript_path": "/t",
        "cwd": "/c", "scratchpad_dir": "/s", "permission_mode": "default",
        "effort": "medium", "hook_event_name": "SubagentStop",
        "agent_id": "a-sonnet-1", "agent_type": "general-purpose"})
    agent_gate.agent_release()
    stop = settings.state_dir / "resource-watch" / "a-sonnet-1.stop"
    assert stop.is_file()                            # the watcher's exit signal


def test_agent_release_removes_lease(tmp_path, monkeypatch, settings):
    now = datetime.now().astimezone()
    leases_mod.add_pending(settings.agent_leases_file, now,
                           session_id="sess-1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(settings.agent_leases_file, now,
                     session_id="sess-1", agent_id="a-sonnet-1",
                     agent_type="general-purpose")
    _set_stdin(monkeypatch, {
        "session_id": "sess-1", "prompt_id": "p4", "transcript_path": "/t",
        "cwd": "/c", "scratchpad_dir": "/s", "permission_mode": "default",
        "effort": "medium", "hook_event_name": "SubagentStop",
        "agent_id": "a-sonnet-1", "agent_type": "general-purpose"})
    agent_gate.agent_release()
    state = leases_mod.read(settings.agent_leases_file, now)
    assert "a-sonnet-1" not in state["leases"]


def test_a_tagged_spawn_carries_work_id_through_pending_and_the_lease(tmp_path, monkeypatch,
                                                                      settings):
    """Per_Directive_Cost_Directive.md (2026-09-26): a controller may name a directive slug
    as work_id on the Agent tool_input; absent (every other test in this file), it stays
    None throughout - backward compatible."""
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "code-reviewer", "model": "sonnet",
                    "description": "review", "prompt": "...",
                    "work_id": "agentflow-fix-the-thing"}))
    agent_gate.agent_gate()
    now = datetime.now().astimezone()
    state = leases_mod.read(settings.agent_leases_file, now)
    assert state["pending"][0]["work_id"] == "agentflow-fix-the-thing"
    _set_stdin(monkeypatch, {
        "session_id": "sess-1", "prompt_id": "p3", "transcript_path": "/t",
        "cwd": "/c", "scratchpad_dir": "/s", "permission_mode": "default",
        "effort": "medium", "hook_event_name": "SubagentStart",
        "agent_id": "a-sonnet-1", "agent_type": "code-reviewer"})
    agent_gate.agent_start()
    state = leases_mod.read(settings.agent_leases_file, now)
    assert state["leases"]["a-sonnet-1"]["work_id"] == "agentflow-fix-the-thing"


def test_releasing_a_tagged_lease_persists_it_to_the_tags_ledger(tmp_path, monkeypatch,
                                                                 settings):
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "code-reviewer", "model": "sonnet",
                    "description": "review", "prompt": "...",
                    "work_id": "agentflow-fix-the-thing"}))
    agent_gate.agent_gate()
    _set_stdin(monkeypatch, {
        "session_id": "sess-1", "prompt_id": "p3", "transcript_path": "/t",
        "cwd": "/c", "scratchpad_dir": "/s", "permission_mode": "default",
        "effort": "medium", "hook_event_name": "SubagentStart",
        "agent_id": "a-sonnet-1", "agent_type": "code-reviewer"})
    agent_gate.agent_start()
    _set_stdin(monkeypatch, {
        "session_id": "sess-1", "prompt_id": "p4", "transcript_path": "/t",
        "cwd": "/c", "scratchpad_dir": "/s", "permission_mode": "default",
        "effort": "medium", "hook_event_name": "SubagentStop",
        "agent_id": "a-sonnet-1", "agent_type": "code-reviewer"})
    agent_gate.agent_release()
    tags = leases_mod.read_tags(settings.agent_leases_file)
    assert len(tags) == 1
    assert tags[0]["work_id"] == "agentflow-fix-the-thing"
    assert tags[0]["model"] == "sonnet"


def test_stale_entries_dropped_after_hook_read(tmp_path, monkeypatch, settings):
    now = datetime.now().astimezone()
    old = now - timedelta(minutes=10)
    # One stale pending entry and one fresh pending entry.
    leases_mod.add_pending(settings.agent_leases_file, old,
                           session_id="sess-old", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.add_pending(settings.agent_leases_file, now,
                           session_id="sess-1", parent="controller",
                           parent_depth=0, model="sonnet")
    leases_mod.start(settings.agent_leases_file, now,
                     session_id="sess-1", agent_id="a-sonnet-1",
                     agent_type="general-purpose")
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))
    agent_gate.agent_gate()
    state = leases_mod.read(settings.agent_leases_file, now)
    assert all(p["session_id"] != "sess-old" for p in state["pending"])
    assert any(p["session_id"] == "sess-1" for p in state["pending"])


# --- the gaming/overseer resource gate (Overseer_Power_Mode_Directive) ----------
#
# Under gaming/overseer the spawn is paced by the same live CPU/RAM check the
# tick runs; adaptive's low band joins it because that band carries the same
# capacity tightening. Under every other mode resources_ok is never consulted.


def _resources_ok(result):
    return lambda settings, now=None: result


def _spawn_payload(monkeypatch):
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))


def test_the_resource_gate_never_fires_under_normal(tmp_path, monkeypatch, settings):
    """A spawn that would fail resources_ok() is still allowed in the default
    mode - the resource gate does not run in the default mode."""
    monkeypatch.setattr("agentflow_loop.resources.resources_ok",
                        _resources_ok((False, "only 2.0 GB free RAM (floor 4.0 GB); "
                                            "tick skipped")))
    _spawn_payload(monkeypatch)
    agent_gate.agent_gate()
    state = leases_mod.read(settings.agent_leases_file, datetime.now().astimezone())
    assert len(state["pending"]) == 1


@pytest.mark.parametrize("mode", ["gaming", "overseer"])
def test_the_resource_gate_denies_a_spawn_under_gaming_or_overseer(
        tmp_path, monkeypatch, settings, capsys, mode):
    power.set_mode(settings, mode, set_by="cli",
                   now=datetime.now().astimezone())
    monkeypatch.setattr("agentflow_loop.resources.resources_ok",
                        _resources_ok((False, "only 2.0 GB free RAM (floor 4.0 GB); "
                                            "tick skipped")))
    _spawn_payload(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "held:" in reason
    assert "only 2.0 GB free RAM (floor 4.0 GB)" in reason
    # the denial runs before any lease bookkeeping: no pending row was written
    state = leases_mod.read(settings.agent_leases_file, datetime.now().astimezone())
    assert state["pending"] == []


def test_the_resource_gate_denies_a_spawn_under_adaptive_low(
        tmp_path, monkeypatch, settings, capsys):
    adaptive_settings = dataclasses.replace(
        settings, power={"adaptive_enter_s": 0, "adaptive_exit_s": 0})
    monkeypatch.setattr("agentflow_loop.config.load", lambda: adaptive_settings)
    now = datetime.now().astimezone()
    power.set_mode(adaptive_settings, "adaptive", set_by="cli", now=now)
    power.adaptive_step(adaptive_settings, {}, 3.0, 20.0, now)
    assert power.effective_mode(adaptive_settings, now) == "low"
    monkeypatch.setattr("agentflow_loop.resources.resources_ok",
                        _resources_ok((False, "only 2.0 GB free RAM (floor 4.0 GB); "
                                            "tick skipped")))
    _spawn_payload(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert "held:" in out["hookSpecificOutput"]["permissionDecisionReason"]
    state = leases_mod.read(settings.agent_leases_file, datetime.now().astimezone())
    assert state["pending"] == []


@pytest.mark.parametrize("mode", ["gaming", "overseer"])
def test_a_passing_resource_gate_falls_through_to_the_budget_gate(
        tmp_path, monkeypatch, settings, capsys, mode):
    power.set_mode(settings, mode, set_by="cli",
                   now=datetime.now().astimezone())
    monkeypatch.setattr("agentflow_loop.resources.resources_ok",
                        _resources_ok((True, "")))
    now = datetime.now().astimezone()
    # Pre-populate three sonnet leases, the same "sonnet full" picture as
    # test_tier_full_denies_sonnet - the budget gate still denies on its own.
    for i in range(3):
        leases_mod.add_pending(settings.agent_leases_file, now,
                               session_id=f"s{i}", parent="controller",
                               parent_depth=0, model="sonnet")
        leases_mod.start(settings.agent_leases_file, now,
                         session_id=f"s{i}", agent_id=f"a-sonnet-{i}",
                         agent_type="general-purpose")
    _spawn_payload(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert "held: sonnet full" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_internal_error_allows_and_logs_to_stderr(tmp_path, monkeypatch, settings, capsys):
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))

    def _boom():
        raise RuntimeError("boom")

    monkeypatch.setattr("agentflow_loop.config.load", _boom)
    agent_gate.agent_gate()
    assert "(allowed)" in capsys.readouterr().err


def test_queue_dispatched_runs_count_toward_the_allowance(tmp_path, monkeypatch,
                                                          settings, capsys):
    """Claude_Model_Lanes §3.3: queue-dispatched claude runs spend the same
    allowance the leases track - three live sonnet dispatches hold an
    in-session sonnet spawn even with an empty lease file."""
    from directive_queue_mcp import runner as queue_runner
    monkeypatch.setattr(queue_runner, "claude_lane_counts",
                        lambda: {"sonnet": 3})
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))
    with pytest.raises(SystemExit) as exc:
        agent_gate.agent_gate()
    assert exc.value.code == 2
    out = json.loads(capsys.readouterr().out)
    assert "held: sonnet full" in \
        out["hookSpecificOutput"]["permissionDecisionReason"]


def test_an_unreadable_queue_counter_never_gates_the_spawn(tmp_path, monkeypatch,
                                                           settings):
    """runs.jsonl missing/corrupt on a box without the queue package must not
    deny in-session work - the counter is advisory, fail-open."""
    from directive_queue_mcp import runner as queue_runner
    def boom():
        raise RuntimeError("runs.jsonl corrupt")
    monkeypatch.setattr(queue_runner, "claude_lane_counts", boom)
    _set_stdin(monkeypatch, _payload(
        tool_name="Agent",
        tool_input={"subagent_type": "general-purpose", "model": "sonnet",
                    "description": "review", "prompt": "..."}))
    agent_gate.agent_gate()
    state = leases_mod.read(settings.agent_leases_file, datetime.now().astimezone())
    assert len(state["pending"]) == 1
