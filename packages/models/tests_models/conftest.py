"""Install isolation for this package's tests, under any pytest rootdir.

The checkout-root conftest is outside confcutdir when a package dir becomes
the pytest rootdir; pulling the shared fixtures here keeps AGENTFLOW_CONFIG
pointed at a missing file and fast-path peer resolution cut on every
invocation - see directive_queue_mcp.testing.
"""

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
