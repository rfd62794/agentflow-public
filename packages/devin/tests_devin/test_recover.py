import os

import pytest


@pytest.fixture
def state(tmp_path, monkeypatch):
    import importlib

    # STATE_DIR too: attempt() writes configs/<slug>.json under it. Unset, that was
    # the live %LOCALAPPDATA%\DevinHarness on Windows and ./DevinHarness elsewhere.
    monkeypatch.setenv("DH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DH_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("DH_PROMPTS_DIR", str(tmp_path / "prompts"))
    monkeypatch.setenv("DH_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("DH_EXPORTS_DIR", str(tmp_path / "exports"))
    monkeypatch.setenv("DH_SESSIONS_DB", str(tmp_path / "none.db"))
    from devin_cli_mcp import config, recover, runs

    importlib.reload(config)
    importlib.reload(runs)
    importlib.reload(recover)
    return tmp_path


def _record(tmp_path, **over):
    from devin_cli_mcp import runs

    fields = dict(
        session_id="s", repo="R", directive="d.md", worktree=str(tmp_path),
        branch="b", model="m", pid=1, started="2026-09-19T18:00:00",
        state="refused", last_activity="2026-09-19T18:05:00", turns=5, resumes=0,
        refused_command="cat a && find b",
    )
    fields.update(over)
    return runs.RunRecord(**fields)


def test_the_nudge_quotes_the_refused_command_and_the_rule():
    from devin_cli_mcp import recover

    text = recover.nudge_text("cat a && find b")
    assert "cat a && find b" in text
    assert "one at a time" in text


def test_the_nudge_survives_an_unknown_command():
    from devin_cli_mcp import recover

    assert recover.nudge_text(None)


def test_the_nudge_describes_a_refused_write_not_just_exec():
    """A refused `write` tool call has no command; the described action must
    still be quoted back to the agent."""
    from devin_cli_mcp import recover

    text = recover.nudge_text(r"write C:\somewhere\helper.py")
    assert r"write C:\somewhere\helper.py" in text


def test_a_write_outside_the_worktree_is_named_and_redirected(state):
    """The exact failure a run retried four times: the nudge must say the write
    was outside the worktree and name the scratch area inside it."""
    from devin_cli_mcp import recover

    # The recorded failure was a write to TEMP; /tmp is its POSIX counterpart.
    temp = r"C:\Users\me\AppData\Local\Temp\helper.py" if os.name == "nt" else "/tmp/helper.py"
    text = recover.nudge_text(f"write {temp}", worktree=str(state))
    assert ".devin-scratch" in text
    assert "outside" in text.lower()


def test_a_write_inside_the_worktree_gets_no_scratch_advice(state):
    from devin_cli_mcp import recover

    text = recover.nudge_text(
        f"write {os.path.join(str(state), 'notes.py')}", worktree=str(state)
    )
    assert ".devin-scratch" not in text


def test_a_first_resume_launches_and_increments(state, monkeypatch):
    """A stalled run spends the shared cap; a refused one uses its own counter
    (test_rejection_resume covers that path)."""
    from devin_cli_mcp import recover, runs

    launched = {}

    def fake_launch(argv, cwd, log):
        launched["argv"] = argv
        return 4242

    monkeypatch.setattr(recover.launch, "launch_detached", fake_launch)
    outcome = recover.attempt(_record(state, state="stalled", refused_command=None))
    assert outcome.resumed is True
    assert outcome.pid == 4242
    assert "--resume" in launched["argv"]
    assert runs.load("s").resumes == 1


def test_a_resume_updates_the_run_records_log_path(state, monkeypatch):
    """2026-09-25: spent.py measures elapsed minutes as mtime(record.log) -
    record.started. A resume that leaves record.log on the OLD leg's log
    makes the ledger read 0 minutes for a run that kept working under a new
    one."""
    from devin_cli_mcp import recover, runs

    captured = {}

    def fake_launch(argv, cwd, log):
        captured["log"] = str(log)
        return 99

    monkeypatch.setattr(recover.launch, "launch_detached", fake_launch)
    recover.attempt(_record(state))
    assert runs.load("s").log == captured["log"]


def test_a_resume_creates_the_exports_dir(state, monkeypatch):
    """Same os error 3 hole as dispatch: a resume passes --export
    <EXPORTS_DIR>/<session>.md, so the dir is created before launch."""
    from devin_cli_mcp import recover

    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 7)
    outcome = recover.attempt(_record(state))
    assert outcome.resumed is True
    assert (state / "exports").is_dir()


def test_the_cap_holds_at_two(state, monkeypatch):
    """The shared cap still ends non-rejection deaths; a refused record caps on
    rejection_resumes instead (test_rejection_resume)."""
    from devin_cli_mcp import recover

    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 1)
    outcome = recover.attempt(_record(state, state="stalled", resumes=2,
                                      refused_command=None))
    assert outcome.resumed is False
    assert "cap" in outcome.reason.lower()


