"""Registration for the `AgentFlow Boot Overseer` scheduled task.

The task is what brings the install back at BOOT, before any logon: AtStartup
with a 2-minute delay (let DHCP/tailscale settle), S4U principal so it runs
with no stored password and no interactive session, restart-on-failure, and a
30-minute execution cap (the launcher's own readiness wait is 5). Its action
is `pythonw -m agentflow_loop.cli boot-overseer` -> boot_overseer.run, the
same pythonw shape install_task.shell_command uses.

An AtStartup trigger needs an elevated shell to register. install() refuses
loudly when it is not (never a silent no-op); --logon-fallback trades the
trigger for an unelevated AtLogOn one that only fires after someone logs on.
Code only: nothing here runs until Robert runs `uv run agentflow install-task
boot-overseer` elevated on each machine.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
from types import SimpleNamespace

from agentflow_loop.config import REPO_ROOT

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

TASK = "AgentFlow Boot Overseer"
STARTUP = "startup"
LOGON = "logon"
#: Trigger delay, ISO-8601: start 2 minutes after boot/logon, not mid-boot.
DELAY = "PT2M"

ELEVATION_MESSAGE = (
    "AgentFlow Boot Overseer needs an elevated PowerShell to register an "
    "at-startup task. Re-run \"uv run agentflow install-task boot-overseer\" "
    "as Administrator, or pass --logon-fallback to register an at-logon "
    "trigger instead (starts only after someone logs on).")

_TRIGGERS = {
    STARTUP: "New-ScheduledTaskTrigger -AtStartup",
    LOGON: "New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME",
}

#: Fragments of the CIM/schtasks error when the task being removed is absent -
#: "No MSFT_ScheduledTask objects found ..." on PowerShell, 0x80070002 on
#: schtasks. A missing task is a successful uninstall, not a failure.
_NOT_FOUND = ("no msft_scheduledtask", "cannot find", "0x80070002",
              "not registered", "does not exist")


def register_command(settings, *, trigger: str = STARTUP) -> str:
    """The PowerShell that registers the boot task, as one string like
    install_task's builders. `trigger` is STARTUP or LOGON; the 2-minute delay
    is set on the trigger object either way."""
    pythonw = REPO_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    # Single quotes inside a PowerShell single-quoted string are doubled.
    root = str(REPO_ROOT).replace("'", "''")
    exe = str(pythonw).replace("'", "''")
    # Register-ScheduledTask has no -LogonType parameter: S4U/Limited live on
    # a principal object, passed with -Principal (the logon fallback too).
    return (
        f"$a = New-ScheduledTaskAction -Execute '{exe}' -Argument "
        f"'-m agentflow_loop.cli boot-overseer' -WorkingDirectory '{root}'; "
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


def unregister_command() -> str:
    return f"Unregister-ScheduledTask -TaskName '{TASK}' -Confirm:$false"


def is_elevated() -> bool:
    """True when this shell may register an AtStartup task. False on any error
    and off Windows - the caller refuses loudly rather than try and fail
    silently."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                                # noqa: BLE001
        return False


def real_seams() -> SimpleNamespace:
    """The real platform calls (elevation probe, the PowerShell run); tests
    replace the whole namespace - no real schtasks or shell."""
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
            logon_fallback: bool = False, seams=None) -> int:
    """`agentflow install-task boot-overseer`: register (or remove) the task.

    --dry-run prints the task name and command and touches nothing;
    --uninstall treats an absent task as success; an at-startup registration
    from a non-elevated shell refuses with the elevation instructions instead
    of registering nothing and calling it done."""
    seams = seams or real_seams()
    trigger = LOGON if logon_fallback else STARTUP
    if dry_run:
        print(f"task: {TASK}")
        print(unregister_command() if uninstall else register_command(settings, trigger=trigger))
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
    return 0


def doctor_checks(settings, task_lister=None) -> list[tuple[bool, str]]:
    """Doctor rows for the boot task, same shape as doctor._task_checks':
    absent is informational and names the remedy (severity resolves to warn
    through doctor's `scheduled task "` rule - a missing helper never fails a
    healthy install); present-and-disabled is a fail; unreadable schtasks
    skips."""
    from agentflow_loop import doctor
    tasks = doctor.list_scheduled_tasks(task_lister)
    if not tasks:
        return [(True, "boot overseer task: schtasks unreadable - skipped")]
    status = tasks.get(TASK)
    if status is None:
        return [(True, f'scheduled task "{TASK}": not registered - '
                       'run "agentflow install-task boot-overseer" (needs an '
                       'elevated shell, or add --logon-fallback)')]
    if status.lower() == "disabled":
        return [(False, f'scheduled task "{TASK}": disabled')]
    return [(True, f'scheduled task "{TASK}": {status.lower()}')]
