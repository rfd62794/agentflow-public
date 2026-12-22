"""The queue-MCP launcher state file.

The launcher is the process a client holds; its state is therefore the one
place doctor can learn which server child is really serving. The file lives
under the install's state_dir, never in a checkout. Writes are atomic and
best-effort: state explains the proxy, it must never take the proxy down.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

FILE_NAME = "launcher_state.json"

FIELDS = ("pid", "child_pid", "child_sha", "good_sha", "pinned", "pinned_sha",
          "fast_exits", "streak_sha", "swaps", "last_swap_at", "launcher_sha",
          "last_error")


def path(state_dir) -> Path:
    return Path(state_dir) / FILE_NAME


def read(path_) -> dict:
    """The state object, or {} when absent/unreadable - unknown, never a crash."""
    try:
        data = json.loads(Path(path_).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def write(path_, state: dict) -> None:
    """Atomically replace the state file. Best-effort by design."""
    try:
        target = Path(path_)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n",
                       encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def update(path_, **fields) -> dict:
    """Merge fields into the stored state and return the merged object."""
    state = read(path_)
    state.update(fields)
    write(path_, state)
    return state
