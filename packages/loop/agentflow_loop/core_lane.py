"""The lane host: one small process shell every deterministic-core lane runs on
(docs/architecture/deterministic-core.md P1, Core_Lane_Split_Directive WP1).

A lane is a named loop of steps. The host owns what is the same for every lane
and nothing else: the single-flight lock `<state_dir>/lanes/<name>.lock`, the
heartbeat `<name>.heartbeat.json`, a per-step wall-clock deadline (the
hard_stop worker-abandon mechanism), a resume cursor `<name>.cursor.json` and an
exception fence. No lane calls another lane: state in, state out.

Identity: the lock and every heartbeat carry the process start time (`started`,
mirrored as `proc_started`), so `core stop` and the watchdog only ever act on a
pid they can prove is still this process. The heartbeat also carries `at`
(mirrored as `beat_at`), `step` and `step_started`; a lane may add fields
through its `extra` hook (the verify lane's `oldest_request_age_s`).

Nothing here starts, restarts or supervises a lane - that stays with the
supervisor and the watchdog. No model call anywhere. Every clock, sleep, pid
check and worker spawn is a parameter so tests run on fakes and temp dirs.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from agentflow_loop import hard_stop, state

#: [core] flag that hands a tick step to its lane (all default off).
FLAGS = {"janitor": "janitor_lane", "verify": "verify_lane"}
#: Lanes `core up` knows by name whose process is not built yet: name -> why.
UNBUILT = {"runner": "runner lane not built yet"}
#: A heartbeat this old reads as hung (three missed 60 s beats, as core_up).
STALE_AFTER_S = 3 * 60
#: Seconds between heartbeat rewrites during a long step or the idle wait.
BEAT_S = 30.0
#: The lock never goes stale by age - only a dead or reused pid frees it.
_NEVER_STALE_S = 10 ** 9
#: Heartbeat keeps beating this long past a step's deadline (abandon grace).
_BEAT_GRACE_S = 60.0


def owns(settings, name: str, *, pid_alive=None) -> bool:
    """True when the tick should SKIP lane `name`'s step: its [core] flag is on AND
    the lane's lock names a live process proven by pid + start time. The flag is the
    master switch (off = today's behaviour); a missing, unreadable, start-less, dead
    or recycled lock - or any error - means the lane is not running, so the tick
    runs the step and nothing silently stops when a lane fails to start or dies."""
    flag = FLAGS.get(name)
    core = getattr(settings, "core", None) or {}
    if not (flag and isinstance(core, dict) and core.get(flag, False)):
        return False
    try:
        pid, started = state._read_lock(lock_path(settings.state_dir, name))
        if pid is None or started is None:
            return False
        return bool(state._pid_alive(pid, started, pid_alive))
    except Exception:                                                   # noqa: BLE001
        return False


def lane_dir(state_dir) -> Path:
    return Path(state_dir) / "lanes"


def lock_path(state_dir, name: str) -> Path:
    return lane_dir(state_dir) / f"{name}.lock"


def heartbeat_path(state_dir, name: str) -> Path:
    return lane_dir(state_dir) / f"{name}.heartbeat.json"


def cursor_path(state_dir, name: str) -> Path:
    return lane_dir(state_dir) / f"{name}.cursor.json"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, sort_keys=True))
    os.replace(tmp, path)


def read_json(path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_heartbeat(state_dir, name: str, *, now: float | None = None):
    """(record, age_s, stale) of a lane's heartbeat; (None, None, False) when
    absent. `stale` = older than STALE_AFTER_S - what the watchdog and `core
    status` report as hung."""
    rec = read_json(heartbeat_path(state_dir, name))
    if rec is None:
        return None, None, False
    try:
        beat = datetime.fromisoformat(str(rec.get("beat_at") or rec.get("at")))
    except (TypeError, ValueError):
        return rec, None, False
    if beat.tzinfo is None:
        beat = beat.replace(tzinfo=timezone.utc)
    age = max(0.0, (time.time() if now is None else now) - beat.timestamp())
    return rec, age, age >= STALE_AFTER_S


@dataclass(frozen=True)
class Step:
    """One unit of lane work: `fn()` runs on a worker thread and must be
    abandonable (it may be left running past `deadline_s`). It returns None or a
    small dict that is folded into the cursor."""
    name: str
    fn: Callable[[], object]
    deadline_s: float


class LaneHost:
    def __init__(self, state_dir, name: str, steps, *, interval_s: float,
                 clock=time.time, mono=time.monotonic, sleep=time.sleep,
                 log=None, pid_alive=None, spawn=None, extra=None,
                 pid: int | None = None, proc_started=None):
        self.state_dir = Path(state_dir)
        self.name = name
        self.steps = list(steps)
        self.interval_s = interval_s
        self.clock, self.mono, self.sleep = clock, mono, sleep
        self.log = log or (lambda line: None)
        self.pid_alive = pid_alive
        self.spawn = spawn
        self.extra = extra
        self.pid = os.getpid() if pid is None else pid
        self._proc_started = proc_started
        self.step = "starting"
        self.step_started = self.clock()
        self._abandoned: dict = {}          # step name -> still-running worker

    # --- identity, lock, heartbeat, cursor ---------------------------------

    def started(self):
        if self._proc_started is not None:
            return self._proc_started() if callable(self._proc_started) \
                else self._proc_started
        return state._self_started()

    def claim(self) -> bool:
        """Take the lane's single-flight lock. False when a live process of the
        same name already holds it (pid + start time proved); a dead or reused
        pid's lock is reclaimed."""
        path = lock_path(self.state_dir, self.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    pid, started = state._read_lock(path)
                    if pid is not None and state._pid_alive(pid, started, self.pid_alive):
                        return False
                    path.unlink()
                except (FileNotFoundError, OSError):
                    pass
                continue
            os.write(fd, json.dumps({"pid": self.pid, "started": self.started()}).encode())
            os.close(fd)
            return True
        return False

    def owns_lock(self) -> bool:
        try:
            return state._read_lock(lock_path(self.state_dir, self.name))[0] == self.pid
        except OSError:
            return False

    def release(self) -> None:
        """Drop the lock and heartbeat, only while they still name this process
        (a successor's files are left alone)."""
        if not self.owns_lock():
            return
        for path in (heartbeat_path(self.state_dir, self.name),
                     lock_path(self.state_dir, self.name)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def beat(self) -> bool:
        """Rewrite the heartbeat while the lock still names this process."""
        if not self.owns_lock():
            return False
        now = self.clock()
        started = self.started()
        rec = {"name": self.name, "pid": self.pid, "started": started,
               "proc_started": started, "step": self.step,
               "step_started": _iso(self.step_started),
               "at": _iso(now), "beat_at": _iso(now)}
        if self.extra is not None:
            try:
                rec.update(self.extra(now) or {})
            except Exception as exc:                                    # noqa: BLE001
                self.log(f"extra heartbeat fields failed: {exc}")
        try:
            _atomic_write(heartbeat_path(self.state_dir, self.name), rec)
        except OSError as exc:
            self.log(f"heartbeat write failed: {exc}")
        return True

    def load_cursor(self) -> dict:
        return read_json(cursor_path(self.state_dir, self.name)) or {}

    def save_cursor(self, **fields) -> None:
        cur = self.load_cursor()
        cur.update(fields)
        cur["at"] = _iso(self.clock())
        try:
            _atomic_write(cursor_path(self.state_dir, self.name), cur)
        except OSError as exc:
            self.log(f"cursor write failed: {exc}")

    # --- the loop ------------------------------------------------------------

    def _enter(self, step: str) -> None:
        self.step, self.step_started = step, self.clock()
        self.beat()

    def run_step(self, step: Step) -> str:
        """One step under its deadline: "done", "abandoned" (still running past
        the deadline - never killed), "error" (raised: logged, fenced) or
        "busy" (its previous abandoned worker has not finished - not stacked)."""
        old = self._abandoned.get(step.name)
        if old is not None:
            if not old.wait(0):
                self.log(f"step {step.name}: previous run still going; skipped")
                return "busy"
            del self._abandoned[step.name]
        from agentflow_loop import shell_launcher
        self._enter(step.name)
        with shell_launcher.beating(self.beat, ceiling_s=step.deadline_s + _BEAT_GRACE_S,
                                    every_s=BEAT_S):
            out = hard_stop.run_level(step.fn, timeout_s=step.deadline_s,
                                      clock=self.mono, spawn=self.spawn)
        if out.timed_out:
            self._abandoned[step.name] = out.worker
            self.log(f"step {step.name}: past its {int(step.deadline_s)}s deadline "
                     f"(at {out.step}); abandoned")
            result, detail = "abandoned", {}
        elif out.error is not None:
            self.log(f"step {step.name}: raised {type(out.error).__name__}: {out.error}")
            result, detail = "error", {"error": f"{type(out.error).__name__}: {out.error}"}
        else:
            result = "done"
            detail = out.value if isinstance(out.value, dict) else {}
        self.save_cursor(step=step.name, result=result, detail=detail)
        return result

    def run_pass(self) -> list[str]:
        """Every step once, resuming after the cursor's last step."""
        names = [s.name for s in self.steps]
        last = self.load_cursor().get("step")
        first = (names.index(last) + 1) % len(names) if last in names else 0
        order = self.steps[first:] + self.steps[:first]
        results = []
        for step in order:
            results.append(self.run_step(step))
        self._enter("idle")
        return results

    def nap(self, seconds: float) -> bool:
        """Sleep `seconds` in beat-sized slices; False once the lock is lost."""
        left = seconds
        while left > 0:
            step = min(BEAT_S, left)
            self.sleep(step)
            left -= step
            if not self.beat():
                return False
        return True

    def serve(self, *, max_passes: int | None = None) -> int:
        """Claim, then pass/nap until the lock is lost (or max_passes). A held
        lock is a no-op exit 0 (same idempotence as `pulse --serve`)."""
        if not self.claim():
            self.log("another process holds this lane's lock; exiting")
            return 0
        passes = 0
        try:
            self._enter("starting")
            while max_passes is None or passes < max_passes:
                try:
                    self.run_pass()
                except Exception as exc:                                # noqa: BLE001
                    self.log(f"pass raised {type(exc).__name__}: {exc}")
                passes += 1
                if max_passes is not None and passes >= max_passes:
                    break
                if not self.nap(self.interval_s):
                    self.log("the lock no longer names this lane; exiting")
                    break
        except KeyboardInterrupt:
            pass
        finally:
            self.release()
        return 0
