"""`agentflow core up|stop`: one command over the deterministic core.

P3 of the decentralized deterministic core (docs/architecture/deterministic-core.md
section 2.5): `core up` ensures the supervisor (`shell_launcher.ensure_running`),
each enabled lane (the P1 `[core]` flags), the runner (P2), the watchdog (P0) and
the terminal windows for the chosen layout, then prints the status panel; a second
run attaches and starts nothing. `core status` and the panel itself live in
core_status.py. `core stop` stops lanes in reverse start order, then the runner,
then the supervisor - graceful first, heartbeat-checked; the watchdog only with
`--all`, running agent processes never unless `--agents` (they are nobody's
children).

Missing pieces are never errors: a lane flag off, or the lane/watchdog verb not
registered yet (P0-P2 land after this), reports "not enabled" and `core up` moves
on. Every process, file and clock effect goes through one `seams` namespace so
tests never spawn, kill or sleep for real. No model call anywhere on this path.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import core_lane, state

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_DETACH = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) \
    if os.name == "nt" else 0
_BELOW_NORMAL = subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0

#: The deck layout script's window titles (scripts/overseer_layout.ps1).
WINDOW_TITLES = ("Claude (overseer)", "Devin (overseer)")
LAYOUT_SCRIPT = "scripts/overseer_layout.ps1"

#: A component whose heartbeat is this old reads as hung, not busy - the same
#: three-missed-beats rule shell_liveness uses for the supervisor.
LANE_STALE_AFTER_S = 3 * 60
#: Grace window between terminate and force-kill on `core stop`.
STOP_GRACE_S = 10.0
#: Seconds to keep checking that a force-killed process is gone before `stop`
#: calls it a survivor; the line `stop` prints for one.
KILL_WAIT_S = 5
STILL_RUNNING = "still running after a forced kill"
UNPROVEN = "cannot prove identity, not killed"
#: Findings shown from the watchdog ledger on the status panel.
FINDINGS_SHOWN = 3
#: Spawned-pid claims file: `core up` records a just-spawned component's pid so a
#: second `up` before the lane's own lock/heartbeat exists still attaches.
CLAIMS_FILE = "core-claims.json"


@dataclass(frozen=True)
class Component:
    """One lane-like core piece: a `[core]` flag, the CLI argv its process is
    spawned with, and the heartbeat/lock files P1's lane host writes under
    state_dir. The watchdog sits beside the lanes (own task, own files)."""
    name: str
    flag: str                      # [core] key; all default off until proven
    argv: tuple[str, ...]
    heartbeat: str                 # state_dir-relative
    lock: str                      # state_dir-relative


#: Start order after the supervisor. The runner is last of the lane-shaped
#: pieces (it consumes what the lanes produce); the watchdog starts after
#: everything it watches.
LANES = (
    Component("janitor", "janitor_lane", ("lane", "janitor"),
              "lanes/janitor.heartbeat.json", "lanes/janitor.lock"),
    Component("verify", "verify_lane", ("lane", "verify"),
              "lanes/verify.heartbeat.json", "lanes/verify.lock"),
)
RUNNER = Component("runner", "runner", ("lane", "runner"),
                   "lanes/runner.heartbeat.json", "lanes/runner.lock")
WATCHDOG = Component("watchdog", "watchdog", ("core-watchdog", "--serve"),
                     "watchdog.heartbeat.json", "watchdog.lock")
COMPONENTS = LANES + (RUNNER, WATCHDOG)


# --- small file helpers -------------------------------------------------------


def _read_json(path: Path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _lock_owner(path: Path) -> tuple[int | None, float | None]:
    """(pid, started) of a lane lock file, same shape state._read_lock reads."""
    try:
        return state._read_lock(Path(path))
    except OSError:
        return None, None


def _release_file(path: Path, pid: int, *, pid_alive) -> None:
    """Unlink a pid-naming file only while it still names the dead pid - a
    successor that already reclaimed is left alone (shell_liveness.release's
    own rule, for files `core stop` did not claim)."""
    path = Path(path)
    owner, _started = _lock_owner(path)
    if owner != pid or pid_alive(pid):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _load_claims(state_dir) -> dict:
    data = _read_json(Path(state_dir) / CLAIMS_FILE)
    return data if isinstance(data, dict) else {}


def _save_claims(state_dir, claims: dict) -> None:
    path = Path(state_dir) / CLAIMS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(claims, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _record_claim(state_dir, name: str, pid: int, *, proc_started=None) -> None:
    claims = _load_claims(state_dir)
    claims[name] = {"pid": int(pid), "started": proc_started,
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        _save_claims(state_dir, claims)
    except OSError:
        pass                            # a lost claim only risks a duplicate spawn


def _drop_claim(state_dir, name: str) -> None:
    claims = _load_claims(state_dir)
    if name in claims:
        claims.pop(name, None)
        try:
            _save_claims(state_dir, claims)
        except OSError:
            pass


def _age_s(at, now=None) -> float | None:
    """Seconds since an ISO stamp; None when unparseable."""
    try:
        then = datetime.fromisoformat(str(at))
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    now_dt = datetime.fromtimestamp(now(), timezone.utc) if callable(now) \
        else datetime.now(timezone.utc)
    return max(0.0, (now_dt - then).total_seconds())


def _file_age_s(path: Path, now=None) -> float | None:
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        return None
    now_ts = now() if callable(now) else time.time()
    return max(0.0, now_ts - mtime)


# --- component state -----------------------------------------------------------


def _enabled(settings, comp: Component) -> bool:
    core = getattr(settings, "core", None) or {}
    return bool(core.get(comp.flag, False))


def component_identity(state_dir, comp: Component, *, pid_alive) -> tuple[int | None, float | None, dict]:
    """(pid, its recorded start time, heartbeat-dict) for the live process a component records.
    A record that carries a start time is preferred over one that does not: only that one can prove
    the pid is still the same process."""
    hb = _read_json(Path(state_dir) / comp.heartbeat) or {}
    claim = _load_claims(state_dir).get(comp.name) or {}
    found = [(hb.get("pid"), hb.get("proc_started")), _lock_owner(Path(state_dir) / comp.lock),
             (claim.get("pid"), claim.get("started"))]
    for need_started in (True, False):
        for pid, started in found:
            if pid and (started is not None or not need_started) and pid_alive(pid, started):
                return int(pid), started, hb
    return None, None, hb


def component_pid(state_dir, comp: Component, *, pid_alive) -> tuple[int | None, dict]:
    """The live pid a component records, heartbeat first (the checked claim),
    then its lock, then a `core up` spawn claim - whichever names a pid that is
    still that process. Returns (pid, heartbeat-dict)."""
    hb = _read_json(Path(state_dir) / comp.heartbeat) or {}
    for pid, started in ((hb.get("pid"), hb.get("proc_started")),
                       _lock_owner(Path(state_dir) / comp.lock)):
        if pid and pid_alive(pid, started):
            return int(pid), hb
    claim = (_load_claims(state_dir).get(comp.name) or {})
    pid = claim.get("pid")
    if pid and pid_alive(pid, claim.get("started")):
        return int(pid), hb
    return None, hb


def _component_state(state_dir, comp: Component, *, pid_alive, now=None) -> dict:
    """status-panel row for one component: enabled flag, recorded pid and
    heartbeat age, and the lane's own last step when it publishes one."""
    hb = _read_json(Path(state_dir) / comp.heartbeat) or {}
    pid = component_pid(state_dir, comp, pid_alive=pid_alive)[0]
    age = _age_s(hb.get("beat_at") or hb.get("at"), now=now)
    if age is None:
        age = _file_age_s(Path(state_dir) / comp.heartbeat, now=now)
    return {"pid": pid, "alive": pid is not None,
            "heartbeat_age_s": age,
            "stale": age is not None and age >= LANE_STALE_AFTER_S,
            "last_step": hb.get("step") or hb.get("last_step")}


