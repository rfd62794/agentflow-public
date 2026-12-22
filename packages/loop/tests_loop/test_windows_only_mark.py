"""The windows_only mark and the repo-root cleanliness check
(Cloud_Verify_Routing P1): a marked test must run on Windows and skip with a
`windows-only:` reason elsewhere - the cloud gate refuses any other skip.

The hook is exercised directly with fake items (no pytester): the same
`apply_windows_only` the conftest hook calls per item, with the platform
injected.
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from directive_queue_mcp import platform_skips


class _FakeItem:
    """The marker surface a pytest Item exposes to collection_modifyitems."""

    def __init__(self, marks=()):
        self.nodeid = "tests_loop/test_fake.py::test_fake"
        self.own_markers = list(marks)

    def get_closest_marker(self, name):
        for mark in reversed(self.own_markers):
            if mark.name == name:
                return mark
        return None

    def iter_markers(self, name=None):
        return iter(m for m in self.own_markers
                    if name is None or m.name == name)

    def add_marker(self, mark):
        self.own_markers.append(mark)


def _skip_reasons(item):
    return [m.kwargs.get("reason", "") for m in item.iter_markers("skip")]


def test_windows_only_item_skips_off_win32_with_the_contract_reason():
    item = _FakeItem([pytest.mark.windows_only(reason="needs CreateProcessW")])
    platform_skips.apply_windows_only(item, platform="linux")
    assert _skip_reasons(item) == ["windows-only: needs CreateProcessW"]


def test_windows_only_item_is_untouched_on_win32():
    item = _FakeItem([pytest.mark.windows_only(reason="needs CreateProcessW")])
    platform_skips.apply_windows_only(item, platform="win32")
    assert _skip_reasons(item) == []


def test_the_hook_visits_only_marked_items():
    plain = _FakeItem()
    marked = _FakeItem([pytest.mark.windows_only(reason="junctions")])
    platform_skips.pytest_collection_modifyitems(None, None, [plain, marked])
    assert _skip_reasons(plain) == []
    assert _skip_reasons(marked) == (
        [] if platform_skips.sys.platform == "win32"
        else ["windows-only: junctions"])


def test_a_marker_without_a_reason_is_a_collection_error():
    item = _FakeItem([pytest.mark.windows_only])
    with pytest.raises(pytest.UsageError):
        platform_skips.apply_windows_only(item, platform="linux")


def test_the_hook_is_idempotent():
    item = _FakeItem([pytest.mark.windows_only(reason="needs CreateProcessW")])
    platform_skips.apply_windows_only(item, platform="linux")
    platform_skips.apply_windows_only(item, platform="linux")
    assert _skip_reasons(item) == ["windows-only: needs CreateProcessW"]


# --- repo-root cleanliness -------------------------------------------------------


def test_repo_root_offenders_names_a_new_top_level_entry(tmp_path):
    # a fake root outside any repo: git check-ignore fails, so no ignore
    # filtering - the tool-owned set alone is exempt
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        baseline = platform_skips.snapshot_repo_root(root)
        (root / "state").mkdir()
        (root / ".pytest_cache").mkdir()
        assert platform_skips.repo_root_offenders(baseline, root) == ["state"]


def test_repo_root_offenders_is_empty_when_nothing_changed(tmp_path):
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        baseline = platform_skips.snapshot_repo_root(root)
        assert platform_skips.repo_root_offenders(baseline, root) == []


def test_check_repo_root_fails_the_session_and_names_the_entry(tmp_path,
                                                               monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        monkeypatch.setitem(platform_skips._SESSION, "root", root)
        monkeypatch.setitem(platform_skips._SESSION, "baseline", frozenset())
        (root / "x").mkdir()
        session = SimpleNamespace(exitstatus=pytest.ExitCode.OK)
        assert platform_skips.check_repo_root(session) == ["x"]
        assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
        assert platform_skips.offenders_seen() == ["x"]


def test_linux_platform_skips_list_is_in_sync_with_windows_only_markers():
    """docs/verify/linux_platform_skips.txt must stay in sync with every
    @pytest.mark.windows_only item in the repository."""
    import ast
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[3]
    skip_list = root / "docs" / "verify" / "linux_platform_skips.txt"
    assert skip_list.is_file(), "docs/verify/linux_platform_skips.txt is missing"
    files = []
    for path in sorted(root.glob("packages/*/tests_*/**/*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "windows_only":
                files.append(path.relative_to(root).as_posix())
                break
    assert files, "no windows_only test files found"
    # The parent's PYTEST_ADDOPTS is its own session's pin, never the nested
    # run's: under `agentflow verify` it carries `--basetemp=<the suite's live
    # basetemp>`, which the nested pytest would rm -rf (timing out at 60s and
    # pulling tmp dirs out from under running tests).
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "-p", "no:cacheprovider", "-m", "windows_only", *files],
        cwd=str(root), env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    collected = sorted(ln.strip() for ln in proc.stdout.splitlines() if "::" in ln)
    recorded = [ln.strip() for ln in skip_list.read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.strip().startswith("#")]
    assert recorded == collected

