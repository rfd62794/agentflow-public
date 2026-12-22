"""`agentflow core up|status|stop` and the `AgentFlow Core` task: cold start
starts each component once and a second run starts none; disabled pieces read
"not enabled"; stop runs in reverse start order and needs --agents/--all to
touch agents or the watchdog; the panel renders with a missing lane; task
registration refuses when not elevated. Fakes only - no real process, window,
sleep or PowerShell anywhere here."""

import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from agentflow_loop import core_status, core_task, core_up

FULL_CORE = {"janitor_lane": True, "verify_lane": True, "runner": True,
             "watchdog": True}


def _settings(tmp_path, core=None):
    return SimpleNamespace(state_dir=tmp_path / "state", workspace=tmp_path / "ws",
                           source=tmp_path / "agentflow.toml", name="test-install",
                           free={}, budget={}, protected=frozenset(),
                           core=dict(core or {}))


def _args(**over):
    base = dict(layout=None, detach=True, claude=False, devin=False, agent=[],
                once=True, every=None, json=False, lane=None, agents=False,
                all=False)
    base.update(over)
    return SimpleNamespace(**base)


def _seams(**over):
    base = dict(
        ensure_supervisor=lambda: SimpleNamespace(status="already_running", pid=1,
                                                  detail=""),
        reconcile=lambda tag: {},
        verb_registered=lambda v: True,
        spawn_cli=lambda argv: 9000,
        windows_open=lambda: set(),
        open_layout=lambda layout: 0,
        launch_clients=lambda names: 0,
        pid_alive=lambda pid, started=None: True,
        proc_started=lambda pid: None,
        terminate=lambda pid: True,
        kill=lambda pid: True,
        sleep=lambda s: None,
        now=lambda: 1000.0,
    )
    base.update(over)
    return SimpleNamespace(**base)


# --- core up ---------------------------------------------------------------------


def test_cold_start_starts_each_once_second_run_starts_none(tmp_path, capsys):
    spawned = []
    seams = _seams(spawn_cli=lambda argv: spawned.append(argv) or 9000)
    st = _settings(tmp_path, FULL_CORE)
    out = []

    assert core_up.up(st, _args(detach=True), seams=seams, out=out.append) == 0
    assert spawned == [("lane", "janitor"), ("lane", "verify"),
                       ("lane", "runner"), ("core-watchdog", "--serve")]
    assert "janitor: started (pid 9000)" in out
    assert "watchdog: started (pid 9000)" in out

    out.clear()
    assert core_up.up(st, _args(detach=True), seams=seams, out=out.append) == 0
    assert spawned == [("lane", "janitor"), ("lane", "verify"),
                       ("lane", "runner"), ("core-watchdog", "--serve")]      # nothing new
    assert "janitor: already running (pid 9000)" in out
    assert "watchdog: already running (pid 9000)" in out


def test_disabled_pieces_report_not_enabled(tmp_path, capsys):
    seams = _seams()
    st = _settings(tmp_path, {})                              # every flag off
    out = []
    assert core_up.up(st, _args(detach=True), seams=seams, out=out.append) == 0
    assert "janitor: not enabled" in "\n".join(out)
    assert "runner: not enabled" in "\n".join(out)
    assert "watchdog: not enabled" in "\n".join(out)


def test_flag_on_but_verb_missing_is_not_enabled(tmp_path):
    seams = _seams(verb_registered=lambda v: False)
    st = _settings(tmp_path, FULL_CORE)
    out = []
    assert core_up.up(st, _args(detach=True), seams=seams, out=out.append) == 0
    text = "\n".join(out)
    assert "janitor: not enabled ('lane' verb not built yet)" in text
    assert "watchdog: not enabled ('core-watchdog' verb not built yet)" in text


def test_no_layout_reports_not_enabled_and_detach_skips(tmp_path):
    out = []
    core_up.up(_settings(tmp_path, {}), _args(detach=False, once=True),
               seams=_seams(), out=out.append)
    assert "windows: not enabled (no layout" in "\n".join(out)

    out.clear()
    core_up.up(_settings(tmp_path, {}), _args(detach=True, layout="right-stack"),
               seams=_seams(), out=out.append)
    assert "windows: skipped (--detach)" in "\n".join(out)