# --- real seams -----------------------------------------------------------------


def _pythonw() -> str:
    """pythonw beside this interpreter (the windowless supervisor's own shape)."""
    if os.name == "nt":
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return sys.executable


def _spawn_cli(argv: tuple[str, ...]) -> int:
    """One core component's process: detached, no console, devnull and below
    normal - the verify lane this can start must never inherit an interactive
    or HIGH parent class. Returns the child pid."""
    from agentflow_loop.config import REPO_ROOT
    proc = subprocess.Popen(
        [_pythonw(), "-m", "agentflow_loop.cli", *argv],
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_NO_WINDOW | _DETACH | _BELOW_NORMAL,
        close_fds=True)
    return proc.pid


def _open_window_prefixes() -> set[str]:
    """The WINDOW_TITLES prefixes a visible window currently carries - the
    layout script's own idempotence probe, mirrored so `core up` can report
    "already open" instead of blindly re-running it. Empty off Windows."""
    if os.name != "nt":
        return set()
    import ctypes
    from ctypes import wintypes
    found: set[str] = set()

    def _cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        title = buf.value
        for prefix in WINDOW_TITLES:
            if title.startswith(prefix):
                found.add(prefix)
        return True

    user32 = ctypes.windll.user32
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows(enum_proc(_cb), 0)
    return found


