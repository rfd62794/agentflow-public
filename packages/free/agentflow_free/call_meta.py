"""Attribution and failure detail for the free lane's usage rows.

Every client.ask row carries who asked (`caller`, a `module.function` name)
and which repo's content rode the prompt (`repo`) - a label for the ledger,
never a gate: any repo name (or none) records the row the same. On failure
the row gets `error_class`/`http_status` instead of provider message text:
a provider's error body names the account and can echo prompt content, so
`redact_ids` strips account-shaped ids before a detail string is persisted.

`repo_scope` is the contextvar seam for call chains whose signatures cannot
carry a repo (the eval seam's fixed `ask(prompt)` shape, specialist runs):
set it around the call and client.ask picks the repo up itself.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import socket
import sys
import urllib.error

_REPO = contextvars.ContextVar("agentflow_free_repo", default=None)
_ACCOUNT_ID = re.compile(r"\b(org|user|proj|project|acct|key)[_-][A-Za-z0-9]{6,}")

#: The token-shape half of redact_ids (sk-*, ghp_, Bearer/Authorization
#: headers, private-key blocks): those shapes live in
#: agentflow_loop.free_shadow_scrub, which this package cannot import - the
#: architecture ratchet refuses the edge. The loop installs the scrubber the
#: same way it installs client.ask's egress hook: free_egress.register()
#: calls set_token_scrub. With no hook registered redact_ids still strips the
#: account ids - a persisted detail degrades to the pre-hook behaviour; it
#: never raises and never blocks the write.
_TOKENS = None
_STATUS_CLASS = {400: "bad_request", 401: "auth", 402: "payment", 403: "auth",
                 404: "not_found", 408: "timeout", 413: "bad_request",
                 422: "bad_request", 429: "rate_limit"}


def _names(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set, frozenset)):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def label(repo) -> str | None:
    """The repo field of a usage row: a name, a list of names joined, or None."""
    names = _names(repo)
    return ",".join(names)[:200] if names else None


def caller_name() -> str:
    """`module.function` of the code that asked, skipping the client and here."""
    frame = sys._getframe(1)
    while frame is not None:
        module = str(frame.f_globals.get("__name__") or "")
        if module not in (__name__, "agentflow_free.client"):
            return f"{module.rsplit('.', 1)[-1]}.{frame.f_code.co_name}"
        frame = frame.f_back
    return "unknown"


def error_class(status: int | None = None, exc: BaseException | None = None) -> str:
    """One word for why a call failed, from its status or exception type."""
    if status is not None:
        if status >= 500:
            return "server"
        return _STATUS_CLASS.get(status, "http_error")
    reason = getattr(exc, "reason", None)
    if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, TimeoutError):
        return "timeout"
    if isinstance(exc, (urllib.error.URLError, ConnectionError, OSError)):
        return "network"
    if isinstance(exc, ValueError):
        return "malformed_response"
    return "error"


def set_token_scrub(fn) -> None:
    """Register the token-shape scrub hook for redact_ids: fn(text) -> str.
    agentflow_loop.free_egress.register() installs the real scrubber.
    set_token_scrub(None) unregisters - used by tests."""
    global _TOKENS
    _TOKENS = fn


def redact_ids(text: str) -> str:
    """Provider messages name the account and can echo a token; strip both
    before a detail string is persisted. The account ids are masked here; the
    wider token shapes ride the registered hook (see _TOKENS)."""
    out = _ACCOUNT_ID.sub(r"\1_[redacted]", str(text or ""))
    if _TOKENS is not None:
        try:
            scrubbed = _TOKENS(out)
        except Exception:                                   # noqa: BLE001
            scrubbed = None
        if isinstance(scrubbed, str):
            out = scrubbed
    return out


@contextlib.contextmanager
def repo_scope(repo):
    """Name the repo for a call chain whose signatures cannot carry it."""
    token = _REPO.set(repo)
    try:
        yield
    finally:
        _REPO.reset(token)


def current_repo():
    """The repo named by the innermost `repo_scope`, or None."""
    return _REPO.get()
