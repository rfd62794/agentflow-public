"""Registration for the `AgentFlow Core` scheduled task.

The one at-startup task of the deterministic core (P3, WP4): AtStartup with the
same 2-minute delay, S4U principal, restart-on-failure and 30-minute execution
cap as `AgentFlow Boot Overseer` - but its action is
`pythonw -m agentflow_loop.cli core up --detach`, the command that brings the
whole core up with no overseer required.

Same elevation rule as boot_overseer_task: an AtStartup trigger needs an
elevated shell, install() refuses loudly when it is not, and --logon-fallback
trades the trigger for an unelevated AtLogOn one. The task supersedes
`AgentFlow Boot Overseer` only when explicitly migrated:
--replace-boot-overseer unregisters the old task in the same pass; without it
both may stay registered (their work is idempotent and safe together).
Code only: nothing here runs until Robert runs
`uv run agentflow install-task core` elevated on each machine.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
from types import SimpleNamespace

from agentflow_loop.config import REPO_ROOT

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

TASK = "AgentFlow Core"
BOOT_OVERSEER_TASK = "AgentFlow Boot Overseer"
STARTUP = "startup"
LOGON = "logon"
#: Trigger delay, ISO-8601: start 2 minutes after boot/logon, not mid-boot.
DELAY = "PT2M"

ELEVATION_MESSAGE = (
    "AgentFlow Core needs an elevated PowerShell to register an at-startup "
    "task. Re-run \"uv run agentflow install-task core\" as Administrator, or "
    "pass --logon-fallback to register an at-logon trigger instead (starts "
    "only after someone logs on).")

_TRIGGERS = {
    STARTUP: "New-ScheduledTaskTrigger -AtStartup",
    LOGON: "New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME",
}

#: Fragments of the CIM/schtasks error when the task being removed is absent.
_NOT_FOUND = ("no msft_scheduledtask", "cannot find", "0x80070002",
              "not registered", "does not exist")


def register_command(settings, *, trigger: str = STARTUP) -> str:
    """The PowerShell that registers the core task - boot_overseer_task's shape,
    the action pointed at `core up --detach`. `trigger` is STARTUP or LOGON."""
    pythonw = REPO_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    root = str(REPO_ROOT).replace("'", "''")
    exe = str(pythonw).replace("'", "''")
    return (
        f"$a = New-ScheduledTaskAction -Execute '{exe}' -Argument "
        f"'-m agentflow_loop.cli core up --detach' -WorkingDirectory '{root}'; "
        f"$t = {_TRIGGERS[trigger]}; $t.Delay = '{DELAY}'; "
        f"$s = New-ScheduledTaskSettingsSet -RestartCount 3 "
        f"-RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew "
        f"-ExecutionTimeLimit (New-TimeSpan -Minutes 30) -StartWhenAvailable "
        f"-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; "
        f"$p = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U "
        f"-RunLevel Limited; "
        f"Register-ScheduledTask -TaskName '{TASK}' -Action $a -Trigger $t "
        f"-Settings $s -Principal $p -Force | Out-Null"
    )


def unregister_command(task: str = TASK) -> str:
    return f"Unregister-ScheduledTask -TaskName '{task}' -Confirm:$false"


def is_elevated() -> bool:
    """True when this shell may register an AtStartup task."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                                # noqa: BLE001
        return False


def real_seams() -> SimpleNamespace:
    """The real platform calls (elevation probe, the PowerShell run); tests
    replace the whole namespace."""
    return SimpleNamespace(
        elevated=is_elevated,
        run=lambda cmd: subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd], capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW),
    )


def _missing(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in _NOT_FOUND)


def install(settings, *, dry_run: bool = False, uninstall: bool = False,
            logon_fallback: bool = False, replace_boot_overseer: bool = False,
            seams=None) -> int:
    """`agentflow install-task core`: register (or remove) the at-startup task.

    --replace-boot-overseer additionally removes `AgentFlow Boot Overseer` once
    the core task is registered - the explicit migration; without it both tasks
    may coexist (core up is idempotent with the boot launcher). A missing
    boot-overseer task on migration is reported, not failed."""
    seams = seams or real_seams()
    trigger = LOGON if logon_fallback else STARTUP
    if dry_run:
        print(f"task: {TASK}")
        print(unregister_command() if uninstall else register_command(settings, trigger=trigger))
        if replace_boot_overseer:
            print(unregister_command(BOOT_OVERSEER_TASK))
        return 0
    if uninstall:
        r = seams.run(unregister_command())
        if r.returncode == 0:
            print(f"unregistered '{TASK}'")
            return 0
        err = f"{r.stdout or ''}{r.stderr or ''}".strip()
        if _missing(err):
            print("not registered")
            return 0
        print(err or f"unregister failed (exit {r.returncode})")
        return 1
    if not logon_fallback and not seams.elevated():
        print(ELEVATION_MESSAGE)
        return 1
    r = seams.run(register_command(settings, trigger=trigger))
    if r.returncode != 0:
        print(f"{r.stderr or ''}{r.stdout or ''}".strip()
              or f"register failed (exit {r.returncode})")
        return 1
    print(f"registered '{TASK}'" + (
        " - at-logon trigger: fires only after someone logs on" if logon_fallback else ""))
    if replace_boot_overseer:
        r = seams.run(unregister_command(BOOT_OVERSEER_TASK))
        if r.returncode == 0:
            print(f"superseded '{BOOT_OVERSEER_TASK}' (unregistered)")
        else:
            err = f"{r.stdout or ''}{r.stderr or ''}".strip()
            print("no boot-overseer task to supersede" if _missing(err)
                  else f"boot-overseer unregister failed: {err or r.returncode}")
    return 0


def doctor_checks(settings, task_lister=None) -> list[tuple[bool, str]]:
    """Doctor rows for the core task, same shape as
    boot_overseer_task.doctor_checks: absent is informational and names the
    remedy; present-and-disabled is a fail; unreadable schtasks skips."""
    from agentflow_loop import doctor
    tasks = doctor.list_scheduled_tasks(task_lister)
    if not tasks:
        return [(True, "core task: schtasks unreadable - skipped")]
    status = tasks.get(TASK)
    if status is None:
        return [(True, f'scheduled task "{TASK}": not registered - '
                       'run "agentflow install-task core" (needs an elevated '
                       'shell, or add --logon-fallback)')]
    if status.lower() == "disabled":
        return [(False, f'scheduled task "{TASK}": disabled')]
    return [(True, f'scheduled task "{TASK}": {status.lower()}')]
