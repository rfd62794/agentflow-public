"""The queue MCP's Streamable HTTP endpoint, served beside the mailbox hub.

Spec docs/superpowers/specs/2026-09-27-mcp-entities.md §2/D1: one `agentflow
mailbox serve` covers both endpoints, so a tailnet client reaches the queue at
http://<bind>:<mcp-port>/mcp with an enrolled bearer token - each call's
identity rides its token instead of this process's DQ_ACTOR.

FastMCP's own Host/Origin guard (fastmcp.server.http.HostOriginGuardMiddleware)
only auto-enables when the bind address is loopback - _should_validate_host
falls back to `mode == "strict" or has_explicit_allowed_hosts`, and neither is
true for a bare `host=<tailnet ip>` run(). This endpoint's whole point is to
serve on the tailnet IP (mailbox.check_bind refuses only 0.0.0.0/::/""), so
without `allowed_hosts` DNS-rebinding protection was silently off for every
real deployment of this listener - a browser lured to an attacker page could
have its JS send a same-origin-looking request that a rebound DNS name routes
straight to this tailnet endpoint. Passing `allowed_hosts` here makes
has_explicit_allowed_hosts True, which switches on both Host and Origin
validation regardless of mode/loopback-ness (see _should_validate_host/
_should_validate_origin) - only this machine's tailnet IP and hostname (plus
FastMCP's own DEFAULT_HOSTS: 127.0.0.1/localhost/::1) may appear in a request's
Host header.
"""

import errno
import os
import socket
import sys
import threading
import time
from datetime import datetime

from agentflow_loop.mailbox import WAIT_SECONDS

# The same two OSError classes mailbox.serve() already retries around a bind:
# the tailnet address isn't up yet (right after a resume/reboot), or the port
# is still held by the process that just died. Anything else is not transient.
_NOT_YET = {errno.EADDRNOTAVAIL, 10049}
_IN_USE = {errno.EADDRINUSE, 10048}

#: The listener's status for the hub's /health `mcp_listener` field: "up" while
#: _run holds queue_mcp.run open, "down" otherwise; `last` keeps the most recent
#: _say line so a dead listener still says why (the 2026-09-28 silent death).
_STATUS = {"state": "down", "last": ""}


def listener_status() -> dict:
    """{"state": "up"|"down", "last": <last _say line>} - read by /health."""
    return {"state": _STATUS["state"], "last": _STATUS["last"]}


def _log(line: str) -> None:
    """Record a line in this install's agentflow.log - the one place a pythonw
    process (no stderr) can still be diagnosed from. Best-effort: a broken log
    write must never also swallow the failure it is trying to record, so any
    problem loading config or writing the file is dropped silently here (the
    stderr print alongside every call site is the fallback when this can't
    land)."""
    try:
        from agentflow_loop import config
        settings = config.load()
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        with open(settings.log_file, "a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
    except Exception:                                                # noqa: BLE001
        pass


def _say(line: str) -> None:
    """Both sinks: stderr (visible under `uv run`/a console, invisible under
    the pythonw the scheduled task actually runs as) and the log (the one sink
    pythonw can't take away). The line is also the `last` /health reports."""
    _STATUS["last"] = line
    print(line, file=sys.stderr, flush=True)
    _log(line)


def _ensure_std_streams() -> None:
    """Under pythonw (the AgentFlow Mailbox task) sys.stdout and sys.stderr are
    None, and uvicorn's logging setup raises "Unable to configure formatter
    'default'" when it probes them - which killed this listener on every start
    while the hub kept serving mail (2026-09-28). Point any missing stream at
    os.devnull; _say still records our own lines in agentflow.log."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


def port(args, block: dict) -> int:
    """The MCP listener's port: --mcp-port, else [mailbox] mcp_port, else the
    hub's own port + 1."""
    return getattr(args, "mcp_port", None) or block.get("mcp_port") \
        or args.port + 1


def _allowed_hosts(host: str) -> list[str]:
    """The tailnet IP this listener binds (`host`) plus this machine's own
    hostname - never a wildcard, never a peer's name. socket.gethostname() can
    raise on an unusual network stack; a listener that can still be reached by
    its bare IP is better than one that crashes at startup over a hostname
    lookup, so that failure just narrows the allow-list rather than failing
    it."""
    hosts = [host]
    try:
        name = socket.gethostname()
    except OSError:
        name = None
    if name and name not in hosts:
        hosts.append(name)
    return hosts


def _run(host: str, mcp_port: int, *, wait: float = WAIT_SECONDS, sleep=time.sleep,
         clock=time.monotonic) -> None:
    """The hub is this process's reason to live, so a dead MCP never takes it
    down: a failure here is recorded (stderr + agentflow.log - see _say) and
    the mailbox keeps serving mail.

    A transient bind failure (the tailnet address not up yet, the port still
    held by the process that just died) is retried with backoff for up to
    `wait` seconds, exactly like the hub's own serve(wait=...) - this listener
    starts a beat after the hub's own bind succeeds, but it is a fresh bind
    call on its own thread, not a guarantee, and a one-shot attempt here used
    to kill this endpoint forever the moment it lost that race, with the
    reason lost under pythonw and the hub none the wiser."""
    _ensure_std_streams()
    from directive_queue_mcp.server import mcp as queue_mcp
    url = f"http://{host}:{mcp_port}/mcp"
    deadline, delay = clock() + wait, 2.0
    while True:
        try:
            _STATUS["state"] = "up"
            queue_mcp.run(transport="http", host=host, port=mcp_port,
                          allowed_hosts=_allowed_hosts(host))
            _STATUS["state"] = "down"
            return
        except OSError as exc:
            _STATUS["state"] = "down"
            transient = (exc.errno in _NOT_YET or exc.errno in _IN_USE
                        or getattr(exc, "winerror", None) in _NOT_YET
                        or getattr(exc, "winerror", None) in _IN_USE)
            if not transient or clock() >= deadline:
                _say(f"queue MCP on {url} stopped: {exc}")
                return
            _say(f"queue MCP on {url}: {exc.strerror or exc}; retrying in {delay:g}s")
            sleep(min(delay, max(0.0, deadline - clock())))
            delay = min(delay * 2, 30.0)
        except Exception as exc:                                    # noqa: BLE001
            _STATUS["state"] = "down"
            _say(f"queue MCP on {url} stopped: {exc}")
            return


def start(args, block: dict, host: str) -> None:
    """Spawn the queue MCP listener on a daemon thread and report its URL.

    `host` arrives already gated by mailbox.check_bind() in main() - the same
    rule the hub itself obeys, so this endpoint never opens on a wildcard
    address either."""
    mcp_port = port(args, block)
    threading.Thread(target=_run, args=(host, mcp_port),
                     daemon=True, name="queue-mcp").start()
    _say(f"queue MCP serving on http://{host}:{mcp_port}/mcp "
         "(enrolled bearer tokens only - `agentflow identity-token`)")
