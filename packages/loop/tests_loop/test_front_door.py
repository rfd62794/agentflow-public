import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import core_status, doctor, employees, front_door


def settings(tmp_path):
    return SimpleNamespace(
        workspace=tmp_path / "workspace",
        state_dir=tmp_path / "state",
        dispatch_logs=tmp_path / "state" / "dispatch_logs",
        source=tmp_path / "agentflow.toml",
        name="test-install",
        free={},
    )


def launch(settings, monkeypatch, order):
    monkeypatch.setattr(front_door, "availability", lambda st, entry: (True, ""))
    monkeypatch.setattr(front_door, "default_ensure_core",
                        lambda st: order.append("core"))
    monkeypatch.setattr(front_door, "default_pid_alive", lambda pid, started=None: True)
    monkeypatch.setattr(front_door, "default_proc_started", lambda pid: 1000.0)
    monkeypatch.setattr(front_door, "resolve_cli_binary", lambda entry: entry.name)
    def spawn(argv, cwd, env):
        order.append("spawn")
        spawn.seen = (argv, cwd, env)
        return 4242
    def picker(st, entry):
        order.append("picker")
        return "picked-model"
    return spawn, picker


def test_catalog_entries_carry_the_front_door_shape():
    cat = front_door.load_catalog()
    for name in ("devin", "claude"):
        entry = front_door.resolve_entry(cat, name)
        assert entry.spec.cli
        assert "{prompt}" in entry.spec.cli or "{prompt_file}" in entry.spec.cli
        assert entry.spec.key_var.isupper()
        assert entry.spec.model_policy["router"]
        assert entry.spec.persona == "overseer"
        assert entry.spec.skill
        assert entry.spec.lanes
        assert entry.spec.sandbox_profile


def test_catalog_agent_without_a_cli_template_fails_closed(tmp_path):
    from agentflow_agents import catalog as catalog_mod
    from agentflow_agents import specs
    spec = specs.AgentSpec(name="plain", description="d", prompt="p", model="cheap")
    cat = catalog_mod.Catalog(entries=[
        catalog_mod.Entry(spec=spec, path=tmp_path / "plain.yaml", scope="project")])
    try:
        front_door.resolve_entry(cat, "plain")
        raise AssertionError("missing-cli entry should refuse")
    except front_door.FrontDoorError as exc:
        assert "no cli template" in str(exc)