def test_nothing_is_launched_once_the_cap_is_reached(state, monkeypatch):
    from devin_cli_mcp import recover

    calls = []
    monkeypatch.setattr(
        recover.launch, "launch_detached",
        lambda argv, cwd, log: calls.append(argv) or 1,
    )
    recover.attempt(_record(state, state="stalled", resumes=2,
                            refused_command=None))
    assert calls == []


def test_giving_up_kills_the_recorded_process_tree(state, monkeypatch):
    """2026-09-22: a run Blocked at the resume cap left its devin.exe alive for
    18 minutes, holding a concurrency slot. The give-up path reaps the pid the
    harness recorded — and nothing else."""
    from devin_cli_mcp import recover

    killed = []
    monkeypatch.setattr(recover.process, "kill_tree", lambda pid: killed.append(pid) or True)
    outcome = recover.attempt(_record(state, state="stalled", resumes=2, pid=4321,
                                      refused_command=None))
    assert outcome.resumed is False and "cap" in outcome.reason.lower()
    assert killed == [4321]


def test_a_failed_resume_launch_also_reaps_the_run(state, monkeypatch):
    """'could not launch' is still giving up: the dead-again run's process tree
    must not be left running against a Blocked directive."""
    from devin_cli_mcp import launch, recover

    killed = []
    monkeypatch.setattr(recover.process, "kill_tree", lambda pid: killed.append(pid) or True)

    def boom(argv, cwd, log):
        raise launch.LaunchError("no binary")

    monkeypatch.setattr(recover.launch, "launch_detached", boom)
    outcome = recover.attempt(_record(state, pid=4321))
    assert outcome.resumed is False and killed == [4321]


def test_recovery_never_touches_permission_rules(state, monkeypatch):
    """The nudge may not widen what the agent is allowed to run."""
    from devin_cli_mcp import recover

    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 1)
    recover.attempt(_record(state))
    text = recover.nudge_text("anything")
    for forbidden in ("permission", "allow", "--dangerous"):
        assert forbidden not in text.lower()


def test_a_resume_keeps_the_permissions_it_was_launched_with(state, monkeypatch):
    # 2026-09-22: resumes ran with no --config, so every tool call was rejected.
    from devin_cli_mcp import recover

    cfg = state / "run.devin.json"
    cfg.write_text("{}", encoding="utf-8")
    launched = {}
    monkeypatch.setattr(recover.launch, "launch_detached",
                        lambda argv, cwd, log: launched.setdefault("argv", argv) and 7)
    recover.attempt(_record(state, devin_config=str(cfg)))
    argv = launched["argv"]
    assert argv[argv.index("--config") + 1] == str(cfg)


def test_a_resume_without_a_recorded_config_gets_a_fresh_one(state, monkeypatch):
    from devin_cli_mcp import recover

    launched = {}
    monkeypatch.setattr(recover.launch, "launch_detached",
                        lambda argv, cwd, log: launched.setdefault("argv", argv) and 7)
    monkeypatch.setattr(recover.devin, "write_config", lambda path, worktree: path)
    recover.attempt(_record(state))
    assert "--config" in launched["argv"]


