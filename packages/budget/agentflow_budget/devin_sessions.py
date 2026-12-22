"""The Devin ledger: Devin's own sessions.db, read-only.

Every Devin CLI session - interactive and dispatched alike - lands in
%APPDATA%/devin/cli/sessions.db: one `sessions` row (working directory, model,
created_at/last_activity_at epoch seconds) and one `message_nodes` row per
turn, whose chat_message JSON carries the role plus metadata.metrics, the
per-turn token counts /session-stats shows.

sessions.db belongs to Devin: every connection opens read-only, closes before
the call returns, and tolerates a shape it does not recognise. A missing or
unreadable database is an "unavailable" answer, never an exception, and the
file is never written or created.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from .claude import Limit, reset_from_text
from .devin import LIMIT_PATTERNS

# sessions.db is Devin's own, live, WAL-mode database - every interactive and
# dispatched Devin session appends to it while this module only ever reads. Its
# WAL file routinely sits at several hundred MB uncheckpointed when Devin is busy
# (2026-09-27: 521MB WAL against a 3GB db), and a reader's query time scales with
# how much WAL a concurrent writer has piled up, not with how many rows match -
# `_connect`'s `timeout=` only bounds the wait to ACQUIRE the read lock, not how
# long the statement itself takes once it has one. A query that outruns
# _QUERY_TIMEOUT_S is interrupted rather than left to run: this is what turned a
# CLI command (`agentflow budget allowance`/`sessions`, and every pulse/statusline
# tick behind it) into an hours-long hang on 2026-09-27 when Devin dispatch was
# heavy - see packages/loop/tests_loop/test_cli.py::test_budget_allowance_prints_json.
_QUERY_TIMEOUT_S = 5.0


def _execute_bounded(con: sqlite3.Connection, sql: str, params: tuple,
                     timeout_s: float = _QUERY_TIMEOUT_S) -> list:
    """`con.execute(sql, params).fetchall()`, but a query still running after
    timeout_s is interrupted (con.interrupt() raises sqlite3.OperationalError
    inside it) instead of left to block the caller - every caller here already
    treats sqlite3.Error as an "unavailable" answer, so this only ever turns an
    indefinite hang into a bounded one."""
    timer = threading.Timer(timeout_s, con.interrupt)
    timer.daemon = True
    timer.start()
    try:
        return con.execute(sql, params).fetchall()
    finally:
        timer.cancel()


_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens",
               "cache_creation_tokens")

# Only error/system nodes can carry a Devin billing-limit message. tool and
# assistant content quotes the same phrases (file views, the agent's own
# report prose) - a 2026-09-25 sweep matched a tool row that was just a file
# listing.
_LIMIT_ROLES = ("error", "system")

# A real limit notice is a short runtime-generated message. role="system" also
# carries conversation-continuation summaries and large XML-wrapped context
# blocks (a session's whole history, or a list of files/user actions) whose
# prose can quote the same phrases while merely describing code or a prior
# turn - a second 2026-09-25 sweep matched two continuation summaries this way,
# pausing all Devin dispatch on a "limit hit, reset unknown". Every summary
# node observed in the real db carries a message_nodes.metadata row with a
# non-null "summarized_from", and runs from several KB to several MB; a
# genuine notice is nowhere near that long. A system row only counts when it
# is short AND its own metadata does not mark it as summarized from an
# earlier thread.
_SYSTEM_NOTICE_MAX_CHARS = 1000

# A genuine runtime notice leads with the limit phrase; a role=system row where the
# phrase is only quoted further in (a report line, a tool-output excerpt) is prose
# about a limit, not a limit notice - PR #211 filtered length and summarized_from but
# not position (2026-09-25: this is the residual gap that PR #211 did not close).
_LIMIT_PATTERN_PREFIX_CHARS = 20


def _connect(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)


def _num(value):
    """A token count; null, missing and non-numeric (bool included) read as 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def _kind(working_directory) -> str:
    w = str(working_directory or "")
    return ("dispatched" if "\\.worktrees\\" in w or "/.worktrees/" in w
            else "interactive")


