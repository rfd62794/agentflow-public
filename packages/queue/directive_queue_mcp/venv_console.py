"""Undo the pythonw swap of a worktree venv's python.exe (PR #661 regression).

PR #661 replaced a worktree venv's `Scripts/python.exe` with a copy of
`pythonw.exe` (keeping the original as `python-console.exe`). pythonw has no
std handles, so any test that spawns a subprocess without explicit stdio dies
with `OSError: [WinError 6] The handle is invalid`. The console-window problem
the swap targeted is covered by the hidden-desktop spawn and CREATE_NO_WINDOW
helpers instead (2026-10-10). This module only repairs venvs already swapped.
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger(__name__)


def _same_file(a: Path, b: Path) -> bool:
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def restore_venv_console(venv_dir: Path) -> bool:
    """Copy python-console.exe back over python.exe when python.exe is the
    pythonw image. Idempotent; True only when it repaired something. Never
    raises. Junctioned/symlinked venvs (the main checkout's) are left alone."""
    venv = Path(venv_dir)
    if venv.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(str(venv)):
        return False
    scripts = venv / "Scripts"
    python = scripts / "python.exe"
    pythonw = scripts / "pythonw.exe"
    console = scripts / "python-console.exe"
    if not (console.is_file() and pythonw.is_file()):
        return False
    if python.exists() and not _same_file(python, pythonw):
        return False
    try:
        shutil.copy2(console, python)
    except OSError as exc:
        log.warning("venv console restore failed for %s: %s", python, exc)
        return False
    return True
