"""The disk admission guard at the queue's byte-spenders
(Disk_Admission_Guard_Directive): provision_worktree refuses with
RunnerError before any setup command runs when the volume is critical,
and a broken guard or loop config fails open - never a refusal that
names no cause. Fake settings and a fake volume read throughout; never
a real venv, worktree or WMI call.
"""

from types import SimpleNamespace

import pytest

from directive_queue_mcp import runner


def _settings(tmp_path, **disk):
    cfg = {"guard": True, "ok_gb": 20, "aggressive_gb": 15, "critical_gb": 10}
    cfg.update(disk)
    return SimpleNamespace(state_dir=tmp_path / "sd", name="test-install",
                           approvers=(), power={}, janitor={"disk": cfg})


def _guard(monkeypatch, tmp_path, free, **disk):
    """Point the guard's lazy imports at a fake install reading `free` GB."""
    from agentflow_loop import config as loop_config, disk_guard
    monkeypatch.setattr(loop_config, "load",
                        lambda *a, **k: _settings(tmp_path, **disk))
    monkeypatch.setattr(disk_guard, "_read_volumes", lambda _v: free)


def _no_recipe(monkeypatch):
    """No install recipe for the fixture repo - the uv.lock default plan."""
    from agentflow_loop import verify as loop_verify
    monkeypatch.setattr(loop_verify, "recipe_for",
                        lambda repo_root, git=None: None)


def _workdir(tmp_path):
    workdir = tmp_path / "wt"
    workdir.mkdir()
    (workdir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    return workdir


def test_provision_refuses_at_critical_and_runs_no_setup(tmp_path, monkeypatch):
    _guard(monkeypatch, tmp_path, 3.1)
    _no_recipe(monkeypatch)
    workdir = _workdir(tmp_path)
    calls = []
    with pytest.raises(runner.RunnerError, match="3.1 GB free"):
        runner.provision_worktree(tmp_path, workdir,
                                  run=lambda *a: calls.append(a) or (0, ""))
    assert calls == []


def test_provision_admits_and_runs_setup_when_the_guard_is_off(tmp_path, monkeypatch):
    _guard(monkeypatch, tmp_path, 1.0, guard=False)
    _no_recipe(monkeypatch)
    workdir = _workdir(tmp_path)
    calls = []
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda *a: calls.append(a) or (0, ""))
    assert calls and calls[0][0] == "uv sync --frozen"
    assert ran == ["uv sync --frozen"]


def test_provision_admits_at_aggressive_with_the_low_disk_note(tmp_path, monkeypatch):
    _guard(monkeypatch, tmp_path, 12.0)
    _no_recipe(monkeypatch)
    workdir = _workdir(tmp_path)
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda *a: (0, ""))
    assert ran == ["uv sync --frozen"]


def test_a_broken_guard_or_config_fails_open(tmp_path, monkeypatch):
    """An unloadable loop config (or agentflow_loop absent) is never a
    RunnerError - the guard refusing to read itself is not a refusal."""
    from agentflow_loop import config as loop_config
    def broken(*a, **k):
        raise RuntimeError("config gone")
    monkeypatch.setattr(loop_config, "load", broken)
    _no_recipe(monkeypatch)
    workdir = _workdir(tmp_path)
    calls = []
    ran = runner.provision_worktree(tmp_path, workdir,
                                    run=lambda *a: calls.append(a) or (0, ""))
    assert ran == ["uv sync --frozen"] and calls
