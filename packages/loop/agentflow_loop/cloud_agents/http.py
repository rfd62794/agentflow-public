"""The injectable HTTP client every cloud adapter takes - the fake in tests.

UrllibClient is the only real implementation, over `urllib.request` in the
same shape as devin_track._request (packages/budget/agentflow_budget/
devin_track.py line 91): JSON in and out, and it never raises - an exception
becomes Response(status=0, body=None, error=<text>) and an HTTP error answer
keeps its status code. Error text is scrubbed: every header value (the
Authorization bearer among them) is replaced by "***" so a server that echoes
the request cannot leak the key into an exception message. No retries live in
this module.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Response:
    status: int            # the HTTP status; 0 when no answer ever arrived
    body: dict | None      # the parsed JSON object; None on any gap or non-object
    #                        (an HTTP error answer may carry its problem body)
    error: str | None      # scrubbed failure text; None on a clean 2xx


class HttpClient(Protocol):
    """One JSON request, never raises. The seam every cloud test fakes."""

    def request(self, method: str, url: str, *, headers: dict,
                body: dict | None, timeout: float) -> Response: ...


def _scrub(text: str, values) -> str:
    """Replace every secret-shaped string in `values` with "***" - the error
    text names what failed, never what authenticated it."""
    out = text or ""
    for value in values:
        if value:
            out = out.replace(str(value), "***")
    return out


class UrllibClient:
    """urllib.request-backed HttpClient."""

    def request(self, method: str, url: str, *, headers: dict,
                body: dict | None, timeout: float) -> Response:
        headers = dict(headers or {})
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode() if body is not None else None,
                method=method,
                headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            try:
                data = json.loads(raw) if raw else None
            except (ValueError, TypeError):
                data = None
            return Response(status=int(resp.status),
                            body=data if isinstance(data, dict) else None,
                            error=None)
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:                                    # noqa: BLE001
                pass
            detail = raw[:400].decode("utf-8", errors="replace")
            text = f"HTTP {exc.code}: {exc.reason}" + (f" ({detail})" if detail else "")
            # An RFC 7807 problem body rides along parsed (the error text
            # stays the failure signal); an unparseable one is just None.
            try:
                problem = json.loads(raw) if raw else None
            except (ValueError, TypeError):
                problem = None
            return Response(status=int(exc.code),
                            body=problem if isinstance(problem, dict) else None,
                            error=_scrub(text, headers.values()))
        except Exception as exc:                                 # noqa: BLE001
            return Response(status=0, body=None,
                            error=_scrub(str(exc), headers.values()))
