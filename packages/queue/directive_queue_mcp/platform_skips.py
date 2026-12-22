"""Platform-honest test marks: `windows_only` and the repo-root cleanliness check.

Cloud_Verify_Routing_Directive P1: the suite must run green on Linux with every
skip carrying a `windows-only:` reason - a plain skipif reason or a runtime
pytest.skip is an unexplained skip and the cloud merge gate refuses the record.
`@pytest.mark.windows_only(reason=...)` is the contract: on Windows the mark is
a no-op and the test runs; elsewhere the conftest hook adds a
`windows-only: <reason>` skip at collection so `-rs` output is honest by
construction. A marker with no reason is a UsageError, never a silent skip.

The same module owns the repo-root cleanliness check: the suite must leave the
invocation directory as it found it - a test that drops `x/` or `state/`
relative to CWD polluted the checkout (commit 1739a0ed5 committed both).
`note_repo_root` snapshots top-level names at session start, `check_repo_root`
fails the session when a new entry appears - ignoring the tool-owned set and
anything `git check-ignore` already ignores, per the directive's own rule.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

#: Every skip reason a platform-marked test produces carries this prefix.
SKIP_PREFIX = "windows-only: "

#: Top-level entries a run may legitimately create - never pollution.
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_TOOL_OWNED = frozenset({".pytest_cache", "__pycache__", ".venv", ".git",
                         ".ruff_cache"})


def apply_windows_only(item, platform=None) -> None:
    """Add the `windows-only:` skip to a windows_only-marked item off win32.

    Idempotent: the hook lands in more than one conftest in a full run, so a
    second pass sees the skip mark it already added and returns. `platform` is
    injectable so the mark's own tests exercise both arms without faking
    sys.platform process-wide."""
    marker = item.get_closest_marker("windows_only")
    if marker is None:
        return
    reason = marker.kwargs.get("reason") or (marker.args[0] if marker.args else None)
    if not reason or not str(reason).strip():
        raise pytest.UsageError(
            f"windows_only requires a non-empty reason ({item.nodeid})")
    if any(str((m.kwargs or {}).get("reason", "")).startswith(SKIP_PREFIX)
           for m in item.iter_markers("skip")):
        return
    if (platform or sys.platform) != "win32":
        item.add_marker(pytest.mark.skip(reason=SKIP_PREFIX + str(reason)))


def pytest_collection_modifyitems(session, config, items) -> None:
    """Skip `windows_only` items off win32 with the contract reason. Imported
    into each tests_* conftest that holds a marked test (same pattern as the
    helper-guard hooks, so the mark works under any rootdir)."""
    for item in items:
        apply_windows_only(item)


# --- repo-root cleanliness ------------------------------------------------------

#: Set once at session start (first call wins - the hook lands in several
#: conftests), checked at session finish.
_SESSION = {"root": None, "baseline": frozenset(), "offenders": []}


def snapshot_repo_root(root) -> frozenset:
    """The top-level names in `root` - one scandir, the session baseline."""
    return frozenset(e.name for e in os.scandir(root))


def _git_ignored(root, names) -> frozenset:
    """The subset of `names` git already ignores under `root`. Empty on any
    failure - git missing or not a repo excuses nothing. The root itself must
    be the checkout: a temp dir merely nested below one still answers true for
    every name when a parent ignores the temp tree, which would excuse any
    pollution there."""
    if not (Path(root) / ".git").exists():
        return frozenset()
    try:
        out = subprocess.run(
            ["git", "check-ignore", "--stdin"], cwd=str(root),
            input="\n".join(sorted(names)), capture_output=True, text=True,
            timeout=15, creationflags=_NO_WINDOW)
    except Exception:                                               # noqa: BLE001
        return frozenset()
    return frozenset(out.stdout.split())


def repo_root_offenders(baseline, root) -> list:
    """New top-level entries under `root` since `baseline`, minus the
    tool-owned set and anything git ignores. Sorted for a stable report."""
    new = snapshot_repo_root(root) - set(baseline) - _TOOL_OWNED
    return sorted(new - _git_ignored(root, new)) if new else []


def note_repo_root(root=None) -> None:
    """The session baseline: the earliest snapshot wins, so pollution created
    after session start is always caught at finish."""
    if _SESSION["root"] is None:
        _SESSION["root"] = Path(root) if root else Path.cwd()
        _SESSION["baseline"] = snapshot_repo_root(_SESSION["root"])


def check_repo_root(session=None) -> list:
    """Fail the session when a new top-level entry appeared under the recorded
    root; offenders are kept for the terminal summary to name."""
    root = _SESSION["root"]
    if root is None:
        return []
    offenders = repo_root_offenders(_SESSION["baseline"], root)
    _SESSION["offenders"] = offenders
    if offenders and session is not None:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    return offenders


def offenders_seen() -> list:
    return list(_SESSION["offenders"])
