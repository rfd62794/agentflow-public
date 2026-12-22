"""Canary for the install-isolation scrub (Standalone_Package_Tests_Hermetic).

config.install_name() re-reads AGENTFLOW_CONFIG on every call, so it answers
"" only while the scrub is pointing the var at a missing file. When a package
dir becomes pytest's rootdir the checkout-root conftest is outside confcutdir
and never loads - on a live install the real install name leaks in here and
this test fails. It must pass under every rootdir once each package's own
conftest pulls the shared isolation fixtures.
"""

from directive_queue_mcp import config


def test_install_name_is_unconfigured():
    assert config.install_name() == ""
