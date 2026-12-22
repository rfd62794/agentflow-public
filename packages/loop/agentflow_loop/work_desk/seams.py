"""The real seams. Every outside read the work desk makes goes through one of these
callables, so the collectors are tested with fakes and `--no-network` is one flag:

    git(repo, *args)   -> (returncode, stdout)  local git only; --no-optional-locks, never fetch
    gh(*args)          -> stdout or None        the only network seam (skipped under --no-network)
    read_text(path)    -> str or None           a file, UTF-8 with replacement
    scan(workspace)    -> queue rows            the queue's workspace scanner
    discover(workspace)-> [Path]                the repos the queue itself would scan
    now()              -> aware datetime
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
GIT_TIMEOUT_S = 30


@dataclass
class Seams:
    git: Callable
    gh: Callable
    read_text: Callable
    scan: Callable
    discover: Callable
    now: Callable


def _git(repo, *args) -> tuple[int, str]:
    """(rc, stdout); (-1, "") when git cannot start or outlives its bound. No fetch, no
    index write: --no-optional-locks keeps `status` from rewriting .git/index."""
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *map(str, args)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S,
                           creationflags=_NO_WINDOW, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, r.stdout or ""


def _read_text(path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _scan(workspace) -> list:
    from directive_queue_mcp import scanner
    return scanner.scan_workspace(Path(workspace))


def _discover(workspace) -> list:
    from directive_queue_mcp import scanner
    return scanner.discover_repos(Path(workspace))


def real(*, network: bool = True) -> Seams:
    """Production seams. Without the network the gh seam answers None for everything,
    which every caller already treats as "not looked up"."""
    if network:
        from agentflow_board.prs import _gh
        gh = _gh
    else:
        gh = lambda *_a, **_k: None                                   # noqa: E731
    return Seams(git=_git, gh=gh, read_text=_read_text, scan=_scan,
                 discover=_discover, now=lambda: datetime.now().astimezone())
