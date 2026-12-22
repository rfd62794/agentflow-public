"""The repo's default branch, for the cloud prompt's `Base branch:` line.

Not every repo is on main (example-lab is on master), so a hard-coded "main"
tells the cloud session to branch from, and diff against, a ref that does not
exist. Resolution order: the checkout's cached origin/HEAD, then the remote's
own answer (`ls-remote --symref`), then FALLBACK. Never raises.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

FALLBACK = "main"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_SYMREF = re.compile(r"^ref:\s+refs/heads/(\S+)\s+HEAD\s*$", re.MULTILINE)


def _git(root: Path, *args: str, timeout: float):
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
            creationflags=_NO_WINDOW, timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired):
        return None


def default_branch(repo_root) -> str:
    """The default branch of the checkout at repo_root, else "main"."""
    root = Path(repo_root)
    if not (root / ".git").exists():
        return FALLBACK
    out = _git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD",
               timeout=15)
    if out is not None and out.returncode == 0:
        name = out.stdout.strip()
        if name.startswith("origin/") and len(name) > len("origin/"):
            return name[len("origin/"):]
    out = _git(root, "ls-remote", "--symref", "origin", "HEAD", timeout=20)
    if out is not None and out.returncode == 0:
        match = _SYMREF.search(out.stdout or "")
        if match:
            return match.group(1)
    return FALLBACK
