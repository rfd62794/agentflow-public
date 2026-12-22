"""`agentflow eval sweep --providers`: the command's dry-run default, its
refusals, and the live-path guards. Fakes only - no provider call, no trial,
no machine probe."""

import argparse
from types import SimpleNamespace

from agentflow_loop.cli_commands import eval_sweep_cmd


def _args(tmp_path, **overrides):
    values = {
        "providers": ["gemini"],
        "suite": "role-pinned",
        "k": 3,
        "live": False,
        "tasks": str(tmp_path / "tasks"),
        "out": str(tmp_path / "out"),
        "timeout": 60.0,
        "workspace": str(tmp_path / "workspace"),
        "include_contract_gaps": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _task(tid, *, role="small-fix", k=5, repo=""):
    return {"id": tid, "role": role, "k": k, "repo": repo}


def _patch_plan_path(monkeypatch, *, tasks, settings, cells=None):
    """Put the command on a fake planning path; return what each seam saw."""
    from agentflow_loop import eval_run, eval_sweep

    calls = {"select": None, "load_usage": None, "plan": None,
             "print_plan": None, "run": []}
    planned = cells if cells is not None else [SimpleNamespace(status="planned")]

    monkeypatch.setattr(eval_run, "_settings", lambda: settings)

    def fake_select(tasks_dir, *, suite=None, include_contract_gaps=False, say=print):
        calls["select"] = {"tasks_dir": tasks_dir, "suite": suite,
                           "include_contract_gaps": include_contract_gaps}
        return tasks

    def fake_load_usage(settings_arg, providers):
        calls["load_usage"] = {"settings": settings_arg, "providers": list(providers)}
        return {"usage": tuple(providers)}

    def fake_plan_sweep(providers, selected, settings_arg, usage):
        calls["plan"] = {"providers": list(providers), "tasks": selected,
                         "settings": settings_arg, "usage": usage}
        return planned

    def fake_print_plan(plan_cells, *, dry_run, say):
        calls["print_plan"] = {"cells": plan_cells, "dry_run": dry_run}
        say("plan printed")

    def fake_run_sweep(*args, **kwargs):
        calls["run"].append((args, kwargs))
        return args[0]

    monkeypatch.setattr(eval_run, "select", fake_select)
    monkeypatch.setattr(eval_sweep, "load_usage", fake_load_usage)
    monkeypatch.setattr(eval_sweep, "plan_sweep", fake_plan_sweep)
    monkeypatch.setattr(eval_sweep, "print_plan", fake_print_plan)
    monkeypatch.setattr(eval_sweep, "run_sweep", fake_run_sweep)
    return calls


def test_add_arguments_parses_the_provider_sweep_flags():
    parser = argparse.ArgumentParser()
    eval_sweep_cmd.add_arguments(parser)

    args = parser.parse_args([
        "--providers", "gemini", "groq", "--suite", "regression", "--k", "7",
        "--live", "--tasks", "tasks-dir", "--out", "out-dir", "--timeout", "2.5",
    ])
    assert args.providers == ["gemini", "groq"]
    assert args.suite == "regression"
    assert args.k == 7
    assert args.live is True
    assert args.tasks == "tasks-dir"
    assert args.out == "out-dir"
    assert args.timeout == 2.5

    defaults = parser.parse_args(["--providers", "gemini"])
    assert defaults.suite == "role-pinned"
    assert defaults.k == 3
    assert defaults.live is False               # dry-run is the default
    assert defaults.tasks is None and defaults.out is None
    assert defaults.timeout == 60.0


def test_dry_run_retunes_only_role_cells_and_never_launches(tmp_path, monkeypatch):
    from agentflow_loop import config, eval_tasks

    settings = SimpleNamespace(state_dir=tmp_path / "state")
    control = _task("control-always-pass", role="control", k=5)
    control_id = _task("known-fail-inverted", role="small-fix", k=5)
    role_task = _task("fix-the-bug", k=5)
    tasks = [control, control_id, role_task]
    calls = _patch_plan_path(monkeypatch, tasks=tasks, settings=settings)
    repo_root = tmp_path / "repo-root"
    monkeypatch.setattr(config, "REPO_ROOT", repo_root)
    lines = []

    assert eval_sweep_cmd.main(_args(tmp_path, k=2, tasks=None), say=lines.append) == 0

    assert control["k"] == 5                    # controls keep the suite's k
    assert control_id["k"] == 5                 # even if the role field is wrong
    assert role_task["k"] == 2                  # --k retunes role cells only
    assert calls["select"] == {"tasks_dir": repo_root / eval_tasks.TASKS_DIR,
                               "suite": "role-pinned",
                               "include_contract_gaps": False}
    assert calls["plan"]["providers"] == ["gemini"]
    assert calls["print_plan"]["dry_run"] is True
    assert calls["run"] == []
    assert "plan printed" in lines
    assert any("dry-run spends nothing" in line for line in lines)


def test_empty_providers_refuse_before_task_selection(tmp_path, monkeypatch, capsys):
    settings = SimpleNamespace(state_dir=tmp_path / "state")
    calls = _patch_plan_path(monkeypatch, tasks=[_task("a")], settings=settings)

    assert eval_sweep_cmd.main(_args(tmp_path, providers=[])) == 1

    assert "eval sweep refused: --providers needs at least one name" in \
        capsys.readouterr().out
    assert calls["select"] is None
    assert calls["load_usage"] is None


def test_an_empty_task_selection_is_a_refusal(tmp_path, monkeypatch, capsys):
    settings = SimpleNamespace(state_dir=tmp_path / "state")
    calls = _patch_plan_path(monkeypatch, tasks=[], settings=settings)

    assert eval_sweep_cmd.main(_args(tmp_path, suite="empty-suite")) == 1

    assert "no tasks selected (suite 'empty-suite')" in capsys.readouterr().out
    assert calls["select"]["suite"] == "empty-suite"
    assert calls["load_usage"] is None


def test_live_sweep_stops_before_launching_in_gaming_mode(tmp_path, monkeypatch):
    from agentflow_loop import power

    settings = SimpleNamespace(state_dir=tmp_path / "state")
    calls = _patch_plan_path(monkeypatch, tasks=[_task("a")], settings=settings)
    monkeypatch.setattr(power, "current", lambda settings_arg: "gaming")
    lines = []

    assert eval_sweep_cmd.main(_args(tmp_path, live=True), say=lines.append) == 0

    assert calls["print_plan"]["dry_run"] is False
    assert calls["run"] == []
    assert "eval sweep skipped: gaming mode is on - evals wait" in lines


def test_live_sweep_refuses_a_protected_repo_before_launching(
        tmp_path, monkeypatch, capsys):
    import directive_queue_mcp.config as qconfig
    from agentflow_loop import power, scorecard

    settings = SimpleNamespace(state_dir=tmp_path / "state")
    tasks = [_task("a", repo="ProtectedRepo")]
    calls = _patch_plan_path(monkeypatch, tasks=tasks, settings=settings)
    monkeypatch.setattr(power, "current", lambda settings_arg: "normal")
    monkeypatch.setattr(scorecard, "workspace", lambda value: tmp_path / "workspace")
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset({"ProtectedRepo"}))

    assert eval_sweep_cmd.main(_args(tmp_path, live=True)) == 1

    assert "protected repo(s) ['ProtectedRepo']: never run" in capsys.readouterr().out
    assert calls["run"] == []


