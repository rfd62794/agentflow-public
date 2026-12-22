"""The commit-message trailer requirements of docs/STANDARDS.md as a pure
library (Commit_And_Timestamp_Standards_Directive).

`missing_trailer_message(sha)` is the one line verify's unsigned-commit
render prints for an unsigned commit with no `Unsigned-Reason:` trailer: it
keeps the exact `MISSING Unsigned-Reason: trailer` marker the existing
regression test greps, then says how to fix it and names the allowed
reasons.

`check_message(text, *, unsigned)` audits a commit message and returns the
names of the required trailers it is missing. A library only: nothing here
installs a hook, and nothing reads git config.
"""

from __future__ import annotations

import re

#: Attribution trailers every agent-authored commit carries at the foot of
#: its message (docs/STANDARDS.md).
REQUIRED_TRAILERS = ("Co-Authored-By", "Claude-Session")

#: The only `<reason>` values an `Unsigned-Reason:` trailer may give; the
#: trailer's full form is `Unsigned-Reason: <reason>; <who approved>`.
ALLOWED_UNSIGNED_REASONS = (
    "signing-helper outage",
    "no signing key on this install",
    "automation without a key",
)


def missing_trailer_message(sha) -> str:
    """The verify/merge-ready line for one unsigned commit that lacks the
    trailer. The `MISSING Unsigned-Reason: trailer` marker is a contract -
    test_merge_ready_unsigned greps it; everything after it is the fix: add
    `Unsigned-Reason: <reason>; <who approved>` with <reason> one of
    ALLOWED_UNSIGNED_REASONS, per docs/STANDARDS.md."""
    return (f"{str(sha or '')[:7]} MISSING Unsigned-Reason: trailer - add "
            "`Unsigned-Reason: <reason>; <who approved>` "
            f"(allowed: {', '.join(ALLOWED_UNSIGNED_REASONS)}; "
            "see docs/STANDARDS.md)")


def check_message(text: str, *, unsigned: bool) -> list[str]:
    """The required trailers `text` is missing, by name: REQUIRED_TRAILERS
    always, plus `Unsigned-Reason` when `unsigned` (the commit carries no
    gpgsig header). A trailer counts only with a non-empty value. [] means
    the message satisfies docs/STANDARDS.md."""
    required = list(REQUIRED_TRAILERS) + (["Unsigned-Reason"] if unsigned else [])
    return [name for name in required
            if not re.search(rf"^{re.escape(name)}:[ \t]*\S", text, re.MULTILINE)]
