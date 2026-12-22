import subprocess

import pytest


@pytest.fixture
def state(tmp_path, monkeypatch):
    import importlib

    for var, sub in (
        ("DH_RUNS_DIR", "runs"),
        ("DH_PROMPTS_DIR", "prompts"),
        ("DH_LOGS_DIR", "logs"),
        ("DH_EXPORTS_DIR", "exports"),
        ("DH_STATE_DIR", "state"),
    ):
        monkeypatch.setenv(var, str(tmp_path / sub))
    monkeypatch.setenv("DH_SESSIONS_DB", str(tmp_path / "none.db"))
    monkeypatch.setenv("DH_DEVIN_BASE_CONFIG", str(tmp_path / "no-base.json"))
    from devin_cli_mcp import config, dispatch, prompt, runs

    importlib.reload(config)
    importlib.reload(runs)
    importlib.reload(prompt)
    importlib.reload(dispatch)
    return tmp_path


def _directive(tmp_path, text="# D\n\n<!-- check: echo ok -->\n"):
    d = tmp_path / "d.md"
    d.write_text(text, encoding="utf-8")
    return d


def test_a_failed_preflight_launches_nothing(state, monkeypatch):
    from devin_cli_mcp import dispatch, preflight

    calls = []
    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report(
                            ok=False, failures=["doctor: broken"]))
    monkeypatch.setattr(dispatch.launch, "launch_detached",
                        lambda *a, **k: calls.append(a) or 1)
    result = dispatch.dispatch("R", _directive(state), state, "b")
    assert result.ok is False
    assert "doctor: broken" in result.failures
    assert calls == []


def test_dispatch_creates_the_exports_dir(state, monkeypatch):
    """The CLI's --export writes <EXPORTS_DIR>/<slug>.md itself and dies with
    "os error 3" when the dir is missing - every dir the harness hands the CLI
    is created where its path is built, same as the log's parent."""
    from devin_cli_mcp import dispatch, preflight

    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 4242)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    result = dispatch.dispatch("R", _directive(state), state, "b")
    assert result.ok is True
    assert (state / "exports").is_dir()


def test_a_successful_dispatch_writes_a_running_record(state, monkeypatch):
    from devin_cli_mcp import dispatch, preflight, runs

    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 4242)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    result = dispatch.dispatch("R", _directive(state), state, "b")
    assert result.ok is True
    assert result.pid == 4242
    record = runs.load(result.session_id)
    assert record.state == "running"
    assert record.repo == "R"


def test_a_reused_worktree_does_not_bind_the_old_session(state, monkeypatch):
    """Reaping leaves worktrees in place, so sessions_for can still hold a
    previous run's session at dispatch time. The new record must not bind to
    it."""
    from devin_cli_mcp import dispatch, preflight, registry, runs

    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 4242)
    old = registry.Session("old-session", str(state), 1, "t", "m", 0.0, 0.0)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [old])
    result = dispatch.dispatch("R", _directive(state), state, "b")
    assert result.ok is True
    assert result.session_id == "r-d"
    record = runs.load(result.session_id)
    assert record.session_id == "r-d"


def test_a_session_created_by_the_launch_is_the_one_bound(state, monkeypatch):
    """The positive case: a session that appears only after launch is fresh,
    and the run record binds to it."""
    from devin_cli_mcp import dispatch, preflight, registry, runs

    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 4242)
    old = registry.Session("old-session", str(state), 1, "t", "m", 0.0, 0.0)
    new = registry.Session("new-session", str(state), 2, "t", "m", 0.0, 0.0)
    sessions = {"calls": 0}

    def fake_sessions_for(wt):
        sessions["calls"] += 1
        return [old] if sessions["calls"] == 1 else [new, old]

    monkeypatch.setattr(dispatch.registry, "sessions_for", fake_sessions_for)
    result = dispatch.dispatch("R", _directive(state), state, "b")
    assert result.ok is True
    assert result.session_id == "new-session"
    assert runs.load("new-session").session_id == "new-session"


def test_a_session_that_has_not_written_yet_leaves_a_slug_record(state, monkeypatch):
    """launch_detached returns before Devin writes its session row, so the
    common case binds nothing: the record keeps the slug as its id, names the
    slug, and carries the pre-launch sessions for the supervisor to rebind."""
    from devin_cli_mcp import dispatch, preflight, runs

    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 4242)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    result = dispatch.dispatch("R", _directive(state), state, "b")
    assert result.ok is True
    assert result.session_id == "r-d"
    record = runs.load(result.session_id)
    assert record.session_id == "r-d"
    assert record.slug == "r-d"
    assert record.pre_launch_sessions == []


def test_a_corrupt_devin_config_fails_before_launching(state, monkeypatch):
    from devin_cli_mcp import dispatch, preflight
    from devin_cli_mcp.adapters import devin

    calls = []
    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.devin, "write_config",
                        lambda p, wt: (_ for _ in ()).throw(devin.ConfigError("bad base")))
    monkeypatch.setattr(dispatch.launch, "launch_detached",
                        lambda *a, **k: calls.append(a) or 1)
    result = dispatch.dispatch("R", _directive(state), state, "b")
    assert result.ok is False
    assert calls == []


def test_the_rules_file_lands_in_the_worktree(state, monkeypatch):
    from devin_cli_mcp import dispatch, preflight

    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 1)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    dispatch.dispatch("R", _directive(state), state, "b")
    assert (state / ".windsurf" / "rules" / "devin-harness.md").exists()