def _content_text(content) -> str:
    """chat_message.content as one string; a list of blocks joins their text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text", "")) if isinstance(p, dict) else str(p)
                         for p in content)
    return "" if content is None else str(content)


def _empty_bucket() -> dict:
    return {"sessions": 0, "minutes": 0.0, "assistant_nodes": 0,
            **{k: 0 for k in _TOKEN_KEYS}}


def ledger(db_path: Path, since: datetime, now: datetime) -> dict:
    """The sessions picture over [since, now].

    Missing file or any sqlite3.Error -> {"available": False, "error": ...}.
    Otherwise {"available": True, "by_kind": {"interactive"/"dispatched":
    {sessions, minutes, assistant_nodes, <token keys>}}, "by_model": {<model>:
    <token keys>}}. A session counts when last_activity_at >= since; its
    minutes are the overlap of [created_at, last_activity_at] with [since,
    now]. assistant_nodes counts its message_nodes rows at/after since whose
    chat_message role is "assistant"; their metadata.metrics feed the token
    sums, deduplicated on metadata.request_id (a request that produced
    several nodes still counts once). A node's model is
    metadata.generation_model, else the session's model. Tokens only - no
    cost conversion.
    """
    try:
        con = _connect(Path(db_path))
        try:
            rows = _execute_bounded(
                con,
                "SELECT s.id, s.working_directory, s.model, s.created_at,"
                "       s.last_activity_at, n.chat_message"
                "  FROM sessions s"
                "  LEFT JOIN message_nodes n"
                "    ON n.session_id = s.id AND n.created_at >= ?"
                " WHERE s.last_activity_at >= ?"
                " ORDER BY s.id, n.row_id",
                (since.timestamp(), since.timestamp()))
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        return {"available": False,
                "error": (str(exc) or type(exc).__name__)[:200]}

    by_kind = {"interactive": _empty_bucket(), "dispatched": _empty_bucket()}
    by_model: dict[str, dict] = {}
    since_ts, now_ts = since.timestamp(), now.timestamp()
    current_sid = object()
    bucket = by_kind["interactive"]
    seen_requests: set = set()
    for sid, wdir, sess_model, created, last, raw in rows:
        if sid != current_sid:                       # rows arrive grouped by id
            current_sid = sid
            seen_requests = set()
            bucket = by_kind[_kind(wdir)]
            bucket["sessions"] += 1
            overlap = min(last or 0, now_ts) - max(created or 0, since_ts)
            bucket["minutes"] += max(0.0, overlap / 60.0)
        if raw is None:                              # LEFT JOIN: no recent nodes
            continue
        try:
            msg = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        bucket["assistant_nodes"] += 1
        meta = msg.get("metadata")
        meta = meta if isinstance(meta, dict) else {}
        request_id = meta.get("request_id")
        if request_id:
            if request_id in seen_requests:
                continue
            seen_requests.add(request_id)
        metrics = meta.get("metrics")
        metrics = metrics if isinstance(metrics, dict) else {}
        model = str(meta.get("generation_model") or sess_model or "unknown")
        by_model_row = by_model.setdefault(model, {k: 0 for k in _TOKEN_KEYS})
        for key in _TOKEN_KEYS:
            value = _num(metrics.get(key))
            bucket[key] += value
            by_model_row[key] += value
    return {"available": True, "by_kind": by_kind, "by_model": by_model}


def limit_events(db_path: Path, since: datetime) -> list[Limit]:
    """error/system message_nodes rows at/after `since` whose content names a
    LIMIT_PATTERNS phrase (case-insensitive) -> one Limit each, kind "devin",
    reset_at from "resets <when>" as reset_from_text parses it. A missing or
    unreadable db, and a window with no matches, both read as [].

    A role="system" row only counts when it looks like a runtime notice: its
    content is under _SYSTEM_NOTICE_MAX_CHARS and its message_nodes.metadata
    does not carry a non-null "summarized_from" (a continuation-summary node,
    not a limit message) and a LIMIT_PATTERNS phrase appears within
    _LIMIT_PATTERN_PREFIX_CHARS of the start - a phrase quoted further in is
    prose about a limit, not the notice itself. role="error" rows always
    count - there is no summary/report-prose shape on that role to guard
    against."""
    try:
        con = _connect(Path(db_path))
        try:
            rows = _execute_bounded(
                con,
                "SELECT created_at, chat_message, metadata FROM message_nodes"
                " WHERE created_at >= ? ORDER BY row_id",
                (since.timestamp(),))
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return []
    out: list[Limit] = []
    for created, raw, node_meta in rows:
        try:
            msg = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role not in _LIMIT_ROLES:
            continue
        content = _content_text(msg.get("content"))
        lower = content.lower()
        if role == "system":
            if len(content) > _SYSTEM_NOTICE_MAX_CHARS:
                continue
            try:
                nmeta = json.loads(node_meta) if node_meta else None
            except (ValueError, TypeError):
                nmeta = None
            if isinstance(nmeta, dict) and nmeta.get("summarized_from") is not None:
                continue
            hits = [lower.find(p) for p in LIMIT_PATTERNS if p in lower]
            if not hits or min(hits) > _LIMIT_PATTERN_PREFIX_CHARS:
                continue
            source = "runtime"
        else:                                          # role == "error"
            if not any(p in lower for p in LIMIT_PATTERNS):
                continue
            source = "error"
        try:
            ts = datetime.fromtimestamp(created).astimezone()
        except (OSError, OverflowError, TypeError, ValueError):
            continue
        out.append(Limit(ts=ts, kind="devin",
                         reset_at=reset_from_text(content, ts),
                         text=content[:500], source=source))
    return out