def _open_layout(settings, layout: str) -> int:
    """Run the deck layout script for the chosen layout; the script itself
    never opens a second copy of a window it already sees."""
    from agentflow_loop.config import REPO_ROOT
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
           str(REPO_ROOT / LAYOUT_SCRIPT), "-ProjectDir", str(REPO_ROOT.parent),
           "-InstallName", str(settings.name)]
    if layout:
        cmd += ["-Layout", str(layout)]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                       stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    return r.returncode


def real_seams(settings) -> SimpleNamespace:
    """The real process/window calls; tests pass a namespace of fakes."""
    from agentflow_loop import boot_reconcile, cli_registry, shell_agents, shell_launcher
    from devin_cli_mcp import process
    return SimpleNamespace(
        ensure_supervisor=lambda: shell_launcher.ensure_running(settings),
        reconcile=lambda tag: boot_reconcile.run(settings, tag),
        verb_registered=lambda v: v in cli_registry.VERBS,
        lane_unbuilt=core_lane.UNBUILT.get,
        spawn_cli=_spawn_cli,
        windows_open=_open_window_prefixes,
        open_layout=lambda layout: _open_layout(settings, layout),
        launch_clients=lambda names: shell_agents.launch_clients(settings, names),
        pid_alive=lambda pid, started=None: process.pid_alive(pid, started),
        proc_started=process.process_started,
        terminate=process.terminate_tree,
        kill=process.kill_tree,
        sleep=time.sleep,
        now=time.time,
    )


# --- core up ---------------------------------------------------------------------


def _ensure_component(settings, comp: Component, seams) -> str:
    """One line on what `core up` did for a component. "not enabled" when its
    flag is off or the verb it runs on is not in this build; a live recorded
    pid attaches instead of double-spawning."""
    if not _enabled(settings, comp):
        return f"{comp.name}: not enabled ([core] {comp.flag} unset)"
    if not seams.verb_registered(comp.argv[0]):
        return f"{comp.name}: not enabled ('{comp.argv[0]}' verb not built yet)"
    why = getattr(seams, "lane_unbuilt", lambda name: None)(comp.name)
    if why:                                 # verb exists, this lane's process does not
        return f"{comp.name}: not enabled ({why})"
    pid, _hb = component_pid(settings.state_dir, comp, pid_alive=seams.pid_alive)
    if pid is not None:
        return f"{comp.name}: already running (pid {pid})"
    try:
        pid = seams.spawn_cli(comp.argv)
    except Exception as exc:                                            # noqa: BLE001
        return f"{comp.name}: failed ({type(exc).__name__}: {exc})"
    if not pid:
        return f"{comp.name}: failed (spawn returned no pid)"
    _record_claim(settings.state_dir, comp.name, pid,
                  proc_started=seams.proc_started(pid))
    return f"{comp.name}: started (pid {pid})"


