"""A read-only window onto Devin's own session store.

This database belongs to another tool. Every connection here is opened read-only
and every query tolerates a shape it does not recognise: a schema change upstream
must degrade this harness, never corrupt Devin's state or crash a supervisor.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from devin_cli_mcp import config, runs


@dataclass(frozen=True)
class Session:
    id: str
    working_directory: str
    last_activity: int
    title: str
    model: str | None
    credits: float
    acu: float
    input_tokens: float = 0.0
    output_tokens: float = 0.0
    cached_input_tokens: float = 0.0


@dataclass(frozen=True)
class ToolFailure:
    """A refused tool call.

    `command` is only meaningful for `exec`. Refusals of other tools carry their
    own arguments — a refused `write` names a file_path and no command at all —
    so `tool` and `target` describe those, and `describe()` is what goes in front
    of a human. Observed on a real run: 4 of 5 refusals were writes, and an
    extractor reading only arguments.command called all four "unknown".
    """

    tool_call_id: str
    reason: str
    command: str | None
    tool: str | None = None
    target: str | None = None

    def describe(self) -> str:
        if self.command:
            return self.command
        if self.tool and self.target:
            return f"{self.tool} {self.target}"
        if self.tool:
            return f"a {self.tool} call"
        return "a tool call (arguments not captured)"


def _connect() -> sqlite3.Connection | None:
    path = Path(config.SESSIONS_DB)
    if not path.exists():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None


def _cost(raw: str | None) -> tuple[float, float]:
    if not raw:
        return 0.0, 0.0
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return 0.0, 0.0
    return float(data.get("total_credit_cost") or 0.0), float(data.get("total_acu_cost") or 0.0)


def _tokens(raw: str | None) -> dict[str, float]:
    """The per-session token rollup that sits in the same sessions.metadata JSON
    as total_credit_cost/total_acu_cost: response_dimensions, the numbers
    `/session-stats` prints (docs/notes/2026-09-25-devin-usage-detection-research.md).
    A row predating the rollup, or a shape this does not recognise, reads as
    zeros - the same tolerance _cost shows a missing credit field."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    dims = data.get("response_dimensions")
    if not isinstance(dims, list):
        return {}
    out: dict[str, float] = {}
    for dim in dims:
        if not isinstance(dim, dict):
            continue
        uid = dim.get("uid")
        if uid not in ("input_tokens", "output_tokens", "cached_input_tokens"):
            continue
        kind = dim.get("kind")
        metric = kind.get("CumulativeMetric") if isinstance(kind, dict) else None
        value = metric.get("value") if isinstance(metric, dict) else None
        out[uid] = float(value) if isinstance(value, (int, float)) else 0.0
    return out


def _row_to_session(row: tuple) -> Session:
    sid, workdir, activity, title, model, metadata = row
    credits, acu = _cost(metadata)
    tokens = _tokens(metadata)
    return Session(
        id=sid,
        working_directory=workdir or "",
        last_activity=int(activity or 0),
        title=title or "",
        model=model or None,
        credits=credits,
        acu=acu,
        input_tokens=tokens.get("input_tokens", 0.0),
        output_tokens=tokens.get("output_tokens", 0.0),
        cached_input_tokens=tokens.get("cached_input_tokens", 0.0),
    )


_SELECT = (
    "SELECT id, working_directory, last_activity_at, title, model, metadata FROM sessions"
)


def sessions_for(working_directory: Path) -> list[Session]:
    con = _connect()
    if con is None:
        return []
    wanted = str(working_directory).replace("/", "\\").lower()
    try:
        rows = con.execute(f"{_SELECT} ORDER BY last_activity_at DESC").fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    out = []
    for row in rows:
        session = _row_to_session(row)
        if session.working_directory.replace("/", "\\").lower() == wanted:
            out.append(session)
    return out


def session(session_id: str) -> Session | None:
    con = _connect()
    if con is None:
        return None
    try:
        row = con.execute(f"{_SELECT} WHERE id = ?", (session_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return _row_to_session(row) if row else None


def _nodes(session_id: str) -> list[dict]:
    con = _connect()
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT chat_message FROM message_nodes WHERE session_id = ? ORDER BY node_id",
            (session_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    out = []
    for (raw,) in rows:
        try:
            out.append(json.loads(raw) if raw else {})
        except (json.JSONDecodeError, TypeError):
            out.append({})
    return out


def turn_count(session_id: str) -> int:
    return len(_nodes(session_id))


def last_assistant_message(session_id: str) -> str | None:
    """The final assistant node's text content, or None.

    Every diagnosis of a dead run used to start with opening sessions.db by
    hand; the run record should carry the agent's last words instead.
    """
    last = None
    for node in _nodes(session_id):
        if node.get("role") != "assistant":
            continue
        content = node.get("content")
        if isinstance(content, str) and content.strip():
            last = content
        elif isinstance(content, list):
            texts = [
                block.get("text", "")
                for block in content
                if isinstance(block, dict)
            ]
            joined = "\n".join(t for t in texts if t)
            if joined.strip():
                last = joined
    return last


def refusals(session_id: str) -> list[ToolFailure]:
    """Refused tool calls, each paired with the command that was refused.

    A refusal is a `tool` node carrying chisel/tool_failure with reason Rejected;
    the command lives in the tool_calls entry with the matching id, which appears
    in an earlier node.
    """
    nodes = _nodes(session_id)
    # call_id -> (tool name, command, target). Every refused tool is describable,
    # not just exec.
    calls: dict[str, tuple[str | None, str | None, str | None]] = {}
    for node in nodes:
        for call in node.get("tool_calls") or []:
            call_id = call.get("id")
            if not call_id:
                continue
            args = call.get("arguments") or {}
            target = None
            for key in ("file_path", "path", "filename", "workdir"):
                if args.get(key):
                    target = str(args[key])
                    break
            calls[call_id] = (call.get("name"), args.get("command"), target)

    out = []
    for node in nodes:
        failure = (
            ((node.get("metadata") or {}).get("extensions") or {}).get("chisel/tool_failure")
        )
        if not failure:
            continue
        reason = failure.get("reason")
        if isinstance(reason, dict):
            reason_name = next(iter(reason), "Unknown")
        else:
            reason_name = str(reason)
        if reason_name != "Rejected":
            continue
        call_id = node.get("tool_call_id") or ""
        tool, command, target = calls.get(call_id, (None, None, None))
        out.append(
            ToolFailure(
                tool_call_id=call_id,
                reason=reason_name,
                command=command,
                tool=tool,
                target=target,
            )
        )
    return out


def _refusal_line(failure: ToolFailure) -> str:
    tool = failure.tool or "tool"
    command = failure.command or failure.target or "call (arguments not captured)"
    reason = (failure.reason or "").strip()[:120]
    return f"{tool} {command}: {reason}"


def refused_for(repo: str, directive: str) -> list[str]:
    """One line per refused tool call in the newest recorded run for a directive.

    A dispatch log can only say *that* a tool call was rejected; the run record's
    session says which command, so a dead-run diagnosis built on this can name it.
    Never raises: a missing record, an absent sessions.db or a store that blows
    up all read as no refusals.
    """
    try:
        record = runs.for_directive(repo, directive)
        if record is None:
            return []
        return [_refusal_line(failure) for failure in refusals(record.session_id)]
    except Exception:
        return []


def refusal_lines(session_id: str) -> list[str]:
    """One line per refused tool call in a session, newest last; never raises."""
    try:
        return [_refusal_line(f) for f in refusals(session_id)]
    except Exception:                                                    # noqa: BLE001
        return []