def test_preflight_receives_the_directives_declared_outputs(state, monkeypatch):
    """A directive naming a gitignored output must fail before a run is spent."""
    from devin_cli_mcp import dispatch, preflight

    seen = {}

    def fake_check(wt, cmd, output_paths=None):
        seen["output_paths"] = output_paths
        return preflight.Report()

    monkeypatch.setattr(dispatch.preflight, "check", fake_check)
    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 1)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    d = _directive(
        state,
        "# D\n\n<!-- outputs: docs/report.md; dist/out.txt -->\n<!-- check: echo ok -->\n",
    )
    dispatch.dispatch("R", d, state, "b")
    assert seen["output_paths"] == ["docs/report.md", "dist/out.txt"]


def test_a_gitignored_output_fails_before_anything_launches(state, monkeypatch):
    from devin_cli_mcp import dispatch, preflight

    subprocess.run(["git", "init"], cwd=str(state), check=True, capture_output=True)
    (state / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    monkeypatch.setattr(preflight, "_doctor_ok", lambda: (True, ""))
    calls = []
    monkeypatch.setattr(dispatch.launch, "launch_detached",
                        lambda *a, **k: calls.append(a) or 1)
    d = _directive(state, "# D\n\n<!-- outputs: ignored.txt -->\n")
    result = dispatch.dispatch("R", d, state, "b")
    assert result.ok is False
    assert calls == []
    assert any("ignored.txt" in f for f in result.failures)


def test_dispatch_starts_a_supervisor(state, monkeypatch):
    from devin_cli_mcp import dispatch, preflight

    launched = []

    def fake_launch(argv, cwd, log):
        launched.append(argv)
        return 4242

    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.launch, "launch_detached", fake_launch)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    dispatch.dispatch("R", _directive(state), state, "b")
    assert any("watch" in argv for argv in launched), "the supervisor must be started"


def test_a_supervisor_that_cannot_launch_still_leaves_a_run(state, monkeypatch):
    """An unsupervised run is worse than no run, but killing a healthy run to
    report a supervisor failure is worse still."""
    from devin_cli_mcp import dispatch, launch, preflight, runs

    monkeypatch.setattr(dispatch.preflight, "check",
                        lambda wt, cmd, output_paths=None: preflight.Report())
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])

    calls = []

    def launch_agent_then_fail(argv, cwd, log):
        calls.append(argv)
        if len(calls) == 1:
            return 4242
        raise launch.LaunchError("no supervisor")

    monkeypatch.setattr(dispatch.launch, "launch_detached", launch_agent_then_fail)
    result = dispatch.dispatch("R", _directive(state), state, "b")
    assert result.ok is True
    record = runs.load(result.session_id)
    assert record.state == "running"
    assert "supervisor" in (record.note or "").lower()


def test_supervise_launched_writes_a_slug_record_and_spawns_the_watcher(state, monkeypatch):
    """The adopt seam is what the queue calls after launching a run itself."""
    from devin_cli_mcp import dispatch, runs

    launched = []

    def fake_launch(argv, cwd, log):
        launched.append(argv)
        return 777

    monkeypatch.setattr(dispatch.launch, "launch_detached", fake_launch)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    record = dispatch.supervise_launched(
        "R", _directive(state), state, "b", 4242, state / "run.log",
        before_sessions={"old-session"},
    )
    assert record.session_id == "r-d"
    assert record.slug == "r-d"
    assert record.pid == 4242
    assert record.state == "running"
    assert record.pre_launch_sessions == ["old-session"]
    assert record.log == str(state / "run.log")
    assert runs.load("r-d").session_id == "r-d"
    watch = [a for a in launched if "watch" in a]
    assert len(watch) == 1
    assert watch[0][watch[0].index("--session") + 1] == "r-d"


def test_supervise_launched_binds_a_session_that_appeared_since_the_snapshot(state, monkeypatch):
    """The caller snapshots before launch; by adopt time the new session may
    already exist, and the record must bind to it rather than the slug."""
    from devin_cli_mcp import dispatch, registry, runs

    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 1)
    new = registry.Session("new-session", str(state), 2, "t", "m", 0.0, 0.0)
    old = registry.Session("old-session", str(state), 1, "t", "m", 0.0, 0.0)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [new, old])
    record = dispatch.supervise_launched(
        "R", _directive(state), state, "b", 1, state / "run.log",
        before_sessions={"old-session"},
    )
    assert record.session_id == "new-session"
    assert runs.load("new-session") is not None


def test_supervise_launched_stores_the_queue_minted_agent_id(state, monkeypatch):
    """service._dispatch hands over the run's spawn_env ulid; it lands on the
    run record so silver's agent_id -> RunRecord -> session_id join resolves."""
    from devin_cli_mcp import dispatch, runs

    monkeypatch.setattr(dispatch.launch, "launch_detached", lambda *a, **k: 1)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    record = dispatch.supervise_launched(
        "R", _directive(state), state, "b", 1, state / "run.log",
        before_sessions=set(), agent_id="01TESTULID",
    )
    assert record.agent_id == "01TESTULID"
    assert runs.load("r-d").agent_id == "01TESTULID"


def test_supervise_launched_marks_the_record_when_the_watcher_cannot_launch(state, monkeypatch):
    from devin_cli_mcp import dispatch, launch, runs

    def boom(argv, cwd, log):
        raise launch.LaunchError("no supervisor")

    monkeypatch.setattr(dispatch.launch, "launch_detached", boom)
    monkeypatch.setattr(dispatch.registry, "sessions_for", lambda wt: [])
    record = dispatch.supervise_launched(
        "R", _directive(state), state, "b", 1, state / "run.log",
        before_sessions=set(),
    )
    assert record.state == "running"
    assert "unsupervised" in record.note
    assert "unsupervised" in runs.load("r-d").note
