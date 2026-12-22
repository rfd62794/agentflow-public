"""A hub remembered dead for DEAD_TTL_S: {hub_url: dead_at} in hub-health.json.
A file in ~/.agentflow (next to the cursors) because every CLI/MCP call is a
new process. Atomic writes, torn-reads-empty, swallowed failures: a hint, never
a gate. A loopback hub is never marked. hub_health lives here too (the client
had to shrink): its three-second probe is the call a skip saves paying.
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

HUB_TIMEOUT_S = 3.0      # one tailnet probe; hub_health has always used 3 s
DEAD_TTL_S = 600         # a marked-down hub earns one retry per ten minutes


def _loopback(url: str) -> bool:
    return urllib.parse.urlsplit(str(url)).hostname in ("127.0.0.1", "localhost", "::1")


def _load() -> dict:
    try:
        path = Path.home() / ".agentflow" / "hub-health.json"
        return {str(h): float(v) for h, v in json.loads(path.read_text("utf-8")).items()}
    except Exception:                      # noqa: BLE001 - a hint file never breaks mail
        return {}


def _save(dead: dict) -> None:
    try:
        path = Path.home() / ".agentflow" / "hub-health.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dead), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:                      # noqa: BLE001 - a failed write is not a mail error
        pass


def skip_reason(hub: str, now: float | None = None) -> str:
    """"hub skipped: marked down at HH:MM, retrying after HH:MM" while the mark is
    < DEAD_TTL_S old, else ""."""
    try:
        at = None if _loopback(hub) else _load().get(str(hub).rstrip("/"))
        t = time.time() if now is None else now
        # A mark from the future (clock set back) or non-finite never expires: drop it.
        if at is None or not (0 <= t - at < DEAD_TTL_S):
            return ""
        return (f"hub skipped: marked down at {time.strftime('%H:%M', time.localtime(at))}, "
                f"retrying after {time.strftime('%H:%M', time.localtime(at + DEAD_TTL_S))}")
    except Exception:                      # noqa: BLE001 - fail soft: try the hub
        return ""


def is_dead(hub: str, now: float | None = None) -> bool:
    """True while `hub`'s mark is < DEAD_TTL_S old."""
    return bool(skip_reason(hub, now))


def mark_dead(hub: str, now: float | None = None) -> None:
    """Record a connection-level failure; a loopback hub is never marked."""
    if not _loopback(hub):
        dead = _load()
        dead[str(hub).rstrip("/")] = now or time.time()
        _save(dead)


def mark_alive(hub: str) -> None:
    """Forget the mark (called on any answer); a loopback hub never consults it."""
    if not _loopback(hub):
        dead = _load()
        if dead.pop(str(hub).rstrip("/"), None) is not None:
            _save(dead)


def hub_health(hub: str, timeout: float = HUB_TIMEOUT_S, proxy: str | None = None,
               ) -> tuple[bool, str, dict]:
    """GET <hub>/health -> (answered, detail, payload); `proxy` None resolves it."""
    from directive_queue_mcp import mailbox_client   # lazy: the client imports this module
    proxy = mailbox_client.proxy_url() if proxy is None else proxy
    via = f" via proxy {proxy}" if proxy else ""
    try:
        with mailbox_client._open(urllib.request.Request(hub.rstrip("/") + "/health"),
                                  timeout, proxy) as resp:
            try:
                data = json.loads(resp.read() or b"{}")
            except ValueError:
                data = {}
            return resp.status == 200, f"answers{via}", data if isinstance(data, dict) else {}
    except Exception as exc:                                             # noqa: BLE001
        return False, f"unreachable{via} ({getattr(exc, 'reason', exc)})", {}
