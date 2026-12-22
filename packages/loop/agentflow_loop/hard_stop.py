"""A wall-clock hard stop for one pulse level, and the step journal behind the
slowest-steps line (Pulse_Level_Hard_Stop 2.2/2.3).

[pulse] level_budget_s only checks the clock at step boundaries: a step that
never returns (the 2026-10-08 stall - 3256 s inside flow's watch) holds every
later level hostage for the life of the process. levels.run() calls each level
through run_level(): the level runs in a daemon worker thread and the pulse
waits at most its [pulse] level_hard_stop_s for it. Past the limit the worker
is abandoned - the thread itself is never killed; it is a daemon - and after
[pulse] step_kill_grace_s the subprocesses it registered are tree-killed so a
hung child cannot hold pipes, locks or memory for hours. The level is logged,
rescheduled, and the pulse moves on.

The same worker/abandon mechanism bounds the flow level's individual tier-2
steps (levels._run_tier2): a step past its own budget is abandoned and recorded
on the level result as skipped_tier2 while every tier-1 step still runs.

Step names and durations come from tick_watchdog.note_step(): the worker
thread's thread-local journal there is this run's Journal and collects every
boundary the level code crosses - so a hard stop names the step it died in,
and a slow level names its slowest two steps. Thread-local because an
abandoned worker keeps running: a module global would let it write into
whatever level's journal came next.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from agentflow_loop import tick_watchdog

_LOG = logging.getLogger(__name__)
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: [pulse] step_kill_grace_s when a caller has no install settings in hand:
#: the timed-out worker gets this long to finish cleanly before its registered
#: subprocesses are tree-killed.
DEFAULT_STEP_KILL_GRACE_S = 30

#: [pulse] level_hard_stop_s defaults (config._pulse merges overrides over
#: these). A level not listed is never abandoned mid-run.
DEFAULT_HARD_STOP_S = {"liveness": 120, "flow": 300, "attention": 120,
                       "full": 300, "cloud": 120}

#: consecutive hard stops before the doctor names it (levels.json hard_stops)
FINDING_STREAK = 2

#: consecutive still-running skips before the doctor/digest name it
#: (levels.json skipped): one skip is the abandoned worker finishing late,
#: a run of them is a level that will never run again without a restart.
SKIP_FINDING = 3

#: the streak counts that raise the alarm (WP3): a level hitting one of these
#: sends one notifier line; a streak at/over DIGEST_STREAK keeps a
#: `hard stops:` row in the beat digest for as long as it persists.
ESCALATE_AT = (3, 12, 48, 288)
DIGEST_STREAK = 3


def _map(settings, key: str) -> dict:
    """One levels.json map ({...}: hard_stops, skipped); {} when the file is
    absent or malformed."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return {}
    try:
        data = json.loads((Path(state_dir) / "levels.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    got = data.get(key) if isinstance(data, dict) else None
    return got if isinstance(got, dict) else {}


def streaks(settings) -> dict:
    """levels.json's hard_stops map, {level: {streak, step, at, first_at}}."""
    return _map(settings, "hard_stops")


def skipped(settings) -> dict:
    """levels.json's skipped map, {level: {count, first_at, last_at}} - the
    passes a level lost because its previous worker was still alive."""
    return _map(settings, "skipped")


def escalation_line(level: str, rec: dict) -> str:
    """`level flow hard-stopped 12 times in a row at step watch since <at>` -
    the notifier line levels.run sends at each ESCALATE_AT count."""
    return (f"level {level} hard-stopped {rec.get('streak')} times in a row "
            f"at step {rec.get('step') or 'unknown'} "
            f"since {rec.get('first_at') or rec.get('at') or 'unknown'}")


def skip_escalation_line(level: str, rec: dict) -> str:
    """`level flow skipped 12 passes in a row - worker still running since
    <at>` - the notifier line levels.run sends at each ESCALATE_AT skip
    count: a permanently skipped level is the hard-stop freeze's blind spot."""
    return (f"level {level} skipped {rec.get('count')} passes in a row - "
            f"worker still running "
            f"since {rec.get('first_at') or 'unknown'}")


def digest_lines(settings) -> list[str]:
    """`hard stops: <level> x<N> at <step>` per level at/over DIGEST_STREAK -
    the beat digest's loud row for a repeat hang (WP3)."""
    out = []
    for level in sorted(streaks(settings)):
        rec = streaks(settings)[level]
        try:
            streak = int(rec.get("streak") or 0) if isinstance(rec, dict) else 0
        except (TypeError, ValueError):
            streak = 0
        if streak >= DIGEST_STREAK:
            step = rec.get("step") if isinstance(rec, dict) else None
            out.append(f"hard stops: {level} x{streak} at {step or 'unknown'}")
    for level in sorted(skipped(settings)):
        rec = skipped(settings)[level]
        try:
            count = int(rec.get("count") or 0) if isinstance(rec, dict) else 0
        except (TypeError, ValueError):
            count = 0
        if count >= SKIP_FINDING:
            out.append(f"skipped: {level} x{count} (worker still running)")
    # Flow_Watch_Step_Budget: the watch step's deferred phases and the queue
    # lane's deferred rows/sweeps get the same loud-row treatment at the same
    # streak the doctor finding fires (stall_checks' thresholds) - a run of
    # deferrals means the share never reaches that work, and the directive
    # names the digest as one of the places the debt must be visible.
    try:
        from agentflow_loop import stall_checks
        watch_streak = stall_checks.WATCH_SKIP_STREAK
        maint_streak = stall_checks.MAINT_SKIP_STREAK
    except Exception:                                            # noqa: BLE001
        watch_streak = maint_streak = 3
    rec = _map(settings, "skipped_watch")
    try:
        streak = int(rec.get("streak") or 0)
    except (TypeError, ValueError):
        streak = 0
    if streak >= watch_streak:
        names = sorted({str(r.get("step")) for r in rec.get("rows") or ()
                        if isinstance(r, dict) and r.get("step")})
        out.append(f"watch deferred: {', '.join(names) or 'phases'} x{streak}")
    rec = _map(settings, "maintenance_deferred")
    try:
        streak = int(rec.get("streak") or 0)
    except (TypeError, ValueError):
        streak = 0
    if streak >= maint_streak:
        items = [str(x) for x in
                 ((rec.get("rows") or []) + (rec.get("sweeps") or []))[:4]]
        out.append(f"queue deferred: {', '.join(items) or 'work'} x{streak}")
    return out


@dataclass
class ChildProcess:
    """One subprocess a worker spawned: its pid, the creation-time identity the
    kill path re-checks, and the Popen-ish object it came from."""
    pid: int
    started: float | None
    proc: object = None


class ChildRegistry:
    """The subprocesses one run_level worker registered. Thread-shared on
    purpose: the worker keeps spawning after its hard stop while the pulse
    thread is the one reaping, so every mutation goes through the lock."""

    def __init__(self):
        self._lock = threading.Lock()
        self._children: dict[int, ChildProcess] = {}

    def add(self, child: ChildProcess) -> None:
        with self._lock:
            self._children[child.pid] = child

    def remove(self, pid: int) -> None:
        with self._lock:
            self._children.pop(pid, None)

    def snapshot(self) -> list[ChildProcess]:
        with self._lock:
            return list(self._children.values())

    def kill_children(self) -> list[int]:
        """Tree-kill every registered child whose pid still proves to be the
        process that registered it. Best-effort: one bad child never stops the
        rest, and nothing here raises."""
        killed = []
        for child in self.snapshot():
            if _kill_child_tree(child):
                killed.append(child.pid)
            elif (child.started is None and child.pid > 0
                  and not (child.proc is not None and _process_done(child.proc))):
                _LOG.warning("hard-stop: start time unknown for pid %s; "
                             "child left running", child.pid)
        return killed


#: The active registries, innermost last. run_level copies the caller's stack
#: into the worker thread it spawns, so a subprocess spawned inside a nested
#: step worker is registered both on that step and on the level worker around
#: it - an outer hard stop can reap what an inner abandon left behind.
_child_registries = threading.local()

#: The step kill grace nested run_level calls inherit. levels.run installs the
#: install's configured value on its worker; queue-row run_level calls several
#: layers below it therefore need no settings plumbing of their own.
_step_context = threading.local()


def _registry_stack() -> list[ChildRegistry]:
    stack = getattr(_child_registries, "stack", None)
    if stack is None:
        stack = []
        _child_registries.stack = stack
    return stack


def _proc_started(pid: int) -> float | None:
    """The queue runner's read-only creation-time probe, lazily imported like
    the loop's other queue reads; unreadable is None and never fatal."""
    try:
        from directive_queue_mcp.runner import _proc_started as probe
        return probe(int(pid))
    except Exception:                                                   # noqa: BLE001
        return None


def _pid_alive(pid: int, started: float | None = None) -> bool:
    """pid_alive plus start-time identity, lazily imported; any probe failure
    answers False so a doubtful pid is left alone."""
    try:
        from directive_queue_mcp.runner import pid_alive as probe
        return bool(probe(int(pid), started))
    except Exception:                                                   # noqa: BLE001
        return False


def register_child(proc) -> ChildProcess:
    """Register one just-started Popen with every active worker registry and
    return its kill record. Outside a run_level worker the record still comes
    back - the subprocess timeout path uses it even with no outer reaper."""
    try:
        pid = int(getattr(proc, "pid", 0) or 0)
    except (TypeError, ValueError):
        pid = 0
    started = None
    for attr in ("proc_started", "started"):
        value = getattr(proc, attr, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            started = float(value)
            break
    if started is None and pid > 0:
        started = _proc_started(pid)
    child = ChildProcess(pid=pid, started=started, proc=proc)
    for registry in list(_registry_stack()):
        registry.add(child)
    return child


def unregister_child(child: ChildProcess | None) -> None:
    """Drop a finished child from the active registries. A still-live one stays
    registered so an abandoned worker's reaper can still find it."""
    if child is None:
        return
    for registry in list(_registry_stack()):
        registry.remove(child.pid)


def _kill_tree(pid: int) -> None:
    """Kill a process AND its children - the store.py shape: Windows taskkill
    walks the tree; POSIX children are in their own session/group. Best-effort,
    never raises.

    The POSIX group kill only fires when the pid leads its own process group
    (run_process's start_new_session). A child registered from a Popen that
    shares a group - perhaps the supervisor's own - gets a plain pid kill, so
    the reaper can never take the pulse or its --serve supervisor with it."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                           timeout=15, creationflags=_NO_WINDOW)
        elif os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except Exception:                                                   # noqa: BLE001
        pass


def _process_done(proc) -> bool:
    try:
        return proc.poll() is not None
    except Exception:                                                   # noqa: BLE001
        return False


def _identity_alive(child: ChildProcess) -> bool:
    """True only while the pid still belongs to the process that registered it
    (pid + creation time, kill.py's discipline). No readable identity, no kill."""
    if child is None or child.pid <= 0 or child.started is None:
        return False
    if child.proc is not None and _process_done(child.proc):
        return False
    return _pid_alive(child.pid, child.started)


def _kill_child_tree(child: ChildProcess) -> bool:
    """One best-effort tree kill after pid identity re-verification. False means
    the identity did not prove the child or the kill boundary itself failed."""
    try:
        if not _identity_alive(child):
            return False
        _kill_tree(child.pid)
        return True
    except Exception as exc:                                            # noqa: BLE001
        try:
            _LOG.warning("hard-stop child kill failed for pid %s: %s",
                         getattr(child, "pid", "?"), exc)
        except Exception:                                               # noqa: BLE001
            pass
        return False


def run_process(argv: list[str], *, timeout_s, input_data=None, text: bool = False,
                encoding: str | None = None, errors: str | None = None,
                env: dict | None = None, creationflags: int = 0,
                cwd=None) -> subprocess.CompletedProcess:
    """Popen + communicate(timeout=), with the expiry killing the whole tree.

    This is directive_queue_mcp.store._git_run's shape without its git-specific
    environment: POSIX children start in their own session so the kill can take
    the group, and every child is registered with the active hard-stop worker
    before communicate starts. TimeoutExpired is re-raised after the kill so
    the calling seam keeps its old failure shape."""
    kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
          "stdin": subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
          "env": env, "start_new_session": os.name != "nt"}
    if cwd is not None:
        kw["cwd"] = cwd
    if text:
        kw["text"] = True
    if encoding is not None:
        kw["encoding"] = encoding
    if errors is not None:
        kw["errors"] = errors
    # Always hidden (test_no_popups): CREATE_NO_WINDOW rides on whatever
    # flags the seam passed, so a caller that forgot it cannot flash a console.
    proc = subprocess.Popen(argv, creationflags=creationflags | _NO_WINDOW, **kw)
    child = register_child(proc)
    try:
        out, err = proc.communicate(input=input_data, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        if not _kill_child_tree(child) and not _process_done(proc):
            # No proven identity (no /proc on macOS, or the creation-time probe
            # failed): the tree kill refused. The live, unreaped Popen still
            # proves the pid is ours - a pid cannot be recycled before it is
            # reaped - so the direct child is killed through the Popen itself.
            if child.started is None:
                _LOG.warning("hard-stop: start time unknown for pid %s; "
                             "killing the direct child only", child.pid)
            try:
                proc.kill()
            except Exception:                                           # noqa: BLE001
                pass
        try:
            proc.wait(timeout=10)
        except Exception:                                               # noqa: BLE001
            pass
        raise
    finally:
        if _process_done(proc):
            unregister_child(child)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


class Journal:
    """The step boundaries one level crosses, timestamped on the run clock.

    tick_watchdog.note_step calls journal.note(step) while the journal is
    installed. A level that never notes a boundary still has the "start" mark,
    which is also the step a hard stop names when nothing was reached.
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._marks: list[tuple[str, float]] = [("start", clock())]

    def note(self, step: str) -> None:
        self._marks.append((str(step), self._clock()))

    def last_step(self) -> str:
        return self._marks[-1][0]

    def durations(self, end: float) -> list[tuple[str, float]]:
        """[(step, seconds it spanned)] in order; the last step closes at `end`."""
        marks = self._marks + [("_end", end)]
        return [(marks[i][0], marks[i + 1][1] - marks[i][1])
                for i in range(len(marks) - 1)]


@dataclass
class Outcome:
    """What run_level saw: the level's value, its raised exception, or a
    timeout. `step` is the last boundary the journal saw ("start" before the
    first note_step), `elapsed_s` the wall-clock run time and `steps` the
    per-step durations the slowest-steps line reads. `worker` is the spawned
    worker shell - levels.run keeps it so the next pass can tell whether an
    abandoned level is still running instead of stacking a second worker."""
    value: object = None
    error: BaseException | None = None
    timed_out: bool = False
    step: str = "start"
    elapsed_s: float = 0.0
    steps: list = field(default_factory=list)
    worker: object = None


class _Worker:
    """The daemon-thread shell run_level waits on. join's timeout IS the hard
    stop; a False return means the level is still running and is abandoned -
    the thread lives on, doing no harm the process would wait on."""

    def __init__(self, target):
        self._thread = threading.Thread(target=target, daemon=True)
        self._thread.start()

    def wait(self, timeout_s) -> bool:
        """True when the worker finished inside timeout_s (None: wait forever)."""
        self._thread.join(timeout_s)
        return not self._thread.is_alive()


def _spawn(target) -> _Worker:
    return _Worker(target)


def _kill_grace(value) -> float:
    """A non-negative grace in seconds: explicit when given, otherwise the
    current worker's inherited value, otherwise the install-schema default."""
    if value is None:
        value = getattr(_step_context, "kill_grace_s", DEFAULT_STEP_KILL_GRACE_S)
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return float(DEFAULT_STEP_KILL_GRACE_S)


def run_level(fn, *, timeout_s=None, clock=time.monotonic, spawn=None,
              kill_grace_s=None, reap_children: bool = True) -> Outcome:
    """Run fn() in a worker, waiting at most timeout_s (missing or <= 0: no cap).

    The journal installs on the worker thread (tick_watchdog's journal slot is
    thread-local), so a worker abandoned mid-run keeps writing to its own
    already-reported journal and can never touch the NEXT level's. `spawn` and
    `clock` are the test seams; production gets a daemon thread and
    time.monotonic. On a timeout the worker is still abandoned, never killed;
    after kill_grace_s its registered subprocess trees are killed instead.

    reap_children=False is the detach contract (directive section 3.5, the
    pulse's doctor_findings): a timed-out worker is abandoned with no grace
    wait and no kill, and its subprocesses are registered with no reaper at
    all - neither this call's nor any enclosing worker's - so they keep their
    own timeouts even when an outer level is later hard-stopped.
    """
    journal = Journal(clock)
    children = ChildRegistry()
    # A detached worker's children are invisible to every reaper: the stack
    # its body sees holds neither this call's registry nor the caller's.
    worker_registries = [*_registry_stack(), children] if reap_children else []
    grace = _kill_grace(kill_grace_s)
    box: dict = {}
    missing = object()

    def target():
        tick_watchdog._journal.current = journal
        previous_stack = getattr(_child_registries, "stack", missing)
        previous_grace = getattr(_step_context, "kill_grace_s", missing)
        _child_registries.stack = list(worker_registries)
        _step_context.kill_grace_s = grace
        try:
            box["value"] = fn()
        except BaseException as exc:                          # noqa: BLE001
            box["error"] = exc
        finally:
            tick_watchdog._journal.current = None
            if previous_stack is missing:
                try:
                    del _child_registries.stack
                except AttributeError:
                    pass
            else:
                _child_registries.stack = previous_stack
            if previous_grace is missing:
                try:
                    del _step_context.kill_grace_s
                except AttributeError:
                    pass
            else:
                _step_context.kill_grace_s = previous_grace

    try:
        timeout = float(timeout_s) if timeout_s is not None else 0.0
    except (TypeError, ValueError):
        timeout = 0.0
    worker = (spawn or _spawn)(target)
    done = worker.wait(timeout if timeout > 0 else None)

    end = clock()
    elapsed = max(0.0, end - journal._marks[0][1])
    steps = journal.durations(end)
    step = journal.last_step()
    if not done and not reap_children:
        return Outcome(timed_out=True, step=step, elapsed_s=elapsed,
                       steps=steps, worker=worker)
    if not done:
        if grace > 0:
            try:
                worker.wait(grace)       # a clean exit may still finish; it stays timed out
            except Exception as exc:                            # noqa: BLE001
                _LOG.warning("hard-stop grace wait failed: %s", exc)
        try:
            children.kill_children()
        except Exception as exc:                                # noqa: BLE001
            _LOG.warning("hard-stop child reaping failed: %s", exc)
        return Outcome(timed_out=True, step=step, elapsed_s=elapsed,
                       steps=steps, worker=worker)
    if "error" in box:
        return Outcome(error=box["error"], step=step, elapsed_s=elapsed,
                       steps=steps, worker=worker)
    return Outcome(value=box.get("value"), step=step, elapsed_s=elapsed,
                   steps=steps, worker=worker)


def doctor_checks(settings) -> list[tuple[bool, str]]:
    """`level <name> hard-stopped twice at step <step>` once a level has been
    abandoned twice in a row (levels.json's "hard_stops" streak map, written
    by levels.run), and `level <name> skipped <n> passes in a row` once a
    level's still-running worker has eaten SKIP_FINDING passes (the "skipped"
    map). A level that returns - even failing - clears its streak, so the
    rows name real hangs, not ordinary errors."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return []
    try:
        data = json.loads((Path(state_dir) / "levels.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    hard = data.get("hard_stops") if isinstance(data, dict) else None
    out = []
    if isinstance(hard, dict):
        for level in sorted(hard):
            rec = hard[level]
            try:
                streak = int(rec.get("streak") or 0) if isinstance(rec, dict) else 0
            except (TypeError, ValueError):
                streak = 0
            if streak >= FINDING_STREAK:
                step = rec.get("step") if isinstance(rec, dict) else None
                out.append((False, f"level {level} hard-stopped twice at step "
                                   f"{step or 'unknown'}"))
    skips = data.get("skipped") if isinstance(data, dict) else None
    if isinstance(skips, dict):
        for level in sorted(skips):
            rec = skips[level]
            try:
                count = int(rec.get("count") or 0) if isinstance(rec, dict) else 0
            except (TypeError, ValueError):
                count = 0
            if count >= SKIP_FINDING:
                out.append((False, f"level {level} skipped {count} passes in a "
                                   f"row - previous worker still running"))
    return out
