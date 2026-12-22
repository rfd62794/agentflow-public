"""The at-boot launcher the `AgentFlow Boot Overseer` scheduled task runs.

Every existing task trigger is AtLogOn: a reboot leaves the install dead until
someone logs on. This launcher is the startup half - one pass, run by an
AtStartup S4U task (`agentflow install-task boot-overseer`), that waits
(bounded) for the network, ensures the pulse supervisor through the same
`shell_launcher.ensure_running` `agentflow up` uses, and starts the resident
overseer driver when its lock says none is alive.

Every step appends one timestamped line to `state_dir/boot_overseer.log`; the
pass is idempotent (a live supervisor or driver makes it a near-no-op), a
paused install exits before touching anything, and every effect goes through
the `seams` namespace so tests never touch a real process, socket or clock.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import traceback
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import overseer_driver, power, shell_launcher

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

LOG_FILE = "boot_overseer.log"
#: One shared readiness budget for the network probe and the tailscale poll,
#: and the step between tries. A boot task can fire before DHCP or the tailnet
#: is up; 5 minutes covers that without holding the task open forever.
READY_BUDGET_S = 300.0
READY_STEP_S = 5.0
PROBE = ("1.1.1.1", 443)
#: After spawning the driver, keep this task alive until the driver is seen
#: alive (bounded) plus a short grace: the pythonw driver is a child of the
#: task, and a Task Scheduler job object may kill the tree when the task ends.
SPAWN_CONFIRM_BUDGET_S = 60.0
SPAWN_CONFIRM_STEP_S = 2.0
SPAWN_GRACE_S = 5.0


def _log(settings, msg: str) -> None:
    """One timestamped line on the launcher's own log (state_dir/boot_overseer.log)."""
    path = Path(settings.state_dir) / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{stamp} {msg}\n")


def real_seams(settings) -> SimpleNamespace:
    """The real platform calls; tests replace the whole namespace. pid_alive and
    spawn_driver are taken from overseer_driver.default_seams itself, so this
    launcher's idea of a live driver can never drift from the driver's own."""
    driver = overseer_driver.default_seams(settings)
    return SimpleNamespace(
        power_mode=lambda: power.current(settings),
        net_connect=lambda: socket.create_connection(PROBE, timeout=3),
        which=shutil.which,
        tailscale_status=lambda: subprocess.run(
            ["tailscale", "status"], capture_output=True, timeout=15,
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW).returncode,
        monotonic=time.monotonic,
        sleep=time.sleep,
        ensure_running=lambda: shell_launcher.ensure_running(settings),
        driver_pid=lambda: overseer_driver.driver_pid(settings),
        pid_alive=driver.pid_alive,
        spawn_driver=driver.spawn_driver,
    )


def _wait_ready(seams, log) -> None:
    """Bounded readiness wait, READY_BUDGET_S total: 1.1.1.1:443 first, then -
    only when a tailscale binary exists - `tailscale status`, all inside the
    same deadline. A timeout is logged and the pass continues: the supervisor
    tolerates an offline start and the pulse's own levels retry on their own."""
    deadline = seams.monotonic() + READY_BUDGET_S
    while seams.monotonic() < deadline:
        try:
            conn = seams.net_connect()
        except OSError:
            conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception as exc:                             # noqa: BLE001
                log(f"closing the probe socket failed: {type(exc).__name__}: {exc}")
            log("network reachable (1.1.1.1:443)")
            break
        seams.sleep(READY_STEP_S)
    else:
        log(f"network probe still failing after {READY_BUDGET_S:.0f}s - continuing anyway")
    if not seams.which("tailscale"):
        log("no tailscale binary - tailnet wait skipped")
        return
    while seams.monotonic() < deadline:
        try:
            if seams.tailscale_status() == 0:
                log("tailscale status ok")
                return
        except Exception as exc:                                 # noqa: BLE001
            log(f"tailscale status raised {type(exc).__name__}: {exc}")
        seams.sleep(READY_STEP_S)
    log("tailscale status not ok within the readiness budget - continuing anyway")


def _confirm_driver(seams, log, spawned_pid) -> None:
    """Hold the task open (<= SPAWN_CONFIRM_BUDGET_S) until the spawned driver
    is seen alive - by its own pid or the lock pid - then a short grace, and
    log the outcome. Never raises past its budget; the caller exits 0 either
    way."""
    deadline = seams.monotonic() + SPAWN_CONFIRM_BUDGET_S
    while True:
        lock_pid = seams.driver_pid()
        alive = next((p for p in (spawned_pid, lock_pid)
                      if p is not None and seams.pid_alive(p)), None)
        if alive is not None:
            seams.sleep(SPAWN_GRACE_S)
            if seams.pid_alive(alive):
                log(f"overseer driver confirmed alive (pid {alive})")
            else:
                log(f"overseer driver (pid {alive}) died within {SPAWN_GRACE_S:.0f}s grace")
            return
        if seams.monotonic() >= deadline:
            log(f"overseer driver not confirmed alive within "
                f"{SPAWN_CONFIRM_BUDGET_S:.0f}s - exiting anyway")
            return
        seams.sleep(SPAWN_CONFIRM_STEP_S)


def _reboot_report(settings, seams, log) -> None:
    """Safe_Reboot_And_Recovery phase 0: after the boot steps, and ONLY when
    [reboot] report = true (default off), the recover dry-run plan is mailed once
    and ledgered. Report-only and fail-soft: nothing here can fail the boot."""
    raw = getattr(settings, "reboot", None)
    if not (isinstance(raw, dict) and raw.get("report") is True):
        return
    try:
        report = getattr(seams, "reboot_report", None)
        if report is None:
            from agentflow_loop import recover
            report = lambda: recover.boot_report(                  # noqa: E731
                settings, recover.real_seams(settings), time.time())
        report()
        log("reboot boot report sent")
    except Exception as exc:                                       # noqa: BLE001
        log(f"reboot boot report failed (ignored): {type(exc).__name__}: {exc}")


def run(settings, seams) -> int:
    """One boot-overseer pass; its return code is the task's exit code.

    paused -> log and out before any other step; a dead/missing driver lock is
    the only thing that earns a spawn (the driver's lock is the authority -
    this never starts a second one); any launcher exception is logged with its
    traceback and reported as 1 so Task Scheduler's restart-on-failure sees it.
    """
    def log(msg: str) -> None:
        _log(settings, msg)

    try:
        if seams.power_mode() == "paused":
            log("power=paused - nothing to do")
            return 0
        _wait_ready(seams, log)
        outcome = seams.ensure_running()
        detail = (f" (pid {outcome.pid})" if outcome.pid else "") + \
            (f" - {outcome.detail}" if outcome.detail else "")
        log(f"supervisor: {outcome.status}{detail}")
        pid = seams.driver_pid()
        if pid is not None and seams.pid_alive(pid):
            log(f"overseer driver already running (pid {pid})")
        else:
            proc = seams.spawn_driver()
            log(f"overseer driver spawned (pid {proc.pid})")
            _confirm_driver(seams, log, proc.pid)
        _reboot_report(settings, seams, log)
        return 0
    except Exception:                                             # noqa: BLE001
        try:
            log("boot overseer failed:\n" + traceback.format_exc().rstrip())
        except OSError:
            pass
        return 1
