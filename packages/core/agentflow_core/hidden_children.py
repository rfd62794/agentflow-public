"""Hide the console windows of subprocesses started by a console-less Python.

On Windows a console-subsystem child (git, gh, uv, python.exe) started by a
process with no console, without CREATE_NO_WINDOW, gets a fresh, VISIBLE
console window. Background AgentFlow jobs (scheduled tick/pulse, MCP servers,
verify pytest runs) run under the pythonw image, so they have no console and
every such spawn flashed a window ("git terminal window spam"). Passing
CREATE_NO_WINDOW call by call never converged; `install()` makes it the default
for the whole process instead, by wrapping `subprocess.Popen.__init__`.

No-op off Windows and in any process that owns a console (interactive terminals
behave exactly as before). Callers that pass CREATE_NEW_CONSOLE, DETACHED_PROCESS
or CREATE_NO_WINDOW themselves are left untouched. Idempotent and never raises.

This file is stdlib-only on purpose: agentflow_loop.hidden_children_guard copies
it verbatim into a venv's site-packages as `_agentflow_hidden_children.py` so a
`.pth` line can load it at interpreter start, before the editable-install paths
that make `agentflow_core` importable have been added.
"""
import os
import subprocess

MODULE_NAME = "_agentflow_hidden_children"


def _has_console() -> bool:
    import ctypes
    return bool(ctypes.windll.kernel32.GetConsoleWindow())


def install() -> bool:
    """Wrap Popen so children default to CREATE_NO_WINDOW. True only when this
    call installed the wrapper; False when it was not needed or already there."""
    try:
        if os.name != "nt":
            return False
        if _has_console():
            return False
        orig = subprocess.Popen.__init__
        if getattr(orig, "_agentflow_hidden", False):
            return False
        explicit = (subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS
                    | subprocess.CREATE_NO_WINDOW)

        def __init__(self, *args, **kwargs):
            # creationflags is args[13] (after self); a caller passing it
            # positionally owns it.
            if len(args) < 14:
                flags = kwargs.get("creationflags", 0) or 0
                if not flags & explicit:
                    kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
            return orig(self, *args, **kwargs)

        __init__._agentflow_hidden = True
        subprocess.Popen.__init__ = __init__
        return True
    except Exception:
        return False