def test_a_resume_without_a_recorded_config_can_still_push_its_own_branch(state, monkeypatch):
    # 2026-09-22/23: resumed runs fell back to a config with no push grant, finished the
    # work and then had `git push -u origin <branch>` refused until the cap ran out.
    import json

    from devin_cli_mcp import recover
    from directive_queue_mcp import config as queue_config

    monkeypatch.setattr(queue_config, "DEVIN_BASE_CONFIG", str(state / "no-base.json"))
    launched = {}
    monkeypatch.setattr(recover.launch, "launch_detached",
                        lambda argv, cwd, log: launched.setdefault("argv", argv) and 7)
    branch = "directive/agentflow-some-directive"
    recover.attempt(_record(state, branch=branch))
    argv = launched["argv"]
    perms = json.loads(open(argv[argv.index("--config") + 1], encoding="utf-8").read())["permissions"]
    assert f"Exec(git push -u origin {branch})" in perms["allow"]
    assert f"Read({state})" in perms["allow"] and f"Write({state})" in perms["allow"]
    # still only the literal: the closing denies ride along
    assert f"Exec(git push -u origin {branch} )" in perms["deny"]


def test_a_resume_of_a_branchless_run_gets_no_push_grant(state, monkeypatch):
    import json

    from devin_cli_mcp import recover
    from directive_queue_mcp import config as queue_config

    monkeypatch.setattr(queue_config, "DEVIN_BASE_CONFIG", str(state / "no-base.json"))
    launched = {}
    monkeypatch.setattr(recover.launch, "launch_detached",
                        lambda argv, cwd, log: launched.setdefault("argv", argv) and 7)
    recover.attempt(_record(state, branch=None))
    argv = launched["argv"]
    perms = json.loads(open(argv[argv.index("--config") + 1], encoding="utf-8").read())["permissions"]
    assert not [rule for rule in perms["allow"] if rule.startswith("Exec(git push")]


def test_a_resume_spawns_an_exit_watcher_on_the_new_pid_and_log(state, monkeypatch):
    """A resumed leg is a new pid over a new log: its <log>.exit.json record is
    keyed to this leg's log, so the death story lands beside the log it ended."""
    from devin_cli_mcp import recover
    from directive_queue_mcp import exitwatch

    watched = []
    monkeypatch.setattr(exitwatch, "spawn",
                        lambda pid, log: watched.append((pid, str(log))) or True)
    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 777)

    outcome = recover.attempt(_record(state))

    assert outcome.resumed is True
    assert watched == [(777, str(state / "logs" / "s-resume1.log"))]


def test_an_exitwatch_failure_never_blocks_the_resume(state, monkeypatch):
    """The watcher is evidence, not a gate: a spawn that raises still leaves
    the resume launched and recorded."""
    from devin_cli_mcp import recover, runs
    from directive_queue_mcp import exitwatch

    def boom(pid, log):
        raise OSError("no spawn")

    monkeypatch.setattr(exitwatch, "spawn", boom)
    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 777)

    outcome = recover.attempt(_record(state))

    assert outcome.resumed is True and outcome.pid == 777
    # _record starts state="refused" - rejection legs count on
    # rejection_resumes since the resumes/rejection_resumes split.
    assert runs.load("s").rejection_resumes == 1


def test_a_standalone_install_without_the_queue_package_still_resumes(state, monkeypatch):
    """exitwatch lives in directive_queue_mcp; a devin-only install resumes
    without it rather than failing the leg."""
    import sys

    from devin_cli_mcp import recover

    monkeypatch.setitem(sys.modules, "directive_queue_mcp", None)
    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 777)

    assert recover.attempt(_record(state)).resumed is True


def test_a_stalled_or_exited_run_resumes_with_a_check_your_push_prompt(state, monkeypatch):
    from devin_cli_mcp import recover, runs

    prompts = []
    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 4243)
    real_write = recover.prompt.write
    monkeypatch.setattr(recover.prompt, "write",
                        lambda text, name: prompts.append(text) or real_write(text, name))
    # An earlier leg's refused_command must not leak into this leg's prompt.
    recover.attempt(_record(state, state="stalled", refused_command="cat a && find b"))
    assert "went quiet" in prompts[-1] and "Nothing was refused" in prompts[-1]
    assert "git push -u origin" in prompts[-1] and "cat a && find b" not in prompts[-1]
    assert runs.load("s").note.startswith("resumed after stalled")
    recover.attempt(_record(state, state="exited_unreported", refused_command=None))
    assert "ended before it reported" in prompts[-1]
    recover.attempt(_record(state))                                  # a refusal: the nudge
    assert "rejected" in prompts[-1] and "cat a && find b" in prompts[-1]


