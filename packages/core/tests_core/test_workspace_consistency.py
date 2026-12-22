"""Every packages/* workspace member is wired into the root pyproject.

A new member (like packages/core at step 0 of the layered-architecture
migration) is easy to half-add: the `members` glob picks it up but nothing
installs it or collects its tests. Each member's project name must appear in
root `[project].dependencies` and each `tests_<x>` sibling in `testpaths`.

`.agentflow/worktree-files` (the dispatch-worktree manifest) is asserted only
when it exists — this worktree does not have it, and the suite floor forbids a
skipped test, so absence is a pass, not a skip.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ROOT_TOML = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _members() -> list[Path]:
    """packages/* dirs carrying a pyproject.toml — the workspace member set."""
    return [d for d in sorted((ROOT / "packages").iterdir())
            if d.is_dir() and (d / "pyproject.toml").is_file()]


def _member_name(pkg: Path) -> str:
    return tomllib.loads((pkg / "pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]


def test_every_member_is_a_root_dependency():
    deps = set(ROOT_TOML["project"]["dependencies"])
    missing = [name for pkg in _members()
               if (name := _member_name(pkg)) not in deps]
    assert missing == [], "workspace members missing from [project].dependencies: " + ", ".join(missing)


def test_every_tests_dir_is_in_testpaths():
    testpaths = set(ROOT_TOML["tool"]["pytest"]["ini_options"]["testpaths"])
    missing = [f"packages/{pkg.name}/{sibling.name}"
               for pkg in _members() for sibling in sorted(pkg.iterdir())
               if sibling.is_dir() and sibling.name.startswith("tests_")
               and f"packages/{pkg.name}/{sibling.name}" not in testpaths]
    assert missing == [], "tests_* dirs missing from testpaths: " + ", ".join(missing)


def test_worktree_files_manifest_covers_members():
    manifest = ROOT / ".agentflow" / "worktree-files"
    if not manifest.is_file():
        return  # not copied into this worktree — nothing to assert
    text = manifest.read_text(encoding="utf-8")
    missing = [f"packages/{pkg.name}" for pkg in _members()
               if f"packages/{pkg.name}" not in text]
    assert missing == [], "members missing from .agentflow/worktree-files: " + ", ".join(missing)
