"""shell_agents: the registry-driven client table behind `up --agent`."""

import argparse
from types import SimpleNamespace

from agentflow_loop import shell_agents as sa
from agentflow_loop.cli_commands import up as up_cmd


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", workspace=tmp_path / "ws",
                           source=tmp_path / "agentflow.toml", name="test-install",
                           free={})


def _up_args(**over):
    base = dict(detach=False, claude=False, devin=False, agent=[],
                once=True, every=None)
    base.update(over)
    return SimpleNamespace(**base)


def _parse(argv):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    up_cmd.add_parser(sub)
    return ap.parse_args(argv)


def test_flag_parsing_and_combined_flags(tmp_path):
    """--claude and --devin are shortcuts; repeatable --agent combines with them,
    and the flags are the only path that launches a client (injected launcher)."""
    args = _parse(["up", "--claude", "--devin", "--agent", "aider",
                   "--agent", "aider"])          # a repeat dedupes
    launched = []
    rc = up_cmd.main(_settings(tmp_path), args,
                     ensure=lambda s: SimpleNamespace(status="already_running",
                                                      pid=1, detail=""),
                     view=lambda s, **kw: 0,
                     agents=lambda s, names: launched.extend(names) or 0,
                     reconcile=lambda s, t: {})
    assert rc == 0
    assert launched == ["claude", "devin", "aider"]
    clients, unknown = sa.resolve(launched)
    assert unknown == []
    assert [c.family for c in clients] == ["claude", "devin", "free"]


def test_unknown_agent_lists_registered(tmp_path, capsys):
    rc = sa.launch_clients(_settings(tmp_path), ["nosuch", "claude"],
                           spawn=lambda *a, **k: 1)
    assert rc == 2
    out = capsys.readouterr().out
    assert "nosuch" in out
    for name in sa.registered_names():
        assert name in out
    assert "claude" in sa.registered_names() and "devin" in sa.registered_names()


def test_unavailable_agent_reported_not_fatal(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sa, "available",
                        lambda settings, client: ((False, "quota exhausted")
                                                  if client.family == "devin"
                                                  else (True, "")))
    spawned = []
    rc = sa.launch_clients(_settings(tmp_path), ["devin", "claude"],
                           spawn=lambda argv, cwd, env: spawned.append(argv) or 9001)
    assert rc == 0                                   # a skipped client is not fatal
    out = capsys.readouterr().out
    assert "devin: unavailable (quota exhausted)" in out
    assert "claude: launched (pid 9001)" in out
    assert len(spawned) == 1


def test_antigravity_reports_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(sa, "_signal_available", lambda s, c: (True, ""))
    ok, reason = sa.available(_settings(tmp_path),
                              sa.AgentClient("antigravity-any", "antigravity"))
    assert not ok and "not dispatchable" in reason


def test_client_gets_instance_env_after_supervisor(tmp_path, monkeypatch):
    """A launched client carries AGENTFLOW_CONFIG/AGENTFLOW_AGENT/DQ_ACTOR of
    this instance, and up ensures the supervisor BEFORE any client launches."""
    st = _settings(tmp_path)
    order = []
    envs = []
    monkeypatch.setattr(sa, "available", lambda s, c: (True, ""))
    rc = up_cmd.main(st, _up_args(agent=["devin"]),
                     ensure=lambda s: order.append("ensure")
                     or SimpleNamespace(status="started", pid=777, detail=""),
                     view=lambda s, **kw: order.append("view") or 0,
                     agents=lambda s, names: order.append("agents")
                     or sa.launch_clients(
                         s, names, spawn=lambda argv, cwd, env:
                         envs.append(env) or 4242),
                     reconcile=lambda s, t: {})
    assert rc == 0
    assert order == ["ensure", "agents", "view"]  # supervisor ensured first
    assert envs and envs[0]["AGENTFLOW_CONFIG"] == str(st.source)
    assert envs[0]["AGENTFLOW_AGENT"] == "devin" and envs[0]["DQ_ACTOR"] == "devin"
    assert envs[0]["WORKSPACE_ROOT"] == str(st.workspace)


def test_signal_available_labels_adaptive_with_its_band(tmp_path):
    st = _settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "power.json").write_text(
        '{"mode": "adaptive", "effective": "low"}', encoding="utf-8")
    ok, reason = sa._signal_available(st, sa.AgentClient("claude", "claude"))
    assert not ok and "power mode 'adaptive(low)'" in reason