def _directive(tmp_path, repo="R", directive="d.md", needs=()):
    """<ws>/<repo>/docs/directives/<directive> carrying `## Sandbox needs`."""
    ws = tmp_path / "ws"
    path = ws / repo / "docs" / "directives" / directive
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"- {rule}" for rule in needs)
    path.write_text(f"# d\n\n## Sandbox needs\n\n{body}\n", encoding="utf-8")
    return ws


def _validate_stub(monkeypatch):
    """The real validate() with empty allow/deny/copy_roots/download_hosts —
    the same gates a fresh dispatch applies, decoupled from the install's
    live devin_rules.json."""
    from directive_queue_mcp import sandbox

    real = sandbox.validate
    monkeypatch.setattr(
        sandbox, "validate",
        lambda rules, **kw: real(rules, allow=[], deny=[],
                                 copy_roots=[], download_hosts=[]))


def test_a_resumed_run_carries_a_grant_the_directive_gained(state, monkeypatch):
    """The launch config predates a pasted `## Sandbox needs` grant: the resume
    re-reads the directive, re-vets, and launches on a -resume copy with it."""
    import json

    from devin_cli_mcp import recover
    from directive_queue_mcp import config as queue_config

    monkeypatch.setattr(queue_config, "WORKSPACE_ROOT",
                        str(_directive(state, needs=["Exec(uv run pytest -q)"])))
    _validate_stub(monkeypatch)
    orig = state / "run.devin.json"
    orig.write_text('{"permissions": {"allow": ["Read(x)"], "deny": []}, "k": 1}',
                    encoding="utf-8")
    cfg = recover._resume_config(_record(state, devin_config=str(orig)))
    perms = json.loads(cfg.read_text(encoding="utf-8"))["permissions"]
    assert "Exec(uv run pytest -q)" in perms["allow"]
    assert "Read(x)" in perms["allow"] and cfg != orig
    assert cfg.name.endswith("-resume.json")
    # the launch config is never rewritten
    assert json.loads(orig.read_text(encoding="utf-8"))["permissions"]["allow"] \
        == ["Read(x)"]


def test_refused_and_staging_needs_are_not_merged(state, monkeypatch):
    """A declared `git push` validate() refuses and a Copy() rule (staging-only)
    never reach the resume config — a bad declaration never widens a resume."""
    import json

    from devin_cli_mcp import recover
    from directive_queue_mcp import config as queue_config

    monkeypatch.setattr(queue_config, "WORKSPACE_ROOT", str(_directive(
        state, needs=["Exec(uv run pytest -q)", "Exec(git push origin x)",
                      "Copy(C:/f/x)"])))
    _validate_stub(monkeypatch)
    orig = state / "run.devin.json"
    orig.write_text('{"permissions": {"allow": [], "deny": []}}', encoding="utf-8")
    cfg = recover._resume_config(_record(state, devin_config=str(orig)))
    allow = json.loads(cfg.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert "Exec(uv run pytest -q)" in allow
    assert not [r for r in allow if "git push" in r or r.startswith("Copy(")]


def test_an_unreadable_directive_leaves_the_original_config(state, monkeypatch):
    from devin_cli_mcp import recover
    from directive_queue_mcp import config as queue_config

    monkeypatch.setattr(queue_config, "WORKSPACE_ROOT", str(state / "no-ws"))
    orig = state / "run.devin.json"
    orig.write_text('{"permissions": {"allow": [], "deny": []}}', encoding="utf-8")
    cfg = recover._resume_config(_record(state, devin_config=str(orig)))
    assert cfg == orig


def test_a_fresh_fallback_config_also_carries_the_declared_needs(state, monkeypatch):
    """No recorded config: write_devin_config composes fresh, and the re-vetted
    declared needs ride extra_allow exactly like a fresh dispatch's."""
    import json

    from devin_cli_mcp import recover
    from directive_queue_mcp import config as queue_config

    monkeypatch.setattr(queue_config, "WORKSPACE_ROOT",
                        str(_directive(state, needs=["Exec(uv run pytest -q)"])))
    monkeypatch.setattr(queue_config, "DEVIN_BASE_CONFIG", str(state / "no-base.json"))
    _validate_stub(monkeypatch)
    cfg = recover._resume_config(_record(state))
    allow = json.loads(cfg.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert "Exec(uv run pytest -q)" in allow
