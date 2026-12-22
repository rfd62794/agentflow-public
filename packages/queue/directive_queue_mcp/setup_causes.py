"""Setup-failure cause classes for provision_worktree's single retry.

One pure function, no I/O: classify() reads a failed step's FULL output and
names the retryable cause class, or None for fail-closed. The classifier
reads the whole output, never the RunnerError tail: the real error usually
sits above a trailing `help:` line, which is all the last-line tail kept.
runner._setup_cause delegates here so existing callers and tests keep
working.

2026-10-06 evidence (Dispatch_Setup_Hardening_Directive): the NTFS
per-file hard-link cap (Windows error 1142, ~1023 links) also surfaces as
`... supports. (os error 1142)` - no `failed to hardlink` text - so the
cap is recognised three ways: the uv verb, the error number, and the
`too many links` phrasing. The socket reset keeps its three markers.
"""

from __future__ import annotations


def classify(output: str) -> str | None:
    """The retryable cause class of a failed step's full output, or None."""
    low = (output or "").lower()
    if ("failed to hardlink" in low or "os error 1142" in low
            or "too many links" in low):
        return "setup-hardlink"
    if "10054" in low or "connection reset" in low or "forcibly closed" in low:
        return "setup-network"
    return None
