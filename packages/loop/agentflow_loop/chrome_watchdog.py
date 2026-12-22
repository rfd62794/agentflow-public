"""The Chrome zombie-session watchdog (`agentflow chrome-watchdog`).

Chrome can wedge into "processes alive, no window": chrome.exe instances keep
running, every later launch delegates to the invisible session, and nothing
renders (Tower, 2026-10-10: 13 chrome.exe processes, zero windows, killed and
relaunched by hand). The suspected cause is AgentFlow-spawned agents stacking
webbrowser.open tabs - the leak half of that is the NO_BROWSER_ENV audit in
directive_queue_mcp.runner.clean_env; this module is the second half: a
resident watchdog that detects the zombie and restarts it.

One check pass is two Win32 reads: every live chrome.exe pid (the toolhelp
snapshot resource_sampler_io already walks) and every pid owning at least one
visible top-level window (EnumWindows + IsWindowVisible). Chrome pids present
AND none of them owning a window is a zombie sighting; CHECKS consecutive
sightings (one per INTERVAL_S seconds) trigger the intervention: kill every
detected chrome pid, then relaunch `chrome` through `cmd /c start` (App Paths
resolves the binary; the killed session's pages come back through Chrome's own
restore prompt). `--kill-only` skips the relaunch for a manual one. Each
intervention appends one JSON line to <state_dir>/watchdog/chrome-watchdog.jsonl
so the pattern stays auditable.

The kill guard is asymmetric on purpose: a zombie verdict requires chrome pids
*and* a successful window enumeration showing zero of them. A failed
enumeration reports an error and is never read as "no windows" - that would
kill a healthy session, the one thing this watchdog must never do.

Automation chrome (--headless, --remote-debugging-*, and its child tree) is
excluded by agentflow_loop.chrome_automation: it has no window by design and is
never flagged or killed. Chrome's "continue running background apps" mode is
still chrome.exe with zero windows and cannot be told apart from a zombie, so a
host that uses background mode should not install the task.

Off Windows the command is a documented no-op: it prints that and exits 0.

Install follows the install-task pattern: `agentflow install-task
chrome-watchdog` registers "AgentFlow Chrome Watchdog" (AtLogOn plus the same
5-minute IgnoreNew retry the other servers get). To test by hand, kill
a windowed chrome's window process tree is not possible; use the unit tests.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: One detection pass per INTERVAL_S seconds; a zombie must be seen CHECKS
#: consecutive times before anything is killed - a momentary "relaunching, no
#: window up yet" state never triggers an intervention.
INTERVAL_S = 60.0
CHECKS = 3

LOG_DIRNAME = "watchdog"
LOG_FILENAME = "chrome-watchdog.jsonl"


def check(seams) -> dict:
    """One detection pass: every chrome.exe pid vs the pids owning a visible
    top-level window. zombie = chrome alive AND zero windows. A window-
    enumeration failure is an error in the verdict, never "no windows"."""
    pids = set(seams.chrome_pids() or ())
    windowed = seams.windowed_pids()
    # Headless / remote-debugging chrome (automation) has no window by design:
    # never a zombie, never a kill target. Unknown (None) = cannot tell, so no verdict.
    reader = getattr(seams, "automation_pids", None)
    automation = reader() if reader else set()
    if automation is None:
        windowed = None
    else:
        pids -= set(automation)
    visible = pids & set(windowed or ())
    verdict = {"chrome": len(pids), "windows": len(visible),
               "zombie": bool(pids) and windowed is not None and not visible,
               "pids": sorted(pids)}
    if windowed is None:
        verdict["error"] = "window or command-line enumeration failed"
    return verdict


def once(seams, out=print) -> dict:
    """`--once`: a single detection pass with the verdict printed - the manual
    test path (headless chrome shows zombie:true), no loop."""
    if seams is None:
        out("chrome-watchdog: no-op off Windows")
        return {"zombie": False, "noop": True}
    verdict = check(seams)
    out(f"chrome-watchdog: {json.dumps(verdict)}")
    return verdict


def serve(settings, *, interval_s: float = INTERVAL_S, checks: int = CHECKS,
          relaunch: bool = True, seams=None, sleep=None, out=print,
          iterations: int | None = None) -> int:
    """The resident loop: a check pass every interval_s, kill + relaunch after
    `checks` consecutive zombie sightings. iterations=None means forever (the
    scheduled task); tests bound it. Off Windows there are no seams and the
    loop is the documented no-op."""
    if seams is None:
        seams = default_seams()
    if seams is None:
        out("chrome-watchdog: no-op off Windows")
        return 0
    sleep = sleep or time.sleep
    streak = 0
    done = 0
    while iterations is None or done < iterations:
        verdict = check(seams)
        streak = streak + 1 if verdict["zombie"] else 0
        if streak >= checks:
            _intervene(seams, verdict, Path(settings.state_dir),
                       relaunch=relaunch, out=out)
            streak = 0
        done += 1
        sleep(interval_s)
    return 0


def _intervene(seams, verdict: dict, state_dir: Path, *, relaunch: bool, out) -> dict:
    """Kill the detected pids, relaunch unless told not to, log the line."""
    pids = [int(p) for p in verdict.get("pids") or ()]
    killed = [int(p) for p in (seams.kill(pids) or ())]
    restarted = bool(relaunch and seams.relaunch())
    rec = {"ts": datetime.now().isoformat(timespec="seconds"),
           "event": "zombie-chrome", "pids": pids, "killed": killed,
           "relaunched": restarted}
    _append(state_dir, rec)
    out("chrome-watchdog: zombie session - "
        f"{len(pids)} chrome pid(s), 0 windows; killed {len(killed)}"
        + (", relaunched" if restarted else ""))
    return rec


def _append(state_dir: Path, rec: dict) -> bool:
    """One registry-stamped line on the audit ledger (the ledgers.append
    contract: never raises, and the record's own `ts` wins the merge). A
    write failure is evidence lost, never a failed intervention."""
    from agentflow_loop import ledgers
    return ledgers.append(state_dir, "watchdog/chrome-watchdog", rec) is not None


# --- the real OS seams -----------------------------------------------------------

def default_seams():
    """The Win32 readers/actions; None off Windows, the documented no-op."""
    if os.name != "nt":
        return None
    from agentflow_loop import chrome_automation
    return SimpleNamespace(chrome_pids=_chrome_pids, windowed_pids=_window_pids,
                           kill=_kill_pids, relaunch=_relaunch_chrome,
                           automation_pids=chrome_automation.default_automation_pids)


def _chrome_pids() -> set[int]:
    """Every live chrome.exe pid via the same toolhelp snapshot the resource
    sampler walks; {} when the process list cannot be read - a read failure
    must never look like a zombie."""
    try:
        from agentflow_loop import resource_sampler_io as rsio
        parent_map = rsio._win32_readers().parent_map
        return {pid for pid, (_ppid, name) in parent_map().items()
                if str(name).lower() == "chrome.exe"}
    except Exception:                                                    # noqa: BLE001
        return set()


def _window_pids() -> set[int] | None:
    """Every pid owning at least one visible top-level window, via EnumWindows;
    None when the enumeration itself failed (distinct from an empty result -
    "we could not look" must never read as "no windows")."""
    try:
        user32 = ctypes.windll.user32
        out: set[int] = set()

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _each(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                out.add(int(pid.value))
            return True

        if not user32.EnumWindows(_each, 0):
            return None
        return out
    except Exception:                                                    # noqa: BLE001
        return None


def _kill_pids(pids) -> list[int]:
    """taskkill /F each detected pid; returns the ones that died. /T is not
    needed - the snapshot already named every chrome.exe pid, so killing the
    list is killing the tree."""
    killed = []
    for pid in (int(p) for p in pids):
        try:
            done = subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                                  capture_output=True, text=True, timeout=30,
                                  stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            killed.append(pid)
    return killed


def _relaunch_chrome() -> bool:
    """`start chrome` through cmd so App Paths resolves the binary wherever it
    is installed; False only when the spawn itself failed."""
    try:
        subprocess.Popen(["cmd", "/c", "start", "", "chrome"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW,
                         close_fds=True)
        return True
    except OSError:
        return False
