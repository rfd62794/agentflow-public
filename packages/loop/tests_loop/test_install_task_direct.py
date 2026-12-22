"""Task actions launch the base interpreter directly; --shim keeps the venv launcher."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import install_task
from agentflow_loop.config import REPO_ROOT

SETTINGS = SimpleNamespace(tick_minutes=5)
SHIM = str(REPO_ROOT / ".venv" / "Scripts" / "pythonw.exe")


def test_default_action_is_the_base_interpreter_not_the_shim(monkeypatch, tmp_path):
    base = tmp_path / "python.exe"
    (tmp_path / "pythonw.exe").write_text("")
    monkeypatch.setattr(sys, "_base_executable", str(base), raising=False)
    exe, arg = install_task.action("mailbox serve")
    assert exe == str(tmp_path / "pythonw.exe")
    assert arg == f'"{REPO_ROOT / "scripts" / "af_direct.py"}" mailbox serve'
    for cmd in (install_task.server_command("mailbox"), install_task.shell_command(SETTINGS),
                install_task.pulse_command(SETTINGS), install_task.command(SETTINGS)):
        assert SHIM not in cmd
        assert str(tmp_path / "pythonw.exe") in cmd
        assert "af_direct.py" in cmd
        assert "-m agentflow_loop.cli" not in cmd


def test_falls_back_to_python_exe_without_pythonw(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "_base_executable", str(tmp_path / "python3"), raising=False)
    assert install_task.base_pythonw() == tmp_path / "python3"


def test_shim_flag_keeps_the_old_action():
    exe, arg = install_task.action("collective-serve", shim=True)
    assert (exe, arg) == (SHIM, "-m agentflow_loop.cli collective-serve")
    for cmd in (install_task.server_command("collective", shim=True),
                install_task.shell_command(SETTINGS, shim=True),
                install_task.command(SETTINGS, shim=True),
                install_task.overseer_gate_command(SETTINGS, shim=True)):
        assert SHIM in cmd and "-m agentflow_loop.cli" in cmd and "af_direct" not in cmd


def test_install_task_verb_has_shim_flag():
    from agentflow_loop import cli_registry
    import argparse
    sub = argparse.ArgumentParser().add_subparsers(dest="cmd")
    cli_registry.load("install-task").add_parser(sub)
    assert sub.choices["install-task"].parse_args(["mailbox", "--shim"]).shim is True
    assert sub.choices["install-task"].parse_args(["mailbox"]).shim is False


def test_devin_overseer_task_runs_the_restart_wrapper(tmp_path):
    """WP2: `AgentFlow Devin Overseer` runs devin_overseer_pane.ps1 (the
    capped/jittered restart loop) interactively at logon - the old raw
    `cmd /k devin` action left a dead prompt after devin exited."""
    settings = SimpleNamespace(name="tower-b")
    cmd = install_task.devin_overseer_command(settings)
    assert "AgentFlow Devin Overseer" in cmd
    assert "devin_overseer_pane.ps1" in cmd
    assert "powershell.exe" in cmd and "-ExecutionPolicy Bypass" in cmd
    assert "New-ScheduledTaskTrigger -AtLogOn" in cmd
    assert "-MultipleInstances IgnoreNew" in cmd
    assert "-Priority 4" in cmd
    assert "cmd /k" not in cmd and "cmd.exe" not in cmd


def test_devin_overseer_pane_wrapper_contract():
    """The wrapper the task runs: `devin -c` first with a fresh-session
    fallback, ~6 launches/hour cap, jittered waits, and it never exits to a
    dead prompt - the loop only acts when the devin process exits."""
    script = REPO_ROOT / "scripts" / "devin_overseer_pane.ps1"
    text = script.read_text(encoding="utf-8")
    assert "devin --permission-mode smart -c" in text
    assert "& devin --permission-mode smart" in text   # the fresh-session fallback
    assert "MaxRestartsPerHour = 6" in text
    assert "Get-Random" in text                        # jitter
    assert "while ($true)" in text                     # relaunch loop, no dead prompt
    assert "dangerous" not in text


def test_machine_sample_task_uses_the_direct_action_not_a_shim():
    """WP5: `AgentFlow Machine Sample` launches the resident sampler through
    af_direct.py under the base interpreter - a `uv run` child would lock
    .venv exes against uv sync."""
    cmd = install_task.server_command("machine-sample")
    assert "AgentFlow Machine Sample" in cmd
    assert "machine-sample --serve" in cmd
    assert "af_direct.py" in cmd
    assert SHIM not in cmd


def test_af_direct_runs_a_verb_outside_the_venv_with_children_inheriting_paths(tmp_path):
    """The launcher, run by the bare base interpreter, finds the venv's packages and exports
    them for child processes."""
    base = getattr(sys, "_base_executable", sys.executable)
    script = REPO_ROOT / "scripts" / "af_direct.py"
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")}
    probe = ("import os,sys; sys.argv=['af_direct.py']; "
             "import runpy; m=runpy.run_path(%r, run_name='probe'); m['prepare'](); "
             "import agentflow_loop; print('PP', bool(os.environ.get('PYTHONPATH')))" % str(script))
    out = subprocess.run([base, "-c", probe], capture_output=True,
                         text=True, env=env, cwd=tmp_path)
    assert "PP True" in out.stdout, out.stdout + out.stderr