def test_layout_ensures_windows_once(tmp_path):
    opened = []
    st = _settings(tmp_path, {})
    seams = _seams(windows_open=lambda: set(),
                   open_layout=lambda layout: opened.append(layout) or 0)
    out = []
    core_up.up(st, _args(detach=False, once=True, layout="right-stack"),
               seams=seams, out=out.append)
    assert opened == ["right-stack"]
    assert "windows: ensured (layout right-stack)" in "\n".join(out)

    seams2 = _seams(windows_open=lambda: set(core_up.WINDOW_TITLES),
                    open_layout=lambda layout: opened.append(layout) or 0)
    out.clear()
    core_up.up(st, _args(detach=False, once=True, layout="right-stack"),
               seams=seams2, out=out.append)
    assert opened == ["right-stack"]                            # never twice
    assert "windows: already open (layout right-stack)" in "\n".join(out)


def test_supervisor_failure_stops_the_up(tmp_path):
    seams = _seams(ensure_supervisor=lambda: SimpleNamespace(
        status="failed", pid=None, detail="spawn exploded"))
    out = []
    assert core_up.up(_settings(tmp_path, FULL_CORE), _args(detach=True),
                      seams=seams, out=out.append) == 1
    assert "failed" in out[0] and "spawn exploded" in out[0]
    assert len(out) == 1


def test_default_up_launches_no_connector_client(tmp_path):
    def _must_not_run(names):
        raise AssertionError("no-flag core up launched a connector client")
    out = []
    core_up.up(_settings(tmp_path, {}), _args(detach=True),
               seams=_seams(launch_clients=_must_not_run), out=out.append)
    assert any("supervisor:" in line for line in out)


def test_connector_flags_launch_clients(tmp_path):
    launched = []
    out = []
    core_up.up(_settings(tmp_path, {}), _args(detach=True, claude=True, devin=True,
                                             agent=["aider"]),
               seams=_seams(launch_clients=lambda names: launched.extend(names) or 0),
               out=out.append)
    assert launched == ["claude", "devin", "aider"]


# --- core status ------------------------------------------------------------------


def test_panel_renders_with_a_missing_lane(tmp_path, capsys):
    """A lane whose flag is on but has no heartbeat/lock yet renders 'enabled,
    not running' - never an error row."""
    st = _settings(tmp_path, {"verify_lane": True})
    core_status.status(st, _args(), seams=_seams(), out=print)
    text = capsys.readouterr().out
    assert "verify enabled, not running" in text
    assert "janitor not enabled" in text
    assert "watchdog: not enabled" in text


def test_status_json_is_the_status_document(tmp_path, capsys):
    st = _settings(tmp_path, {"verify_lane": True})
    core_status.status(st, _args(json=True), seams=_seams())
    doc = json.loads(capsys.readouterr().out)
    assert doc["install"] == "test-install"
    assert set(doc["lanes"]) == {"janitor", "verify", "runner", "watchdog"}
    assert doc["lanes"]["verify"]["enabled"] is True
    assert doc["lanes"]["janitor"]["enabled"] is False
    for key in ("supervisor", "jobs", "capacity", "queue", "verify",
                "overseers", "judgment"):
        assert key in doc


def test_jobs_counts(tmp_path):
    st = _settings(tmp_path, {})
    jobs = st.state_dir / "jobs"
    jobs.mkdir(parents=True)
    (jobs / "a.json").write_text(json.dumps({"state": "pending"}), encoding="utf-8")
    (jobs / "b.json").write_text(json.dumps({"state": "attach"}), encoding="utf-8")
    (jobs / "c.json").write_text(json.dumps({"state": "rolled_back"}), encoding="utf-8")
    assert core_status._jobs_status(st, _seams()) == \
        {"pending": 1, "running": 1, "rolled_back": 1, "done": 0, "failed": 0}


# --- core stop ---------------------------------------------------------------------


