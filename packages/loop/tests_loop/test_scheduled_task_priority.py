"""Scheduled_Task_Priority: AgentFlow* tasks register at Normal (Priority 4)
via -Priority 4 in every settings-set call; dispatched runs opt into
BELOW_NORMAL_PRIORITY_CLASS themselves so they never inherit it; doctor warns
on a task still at the default 7. All probes faked - no real schtasks.
"""
import os
import subprocess
from types import SimpleNamespace

from agentflow_loop import doctor, install_task

ST = SimpleNamespace(tick_minutes=30, name="cleanroom")


def test_settings_set_commands_carry_priority_4():
    assert "-Priority 4" in install_task.command(ST)
    assert "-Priority 4" in install_task.pulse_command(ST)
    for which in install_task.SERVERS:
        assert "-Priority 4" in install_task.server_command(which), which
    assert "-Priority 4" in install_task.overseer_terminal_command(ST)


def _tasks(*rows):
    return "TaskName,Status\n" + "\n".join(f"\\{n},{s}" for n, s in rows)


def test_priority_rows_warn_only_below_normal():
    st = SimpleNamespace(chat={})
    rows = doctor._task_checks(
        st, task_lister=lambda: _tasks(("AgentFlow Pulse", "Ready"),
                                       ("AgentFlow Collective", "Running")),
        priority_lister=lambda: "AgentFlow Pulse|7\nAgentFlow Collective|4")
    low = [m for ok, m in rows if not ok and "priority" in m]
    assert low and "AgentFlow Pulse" in low[0] and "install-task" in low[0]
    assert not any(not ok and "AgentFlow Collective" in m and "priority" in m
                   for ok, m in rows)


def test_priority_rows_quiet_when_all_normal():
    st = SimpleNamespace(chat={})
    rows = doctor._task_checks(
        st, task_lister=lambda: _tasks(("AgentFlow Pulse", "Ready"),
                                       ("AgentFlow Collective", "Running")),
        priority_lister=lambda: "AgentFlow Pulse|4\nAgentFlow Collective|4")
    assert not any("priority" in m for ok, m in rows)


def test_priority_probe_skips_when_unreadable():
    assert doctor.scheduled_task_priorities(lambda: "") == {}
    assert doctor.scheduled_task_priorities(lambda: "garbage\nlines") == {}


def test_launch_create_flags_below_normal_on_windows():
    from devin_cli_mcp import launch
    if os.name != "nt":
        assert launch._CREATE_FLAGS == 0
        return
    assert launch._CREATE_FLAGS & subprocess.BELOW_NORMAL_PRIORITY_CLASS
    assert launch._CREATE_FLAGS & subprocess.CREATE_NEW_CONSOLE
