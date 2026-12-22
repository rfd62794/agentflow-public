"""Shared seam: run a command with a timeout that kills the whole process tree.

`subprocess.run(..., timeout=...)` only kills its direct child. On Windows, when that
child is `cmd.exe` (`shell=True`), `TimeoutExpired`'s cleanup calls `proc.kill()`, which
terminates only `cmd.exe` - not whatever it spawned. A grandchild (`uv run pytest` ->
`pytest.exe` -> `python`) inherited the stdout/stderr pipe handles and keeps them open,
so `subprocess.run`'s post-kill `communicate()` blocks until that grandchild exits on
its own.

Live incident, 2026-09-26: `precheck.py`'s `DEFAULT_TIMEOUT_S=1800` fired at ~13:46, but
the tick (`pythonw -m agentflow_loop.cli tick`) stayed blocked holding `tick.lock` from
13:10 until the controller killed the pytest tree by hand at 13:55 - the whole laptop
pulse (dispatch, maintenance) was frozen for about 45 minutes.

`run_killing_tree` replaces the `subprocess.run(..., timeout=...)` pattern everywhere a
loop/queue seam runs an install- or directive-supplied command: `Popen` +
`communicate(timeout=...)`, and on `TimeoutExpired`, kill the *whole* tree (Windows:
`taskkill /PID <pid> /T /F`; POSIX: the process was started with `start_new_session=True`
so the tree is one process group, killed with `os.killpg`), then a bounded second
`communicate()` to drain whatever partial output is already buffered.
"""

from __future__ import annotations

import os
import subprocess

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_DRAIN_TIMEOUT_S = 10
_OUTPUT_TAIL_CHARS = 4000


def run_killing_tree(command, cwd=None, *, shell: bool = True, env=None,
                      timeout: float, creationflags: int = 0,
                      on_spawn=None, job=None) -> tuple[int | str, str]:
    """Run `command`; on a timeout, kill its whole process tree, not just the child.

    Returns `(returncode, combined stdout+stderr)` on a normal exit, or
    `("timeout", "timed out after Ns; process tree killed" [+ a tail of any partial
    output])` when it had to be killed. `command` is a string when `shell=True` (the
    contract every existing caller here already uses), an argv list otherwise.

    `on_spawn` is the resource sampler's hook (Agent_Resource_Tracking): called
    once with the live Popen right after launch - never waited on, never allowed
    to raise into the run.

    `job` is the suite governor's Job Object (Verify_Suite_Governor): created
    before the Popen so a failed create costs the run nothing, assigned right
    after launch (normal creation + immediate assign - no CREATE_SUSPENDED),
    so the root's whole tree rides the job's caps. A create/assign that fails
    leaves an unjobbed run, exactly as before; the object itself stays
    fail-soft and this seam never learns whether it worked.
    """
    popen_kwargs: dict = dict(
        cwd=str(cwd) if cwd else None, shell=shell, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL,
    )
    if os.name != "nt":
        # One process group for the whole tree, so a POSIX timeout can killpg it.
        popen_kwargs["start_new_session"] = True

    if job is not None:
        try:
            job.create()
        except Exception:                                                # noqa: BLE001
            pass            # unjobbed degrade: the run itself is untouched
    proc = subprocess.Popen(command, creationflags=creationflags | _NO_WINDOW, **popen_kwargs)
    if job is not None:
        try:
            job.assign(proc)
        except Exception:                                                # noqa: BLE001
            pass
    if on_spawn is not None:
        try:
            on_spawn(proc)
        except Exception:                                                # noqa: BLE001
            pass            # the sampler is evidence, never part of the run's result
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, (out or "") + (err or "")
    except subprocess.TimeoutExpired:
        pass

    _kill_tree(proc)
    try:
        out, err = proc.communicate(timeout=_DRAIN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # Draining didn't finish either - give up on the pipes rather than hang again.
        out, err = "", ""
    partial = ((out or "") + (err or "")).strip()
    note = f"timed out after {timeout}s; process tree killed"
    if partial:
        note += f": {partial[-_OUTPUT_TAIL_CHARS:]}"
    return "timeout", note


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill `proc` and everything it spawned, however deep."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True, creationflags=_NO_WINDOW,
        )
    else:
        import signal
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)  # SIGKILL doesn't exist on Windows
        try:
            os.killpg(os.getpgid(proc.pid), sigkill)
        except (ProcessLookupError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