def _live_state(tmp_path):
    """Heartbeat/lock files naming live pids for each component + supervisor."""
    st = _settings(tmp_path, FULL_CORE)
    lanes = st.state_dir / "lanes"
    lanes.mkdir(parents=True, exist_ok=True)
    (lanes / "verify.heartbeat.json").write_text(json.dumps({"pid": 10, "proc_started": 1.0}), encoding="utf-8")
    (lanes / "janitor.heartbeat.json").write_text(json.dumps({"pid": 20, "proc_started": 1.0}), encoding="utf-8")
    (lanes / "runner.heartbeat.json").write_text(json.dumps({"pid": 30, "proc_started": 1.0}), encoding="utf-8")
    (st.state_dir / "watchdog.heartbeat.json").write_text(json.dumps({"pid": 5, "proc_started": 1.0}),
                                                        encoding="utf-8")
    (st.state_dir / "shell.pid").write_text(json.dumps({"pid": 40, "started": 1}),
                                            encoding="utf-8")
    return st


def test_stop_reverse_order_graceful_first(tmp_path):
    st = _live_state(tmp_path)
    live = {5, 10, 20, 30, 40}
    calls = []

    def term(pid):
        calls.append(("term", pid))
        live.discard(pid)
        return True

    seams = _seams(pid_alive=lambda pid, started=None: pid in live,
                   terminate=term,
                   kill=lambda pid: calls.append(("kill", pid)) or True,
                   sleep=lambda s: calls.append(("sleep", s)))
    out = []
    # no --all: watchdog stays; lanes reversed (verify, janitor), then runner,
    # then supervisor - every stop terminates before any kill
    assert core_up.stop(st, _args(), seams=seams, out=out.append) == 0
    terms = [c for c in calls if c[0] == "term"]
    assert [pid for _t, pid in terms] == [10, 20, 30, 40]
    assert not any(c[0] == "kill" for c in calls)                # all graceful
    text = "\n".join(out)
    assert "watchdog" not in text
    assert "verify: stopped (graceful, pid 10)" in text
    assert "supervisor: stopped (graceful, pid 40)" in text


def test_stop_forces_after_grace(tmp_path):
    st = _live_state(tmp_path)
    live = {10, 20, 30, 40}
    calls = []
    seams = _seams(pid_alive=lambda pid, started=None: pid in live,
                   terminate=lambda pid: calls.append(("term", pid)) or True,
                   kill=lambda pid: calls.append(("kill", pid)) or live.discard(pid) or True,
                   sleep=lambda s: calls.append(("sleep", s)))
    out = []
    assert core_up.stop(st, _args(lane="verify"), seams=seams, out=out.append) == 0
    assert [pid for _t, pid in (c for c in calls if c[0] == "term")] == [10]
    assert any(c == ("kill", 10) for c in calls)
    assert "verify: stopped (forced, pid 10)" in "\n".join(out)


def test_stop_watchdog_needs_all(tmp_path):
    st = _live_state(tmp_path)
    calls = []
    live = {5, 10, 20, 30, 40}
    seams = _seams(pid_alive=lambda pid, started=None: pid in live,
                   terminate=lambda pid: calls.append(("term", pid)) or live.discard(pid) or True)
    out = []
    # --all includes the watchdog, stopped first so it cannot restart a lane
    assert core_up.stop(st, _args(all=True), seams=seams, out=out.append) == 0
    assert [pid for _t, pid in calls if _t == "term"][0] == 5
    # --lane watchdog without --all refuses
    out.clear()
    assert core_up.stop(st, _args(lane="watchdog"), seams=seams, out=out.append) == 2


def test_stop_lane_only(tmp_path):
    st = _live_state(tmp_path)
    calls = []
    live = {10, 20, 30, 40}
    seams = _seams(pid_alive=lambda pid, started=None: pid in live,
                   terminate=lambda pid: calls.append(pid) or live.discard(pid) or True)
    out = []
    assert core_up.stop(st, _args(lane="janitor"), seams=seams, out=out.append) == 0
    assert calls == [20]
    assert "janitor: stopped" in "\n".join(out)
    assert "supervisor" not in "\n".join(out)