def _ensure_windows(settings, layout, detach: bool, seams) -> str:
    """The deck windows line. Windows are opt-in: a `--layout` flag or
    `[core] layout` chooses one - with neither, `core up` brings the core up
    with no overseer panes at all (WP5)."""
    if detach:
        return "windows: skipped (--detach)"
    if not layout:
        return "windows: not enabled (no layout - pass --layout or set [core] layout)"
    open_prefixes = seams.windows_open()
    if all(t in open_prefixes for t in WINDOW_TITLES):
        return f"windows: already open (layout {layout})"
    try:
        rc = seams.open_layout(layout)
    except Exception as exc:                                            # noqa: BLE001
        return f"windows: failed ({type(exc).__name__}: {exc})"
    return (f"windows: ensured (layout {layout})" if rc == 0
            else f"windows: failed (layout script exit {rc})")


def up(settings, args, *, seams=None, out=None) -> int:
    """`agentflow core up`: ensure every core piece once, launch any requested
    connector clients, then draw the status panel (one frame on --detach, --once
    or a non-TTY; refreshing otherwise)."""
    seams = seams or real_seams(settings)
    out = out or print
    outcome = seams.ensure_supervisor()
    detail = (f" (pid {outcome.pid})" if outcome.pid else "") + \
        (f" - {outcome.detail}" if outcome.detail else "")
    out(f"supervisor: {outcome.status}{detail}")
    if outcome.status == "failed":
        return 1
    try:
        seams.reconcile("core-up")
    except Exception as exc:                                            # noqa: BLE001
        out(f"boot reconcile failed: {exc}")
    for comp in COMPONENTS:
        out(_ensure_component(settings, comp, seams))
    out(_ensure_windows(settings, getattr(args, "layout", None), args.detach, seams))
    names = list(dict.fromkeys(
        (["claude"] if getattr(args, "claude", False) else [])
        + (["devin"] if getattr(args, "devin", False) else [])
        + list(getattr(args, "agent", None) or ())))
    if names:
        rc = seams.launch_clients(names)
        if rc:
            return rc
    if args.detach:
        return 0
    from agentflow_loop import core_status
    return core_status.show_status(
        settings, every_s=getattr(args, "every", None),
        once_only=getattr(args, "once", False), seams=seams, out=out)


# --- core stop -------------------------------------------------------------------


def _end_process(pid: int, started, seams, grace_s: float) -> str | None:
    """Ask `pid`'s tree to end, wait the grace window, then force it. A refused
    ask (Windows `taskkill /T` without /F refuses a windowless process) skips the
    wait and goes straight to the forced kill. "graceful" or "forced" when the
    process is gone, None when it is still alive after the forced kill, UNPROVEN
    (nothing touched) when the record has no start time. Every liveness look and
    the check right before each terminate and force kill carry `started`: a pid
    Windows handed to another process after the target exited is "gone", never a
    target - taskkill /T /F on it would end an unrelated process and its children."""
    if started is None:
        return UNPROVEN

    def ours() -> bool:
        return seams.pid_alive(pid, started)

    waited = 0.0
    if not ours():
        return "graceful"
    if seams.terminate(pid):
        while waited < grace_s:
            step = min(1.0, grace_s - waited)
            seams.sleep(step)
            waited += step
            if not ours():
                return "graceful"
    if not ours():
        return "forced" if waited else "graceful"
    seams.kill(pid)
    for _ in range(KILL_WAIT_S):
        if not ours():
            return "forced"
        seams.sleep(1.0)
    return None


