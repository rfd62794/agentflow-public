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

import pytest

from agentflow_free import call_meta, client


@pytest.fixture(autouse=True)
def _egress_stub():
    """client.ask fails closed with no egress hook; the free package's tests
    register an identity stub so the existing ask() tests keep their shape.
    The boundary's own tests set the hook explicitly. The loop package
    registers the real scrubber (agentflow_loop.free_egress). call_meta's
    token-scrub hook is cleared the same way - a neighbour suite's
    registration must not leak in either direction."""
    client.set_egress(lambda text, settings=None: str(text))
    call_meta.set_token_scrub(None)
    yield
    client.set_egress(None)
    call_meta.set_token_scrub(None)
