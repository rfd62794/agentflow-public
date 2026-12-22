"""Dispatch_Setup_Hardening_Directive: the pure setup-failure classifier.

setup_causes.classify is the one place the recognised retryable causes live;
runner._setup_cause delegates to it. The hard-link cap is recognised all
three ways it has surfaced (the uv verb, the bare error number, and the
`too many links` phrasing), the socket reset keeps its three markers, and
empty or unrelated output has no cause.
"""

from directive_queue_mcp import setup_causes


def test_hardlink_class_covers_the_uv_verb():
    assert setup_causes.classify("failed to hardlink file from A to B") == "setup-hardlink"


def test_hardlink_class_covers_the_bare_error_number():
    """The 2026-10-06 death line: the cap surfaced as `os error 1142` with no
    `failed to hardlink` text, so the old classifier never recognised it."""
    out = "Downloading cpython-3.12\nerror: supports. (os error 1142)"
    assert setup_causes.classify(out) == "setup-hardlink"


def test_hardlink_class_covers_too_many_links_case_insensitive():
    assert setup_causes.classify("Too Many Links") == "setup-hardlink"


def test_network_class_covers_the_socket_reset_markers():
    assert setup_causes.classify("error: 10054") == "setup-network"
    assert setup_causes.classify("connection reset by peer") == "setup-network"
    assert setup_causes.classify("forcibly closed by the remote host") == "setup-network"


def test_empty_and_unrelated_output_have_no_cause():
    assert setup_causes.classify("") is None
    assert setup_causes.classify("network unreachable") is None


def test_runner_setup_cause_delegates_to_the_module():
    """runner._setup_cause stays the callable existing tests and callers use,
    but its answer is the module's - one table owns the recognised strings."""
    from directive_queue_mcp import runner
    assert runner._setup_cause("(os error 1142)") == "setup-hardlink"
    assert runner._setup_cause("no match here") is None
