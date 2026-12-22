import subprocess

import pytest


@pytest.fixture
def state(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setenv("DH_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("DH_SESSIONS_DB", str(tmp_path / "none.db"))
    from devin_cli_mcp import config, reap, runs

    importlib.reload(config)
    importlib.reload(runs)
    importlib.reload(reap)
    return tmp_path


def _record(tmp_dir, **over):
    from devin_cli_mcp import runs

    fields = dict(
        session_id="s", repo="R", directive="d.md", worktree=str(tmp_dir),
        branch="b", model="m", pid=1, started="2026-09-19T18:00:00",
        state="verified", last_activity="2026-09-19T18:59:00",
    )
    fields.update(over)
    return runs.RunRecord(**fields)


def test_a_worktree_with_uncommitted_work_is_skipped(state, monkeypatch):
    from devin_cli_mcp import reap

    wt = state / "wt"
    wt.mkdir()
    subprocess.run(["git", "init"], cwd=str(wt), check=True, capture_output=True)
    (wt / "unsaved.txt").write_text("precious", encoding="utf-8")
    monkeypatch.setattr(reap, "_candidate_worktrees", lambda: [wt])
    monkeypatch.setattr(reap.registry, "sessions_for", lambda p: [])
    plan = reap.plan()
    assert str(wt) not in plan.worktrees
    assert any("uncommitted" in s for s in plan.skipped)


def test_a_live_session_is_never_reaped(state, monkeypatch):
    from devin_cli_mcp import reap, runs

    runs.save(_record(state, session_id="live", state="running"))
    monkeypatch.setattr(reap, "_candidate_worktrees", lambda: [])
    monkeypatch.setattr(reap.process, "pid_alive", lambda pid, *a: True)
    assert "live" not in reap.plan().sessions


def test_scratch_of_a_terminal_run_is_reaped(state, monkeypatch):
    """Cleanup is the harness's job, not the agent's: a finished run's
    .devin-scratch is removed by reap."""
    from devin_cli_mcp import reap, runs

    scratch = state / ".devin-scratch"
    scratch.mkdir()
    (scratch / "helper.py").write_text("x = 1", encoding="utf-8")
    runs.save(_record(state, state="verified"))
    monkeypatch.setattr(reap, "_candidate_worktrees", lambda: [])
    monkeypatch.setattr(reap.process, "pid_alive", lambda pid, *a: False)
    # never let a test run `devin rm` against the real CLI
    monkeypatch.setattr(
        reap.launch, "run_blocking",
        lambda argv, cwd, timeout: reap.launch.Result(0, "", False),
    )
    plan = reap.plan()
    assert str(scratch) in plan.scratch
    reap.apply(plan)
    assert not scratch.exists()


def test_scratch_of_a_running_run_is_never_reaped(state, monkeypatch):
    from devin_cli_mcp import reap, runs

    scratch = state / ".devin-scratch"
    scratch.mkdir()
    (scratch / "helper.py").write_text("x = 1", encoding="utf-8")
    runs.save(_record(state, session_id="live", state="running"))
    monkeypatch.setattr(reap, "_candidate_worktrees", lambda: [])
    monkeypatch.setattr(reap.process, "pid_alive", lambda pid, *a: True)
    plan = reap.plan()
    assert str(scratch) not in plan.scratch
    reap.apply(plan)
    assert scratch.exists()


def test_apply_reports_what_it_did(state, monkeypatch):
    from devin_cli_mcp import reap

    monkeypatch.setattr(reap, "_candidate_worktrees", lambda: [])
    monkeypatch.setattr(reap.process, "pid_alive", lambda pid, *a: False)
    actions = reap.apply(reap.Plan(sessions=[], worktrees=[], skipped=[]))
    assert actions == []


def test_apply_removes_a_planned_orphan_worktree(state, monkeypatch):
    """plan() vets orphans; apply() must actually remove them, through git so
    the owning repo's worktree metadata goes with the directory."""
    from devin_cli_mcp import reap

    repo = state / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    (repo / "f.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=str(repo), check=True, capture_output=True,
    )
    wt = state / "orphan"
    subprocess.run(["git", "worktree", "add", str(wt), "-b", "orphan-branch"],
                   cwd=str(repo), check=True, capture_output=True)

    monkeypatch.setattr(reap, "_candidate_worktrees", lambda: [wt])
    monkeypatch.setattr(reap.registry, "sessions_for", lambda p: [])
    plan = reap.plan()
    assert str(wt) in plan.worktrees

    actions = reap.apply(plan)
    assert not wt.exists()
    assert any("removed worktree" in a for a in actions)
    listed = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=str(repo),
                            check=True, capture_output=True, text=True).stdout
    assert str(wt) not in listed


def test_apply_leaves_a_directory_that_is_not_a_linked_worktree(state):
    """apply() re-judges nothing: a dir git does not see as a linked worktree
    is reported and left, never force-removed."""
    from devin_cli_mcp import reap

    plain = state / "plain-clone"
    plain.mkdir()
    subprocess.run(["git", "init"], cwd=str(plain), check=True, capture_output=True)
    actions = reap.apply(reap.Plan(worktrees=[str(plain)]))
    assert plain.exists()
    assert any("not a linked worktree" in a for a in actions)
