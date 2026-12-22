"""Token and origin checks for the local website (spec W3).

The site binds 127.0.0.1 only. Every POST must carry the site's secret token (kept in
``state_dir/web-token``, created on first use) and come from the site itself: the ``Origin``
header must be this site, or - when a browser omits it - the ``Referer`` must point at it.
"""

from __future__ import annotations

import hmac
import re
import secrets
from pathlib import Path
from typing import Mapping


def load_token(state_dir: Path) -> str:
    """Return the site's secret token, creating ``state_dir/web-token`` on first use."""
    path = state_dir / "web-token"
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if token:
        return token
    token = secrets.token_urlsafe(32)
    path.write_text(token, encoding="utf-8")
    return token


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


_LOCALHOST_NAME = re.compile(r"(?:[a-z0-9-]+\.)*localhost")


def _is_site(origin: str, port: int) -> bool:
    """This site's own origins: 127.0.0.1, localhost, and any *.localhost name (browsers
    resolve those to loopback without DNS - RFC 6761 - e.g. http://agents.localhost:8787),
    all on this port. Another host or port is another site."""
    prefix, sep, host = origin.lower().partition("http://")
    if prefix or not sep:
        return False
    name, colon, p = host.rpartition(":")
    if not colon or p != str(port):
        return False
    return name == "127.0.0.1" or bool(_LOCALHOST_NAME.fullmatch(name))


def refusal(headers: Mapping[str, str], form_token: str, token: str, port: int) -> str | None:
    """None for a POST carrying the site token and originating from the site itself;
    otherwise one line saying which check failed and what the browser sent."""
    if not hmac.compare_digest(str(form_token).encode("utf-8"), str(token).encode("utf-8")):
        return "the page's token is stale or missing - reload the page and try again"
    origin = _header(headers, "origin")
    if origin is not None:
        return None if _is_site(origin, port) else (
            f"the request came from {origin!r}, not http://127.0.0.1:{port} - open the site at that address")
    referer = _header(headers, "referer") or ""
    parts = referer.split("/", 3)                  # scheme:, "", host:port, path
    if len(parts) == 4 and _is_site("/".join(parts[:3]), port):
        return None
    return f"the browser sent no Origin and the Referer {referer!r} is not this site"


def allowed_post(headers: Mapping[str, str], form_token: str, token: str, port: int) -> bool:
    """True only for a POST carrying the site token and originating from the site itself."""
    return refusal(headers, form_token, token, port) is None