def test_bare_positional_is_the_front_door_after_the_static_registry(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    from agentflow_loop.cli_commands import _shared
    st = settings(tmp_path)
    seen = []
    monkeypatch.setattr(_shared, "load_settings", lambda: st)
    def fake_launch(settings_arg, name):
        seen.append(name)
        return front_door.LaunchOutcome(True, "devin: launched (pid 4242, model picked-model)")
    monkeypatch.setattr(front_door, "launch_employee", fake_launch)
    assert cli.main(["devin"]) == 0
    assert seen == ["devin"]
    assert "devin: launched" in capsys.readouterr().out


def test_explicit_agent_launch_verb_dispatches_the_catalog_kind(tmp_path, monkeypatch):
    from agentflow_loop import cli
    from agentflow_loop.cli_commands import agent as agent_command
    st = settings(tmp_path)
    seen = []
    monkeypatch.setattr(agent_command, "load_settings", lambda: st)
    def fake_launch(settings_arg, name):
        seen.append(name)
        return front_door.LaunchOutcome(True, "claude: launched (pid 4243, model picked-model)")
    monkeypatch.setattr(front_door, "launch_employee", fake_launch)
    assert cli.main(["agent", "launch", "claude"]) == 0
    assert seen == ["claude"]


def test_unknown_kind_fails_closed_and_lists_catalog_entries(tmp_path, monkeypatch):
    st = settings(tmp_path)
    monkeypatch.setattr(front_door, "default_ensure_core", lambda st: None)
    called = []
    outcome = front_door.launch_employee(
        st, "no-such-agent", spawn=lambda *a: called.append(a))
    assert not outcome.ok
    assert "unknown agent kind" in outcome.message
    assert "devin" in outcome.message and "claude" in outcome.message
    assert called == []


def test_bare_typo_prints_catalog_exits_nonzero_and_launches_nothing(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    from agentflow_loop.cli_commands import _shared
    st = settings(tmp_path)
    started = []
    monkeypatch.setattr(_shared, "load_settings", lambda: st)
    monkeypatch.setattr(front_door, "default_ensure_core", lambda s: started.append("core"))
    monkeypatch.setattr(front_door, "default_spawn", lambda *a: started.append("spawn"))
    assert cli.main(["stauts"]) != 0
    out = capsys.readouterr().out
    assert "unknown agent kind" in out and "devin" in out and "claude" in out
    assert started == []


def test_core_is_ensured_before_model_pick_and_spawn(tmp_path, monkeypatch):
    st = settings(tmp_path)
    order = []
    spawn, picker = launch(st, monkeypatch, order)
    outcome = front_door.launch_employee(
        st, "devin", spawn=spawn, picker=picker, launch_resource_sampler=False)
    assert outcome.ok, outcome.message
    assert order == ["core", "picker", "spawn"]


def test_mocked_model_pick_is_injected_into_argv_prompt_and_record(tmp_path, monkeypatch):
    st = settings(tmp_path)
    order = []
    spawn, picker = launch(st, monkeypatch, order)
    outcome = front_door.launch_employee(
        st, "devin", spawn=spawn, picker=picker, launch_resource_sampler=False)
    assert outcome.ok, outcome.message
    assert "lanes queue,judgment,mail,verify" in outcome.message
    assert "controller-claimed" in outcome.message
    from agentflow_loop import controller_beat
    assert controller_beat.controller_held(
        st.state_dir, lambda pid, started=None: True).startswith("employee:devin:")
    argv, cwd, env = spawn.seen
    assert "--model" in argv
    assert argv[argv.index("--model") + 1] == "picked-model"
    assert argv[-1] == "-p"
    prompt_path = argv[argv.index("--prompt-file") + 1]
    prompt = Path(prompt_path).read_text(encoding="utf-8")
    assert "You are steady-builder" not in prompt          # no pasted builder persona
    assert "You are the Overseer" in prompt or "overseer" in prompt.lower()
    assert "uv run agentflow agent heartbeat" in prompt
    assert env["AGENTFLOW_EMPLOYEE_FILE"] == str(outcome.record_path)
    record = json.loads(outcome.record_path.read_text(encoding="utf-8"))
    assert record["kind"] == "devin" and record["pid"] == 4242
    assert record["model"] == "picked-model"
    assert record["lanes"] == ["queue", "judgment", "mail", "verify"]
    assert record["console"].startswith("new-console:pid:4242")
    assert record["console_anchor"] == record["console"]
    assert record["proc_started"] == 1000.0
    assert record["started_at"] and record["heartbeat"] == record["heartbeat_at"]
    assert record["lease"] and record["lease_id"] == record["lease"]


def test_claude_mocked_launch_uses_interactive_positional_prompt_and_record(tmp_path, monkeypatch):
    st = settings(tmp_path)
    order = []
    spawn, picker = launch(st, monkeypatch, order)
    outcome = front_door.launch_employee(
        st, "claude", spawn=spawn, picker=picker, launch_resource_sampler=False)
    assert outcome.ok, outcome.message
    argv, _cwd, env = spawn.seen
    assert "-p" not in argv
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert argv[argv.index("--model") + 1] == "picked-model"
    prompt = argv[-1]
    assert "# /claude-loop" in prompt or "claude-loop" in prompt
    assert "uv run agentflow agent heartbeat" in prompt
    assert env["AGENTFLOW_AGENT"] == "claude"
    record = json.loads(outcome.record_path.read_text(encoding="utf-8"))
    assert record["kind"] == "claude" and record["sandbox_profile"] == "auto"


def test_provider_default_pick_omits_the_model_pair_entirely(tmp_path, monkeypatch):
    st = settings(tmp_path)
    order = []
    spawn, _picker = launch(st, monkeypatch, order)
    outcome = front_door.launch_employee(
        st, "devin", spawn=spawn, picker=lambda st, entry: "",
        launch_resource_sampler=False)
    assert outcome.ok, outcome.message
    argv, _cwd, _env = spawn.seen
    assert "--model" not in argv
    assert outcome.model == "provider-default"


def test_stale_employee_records_are_reclaimed_and_live_ones_kept(tmp_path):
    state = tmp_path / "state"
    now = datetime.now(timezone.utc)
    old = employees.write_record(
        state, kind="devin", pid=111, console="old", lanes=["queue"],
        model="old", proc_started=1.0,
        now=now - timedelta(seconds=employees.STALE_AFTER_S + 60))
    live_path = employees.write_record(
        state, kind="devin", pid=222, console="live", lanes=["queue"],
        model="new", proc_started=2.0, now=now)
    stale = employees.prune_stale(
        state, lambda pid, started=None: pid == 222, now=now)
    assert [e.pid for e in stale] == [111]
    assert not old.exists() and live_path.exists()
    rows = employees.status_rows(state, lambda pid, started=None: True, now=now)
    assert len(rows) == 1 and rows[0]["live"] is True


def test_employee_heartbeat_hook_refreshes_the_lease(tmp_path):
    state = tmp_path / "state"
    now = datetime.now(timezone.utc)
    path = employees.write_record(
        state, kind="devin", pid=111, console="c", lanes=["queue"], model="m", now=now)
    later = now + timedelta(minutes=3)
    assert employees.refresh_heartbeat(path, now=later) is True
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["heartbeat"] == payload["heartbeat_at"]
    assert payload["heartbeat"].startswith(later.isoformat(timespec="seconds")[:19])


def test_launch_reclaims_a_stale_same_kind_lease_before_spawning(tmp_path, monkeypatch):
    st = settings(tmp_path)
    now = datetime.now(timezone.utc)
    employees.write_record(
        st.state_dir, kind="devin", pid=111, console="old", lanes=["queue"],
        model="old", now=now - timedelta(seconds=employees.STALE_AFTER_S + 60))
    order = []
    spawn, picker = launch(st, monkeypatch, order)
    outcome = front_door.launch_employee(
        st, "devin", spawn=spawn, picker=picker, now=now,
        launch_resource_sampler=False)
    assert outcome.ok, outcome.message
    assert "reclaimed 1 stale" in outcome.message
    records = employees.list_records(st.state_dir)
    assert len(records) == 1 and records[0].pid == 4242


def test_agentflow_status_prints_employee_lines(tmp_path, monkeypatch, capsys):
    from agentflow_loop.cli_commands import status as status_cmd
    st = settings(tmp_path)
    st.digest = tmp_path / "digest.md"
    employees.write_record(
        st.state_dir, kind="claude", pid=4243, console="new-console:pid:4243",
        lanes=["queue"], model="picked-model", proc_started=1.0)
    monkeypatch.setattr(status_cmd, "load_settings", lambda: st)
    monkeypatch.setattr(front_door, "default_pid_alive", lambda pid, started=None: True)
    assert status_cmd.dispatch(SimpleNamespace()) == 0
    assert "employee claude: pid 4243" in capsys.readouterr().out


def test_status_core_status_and_doctor_render_one_employee_line(tmp_path):
    st = settings(tmp_path)
    employees.write_record(
        st.state_dir, kind="devin", pid=4242, console="new-console:pid:4242",
        lanes=["queue", "mail"], model="picked-model", proc_started=1.0,
        persona="overseer", skill="overseer-loop")
    rows = employees.status_rows(st.state_dir, lambda pid, started=None: True)
    lines = employees.render_rows(rows)
    assert len(lines) == 1
    assert lines[0].startswith("employee devin: pid 4242")
    assert "model picked-model" in lines[0] and "lanes queue,mail" in lines[0]
    assert "console new-console:pid:4242" in lines[0]

    seams = SimpleNamespace(pid_alive=lambda pid, started=None: True, now=lambda: 0)
    doc = core_status.collect_status(st, seams=seams)
    rendered = core_status.render_status(doc)
    assert "employee devin: pid 4242" in rendered

    text = doctor.capabilities_text([], st)
    assert "employee devin: pid 4242" in text