def test_live_sweep_builds_the_launcher_runs_and_summarizes(tmp_path, monkeypatch):
    from agentflow_loop import eval_sweep, power, scorecard

    settings = SimpleNamespace(state_dir=tmp_path / "state")
    planned = [SimpleNamespace(status="planned")]
    calls = _patch_plan_path(
        monkeypatch, tasks=[_task("a", repo="Repo")], settings=settings, cells=planned)
    workspace = tmp_path / "workspace"
    (workspace / "Repo").mkdir(parents=True)
    monkeypatch.setattr(scorecard, "workspace", lambda value: workspace)
    monkeypatch.setattr(power, "current", lambda settings_arg: "normal")

    launcher = object()
    launcher_call = {}

    def fake_launcher_factory(*, repos, out_dir, timeout_minutes, say):
        launcher_call.update(repos=repos, out_dir=out_dir,
                             timeout_minutes=timeout_minutes)
        return launcher

    finished = [SimpleNamespace(status="done"), SimpleNamespace(status="skipped")]
    run_call = {}

    def fake_run_sweep(cells, launcher_arg, now, *, settings=None, free_ram=None,
                       say=None):
        run_call.update(cells=cells, launcher=launcher_arg, settings=settings,
                        free_ram=free_ram)
        return finished

    monkeypatch.setattr(eval_sweep, "eval_run_launcher", fake_launcher_factory)
    monkeypatch.setattr(eval_sweep, "run_sweep", fake_run_sweep)
    lines = []
    args = _args(tmp_path, live=True, out=None, timeout=12.5)

    assert eval_sweep_cmd.main(args, say=lines.append) == 0

    assert launcher_call["repos"]["Repo"] == workspace / "Repo"
    assert "" in launcher_call["repos"]                     # repo-less tasks use AgentFlow
    assert launcher_call["out_dir"] == settings.state_dir / "evals"
    assert launcher_call["timeout_minutes"] == 12.5
    assert run_call["cells"] == planned
    assert run_call["launcher"] is launcher
    assert run_call["settings"] is settings
    assert callable(run_call["free_ram"])
    assert calls["print_plan"]["dry_run"] is False
    assert "sweep finished: 1 done, 1 skipped" in lines
    assert any("agentflow eval results" in line for line in lines)
