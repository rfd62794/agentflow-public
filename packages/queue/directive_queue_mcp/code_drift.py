"""Scoped code drift between the HEAD a queue-MCP process loaded and the
checkout's HEAD now.

Two readers share this one definition (Overseer_Loop_Hardening_Directive):
the server's own `hello` heartbeat, which reports `code_drift` to the session
attached to it, and agentflow_loop.doctor's `_code_paths_differ`, which feeds
`queue_server_code_checks`. Whole-HEAD drift is constant - every queue status
write is a commit on main - so the scope is the code a queue MCP serves:
packages/ plus the dependency manifests. Bookkeeping-only drift never counts,
so it never advises a reconnect.

Everything is None-on-unknown like the existing probes: an unreachable sha or
a non-repo package answers "unknown" and never raises inside a heartbeat. The
`git` seam is injectable so tests never spawn a process.
"""

from __future__ import annotations

import os
import subprocess

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: The paths a queue MCP serves: every package it loaded plus the dependency
#: manifests that decide what its editable installs resolve. The `:(top)`
#: magic anchors each pathspec at the repo toplevel - callers pass the
#: package dir (a nested subdir of the checkout), and a bare `packages/`
#: pathspec resolves relative to that cwd, matching nothing and reporting
#: fresh code while main is commits ahead (2026-11-13 note).
CODE_PATHS = (":(top)packages/", ":(top)pyproject.toml", ":(top)uv.lock")


def _git(repo_dir, *args) -> tuple[int, str]:
    """One `git -C repo_dir <args>`: (returncode, stdout); (-1, "") when the
    process cannot even start - the probes are reports, never failures."""
    try:
        r = subprocess.run(["git", "-C", str(repo_dir), *map(str, args)],
                           capture_output=True, text=True, timeout=15,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    return r.returncode, r.stdout


def paths_differ(repo_dir, loaded, disk, *, git=None) -> bool | None:
    """`git diff --quiet <loaded> <disk>` over CODE_PATHS: True on real code
    drift, False on a bookkeeping-only diff, None when git cannot answer."""
    code, _ = (git or _git)(repo_dir, "diff", "--quiet", loaded, disk, "--", *CODE_PATHS)
    return {0: False, 1: True}.get(code)


def drift(repo_dir, loaded, disk, *, git=None) -> dict | None:
    """{"behind": n, "reconnect": "advised"|"no"}: the CODE_PATHS-scoped commit
    count in `loaded..disk` - hello's additive code_drift field. behind > 0
    means a reconnect loads newer code than the process serves; equal shas and
    bookkeeping-only drift both read "no". None when a sha is absent or git
    cannot answer - the caller renders that "unknown"."""
    if not loaded or not disk:
        return None
    if str(loaded) == str(disk):
        return {"behind": 0, "reconnect": "no"}
    code, out = (git or _git)(repo_dir, "rev-list", "--count",
                              f"{loaded}..{disk}", "--", *CODE_PATHS)
    if code != 0:
        return None
    try:
        behind = int((out or "").strip())
    except ValueError:
        return None
    return {"behind": behind, "reconnect": "advised" if behind else "no"}
