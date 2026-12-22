"""Scheduled-task registration through the tracked hidden-desktop launcher."""

from types import SimpleNamespace

from agentflow_loop import install_task
from agentflow_loop.config import REPO_ROOT

SETTINGS = SimpleNamespace(tick_minutes=5)
LAUNCHER = REPO_ROOT / "scripts" / "run_hidden.pyw"
VENV_PYTHON = REPO_ROOT / ".venv" / "Scripts" / "python.exe"


def test_the_tracked_launcher_carries_the_hidden_desktop_contract():
    text = LAUNCHER.read_text(encoding="utf-8")
    assert 'DESKTOP = "agentflow-dispatch"' in text
    assert "SetThreadDesktop" in text
    assert "CREATE_NO_WINDOW" in text


def _assert_hidden_launcher_action(cmd: str):
    assert str(LAUNCHER) in cmd
    assert str(VENV_PYTHON) in cmd
    assert str(REPO_ROOT / "scripts" / "af_direct.py") in cmd
    assert "-WorkingDirectory" in cmd


def test_tick_and_pulse_register_through_the_tracked_launcher():
    _assert_hidden_launcher_action(install_task.command(SETTINGS))
    _assert_hidden_launcher_action(install_task.pulse_command(SETTINGS))


def test_collective_and_the_other_server_tasks_register_through_the_tracked_launcher():
    for which in install_task.SERVERS:
        _assert_hidden_launcher_action(install_task.server_command(which))


def test_the_shim_fallback_keeps_the_old_unwrapped_action():
    cmd = install_task.server_command("collective", shim=True)
    assert str(LAUNCHER) not in cmd
    assert "-m agentflow_loop.cli collective-serve" in cmd
