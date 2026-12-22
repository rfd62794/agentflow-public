"""Ensure the pulse supervisor is running, and run it (`pulse --serve`).

`ensure_running` is `agentflow up`'s start half: one windowless
`pythonw -m agentflow_loop.cli pulse --serve` per install, claimed through
shell_liveness so a second `up` attaches instead of spawning a twin. `serve`
is the supervisor loop itself: claim the pid file, run the pulse levels every
interval, rewrite the heartbeat each pass, release the claim on exit. A step
exception is logged and the loop continues - the supervisor never dies on a
step bug (deterministic-shell spec section 4's exception fence).

The spawned supervisor runs at the default (Normal) priority the
Scheduled_Task_Priority directive assigns the pulse; the no-window shape is the
same one install_task.py registers. Nothing here calls a model.

`up` and the scheduled 1-minute pulse task are redundant but safe together:
the pid-file claim makes a second `up` attach (or a second serve exit as a
no-op) instead of spawning a twin, and the pulse levels' own locks keep
overlapping runs from doing the work twice.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from agentflow_loop import shell_liveness

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
#: Default serve cadence, matching the scheduled pulse task's 1-minute interval.
SERVE_INTERVAL_S = 60.0
#: `up` claims the pid file with its own pid, spawns the supervisor, then
#: adopts the child's pid into the file. A serve that claims inside that
#: window sees the parent's live pid and is refused; this small bounded retry
#: lets it observe the adoption instead of exiting unstarted.
CLAIM_ATTEMPTS = 4
CLAIM_RETRY_S = 0.5
#: While a pass runs, a helper thread rewrites the heartbeat this often, so a long
#: first pass is not read as a dead supervisor - but only until the pass has run
#: PASS_CEILING_S: a pass hung past that goes quiet and the watchdog sees it.
PASS_BEAT_S = 30.0
PASS_CEILING_S = 900.0
_clock = time.monotonic


@dataclass(frozen=True)
class Outcome:
    """What ensure_running did: "started", "reclaimed" (a stale claim taken
    over), "already_running" (nothing started), or "failed" (spawn returned the
    error rather than raising)."""
    status: str
    pid: int | None
    detail: str = ""


def _pythonw() -> str:
    """pythonw beside this interpreter (no console window), else this
    interpreter - POSIX has no pythonw and CREATE_NO_WINDOW is a no-op there."""
    if os.name == "nt":
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return sys.executable


def default_spawn(settings) -> int:
    """The real supervisor launch: detached, no console window, working
    directory REPO_ROOT, Normal priority (default creationflags + _NO_WINDOW).
    Returns the child pid."""
    from agentflow_loop.config import REPO_ROOT
    proc = subprocess.Popen(
        [_pythonw(), "-m", "agentflow_loop.cli", "pulse", "--serve"],
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=_NO_WINDOW,
        close_fds=True,
    )
    return proc.pid


def _last_event(settings):
    """The wake file's seq - the closest existing 'last event id' while the
    events.jsonl log is still future work. Fail-soft: None on any error."""
    try:
        from agentflow_loop import wake
        data, _err = wake.read_wake(settings.state_dir)
        if isinstance(data, dict):
            return data.get("seq")
    except Exception:                                                   # noqa: BLE001
        pass
    return None


def ensure_running(settings, *, liveness=None, spawn=None, now=None) -> Outcome:
    """Idempotent supervisor start. An alive, non-stale claim means attach only;
    a dead/reused/stale one is reclaimed exactly once. The claim is taken under
    OUR pid before spawning so a concurrent `up` cannot double-spawn, then
    handed to the child (adopt); a failed spawn releases it again."""
    lv = liveness or shell_liveness
    spawn = spawn or (lambda: default_spawn(settings))
    state_dir = settings.state_dir
    before = lv.read(state_dir, now=now)
    if before.alive and not before.stale:
        return Outcome("already_running", before.pid)
    if not lv.claim(state_dir, os.getpid(), now=now):
        after = lv.read(state_dir, now=now)
        return Outcome("already_running", after.pid)
    try:
        # A heartbeat from an earlier run is stale: write ours with the claim, before the child
        # exists, so neither the watchdog nor a second `up` reads the new supervisor as hung.
        lv.write_heartbeat(state_dir, os.getpid())
    except OSError:
        pass
    try:
        pid = spawn()
    except Exception as exc:                                            # noqa: BLE001
        lv.release(state_dir)
        return Outcome("failed", None, f"{type(exc).__name__}: {exc}")
    if not pid:
        lv.release(state_dir)
        return Outcome("failed", None, "spawn returned no pid")
    lv.adopt(state_dir, int(pid))
    return Outcome("reclaimed" if before.pid is not None else "started", int(pid))


@contextmanager
def beating(beat, *, ceiling_s: float | None = None, every_s: float | None = None):
    """Call `beat` every `every_s` (PASS_BEAT_S) from a helper thread for the length of
    the block, and stop calling it once the block has run `ceiling_s` (PASS_CEILING_S)."""
    done = threading.Event()
    start = _clock()
    ceiling_s = PASS_CEILING_S if ceiling_s is None else ceiling_s
    every_s = PASS_BEAT_S if every_s is None else every_s

    def loop():
        while not done.wait(every_s):
            if _clock() - start >= ceiling_s:
                return
            beat()

    thread = threading.Thread(target=loop, name="shell-pass-heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(timeout=5)


def serve(settings, *, interval_s: float = SERVE_INTERVAL_S, run=None,
          liveness=None, sleep=None, log=None) -> int:
    """The `pulse --serve` supervisor loop: claim the pid file, run the same
    levels.run the one-shot pulse runs, keep the heartbeat fresh (right after the
    claim, through a long pass, after each pass), and release the claim on exit.
    A step exception is logged and skipped - the loop itself never dies on a step
    bug. A second serve() on a held claim is a no-op exit 0, same idempotence as a
    second `up`; a serve whose pid file stops naming it (another supervisor
    reclaimed it) leaves the loop instead of running beside its successor."""
    lv = liveness or shell_liveness
    if run is None:
        from agentflow_loop import levels
        run = levels.run
    sleep = sleep or time.sleep
    if log is None:
        from agentflow_loop import tick
        log = lambda msg: tick._log(settings, msg)                      # noqa: E731
    claimed = False
    for attempt in range(CLAIM_ATTEMPTS):
        if lv.claim(settings.state_dir, os.getpid()):
            claimed = True
            break
        if attempt + 1 < CLAIM_ATTEMPTS:
            sleep(CLAIM_RETRY_S)
    if not claimed:
        log("shell: another supervisor holds the pid file; exiting")
        return 0
    tick = 0

    def beat() -> bool:
        """Rewrite the heartbeat while the pid file still names us; False once it does not."""
        if not lv.owns(settings.state_dir, os.getpid()):
            return False
        try:
            lv.write_heartbeat(settings.state_dir, os.getpid(),
                               tick=tick, last_event=_last_event(settings))
        except OSError as exc:
            log(f"shell: heartbeat write failed: {exc}")
        return True

    try:
        while beat():
            with beating(beat):
                try:
                    run(settings)
                except Exception as exc:                                # noqa: BLE001
                    log(f"shell: levels.run failed: {exc}")
            tick += 1
            if not beat():
                break
            sleep(interval_s)
        log("shell: the pid file no longer names this supervisor; exiting")
    except KeyboardInterrupt:
        pass
    finally:
        lv.release(settings.state_dir)
    return 0