def test_stop_agents_only_with_flag(tmp_path, monkeypatch):
    st = _live_state(tmp_path)
    live = {10, 20, 30, 40, 99}
    calls = []
    runs = {(("repo", "file")): {"repo": "Repo", "file": "X.md", "pid": 99, "proc_started": 1.0,
                                 "agent": "devin", "started": "2026-11-24T00:00:00"}}
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "last_runs", lambda: runs)
    monkeypatch.setattr(runner, "record_alive", lambda rec, *a, **k: True)
    seams = _seams(pid_alive=lambda pid, started=None: pid in live,
                   terminate=lambda pid: calls.append(pid) or live.discard(pid) or True)
    out = []
    assert core_up.stop(st, _args(), seams=seams, out=out.append) == 0
    assert calls == [10, 20, 30, 40]                             # pid 99 untouched
    assert "agents: 1 live (untouched - --agents to stop them)" in "\n".join(out)

    live.update({10, 20, 30, 40})
    st = _live_state(tmp_path)
    out.clear()
    calls.clear()
    assert core_up.stop(st, _args(agents=True), seams=seams, out=out.append) == 0
    assert calls == [10, 20, 30, 40, 99]
    assert "agent Repo/X.md (devin): stopped (graceful, pid 99)" in "\n".join(out)


def test_stop_forces_when_terminate_is_refused(tmp_path):
    """Windows `taskkill /T` without /F refuses a windowless process."""
    st = _live_state(tmp_path)
    live = {10, 20, 30, 40}
    calls = []
    seams = _seams(pid_alive=lambda pid, started=None: pid in live,
                   terminate=lambda pid: calls.append(("term", pid)) or False,
                   kill=lambda pid: calls.append(("kill", pid)) or live.discard(pid) or True)
    out = []
    assert core_up.stop(st, _args(), seams=seams, out=out.append) == 0
    assert [pid for what, pid in calls if what == "kill"] == [10, 20, 30, 40]
    assert "supervisor: stopped (forced, pid 40)" in "\n".join(out)
    assert live == set()


def test_stop_exits_nonzero_when_a_process_survives(tmp_path):
    st = _live_state(tmp_path)
    live = {10, 20, 30, 40}
    seams = _seams(pid_alive=lambda pid, started=None: pid in live,
                   terminate=lambda pid: False,
                   kill=lambda pid: (live.discard(pid) if pid != 10 else None) or pid != 10)
    out = []
    assert core_up.stop(st, _args(), seams=seams, out=out.append) == 1
    text = "\n".join(out)
    assert "verify: still running after a forced kill (pid 10)" in text
    assert "supervisor: stopped (forced, pid 40)" in text        # the rest still stop


def test_stop_agents_forces_and_reports_a_survivor(tmp_path, monkeypatch):
    st = _settings(tmp_path)
    live = {98, 99}
    runs = {n: {"repo": "Repo", "file": f"{n}.md", "pid": n, "proc_started": 1.0} for n in (98, 99)}
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "last_runs", lambda: runs)
    monkeypatch.setattr(runner, "record_alive", lambda rec, *a, **k: True)
    seams = _seams(pid_alive=lambda pid, started=None: pid in live,
                   terminate=lambda pid: False,
                   kill=lambda pid: pid == 99 and live.discard(99) is None)
    out = []
    assert core_up.stop(st, _args(agents=True), seams=seams, out=out.append) == 1
    text = "\n".join(out)
    assert "agent Repo/99.md: stopped (forced, pid 99)" in text
    assert "agent Repo/98.md: still running after a forced kill (pid 98)" in text


