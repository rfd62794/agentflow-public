"""Install-isolation fixtures shared by every package's tests.

pytest only loads conftest.py files at or below confcutdir, which defaults to
the rootdir. When a package dir becomes the rootdir (its pyproject carrying
[tool.pytest.ini_options], a --rootdir/--confcutdir flag, or an ini-file
fallback) the checkout-root conftest never loads and these two guards silently
stop running — on a live install AGENTFLOW_CONFIG then resolves the real
agentflow.toml and relay.peer resolution reaches the running hub
(Standalone_Package_Tests_Hermetic, 44 leakage failures observed 2026-10-02/03
on personal-laptop). Living in directive_queue_mcp — always installed in the
workspace venv — makes them importable from any conftest regardless of which
dir pytest picks: each package's own conftest does

    from directive_queue_mcp.testing import (  # noqa: F401 - fixtures
        _no_install_config,
        _no_live_fastpath_peers,
    )

and the scrub runs for `uv run pytest packages/<x>` under any rootdir.
"""

import pytest

# The background-helper guard (recording stubs + leak detector) lives beside
# this module for the same rootdir-independence reason; conftests pull both
# sets of names through this one import block.
from directive_queue_mcp.platform_skips import (  # noqa: F401 - re-exported
    apply_windows_only,
    pytest_collection_modifyitems,
)
from directive_queue_mcp.testing_guard import (  # noqa: F401 - re-exported
    _background_helper_guard,
    helper_launches,
    pytest_configure,
    pytest_sessionfinish,
    pytest_sessionstart,
    pytest_terminal_summary,
    pytest_testnodedown,
    register_markers,
)
from directive_queue_mcp.testing_leaks import (  # noqa: F401 - re-exported
    _helper_leak_detector,
)


@pytest.fixture(autouse=True)
def _no_install_config(tmp_path, monkeypatch):
    """Every test starts with AGENTFLOW_CONFIG naming a file that does not exist.
    Unset is NOT hermetic: config.load, mailbox_cli.resolve, setup.run,
    memory's service_config, the statusline and the queue package's own
    readers (via directive_queue_mcp.config.REPO_CONFIG) all treat unset as
    "use the checkout's own agentflow.toml" - the developer's real, gitignored
    install whenever the suite runs in a live checkout (2026-10-01:
    test_evidence read `claude-cloud` as the verifier). A missing file reads
    as "no install". Package conftests must not delenv it (root autouse runs
    first, so a delenv there would undo this); a test that needs a config
    setenv's its own, and one exercising the unset fallback delenv's it and
    points REPO_ROOT (loop) / config.REPO_CONFIG (queue) at a temp dir."""
    missing = tmp_path / "no-agentflow.toml"
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(missing))
    try:
        from directive_queue_mcp import config as queue_config
    except ImportError:
        return
    # A test may delenv the var to exercise the unset path; REPO_CONFIG must
    # read "no install" there too or the live checkout's toml leaks in.
    monkeypatch.setattr(queue_config, "REPO_CONFIG", missing)


@pytest.fixture(autouse=True)
def _no_live_fastpath_peers(monkeypatch):
    """Queue writes, update pushes and approve all talk to fast-path peers
    (relay.announce / relay.peer_views), and those read the live install's
    AGENTFLOW_CONFIG - on an install, an unguarded test would POST a fake event
    to the real sibling. Every package's tests share this guard: peer resolution
    without an explicit `env` finds nobody. Tests of the relay itself pass their
    own env and get the real resolution; tests of an emitter capture
    relay.announce directly."""
    try:
        from directive_queue_mcp import relay
    except ImportError:
        return
    real = relay._fastpath_peers
    monkeypatch.setattr(relay, "_fastpath_peers",
                        lambda env=None: real(env) if env is not None else [])
