"""Tokens, credits and ACU per model, from Devin's own sessions.db.

The database belongs to another tool: every connection opens `file:...?mode=ro`
(the way `devin_cli_mcp.registry` does) and every query tolerates a shape it
does not recognise - schema drift upstream reads as zero, never as an error.
Nothing here writes, ever.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

UNKNOWN = "unknown"


@dataclass
class Usage:
    model: str
    sessions: int = 0
    tokens: int = 0
    credits: float = 0.0
    acu: float = 0.0


def _connect(db_path) -> sqlite3.Connection | None:
    try:
        path = Path(db_path)
    except TypeError:
        return None
    if not path.exists():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None


def _json(raw) -> dict | None:
    try:
        obj = json.loads(raw) if raw else None
    except (json.JSONDecodeError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def _as_int(value) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return 0
    return 0


def _sessions(con: sqlite3.Connection) -> list[tuple[str, str | None, float, float]]:
    """(id, model, credits, acu) per row; a missing/drifted table reads as []."""
    try:
        rows = con.execute("SELECT id, model, metadata FROM sessions").fetchall()
    except sqlite3.Error:
        return []
    out = []
    for sid, model, metadata in rows:
        meta = _json(metadata) or {}
        out.append((sid, model or None,
                    float(meta.get("total_credit_cost") or 0.0),
                    float(meta.get("total_acu_cost") or 0.0)))
    return out


def _node_tokens(metadata_raw, chat_message_raw) -> int:
    """num_tokens for one message_nodes row. The spec's path is the row's own
    `metadata` column; older rows carry it inside the chat_message JSON's
    `metadata` object instead (the shape registry.py already parses)."""
    meta = _json(metadata_raw)
    if meta is not None and meta.get("num_tokens") is not None:
        return _as_int(meta.get("num_tokens"))
    msg = _json(chat_message_raw)
    inner = msg.get("metadata") if msg else None
    return _as_int(inner.get("num_tokens")) if isinstance(inner, dict) else 0


def _tokens_by_session(con: sqlite3.Connection) -> dict[str, int]:
    try:
        rows = con.execute(
            "SELECT session_id, metadata, chat_message FROM message_nodes"
        ).fetchall()
    except sqlite3.Error:
        # A schema without a metadata column: fall back to chat_message alone.
        try:
            rows = [(sid, None, msg) for sid, msg in con.execute(
                "SELECT session_id, chat_message FROM message_nodes").fetchall()]
        except sqlite3.Error:
            return {}
    out: dict[str, int] = {}
    for sid, metadata_raw, chat_message_raw in rows:
        if sid is None:
            continue
        out[str(sid)] = out.get(str(sid), 0) + _node_tokens(metadata_raw, chat_message_raw)
    return out


def per_model(db_path=None) -> dict[str, Usage]:
    """Tokens/credits/ACU/session-count rollups keyed by model name.

    db_path defaults to the harness's sessions.db (DH_SESSIONS_DB, else
    %APPDATA%/devin/cli/sessions.db). Missing file or schema drift -> {}.
    """
    if db_path is None:
        try:
            from devin_cli_mcp import config
            db_path = config.SESSIONS_DB
        except Exception:
            return {}
    con = _connect(db_path)
    if con is None:
        return {}
    try:
        sessions = _sessions(con)
        tokens = _tokens_by_session(con)
    finally:
        con.close()
    out: dict[str, Usage] = {}
    for sid, model, credits, acu in sessions:
        key = model or UNKNOWN
        row = out.setdefault(key, Usage(model=key))
        row.sessions += 1
        row.credits += credits
        row.acu += acu
        row.tokens += tokens.get(str(sid), 0)
    return out