@pytest.mark.windows_only(reason="the windowless shape is Windows'")
def test_stop_ends_a_real_windowless_process(tmp_path):
    """Our own dummy sleeper standing in for the watchdog, with the real
    process seams."""
    from devin_cli_mcp import process
    dummy = subprocess.Popen(
        [core_up._pythonw(), "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=core_up._NO_WINDOW | core_up._DETACH, close_fds=True)
    try:
        (tmp_path / "watchdog.heartbeat.json").write_text(json.dumps(
            {"pid": dummy.pid, "proc_started": process.process_started(dummy.pid)}),
            encoding="utf-8")
        seams = SimpleNamespace(pid_alive=process.pid_alive, terminate=process.terminate_tree,
                                kill=process.kill_tree, sleep=time.sleep)
        line = core_up._stop_pid(tmp_path, core_up.WATCHDOG, seams, grace_s=2)
        assert "stopped" in str(line)
        assert dummy.wait(timeout=10) is not None
    finally:
        process.kill_tree(dummy.pid)
        dummy.wait(timeout=10)


# --- a pid that is not the recorded process is never killed -----------------------


def _table(started):
    """A fake process table {pid: start time} and its pid_alive (pid + start time)."""
    return lambda pid, since=None: pid in started and (since is None or abs(started[pid] - since) <= 5)


def test_a_pid_recycled_during_the_grace_wait_is_never_killed(tmp_path):
    st = _live_state(tmp_path)
    table = {10: 1.0}
    calls = []

    def sleep(_s):
        table[10] = 5000.0                # the target exited; Windows handed its pid to another process

    seams = _seams(pid_alive=_table(table), terminate=lambda pid: calls.append(("term", pid)) or True,
                   kill=lambda pid: calls.append(("kill", pid)) or True, sleep=sleep)
    out = []
    assert core_up.stop(st, _args(lane="verify"), seams=seams, out=out.append) == 0
    assert ("kill", 10) not in calls
    assert "verify: stopped (graceful, pid 10)" in "\n".join(out)


def test_a_pid_recycled_after_a_refused_terminate_is_never_killed(tmp_path):
    st = _live_state(tmp_path)
    table = {10: 1.0}
    calls = []
    real_alive = _table(table)
    seen = {"n": 0}

    def alive(pid, since=None):
        seen["n"] += 1
        if seen["n"] > 2:                 # component_pid and the pre-terminate check passed; then it flips
            table[10] = 5000.0
        return real_alive(pid, since)

    seams = _seams(pid_alive=alive, terminate=lambda pid: calls.append(("term", pid)) or False,
                   kill=lambda pid: calls.append(("kill", pid)) or True)
    core_up.stop(st, _args(lane="verify"), seams=seams, out=lambda line: None)
    assert ("kill", 10) not in calls


def test_a_record_without_a_start_time_is_not_killed(tmp_path):
    st = _live_state(tmp_path)
    (st.state_dir / "lanes" / "verify.heartbeat.json").write_text(json.dumps({"pid": 10}), encoding="utf-8")
    calls = []
    seams = _seams(pid_alive=lambda pid, since=None: pid == 10,
                   terminate=lambda pid: calls.append(("term", pid)) or True,
                   kill=lambda pid: calls.append(("kill", pid)) or True)
    out = []
    assert core_up.stop(st, _args(lane="verify"), seams=seams, out=out.append) == 1
    assert calls == []
    assert "verify: cannot prove identity, not killed (pid 10)" in "\n".join(out)


def test_stop_agents_never_kills_a_recycled_pid_or_an_unproven_record(tmp_path, monkeypatch):
    st = _settings(tmp_path)
    table = {98: 1.0, 99: 1.0}
    calls = []
    runs = {98: {"repo": "Repo", "file": "98.md", "pid": 98, "proc_started": 1.0},
            99: {"repo": "Repo", "file": "99.md", "pid": 99}}
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "last_runs", lambda: runs)
    monkeypatch.setattr(runner, "record_alive", lambda rec, *a, **k: True)

    def sleep(_s):
        table[98] = 5000.0

    seams = _seams(pid_alive=_table(table), terminate=lambda pid: calls.append(("term", pid)) or True,
                   kill=lambda pid: calls.append(("kill", pid)) or True, sleep=sleep)
    out = []
    assert core_up.stop(st, _args(agents=True), seams=seams, out=out.append) == 1
    assert [c for c in calls if c[0] == "kill"] == []
    assert ("term", 99) not in calls
    text = "\n".join(out)
    assert "agent Repo/98.md: stopped (graceful, pid 98)" in text
    assert "agent Repo/99.md: cannot prove identity, not killed (pid 99)" in text


# --- the AgentFlow Core task ------------------------------------------------------


def _recorder(rc=0, out="", err=""):
    calls = []

    def run(cmd):
        calls.append(cmd)
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    return calls, run


def _task_seams(elevated=True, run=None):
    return SimpleNamespace(elevated=lambda: elevated, run=run or _recorder()[1])


def test_core_task_register_command_shape():
    cmd = core_task.register_command(SimpleNamespace(name="test-install"))
    assert "New-ScheduledTaskTrigger -AtStartup" in cmd
    assert "$t.Delay = 'PT2M'" in cmd
    assert "-LogonType S4U" in cmd
    assert "core up --detach" in cmd
    assert f"-TaskName '{core_task.TASK}'" in cmd


def test_core_task_refuses_when_not_elevated(capsys):
    calls, run = _recorder()
    rc = core_task.install(SimpleNamespace(name="test-install"),
                           seams=_task_seams(elevated=False, run=run))
    assert rc == 1 and calls == []
    out = capsys.readouterr().out
    assert "elevated" in out and "--logon-fallback" in out


def test_core_task_logon_fallback_needs_no_elevation(capsys):
    calls, run = _recorder()
    rc = core_task.install(SimpleNamespace(name="test-install"), logon_fallback=True,
                           seams=_task_seams(elevated=False, run=run))
    assert rc == 0 and len(calls) == 1
    assert "-AtLogOn -User $env:USERNAME" in calls[0]


def test_replace_boot_overseer_is_explicit(capsys):
    calls, run = _recorder()
    st = SimpleNamespace(name="test-install")
    assert core_task.install(st, seams=_task_seams(run=run)) == 0
    assert len(calls) == 1                                       # register only
    calls.clear()
    assert core_task.install(st, replace_boot_overseer=True,
                             seams=_task_seams(run=run)) == 0
    assert len(calls) == 2
    assert "AgentFlow Boot Overseer" in calls[1]
    assert "Unregister-ScheduledTask" in calls[1]


def test_core_task_doctor_rows(capsys):
    st = SimpleNamespace(name="test-install")
    rows = core_task.doctor_checks(
        st, task_lister=lambda: "TaskName,Status\n\\AgentFlow Pulse,Ready")
    assert rows == [(True, 'scheduled task "AgentFlow Core": not registered - '
                           'run "agentflow install-task core" (needs an '
                           'elevated shell, or add --logon-fallback)')]
    rows = core_task.doctor_checks(
        st, task_lister=lambda: "TaskName,Status\n\\AgentFlow Core,Disabled")
    assert rows == [(False, 'scheduled task "AgentFlow Core": disabled')]


def test_core_section_shared_with_invariants_watchdog():
    """[core] has two readers - core_up (lane/runner flags) and the P0
    core_invariants watchdog (thresholds). A section carrying BOTH key sets
    loads without a doctor unknown-key warning and each reader sees its own."""
    import tomllib

    from agentflow_loop import config, core_invariants

    raw = tomllib.loads(
        "[core]\n"
        "janitor_lane = true\nverify_lane = true\nrunner = true\n"
        "watchdog = true\nprewarm = true\nverify_request_max_age_s = 120\n"
        'layout = "right-stack"\n'
        "accounts_stale_s = 1234\nheartbeat_stale_s = 77\n"
        "watchdog_interval_s = 45\nescalate_every_passes = 6\n")
    assert config._validate_strict(raw) == []        # no unknown-key warning
    st = SimpleNamespace(core=config._read_core(raw))
    assert core_up._enabled(st, core_up.RUNNER) is True
    assert core_up._enabled(st, core_up.LANES[0]) is True
    cfg = core_invariants._cfg(st)
    assert (cfg["accounts_stale_s"], cfg["heartbeat_stale_s"],
            cfg["watchdog_interval_s"], cfg["escalate_every_passes"]) == (1234, 77, 45, 6)
    assert cfg["clock_skew_s"] == core_invariants.DEFAULTS["clock_skew_s"]
    # an unrecognised key inside [core] is a warning, never a crash, for both
    raw["core"]["from_the_future"] = 1
    assert len(config._validate_strict(raw)) == 1
    st = SimpleNamespace(core=config._read_core(raw))
    assert core_up._enabled(st, core_up.RUNNER) is True
    assert core_invariants._cfg(st)["accounts_stale_s"] == 1234
