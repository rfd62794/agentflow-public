"""Tree-wide Windows priority ceiling for harness-launched work.

Launch-time creation flags are not enough for a pytest tree: uv's venv
trampoline relaunches the real interpreter, and that relaunch empirically
loses the inherited class (docs/notes/2026-11-06-verify-workers-escape-
below-normal.md). This module owns the post-launch half: walk the tree the
harness itself launched and demote only members whose class is above the
ceiling. It never raises a process: a member already at IDLE stays IDLE, so
the suite governor's stronger demotion is never undone.

Everything is fail-soft and injectable. Tests pass a fake kernel32 and fake
tree readers; no test needs to change a real process's priority. POSIX is a
documented no-op, matching verify_setup_env's launch-flag posture.
"""

from __future__ import annotations

import os
import threading

from agentflow_loop.verify_gov_job import (
    ABOVE_NORMAL_PRIORITY_CLASS, BELOW_NORMAL_PRIORITY_CLASS,
    HIGH_PRIORITY_CLASS, IDLE_PRIORITY_CLASS, NORMAL_PRIORITY_CLASS,
    REALTIME_PRIORITY_CLASS)

# The enforcer must recognize the higher classes it exists to demote, even
# though verify_gov_job's operator-facing launch map intentionally omits them.
PRIORITY_CLASSES = {"realtime": REALTIME_PRIORITY_CLASS,
                    "high": HIGH_PRIORITY_CLASS,
                    "above_normal": ABOVE_NORMAL_PRIORITY_CLASS,
                    "normal": NORMAL_PRIORITY_CLASS,
                    "below_normal": BELOW_NORMAL_PRIORITY_CLASS,
                    "idle": IDLE_PRIORITY_CLASS}

DEFAULT_INTERVAL_S = 2.0


def class_for(name) -> int | None:
    """The Windows class for a lowercase priority name; None when unknown."""
    return PRIORITY_CLASSES.get(str(name or "").strip().lower())


def cap_tree_priority(pids, ceiling_class, *, k32=None) -> int:
    """Demote every process in `pids` whose class is above `ceiling_class`.

    This is the ceiling mode of verify_gov_job's existing tree-priority
    actuator, not a second implementation: access-denied/exited members are
    skipped, a member already at or below the ceiling (IDLE is below
    BELOW_NORMAL) is left alone, and the call can never raise priority.
    """
    from agentflow_loop import verify_gov_job
    return verify_gov_job.set_tree_priority(pids, ceiling_class, k32=k32,
                                            ceiling=True)


def _default_tree_pids():
    from agentflow_loop import resource_sampler_io
    return resource_sampler_io.default_readers().tree_pids


class TreePriorityEnforcer:
    """A daemon thread re-applying a priority ceiling while one tree runs.

    `start(proc_or_pid)` is the same shape resource_sampler.Sampler uses.
    `finish()` stops the thread briefly and never raises. `enforce_once` is the
    unit-testable step: one tree snapshot, one cap pass.
    """

    def __init__(self, *, priority="below_normal",
                 interval_s: float = DEFAULT_INTERVAL_S, tree_pids=None,
                 cap_tree=None, sleeper=None):
        self.ceiling = class_for(priority)
        self.interval_s = float(interval_s)
        self._tree_pids = tree_pids
        self._cap_tree = cap_tree or cap_tree_priority
        self._sleeper = sleeper
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.scans = 0
        self.capped = 0

    def enforce_once(self, root_pid) -> int:
        """Cap the current descendants of `root_pid`; the count demoted."""
        if self.ceiling is None:
            return 0
        try:
            tree = self._tree_pids
            if tree is None:
                tree = self._tree_pids = _default_tree_pids()
            pids = list(tree(int(root_pid)))
            if not pids:
                return 0
            changed = int(self._cap_tree(pids, self.ceiling) or 0)
        except Exception:                                                # noqa: BLE001
            return 0
        self.scans += 1
        self.capped += changed
        return changed

    def start(self, proc) -> None:
        """Start enforcing under the launched root; failures are a no-op."""
        if self.ceiling is None:
            return
        try:
            pid = int(getattr(proc, "pid", proc))
            self._thread = threading.Thread(target=self._run, args=(pid,),
                                            daemon=True)
            self._thread.start()
        except Exception:                                                # noqa: BLE001
            self._thread = None

    def _run(self, root_pid: int) -> None:
        try:
            wait = self._sleeper or self._stop.wait
            while not self._stop.is_set():
                self.enforce_once(root_pid)
                if wait(max(0.0, self.interval_s)):
                    break
        except Exception:                                                # noqa: BLE001
            pass

    def finish(self, timeout_s: float = 2.0) -> None:
        try:
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout_s)
        except Exception:                                                # noqa: BLE001
            pass


def enforcer_for(priority, **kwargs) -> TreePriorityEnforcer | None:
    """The enforcer for a lowered launch class, or None for normal/POSIX.

    Only `below_normal` and `idle` get enforcement: `normal` is the explicit
    opt-out verify already documents, and this harness never lifts any tree.
    """
    if os.name != "nt" or class_for(priority) not in (
            BELOW_NORMAL_PRIORITY_CLASS, IDLE_PRIORITY_CLASS):
        return None
    return TreePriorityEnforcer(priority=priority, **kwargs)
