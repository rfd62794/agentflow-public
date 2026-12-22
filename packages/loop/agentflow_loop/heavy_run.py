"""`agentflow heavy run` - admit one build or test suite through heavy_gate,
run it with the caller's console, and always hand the heavy lease back.

The logic lives outside the verb so tests drive every clock, sleep, RAM probe
and process launch with fakes. The command itself is never captured and never
goes through a shell: its stdin, stdout and stderr stay the caller's own.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

from agentflow_loop import heavy_gate, heavy_lease

LEASE_ENV = "AGENTFLOW_HEAVY_LEASE"
DEFAULT_WAIT_S = 1800.0
POLL_S = 15.0
USAGE = "usage: agentflow heavy run [--need-gb N] [--wait-s S] -- <command...>"


def _print(line: str, err) -> None:
    print(line, file=err if err is not None else sys.stderr)


def _creation_flags() -> int:
    """CREATE_NO_WINDOW only for a console-less parent (pythonw on Windows).

    A caller with a console keeps it: flags stay 0, so the child shares that
    console and its stdio and Ctrl-C reach the command unchanged. Without a
    console the child would otherwise open a visible window. 0 off Windows.
    """
    if os.name != "nt":
        return 0
    try:
        import ctypes
        has_console = bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:                                                   # noqa: BLE001
        return 0
    return 0 if has_console else subprocess.CREATE_NO_WINDOW


def _run_process(argv, *, env):
    """The real process runner: no capture, no shell, inherited standard streams."""
    return subprocess.run([str(a) for a in argv], env=env,
                          creationflags=_creation_flags()).returncode


def _exit_code(code) -> int:
    """subprocess uses -sig for a POSIX signal death; the shell-facing code is 128+sig."""
    rc = int(code)
    return 128 + (-rc) if rc < 0 else rc


def _nested_holder(settings, environ) -> bool:
    """True only when LEASE_ENV names the holder recorded in the lease file now.

    There is deliberately no liveness check here: the rule is byte-simple - an
    exact match against heavy_lease.read() is the inner run, anything else
    (including a value left over from an older parent) gates normally.
    """
    token = str(environ.get(LEASE_ENV) or "")
    if not token:
        return False
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return False
    try:
        current = heavy_lease.read(state_dir)
    except Exception:                                                   # noqa: BLE001
        return False
    return isinstance(current, dict) and current.get("holder") == token


def _admit_once(settings, holder, need_gb, *, log, free_ram, now, pid_alive,
                reclaim):
    return heavy_gate.admit(settings, kind="run", holder=holder, log=log,
                            free_ram=free_ram, now=now(), pid_alive=pid_alive,
                            reclaim=reclaim, need_gb=need_gb)


def _wait_for_admission(settings, holder, need_gb, wait_s, *, log, free_ram,
                        now, monotonic, sleep, pid_alive, reclaim):
    """Poll heavy_gate until it admits or the wait budget is spent.

    The first poll passes the caller's reclaim seam (None keeps heavy_gate's
    automatic-once behaviour); every later poll passes False, so a wait loop
    never turns into a repeated close-the-machine ladder.
    """
    deadline = monotonic() + max(0.0, float(wait_s))
    first = True
    while True:
        dec = _admit_once(settings, holder, need_gb, log=log, free_ram=free_ram,
                          now=now, pid_alive=pid_alive,
                          reclaim=reclaim if first else False)
        first = False
        if dec.ok:
            return dec, ""
        left = deadline - monotonic()
        if left <= 0:
            return dec, dec.reason
        sleep(min(POLL_S, left))


def run(argv, settings, *, need_gb=None, wait_s=DEFAULT_WAIT_S, err=None,
        log=None, free_ram=None, now=None, monotonic=None, sleep=None,
        pid_alive=None, runner=None, which=None, env=None, reclaim=None) -> int:
    """Admit `argv` through the heavy gate, run it, and return its exit code.

    Every external effect is a keyword seam. `env` is the environment mapping
    the command starts from; with the default None it is this process's own.
    A nested run (LEASE_ENV matches the current lease holder) skips admission
    and releases nothing - the outer run owns that lease.
    """
    argv = [str(a) for a in argv]
    if not argv:
        _print(USAGE, err)
        return 2

    err_stream = err if err is not None else sys.stderr
    log_line = log or (lambda line: print(line, file=err_stream))
    clock = now or time.time
    mono = monotonic or time.monotonic
    sleeper = sleep or time.sleep
    resolve = which or shutil.which
    launch = runner or _run_process
    base_env = dict(os.environ if env is None else env)
    holder = str(getattr(settings, "name", "") or "install")

    lease = ""
    try:
        if not _nested_holder(settings, base_env):
            dec, reason = _wait_for_admission(
                settings, holder, need_gb, wait_s, log=log_line,
                free_ram=free_ram, now=clock, monotonic=mono, sleep=sleeper,
                pid_alive=pid_alive, reclaim=reclaim)
            if not dec.ok:
                _print(reason, err_stream)
                return 75
            lease = dec.lease

        resolved = resolve(argv[0])
        if not resolved:
            _print(f"heavy run: command not found: {argv[0]}", err_stream)
            return 127

        command_env = dict(base_env)
        if lease:
            command_env[LEASE_ENV] = lease
        code = launch([resolved, *argv[1:]], env=command_env)
        return _exit_code(code)
    except KeyboardInterrupt:
        _print("heavy run: interrupted", err_stream)
        return 130
    finally:
        if lease:
            heavy_gate.release(settings, lease)
