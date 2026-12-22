"""The controller's environment, minus the controller's own virtualenv.

Dispatches are started from `uv run` inside a controller repo, which puts that
repo's .venv on PATH and sets VIRTUAL_ENV. An agent that inherits it runs the
WRONG interpreter in the target repo: on 2026-09-19 a PhantomArbiter dispatch
died because `python` resolved to DirectiveQueueMCP's venv, which lacked the test
plugins PhantomArbiter needs, and the agent went looking for a better interpreter
until a refused shell loop ended the run.
"""

from __future__ import annotations

import os

_DROP = ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONPATH")

#: The browser no-op a harness child must not run a real browser behind -
#: the same pair directive_queue_mcp.runner.NO_BROWSER_ENV exports for
#: dispatches (Chrome_Watchdog 2026-10-11). Kept as a literal rather than
#: imported: this package is self-contained and the queue package may not be
#: installed beside it.
_NO_BROWSER = {
    "BROWSER": "cmd /c exit 0" if os.name == "nt" else "true",
    "AIDER_DETECT_URLS": "false",
}


def is_venv_path(entry: str, venv: str | None) -> bool:
    low = entry.replace("/", "\\").lower()
    if venv and low.startswith(venv.replace("/", "\\").lower()):
        return True
    return "\\.venv\\" in low or low.endswith("\\.venv")


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _DROP}
    env.update(_NO_BROWSER)
    venv = os.environ.get("VIRTUAL_ENV")
    if env.get("PATH"):
        keep = [p for p in env["PATH"].split(os.pathsep) if p and not is_venv_path(p, venv)]
        env["PATH"] = os.pathsep.join(keep)
    return env
