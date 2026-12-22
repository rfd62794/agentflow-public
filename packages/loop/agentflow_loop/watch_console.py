"""`agentflow watch` needs a real terminal, but this venv's python.exe is a
pythonw copy on purpose (GUI subsystem, so hidden scheduled tasks never flash a
console) - under it sys.stdin/sys.stdout are None and Textual cannot open a
driver. `plan` decides run / relaunch / refuse from facts handed in as
parameters (pure - no os/sys reads, so tests need no Windows); `ensure_console`
gathers the real facts and acts. A relaunch spawns the sibling
python-console.exe with AGENTFLOW_WATCH_RELAUNCHED=1 so a still-console-less
child refuses instead of looping.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

RELAUNCHED_ENV = "AGENTFLOW_WATCH_RELAUNCHED"
CONSOLE_EXE = "python-console.exe"
CLI_ARGS = ("-m", "agentflow_loop.cli")


@dataclass(frozen=True)
class Plan:
    """What ensure_console should do: `run` (a console exists, carry on),
    `relaunch` (re-exec `argv`), or `refuse` (print `message`, exit 2)."""
    action: str                     # "run" | "relaunch" | "refuse"
    argv: tuple = ()
    message: str = ""


def _usable(stream) -> bool:
    """A std stream Textual could drive: present, and isatty() answers without
    raising (pythonw's streams are None; a stream whose isatty() raises is just
    as dead)."""
    if stream is None:
        return False
    try:
        stream.isatty()
    except Exception:                                               # noqa: BLE001
        return False
    return True


def _console_sibling(executable: str) -> Path:
    """python-console.exe next to the interpreter that is running us."""
    return Path(executable).with_name(CONSOLE_EXE)


def _refuse_message(executable: str) -> str:
    """The exact one-line command to type, built from the venv path we know."""
    return (f"no console for the HUD - run this in a terminal: "
            f"{_console_sibling(executable)} -m agentflow_loop.cli watch")


def plan(*, stdin, stdout, platform, executable, argv_tail, relaunched,
         exists) -> Plan:
    """Decide run / relaunch / refuse. `exists` says python-console.exe sits
    next to `executable`; `argv_tail` is the CLI's own args (watch plus flags)."""
    if platform != "win32" or (_usable(stdin) and _usable(stdout)):
        return Plan("run")
    if not relaunched and exists:
        console = _console_sibling(executable)
        return Plan("relaunch", argv=(str(console), *CLI_ARGS, *argv_tail))
    return Plan("refuse", message=_refuse_message(executable))


def ensure_console(argv_tail: list[str], *, run=subprocess.run) -> int | None:
    """Thin actor: gather the real facts, act on plan(). None means run the HUD
    in this process; an int is the final exit code (the relaunched child's, or
    2 on refuse)."""
    decided = plan(stdin=sys.__stdin__, stdout=sys.__stdout__,
                   platform=sys.platform, executable=sys.executable,
                   argv_tail=list(argv_tail),
                   relaunched=bool(os.environ.get(RELAUNCHED_ENV)),
                   exists=_console_sibling(sys.executable).is_file())
    if decided.action == "run":
        return None
    if decided.action == "refuse":
        err = sys.__stderr__
        if _usable(err):
            print(decided.message, file=err)
        return 2
    env = dict(os.environ)
    env[RELAUNCHED_ENV] = "1"
    # CREATE_NEW_CONSOLE: this process has no console, so hidden_children's
    # Popen wrapper would force CREATE_NO_WINDOW onto a flag-less spawn - the
    # child would be console-less too, hit the relaunched guard and refuse.
    # The wrapper leaves an explicit console flag untouched, and the new window
    # is the child's own terminal (an AttachConsole(-1) child would share the
    # input buffer with the still-running shell and fight it for keystrokes).
    done = run(list(decided.argv), env=env,
               creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    return getattr(done, "returncode", done)
