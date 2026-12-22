"""The repo guard tests every scoped verify tier carries (verify_tier's helper).

A scoped pytest tier (`test-only`, `targeted`) runs only one package's tests,
so a diff could break a repo-wide invariant the scoped suite never collects.
These helpers name the repo's guard tests - the GUARD_TEST_NAMES convention
read from the verified head's tree (the checkout on disk as the fallback),
plus `[verify] guard_tests` - and union them into the scoped targets without
collecting any file twice. The docs/skip tiers carry no guards: a docs-shaped
diff cannot trip them. Kept apart from verify_tier.py for the size ratchet.
"""

from __future__ import annotations

import fnmatch
from pathlib import Path

# Repo-wide invariant guards. They are deliberately a small convention set -
# popup-spawn, architecture/import-contract/size-ratchet and CLI-surface
# tests - with [verify] guard_tests as the per-repo extension point.
GUARD_TEST_NAMES = ("test_architecture.py", "test_cli_lazy.py",
                    "test_no_popups.py")
_GUARD_ROOTS = ("tests", "tests_*", "packages/*/tests", "packages/*/tests_*")

def _clean_targets(targets) -> list[str]:
    """Pytest targets as repo-relative POSIX strings, blanks and exact
    duplicates removed while order is kept."""
    if isinstance(targets, str):
        targets = [targets]
    out = []
    for target in targets or []:
        text = str(target).strip().replace("\\", "/")
        if text and text not in out:
            out.append(text)
    return out


def _is_guard_path(rel: str) -> bool:
    """True when repo-relative POSIX `rel` is a GUARD_TEST_NAMES file directly
    inside one of the _GUARD_ROOTS test directories (segment-wise, so a `*`
    never spans a `/` - the same shape Path.glob matches)."""
    parts = rel.split("/")
    if parts[-1] not in GUARD_TEST_NAMES:
        return False
    for root_pattern in _GUARD_ROOTS:
        pattern = root_pattern.split("/")
        if len(pattern) == len(parts) - 1 and all(
                fnmatch.fnmatchcase(part, pat)
                for part, pat in zip(parts, pattern)):
            return True
    return False


def head_guard_tests(git, repo_root, head_ref) -> list[str] | None:
    """The conventional guard tests in the verified head's tree, sorted - the
    tree the suite actually runs, not whatever the lane checkout holds. None
    when the tree cannot be listed (the caller falls back to the checkout)."""
    try:
        code, out = git(repo_root, "ls-tree", "-r", "--name-only", head_ref)
    except Exception:                                            # noqa: BLE001
        return None
    paths = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if code != 0 or not paths:
        return None
    return sorted({p for p in paths if _is_guard_path(p)})


def discovered_guard_tests(repo_root) -> list[str]:
    """The repo's conventional guard tests, repo-relative and sorted.

    A guard is one of GUARD_TEST_NAMES in a root or package test directory;
    repos that do not carry a guard simply contribute nothing, so the
    convention is portable across the workspace. This reads the checkout on
    disk; classify() prefers head_guard_tests() and falls back to this."""
    root = Path(repo_root)
    found = set()
    for root_pattern in _GUARD_ROOTS:
        for name in GUARD_TEST_NAMES:
            for path in root.glob(f"{root_pattern}/{name}"):
                if path.is_file():
                    found.add(path.relative_to(root).as_posix())
    return sorted(found)


def _loaded_verify_config(settings):
    """The [verify] table from the lane's settings, or a fail-soft config
    load when the caller has none. Config must never make the gate fail."""
    if settings is not None:
        return getattr(settings, "verify", None)
    try:
        from agentflow_loop import config
        return getattr(config.load(), "verify", None)
    except Exception:                                            # noqa: BLE001
        return None


def configured_guard_tests(repo: str, settings=None) -> list[str]:
    """This repo's configured guard pytest targets.

    The per-repo form is a table keyed by the repo name classify() receives
    (the lane's repo identity, not the checkout folder - a junction or
    worktree checkout can carry another folder name):

        [verify.guard_tests.AgentFlow]
        tests = ["packages/core/tests_core/test_architecture.py"]

    or equivalently `guard_tests = { AgentFlow = [...] }`. A flat
    `[verify] guard_tests = [...]` list is workspace-wide: it applies to
    EVERY repo the lane verifies, so name only paths every repo carries (a
    missing path fails that repo's scoped run). Unknown types and other
    repos' entries contribute nothing."""
    verify_cfg = _loaded_verify_config(settings)
    if not isinstance(verify_cfg, dict):
        return []
    raw = verify_cfg.get("guard_tests")
    if isinstance(raw, dict):
        entry = raw.get(str(repo))
        if isinstance(entry, dict):
            entry = entry.get("tests")
    else:
        entry = raw
    if isinstance(entry, (list, tuple, str)):
        return _clean_targets(entry)
    return []


def guard_tests_for(repo_root, repo: str, settings=None,
                    discovered=None) -> list[str]:
    """Convention-discovered guards first (`discovered` when the caller read
    them from the verified head, else the checkout on disk), then this repo's
    configured extras."""
    if discovered is None:
        discovered = discovered_guard_tests(repo_root)
    return _clean_targets([*discovered,
                           *configured_guard_tests(repo, settings)])


def _target_path(target: str) -> str:
    """The filesystem part of a pytest target (a nodeid's `::` tail dropped)."""
    return target.split("::", 1)[0].rstrip("/")


def _target_covers(covering: str, target: str) -> bool:
    """True when pytest target `covering` already collects `target`: a directory
    covers what is underneath it, and a whole-file target covers its nodeids."""
    covering_path, target_path = _target_path(covering), _target_path(target)
    if not covering_path or not target_path:
        return False
    if covering_path == target_path:
        return covering == target or "::" not in covering
    return target_path.startswith(covering_path + "/")


def union_test_targets(base_targets, guard_tests) -> list[str]:
    """Base scoped targets unioned with guards, with collection duplicates
    removed. A package test dir therefore covers guard files inside it, while
    guards in other packages remain explicit targets."""
    out = []
    for target in _clean_targets([*(base_targets or []), *(guard_tests or [])]):
        if any(_target_covers(existing, target) for existing in out):
            continue
        out = [existing for existing in out if not _target_covers(target, existing)]
        out.append(target)
    return out
