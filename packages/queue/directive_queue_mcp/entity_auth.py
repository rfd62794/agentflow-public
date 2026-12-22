"""Bearer-token authentication + per-entity guard middleware for the HTTP MCP.

spec docs/superpowers/specs/2026-09-27-mcp-entities.md §2/D1:

- **EntityTokenVerifier** is FastMCP's TokenVerifier hook: every HTTP request's
  Authorization: Bearer token goes through entity_tokens.resolve() against the
  enrolled registry. An unknown or revoked token fails closed (401 before any
  tool runs); a live token puts its record ({entity, actor, install, role}) in
  claims, which service.current_actor() reads to identify the caller. Stdio
  skips this entirely (DQ_ACTOR stays the stdio identity path).
- **EntityGuardMiddleware** is per-call: sliding-window rate limits keyed on the
  entity (60 writes/min, 600 reads/min - the numbers in the spec §3.5), and one
  JSONL line per HTTP write to <state_dir>/entities-audit.jsonl - the same
  <state_dir>/<name>.jsonl convention as agents.jsonl/runs.jsonl. The audit
  records entity + actor + role + tool + a small args summary, never the token.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext

from directive_queue_mcp import config, entity_tokens

# Write tools - a call that can mutate a directive, send mail, relay, dispatch, or
# run a system op. Every other tool is a read. power is a write unconditionally:
# sleep/lock/shutdown on the host is exactly the class of action an observer
# must never trigger, and none of its commands are reads.
# `hello` (presence heartbeat, mcp-entities D2) is deliberately absent here: it mutates no
# queue or mail state, every enrolled role including observer may call it (spec §4/§7 D2
# acceptance), and it inherits the READ_LIMIT/no-audit treatment on purpose - see
# mailbox.py's presence-table docstring for the full reasoning.
WRITE_TOOLS = frozenset({
    "set_directive_status", "approve_directive", "mark_done",
    "dispatch_directive", "create_directive", "mailbox_send",
    "collective_relay", "power",
})

WRITE_LIMIT = 60   # writes per minute per entity (spec §3.5)
READ_LIMIT = 600   # reads per minute per entity (spec §3.5)
WINDOW_SECONDS = 60

# Args worth keeping in the audit summary - the keys that identify what a write
# did without recording its full payload (mail text, directive bodies stay out).
_AUDIT_ARG_KEYS = frozenset({
    "repo", "filename", "status", "expected_status", "assigned_to", "branch",
    "install", "to", "command", "parent", "mode", "payload",
})


class EntityTokenVerifier(TokenVerifier):
    """Bearer-token verifier backed by the install's enrolled-entity registry."""

    async def verify_token(self, token: str) -> AccessToken | None:
        state_dir = config._state_dir()
        if state_dir is None:
            return None
        rec = entity_tokens.resolve(state_dir, token)
        if rec is None:
            return None
        return AccessToken(
            token=token,
            client_id=rec["entity"],
            scopes=[rec["role"]],
            claims=rec,
        )


class _Window:
    """One sliding window of timestamps for one entity's reads or writes."""

    __slots__ = ("limit", "hits")

    def __init__(self, limit: int):
        self.limit = limit
        self.hits: deque[float] = deque()

    def allow(self, now: float) -> bool:
        cutoff = now - WINDOW_SECONDS
        while self.hits and self.hits[0] < cutoff:
            self.hits.popleft()
        if len(self.hits) >= self.limit:
            return False
        self.hits.append(now)
        return True


def _audit_path() -> Path | None:
    state_dir = config._state_dir()
    if state_dir is None:
        return None
    return Path(state_dir) / "entities-audit.jsonl"


def _args_summary(args: Any) -> dict[str, Any]:
    """Small audit-safe view of a tool call's args - identifying keys only,
    scalars only, each string capped short. No token, no free-text bodies."""
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _AUDIT_ARG_KEYS:
        if key in args and isinstance(args[key], (str, int, float, bool)):
            value = args[key]
            out[key] = value if not isinstance(value, str) else value[:80]
    return out


def _audit(claims: dict, tool: str, args: Any) -> None:
    """Append one JSONL line for an HTTP write. Failure to write the audit must
    never fail the tool call - an OSError is reported on stderr and dropped."""
    path = _audit_path()
    if path is None:
        return
    line = json.dumps({
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "entity": claims.get("entity", ""),
        "actor": claims.get("actor", ""),
        "role": claims.get("role", ""),
        "functional_role": claims.get("functional_role", ""),
        "tool": tool,
        "args_summary": _args_summary(args),
    }, sort_keys=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        import sys
        print(f"[agentflow] cannot write {path}; audit line for {tool} dropped",
              file=sys.stderr)


class EntityGuardMiddleware(Middleware):
    """Per-entity rate limiting + write audit for HTTP callers.

    The verifier already rejected unknown tokens before this runs, so a missing
    access token means a stdio-style call or an unauthenticated context - the
    middleware passes those through untouched; nothing here governs the stdio
    path.
    """

    def __init__(self, write_limit: int = WRITE_LIMIT, read_limit: int = READ_LIMIT):
        self._read = defaultdict(lambda: _Window(read_limit))
        self._write = defaultdict(lambda: _Window(write_limit))

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        token = get_access_token()
        if token is None:
            return await call_next(context)

        entity = token.claims.get("entity", token.client_id)
        name = context.message.name
        is_write = name in WRITE_TOOLS
        window = self._write[entity] if is_write else self._read[entity]
        if not window.allow(time.time()):
            kind = "write" if is_write else "read"
            raise ToolError(
                f"rate limit: {entity} exceeded {window.limit} {kind} calls/"
                f"{WINDOW_SECONDS}s - slow down or wait a minute")

        result = await call_next(context)
        if is_write and not _result_is_error(result):
            _audit(dict(token.claims), name, context.message.arguments)
        return result


def _result_is_error(result: Any) -> bool:
    """A refused write ({'error': ...} or isError content) is already logged in
    the refusal itself; only successful writes audit. Best-effort shape check -
    any surprise shape counts as success so a write is never silently unaudited."""
    try:
        if getattr(result, "is_error", False):
            return True
        if isinstance(result, dict) and "error" in result:
            return True
        content = getattr(result, "structured_content", None)
        return isinstance(content, dict) and "error" in content
    except Exception:
        return False
