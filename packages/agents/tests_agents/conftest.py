import subprocess
from pathlib import Path

import pytest

# Install isolation under any rootdir: the checkout-root conftest is outside
# confcutdir when this package dir is the pytest rootdir, so the scrub loads
# from here - see directive_queue_mcp.testing.
from directive_queue_mcp.testing import (  # noqa: F401 - fixtures
    _background_helper_guard,
    _helper_leak_detector,
    _no_install_config,
    _no_live_fastpath_peers,
    helper_launches,
    pytest_configure,
    pytest_sessionfinish,
    pytest_sessionstart,
    pytest_terminal_summary,
    pytest_testnodedown,
)


def run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


# The real install's agentflow.toml must never leak into a test: it carries
# [agents] lanes and budget sources that would change what the seams see. The
# shared _no_install_config points AGENTFLOW_CONFIG at a missing file;
# deleting the variable here would fall back to the checkout's own config.


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "ws" / "DemoRepo"
    (root / "docs" / "directives").mkdir(parents=True)
    run_git(tmp_path, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    run_git(root, "add", ".")
    run_git(root, "commit", "-q", "-m", "init")
    # A real bare origin, like tests_queue's: a -> Review write verifies the
    # branch is on the remote, so the lane pushes its note branch first.
    # file:// keeps the fetch and the push offline.
    bare = tmp_path / "origin.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    run_git(root, "remote", "add", "origin", str(bare))
    run_git(root, "push", "-q", "-u", "origin", "main")
    return root
