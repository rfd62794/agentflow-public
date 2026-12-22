import pytest

# The exact command that killed Stale_Run_Ghost_Reaper_Directive on 2026-10-03:
# a `;` chain with a `2>$null` redirect.
DEATH_COMMAND = (
    "ls .flake8 setup.cfg tox.ini .pre-commit-config.yaml 2>$null; "
    "Get-ChildItem packages\\loop\\pyproject.toml, packages\\queue\\pyproject.toml"
)


@pytest.fixture
def state(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setenv("DH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DH_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("DH_PROMPTS_DIR", str(tmp_path / "prompts"))
    monkeypatch.setenv("DH_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("DH_EXPORTS_DIR", str(tmp_path / "exports"))
    monkeypatch.setenv("DH_SESSIONS_DB", str(tmp_path / "none.db"))
    from devin_cli_mcp import config, recover, runs, watch

    importlib.reload(config)
    importlib.reload(runs)
    importlib.reload(recover)
    importlib.reload(watch)
    return tmp_path


def _record(tmp_path, **over):
    from devin_cli_mcp import runs

    fields = dict(
        session_id="s", repo="R", directive="d.md", worktree=str(tmp_path),
        branch="b", model="m", pid=1, started="2026-09-19T18:00:00",
        state="refused", last_activity="2026-09-19T18:05:00", turns=5,
        resumes=0, refused_command="cat a && find b",
    )
    fields.update(over)
    return runs.RunRecord(**fields)


def test_is_sandbox_rejection_needs_the_state_and_the_command():
    from devin_cli_mcp import rejection_resume

    assert rejection_resume.is_sandbox_rejection("refused", "cat a && find b")
    assert not rejection_resume.is_sandbox_rejection("refused", None)
    assert not rejection_resume.is_sandbox_rejection("refused", "")
    assert not rejection_resume.is_sandbox_rejection("stalled", "cat a && find b")


def test_allowed_alternative_for_the_2026_10_03_death_command():
    from devin_cli_mcp import rejection_resume

    assert (rejection_resume.allowed_alternative(DEATH_COMMAND)
            == "run each part as its own separate tool call")


def test_allowed_alternative_picks_the_first_matching_rule():
    from devin_cli_mcp import rejection_resume

    alt = rejection_resume.allowed_alternative
    assert alt("ls x 2>$null") == "drop the redirect and read the command's output directly"
    assert alt("Get-ChildItem .") == "use the Glob tool to list and the Read tool to read"
    assert alt("cat a.py") == "use the Glob tool to list and the Read tool to read"
    assert alt("Select-String foo *.py") == "use the Grep tool"
    assert alt("findstr foo a.py") == "use the Grep tool"
    assert alt("Get-Process -Id 1") == "do not probe processes; skip this check"
    assert alt("tasklist") == "do not probe processes; skip this check"
    assert alt("python -c 'x=1'") == (
        "use `uv run pytest` for tests and do not install or run one-liners")
    assert alt("pip install foo") == (
        "use `uv run pytest` for tests and do not install or run one-liners")
    assert "Blocked" in alt("some-unlisted-tool")


def test_rejection_text_is_two_sentences():
    from devin_cli_mcp import rejection_resume

    text = rejection_resume.rejection_text("git push --force")
    assert text.startswith("The sandbox refused this call: git push --force")
    assert "Allowed alternative:" in text


def test_rejection_resumes_round_trips_and_defaults_to_zero(state):
    """Old records predate the field; from_dict must fill the default."""
    from devin_cli_mcp import runs

    record = _record(state, rejection_resumes=2)
    runs.save(record)
    assert runs.load("s").rejection_resumes == 2
    old = record.to_dict()
    old.pop("rejection_resumes")
    assert runs.RunRecord.from_dict(old).rejection_resumes == 0


def test_rejection_resume_does_not_consume_resume_cap(state, monkeypatch):
    from devin_cli_mcp import recover, runs

    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 4242)
    outcome = recover.attempt(_record(state))
    assert outcome.resumed is True
    saved = runs.load("s")
    assert saved.resumes == 0
    assert saved.rejection_resumes == 1
    assert "rejection 1/3" in saved.note
    assert "resume cap untouched" in saved.note


def test_a_rejection_resumes_even_at_the_shared_cap(state, monkeypatch):
    """The point of the separate counter: a refused run at resumes=2 used to die."""
    from devin_cli_mcp import config, recover, runs

    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 1)
    outcome = recover.attempt(_record(state, resumes=config.MAX_RESUMES))
    assert outcome.resumed is True
    saved = runs.load("s")
    assert saved.resumes == config.MAX_RESUMES
    assert saved.rejection_resumes == 1


def test_resume_prompt_quotes_command_and_alternative(state, monkeypatch):
    from devin_cli_mcp import recover

    prompts = []
    monkeypatch.setattr(recover.launch, "launch_detached", lambda argv, cwd, log: 4243)
    real_write = recover.prompt.write
    monkeypatch.setattr(recover.prompt, "write",
                        lambda text, name: prompts.append(text) or real_write(text, name))
    recover.attempt(_record(state, refused_command="Get-ChildItem ."))
    assert "The sandbox refused this call: Get-ChildItem ." in prompts[-1]
    assert "Allowed alternative:" in prompts[-1]
    assert "Glob" in prompts[-1]


def test_rejection_cap_is_separate_and_hard(state, monkeypatch):
    """The 4th rejection gives up on its own counter; stalled still caps at
    MAX_RESUMES."""
    from devin_cli_mcp import config, recover, rejection_resume

    calls = []
    monkeypatch.setattr(recover.launch, "launch_detached",
                        lambda argv, cwd, log: calls.append(argv) or 1)
    killed = []
    monkeypatch.setattr(recover.process, "kill_tree", lambda pid: killed.append(pid))
    outcome = recover.attempt(
        _record(state, rejection_resumes=rejection_resume.MAX_REJECTION_RESUMES,
                pid=4321))
    assert outcome.resumed is False
    assert "rejection resume cap reached (3/3)" in outcome.reason
    assert calls == []
    assert killed == [4321]
    outcome = recover.attempt(
        _record(state, state="stalled", resumes=config.MAX_RESUMES,
                refused_command=None))
    assert outcome.resumed is False
    assert "resume cap reached (2/2)" in outcome.reason


def test_exhausted_matches_the_cap_attempt_would_hit(state):
    from devin_cli_mcp import config, recover, rejection_resume

    cap = rejection_resume.MAX_REJECTION_RESUMES
    assert recover.exhausted(_record(state, rejection_resumes=cap))
    assert not recover.exhausted(_record(state, rejection_resumes=cap - 1))
    assert recover.exhausted(
        _record(state, state="stalled", resumes=config.MAX_RESUMES,
                refused_command=None))
    assert not recover.exhausted(
        _record(state, state="stalled", resumes=0, refused_command=None))
    # A refused record at the shared cap is NOT exhausted - its own counter rules.
    assert not recover.exhausted(_record(state, resumes=config.MAX_RESUMES))


def test_exhausted_ends_watch_loop(state, monkeypatch):
    """A capped rejection run must exit the supervise loop, not poll forever."""
    from devin_cli_mcp import rejection_resume, runs, watch

    record = _record(state, rejection_resumes=rejection_resume.MAX_REJECTION_RESUMES)
    runs.save(record)
    ticks = []
    monkeypatch.setattr(watch, "tick",
                        lambda rec, status, now, dp=None: ticks.append(rec) or rec)
    out = watch.supervise("s", state / "missing-directive.md",
                          poll_seconds=0, max_ticks=5)
    assert out.state == "refused"
    assert len(ticks) == 1
