"""Register AgentFlow's scheduled tasks: hidden, as the current user.

`tick` repeats every tick_minutes; `pulse` every minute - each run picks up whichever
check levels are due (see agentflow_loop.levels). `chat`, `web`, `collective`, `mailbox`
and `memory` are long-running servers: they start at logon and are re-tried every
5 minutes, which does nothing while one is already running (IgnoreNew) and brings it
back if it died.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from agentflow_loop.config import REPO_ROOT

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

TASK = "AgentFlow Tick"
SERVERS = {"chat": ("AgentFlow Chat", "chat serve"), "web": ("AgentFlow Web", "web"),
           "collective": ("AgentFlow Collective", "collective-serve"),
           "mailbox": ("AgentFlow Mailbox", "mailbox serve"),
           "mailbox-bridge": ("AgentFlow Mailbox Bridge", "mailbox bridge --every 60"),
           "mailbox-replicate": ("AgentFlow Mailbox Replicate",
                                 "mailbox replicate --every 60"),
           "memory": ("AgentFlow Memory", "memory serve"),
           "chrome-watchdog": ("AgentFlow Chrome Watchdog", "chrome-watchdog"),
           "console-hider": ("AgentFlow Console Hider", "console-hider"),
           # The resident machine sampler (WP5): as a task it launches through
           # af_direct.py on the base interpreter - no .venv launcher shim held
           # open for `uv sync` to trip on, and the 5-minute re-try brings a
           # dead sampler back. Its serve loop exits immediately when
           # [profile] enabled is unset, so registering is harmless anywhere.
           "machine-sample": ("AgentFlow Machine Sample", "machine-sample --serve")}
# Periodic (not server) tasks: which -> (task name, cli args, interval minutes or None
# for the install's own tick_minutes). The pulse interval is fixed at 1 minute, the
# overseer gate's at 5.
PERIODIC = {"tick": (TASK, "tick", None), "pulse": ("AgentFlow Pulse", "pulse", 1),
            "overseer-gate": ("AgentFlow Overseer Gate", "overseer-gate", 5),
            # The independent watchdog (Independent_Watchdog_Directive): one
            # applying pass every 3 min, outside the pulse/tick tree by design.
            "watchdog": ("AgentFlow Watchdog", "watchdog --apply", 3)}


def base_pythonw() -> Path:
    """The base interpreter's windowless python (pythonw.exe beside the real python.exe),
    not the venv launcher shim. sys._base_executable is the interpreter the venv was made
    from; outside a venv it is sys.executable."""
    base = Path(getattr(sys, "_base_executable", None) or sys.executable)
    candidate = base.with_name("pythonw.exe")
    return candidate if candidate.is_file() else base


def action(args: str, *, shim: bool = False) -> tuple[str, str]:
    """(executable, argument) of the unwrapped invocation running `agentflow <args>`.

    Default: the base interpreter runs scripts/af_direct.py, which puts the venv's
    site-packages on the path - one process per service. `shim=True` is the old
    fallback: the venv pythonw.exe launcher (a 5 MB shim that spawns the real one).
    `_action_ps` wraps non-shim registrations in hidden_action instead."""
    if shim:
        return (str(REPO_ROOT / ".venv" / "Scripts" / "pythonw.exe"),
                f"-m agentflow_loop.cli {args}")
    return str(base_pythonw()), f'"{REPO_ROOT / "scripts" / "af_direct.py"}" {args}'


def hidden_action(args: str) -> tuple[str, str]:
    """The default task action on the hidden desktop: the tracked launcher runs
    the venv python against af_direct.py (the same CLI entry the direct action uses)."""
    launcher = REPO_ROOT / "scripts" / "run_hidden.pyw"
    python = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    direct = REPO_ROOT / "scripts" / "af_direct.py"
    return str(base_pythonw()), f'"{launcher}" "{python}" "{direct}" {args}'


def _action_ps(args: str, shim: bool) -> str:
    exe, argument = action(args, shim=True) if shim else hidden_action(args)
    argument = argument.replace("'", "''")
    return (f"$a = New-ScheduledTaskAction -Execute '{exe}' -Argument '{argument}' "
            f"-WorkingDirectory '{REPO_ROOT}'; ")


def command(settings, task: str = TASK, args: str = "tick", minutes: int | None = None,
            shim: bool = False) -> str:
    return (
        _action_ps(args, shim) +
        f"$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        f"-RepetitionInterval (New-TimeSpan -Minutes "
        f"{minutes if minutes is not None else int(settings.tick_minutes)}); "
        f"$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1) -Priority 4; "
        f"Register-ScheduledTask -TaskName '{task}' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
    )


def pulse_command(settings, shim: bool = False) -> str:
    task, args, minutes = PERIODIC["pulse"]
    return command(settings, task, args, minutes, shim=shim)


def overseer_gate_command(settings, enable: bool = False, shim: bool = False) -> str:
    """`AgentFlow Overseer Gate`: the 5-minute digest-gated wake check - the
    same shape as the pulse entry. Registered *disabled* unless `enable`: the
    human applies the task first, flips it on when the gate has proven itself,
    and `Disable-ScheduledTask` keeps the rollback one config key away."""
    task, args, minutes = PERIODIC["overseer-gate"]
    cmd = command(settings, task, args, minutes, shim=shim)
    if not enable:
        cmd += f"; Disable-ScheduledTask -TaskName '{task}' | Out-Null"
    return cmd


def server_command(which: str, shim: bool = False) -> str:
    task, args = SERVERS[which]
    return (
        _action_ps(args, shim) +
        f"$t = @((New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME), "
        f"(New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5))); "
        f"$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4; "
        f"Register-ScheduledTask -TaskName '{task}' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
    )


def shell_command(settings, shim: bool = False) -> str:
    """`AgentFlow Shell`: the logon task that keeps the supervisor up - AtLogOn
    plus the same 5-minute re-try the server tasks use, restart-on-failure, no
    time limit. The action is `pythonw -m agentflow_loop.cli up --detach`,
    which is idempotent (a live supervisor's claim makes the re-try a no-op).
    Code only: nothing here registers the task - `agentflow install-task shell`
    does, and Robert or the controller runs that after merge."""
    return (
        _action_ps("up --detach", shim) +
        f"$t = @((New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME), "
        f"(New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        f"-RepetitionInterval (New-TimeSpan -Minutes 5))); "
        f"$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew "
        f"-ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4 "
        f"-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1); "
        f"Register-ScheduledTask -TaskName 'AgentFlow Shell' -Action $a "
        f"-Trigger $t -Settings $s -Force | Out-Null"
    )


def overseer_terminal_command(settings, project_dir: Path | None = None) -> str:
    """The always-there overseer terminal: a Windows Terminal window running the
    Claude-overseer + Devin deck (scripts/overseer_deck.cmd), started at logon,
    interactively - only when the user is logged on (never "whether logged on or
    not", which gives a hidden session-0 window). No repetition trigger: this is a
    terminal Robert types into, not a server to auto-restart. Sets
    OVERSEER_PROJECT_DIR/OVERSEER_INSTALL_NAME in the same cmd.exe invocation so the
    .cmd knows which install and project directory to open."""
    project_dir = project_dir or REPO_ROOT.parent
    deck = REPO_ROOT / "scripts" / "overseer_deck.cmd"
    task = "AgentFlow Overseer Terminal"
    argument = (
        f'/c "set OVERSEER_PROJECT_DIR={project_dir}&& '
        f'set OVERSEER_INSTALL_NAME={settings.name}&& '
        f'"{deck}""'
    )
    return (
        f"$a = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '{argument}' "
        f"-WorkingDirectory '{project_dir}'; "
        f"$t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
        f"$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew "
        f"-ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4; "
        f"Register-ScheduledTask -TaskName '{task}' -Action $a -Trigger $t "
        f"-Settings $s -Force | Out-Null"
    )


def devin_overseer_command(settings) -> str:
    """`AgentFlow Devin Overseer`: the interactive Devin pane wrapper
    (scripts/devin_overseer_pane.ps1), started at logon, interactively - only
    when the user is logged on, like overseer_terminal_command (a session-0
    hidden pane is useless). The wrapper relaunches `devin --permission-mode
    smart -c` when the devin process exits (capped ~6/hour, jittered), so a
    mid-day exit re-opens the pane instead of leaving the task's console at a
    dead prompt - the Devin-side twin of the claude overseer_terminal.ps1
    restart loop (Overseer_Survives_Session_Death WP2)."""
    script = REPO_ROOT / "scripts" / "devin_overseer_pane.ps1"
    task = "AgentFlow Devin Overseer"
    argument = f'-NoProfile -ExecutionPolicy Bypass -File "{script}"'
    return (
        f"$a = New-ScheduledTaskAction -Execute 'powershell.exe' "
        f"-Argument '{argument}' -WorkingDirectory '{REPO_ROOT}'; "
        f"$t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
        f"$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew "
        f"-ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4; "
        f"Register-ScheduledTask -TaskName '{task}' -Action $a -Trigger $t "
        f"-Settings $s -Force | Out-Null"
    )


def _seed_loop_md(project_dir: Path) -> Path:
    """Copy docs/overseer/loop.seed.md to <project_dir>/.claude/loop.md once. Never
    overwrites an existing loop.md - that file is Robert's to edit, not ours to
    reset."""
    dest = project_dir / ".claude" / "loop.md"
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        seed = REPO_ROOT / "docs" / "overseer" / "loop.seed.md"
        dest.write_text(seed.read_text(encoding="utf-8"), encoding="utf-8")
    return dest


def main(settings, which: str = "tick", *, apply: bool = False,
         enable: bool = False, recycle: bool = True, dry_run: bool = False,
         uninstall: bool = False, logon_fallback: bool = False,
         replace_boot_overseer: bool = False, seams=None,
         shim: bool = False) -> int:
    # overseer-gate is printed, not applied, by default: the human reviews the
    # registration line and re-runs with --apply (plus --enable) when the gate
    # is ready. Nothing here registers it on any machine on its own.
    if which == "overseer-gate" and not apply:
        print(overseer_gate_command(settings, enable=enable, shim=shim))
        return 0
    # boot-overseer owns its whole flow (dry-run/uninstall/elevation gate) -
    # dispatched here, before the doctor gate: a missing task IS the condition
    # it fixes, and its own doctor row is informational anyway. `core` is the
    # same at-startup shape for the same reason.
    if which == "boot-overseer":
        from agentflow_loop import boot_overseer_task
        return boot_overseer_task.install(settings, dry_run=dry_run, uninstall=uninstall,
                                        logon_fallback=logon_fallback, seams=seams)
    if which == "core":
        from agentflow_loop import core_task
        return core_task.install(settings, dry_run=dry_run, uninstall=uninstall,
                                 logon_fallback=logon_fallback,
                                 replace_boot_overseer=replace_boot_overseer,
                                 seams=seams)
    from agentflow_loop import doctor
    # Block only on what doctor itself calls a fail - the same severity table, so the
    # gate and `agentflow doctor` cannot disagree (a warn such as a directive-lint row
    # never blocks). A memory service that does not answer is a doctor fail, but it
    # lives on another install or is the very task being installed, so it is exempt.
    # Similarly, fastpath checks fail for the collective task being installed and for
    # peers on other installs that are unreachable - both expected during installation.
    # Scheduled-task rows are exempt for the same self-reference reason: "disabled"
    # and "below Normal" priority are states re-registering rewrites, and doctor's
    # own fix text for them is `agentflow install-task` - counting them deadlocks the
    # very command named as the remedy (2026-10-05: `install-task overseer-terminal`
    # refused while every fail was such a row). Exempt whichever task the row names,
    # not only `which`: when several tasks sit stale at once, each install-task run
    # must still proceed to fix its own.
    if any(doctor.severity(ok, msg) == "fail" for ok, msg in doctor.checks(settings)
           if not msg.startswith(("memory", "fastpath", 'scheduled task "',
                                  "scheduled task targets:", 'task priority "'))):
        print("doctor has failures; fix them first (uv run agentflow doctor)")
        return 1
    if which == "shell":
        cmd, task = shell_command(settings, shim=shim), "AgentFlow Shell"
    elif which == "overseer-terminal":
        project_dir = REPO_ROOT.parent
        loop_md = _seed_loop_md(project_dir)
        print(f"loop.md: {loop_md}")
        cmd, task = overseer_terminal_command(settings, project_dir), "AgentFlow Overseer Terminal"
    elif which == "devin-overseer":
        cmd, task = devin_overseer_command(settings), "AgentFlow Devin Overseer"
    elif which in SERVERS:
        cmd, task = server_command(which, shim=shim), SERVERS[which][0]
    elif which == "overseer-gate":
        cmd, task = overseer_gate_command(settings, enable=enable, shim=shim), \
            PERIODIC["overseer-gate"][0]
    else:
        task, args, minutes = PERIODIC[which]
        cmd = command(settings, task, args, minutes, shim=shim)
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True,
                       creationflags=_NO_WINDOW)
    print(r.stdout or r.stderr or f"registered '{task}'")
    # `mailbox` alone ends with the stop+start recycle: it serves old code until bounced.
    if r.returncode == 0 and which == "mailbox" and recycle:
        from agentflow_loop import mailbox_recycle
        ok = mailbox_recycle.restart(task, seams or mailbox_recycle.real_seams(),
                                     datetime.now())
        print(f"recycled: {task}" if ok else f"recycle unconfirmed: {task}")
        return 0 if ok else 1
    return r.returncode