def _stop_pid(state_dir, comp: Component, seams, *, grace_s: float = STOP_GRACE_S) -> str:
    """Graceful-first stop of one component's recorded pid: terminate, wait the
    grace window, force-kill. Heartbeat-checked: the pid must still be the
    process the file named (pid + start time), and a dead one is 'not running',
    never killed twice. A process that survives the forced kill keeps its lock
    and claim and the line says so (`stop` then exits non-zero)."""
    pid, started, _hb = component_identity(state_dir, comp, pid_alive=seams.pid_alive)
    if pid is None:
        return f"{comp.name}: not running"
    how = _end_process(pid, started, seams, grace_s)
    if how is None or how == UNPROVEN:
        return f"{comp.name}: {STILL_RUNNING if how is None else UNPROVEN} (pid {pid})"
    _release_file(Path(state_dir) / comp.lock, pid, pid_alive=seams.pid_alive)
    _drop_claim(state_dir, comp.name)
    return f"{comp.name}: stopped ({how}, pid {pid})"


def _stop_supervisor(settings, seams, *, grace_s: float = STOP_GRACE_S) -> str:
    from agentflow_loop import shell_liveness
    sup = Component("supervisor", "", (), "", str(shell_liveness.PID_FILE))
    line = _stop_pid(settings.state_dir, sup, seams, grace_s=grace_s)
    return line


def _stop_agents(settings, seams, *, grace_s: float = STOP_GRACE_S) -> list[str]:
    """`--agents`: terminate each live recorded agent run's tree. Agent pids are
    nobody's children, so without the flag they are only counted, never touched."""
    from directive_queue_mcp import runner
    lines = []
    for rec in (runner.last_runs() or {}).values():
        if not runner.record_alive(rec):
            continue
        pid = int(rec.get("pid") or 0)
        label = f"{rec.get('repo')}/{rec.get('file')}"
        if rec.get("agent"):
            label += f" ({rec['agent']})"
        how = _end_process(pid, rec.get("proc_started"), seams, grace_s)
        lines.append(f"agent {label}: stopped ({how}, pid {pid})" if how in ("graceful", "forced")
                     else f"agent {label}: {STILL_RUNNING if how is None else UNPROVEN} (pid {pid})")
    return lines


def _live_agent_count() -> int:
    try:
        from directive_queue_mcp import runner
        return sum(1 for rec in (runner.last_runs() or {}).values()
                   if runner.record_alive(rec))
    except Exception:                                                   # noqa: BLE001
        return 0


def stop(settings, args, *, seams=None, out=None) -> int:
    """`agentflow core stop`: lanes in reverse start order (heartbeat-checked,
    graceful first), then the runner, then the supervisor. `--lane` stops one;
    `--all` includes the watchdog; `--agents` also ends live agent runs."""
    seams = seams or real_seams(settings)
    out = out or print
    only = getattr(args, "lane", None)
    known = {c.name: c for c in COMPONENTS}
    if only:
        comp = known.get(str(only))
        if comp is None or comp is WATCHDOG and not getattr(args, "all", False):
            if comp is WATCHDOG:
                out("watchdog: needs --all")
                return 2
            out(f"unknown lane {only!r} - lanes: "
                f"{', '.join(c.name for c in COMPONENTS)}")
            return 2
        order = [comp]
    else:
        # watchdog first when --all: a live one could re-start what we are
        # stopping mid-sequence. Lanes in reverse start order, then the
        # runner, then the supervisor (the spec's own order).
        order = ([WATCHDOG] if getattr(args, "all", False) else []) \
            + list(reversed(LANES)) + [RUNNER]
    lines = [_stop_pid(settings.state_dir, comp, seams) for comp in order]
    if not only:
        lines.append(_stop_supervisor(settings, seams))
    if getattr(args, "agents", False):
        lines += _stop_agents(settings, seams)
    for line in lines:
        out(line)
    if not getattr(args, "agents", False) and _live_agent_count():
        out(f"agents: {_live_agent_count()} live (untouched - --agents to stop them)")
    return 1 if any(STILL_RUNNING in line or UNPROVEN in line for line in lines) else 0
