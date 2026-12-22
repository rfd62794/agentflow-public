import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from agentflow_budget import devin_sessions, report


def L(y=2026, mo=9, d=25, h=12, mi=0):
    """Thursday 2026-09-25, aware local time."""
    return datetime(y, mo, d, h, mi).astimezone()


_SCHEMA = """
CREATE TABLE sessions (
  id TEXT PRIMARY KEY, working_directory TEXT NOT NULL, backend_type TEXT NOT NULL,
  model TEXT NOT NULL, agent_mode TEXT NOT NULL,
  created_at INTEGER NOT NULL, last_activity_at INTEGER NOT NULL,
  title TEXT, main_chain_id INTEGER, shell_last_seen_index INTEGER DEFAULT 0,
  cogs_json TEXT, workspace_dirs TEXT, hidden INTEGER NOT NULL DEFAULT 0,
  metadata TEXT);
CREATE TABLE message_nodes (
  row_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
  node_id INTEGER NOT NULL, parent_node_id INTEGER,
  chat_message TEXT NOT NULL, created_at INTEGER NOT NULL, metadata TEXT,
  UNIQUE(session_id, node_id));
"""


def _db(tmp_path, sessions=(), nodes=()):
    """A tmp_path sessions.db in the real schema. `sessions`: {id, dir, model?,
    created, last}; `nodes`: {session, node, ts, role?, content?, metrics?,
    request_id?, generation_model?, node_meta?}. `node_meta`, when given, is a
    dict written to message_nodes.metadata (the real db's row-level metadata
    column, separate from chat_message's own "metadata" key) - this is where a
    continuation-summary node carries "summarized_from"."""
    db = tmp_path / "sessions.db"
    con = sqlite3.connect(db)
    con.executescript(_SCHEMA)
    for s in sessions:
        con.execute(
            "INSERT INTO sessions (id, working_directory, backend_type, model,"
            " agent_mode, created_at, last_activity_at) VALUES (?,?,?,?,?,?,?)",
            (s["id"], s["dir"], "windsurf", s.get("model", "swe-2-high"),
             "normal", int(s["created"].timestamp()), int(s["last"].timestamp())))
    for n in nodes:
        meta = {}
        if n.get("generation_model"):
            meta["generation_model"] = n["generation_model"]
        if n.get("request_id"):
            meta["request_id"] = n["request_id"]
        if "metrics" in n:
            meta["metrics"] = n["metrics"]
        msg = {"message_id": n.get("message_id", "m"), "role": n.get("role", "assistant"),
               "content": n.get("content", ""), "metadata": meta}
        node_meta = json.dumps(n["node_meta"]) if "node_meta" in n else None
        con.execute(
            "INSERT INTO message_nodes (session_id, node_id, chat_message, created_at, metadata)"
            " VALUES (?,?,?,?,?)",
            (n["session"], n["node"], json.dumps(msg), int(n["ts"].timestamp()), node_meta))
    con.commit()
    con.close()
    return db


def test_missing_db_is_unavailable(tmp_path):
    out = devin_sessions.ledger(tmp_path / "nope.db", L(h=0), L())
    assert out["available"] is False
    assert out["error"]
    assert devin_sessions.limit_events(tmp_path / "nope.db", L(h=0)) == []


def test_unreadable_db_is_unavailable(tmp_path):
    db = tmp_path / "sessions.db"
    db.write_text("not a database", encoding="utf-8")
    out = devin_sessions.ledger(db, L(h=0), L())
    assert out["available"] is False
    assert devin_sessions.limit_events(db, L(h=0)) == []


def test_worktree_sessions_are_dispatched_else_interactive(tmp_path):
    db = _db(tmp_path, sessions=[
        {"id": "wt-bs", "dir": "C:\\Github\\.worktrees\\AgentFlow--x",
         "created": L(h=8), "last": L(h=9)},
        {"id": "wt-fs", "dir": "C:/Github/.worktrees/AgentFlow--y",
         "created": L(h=9), "last": L(h=10)},
        {"id": "home", "dir": "C:\\Github\\AgentFlow",
         "created": L(h=8), "last": L(h=10)},
    ])
    out = devin_sessions.ledger(db, L(h=0), L())
    assert out["available"] is True
    disp, inter = out["by_kind"]["dispatched"], out["by_kind"]["interactive"]
    assert disp["sessions"] == 2 and disp["minutes"] == pytest.approx(120.0)
    assert inter["sessions"] == 1 and inter["minutes"] == pytest.approx(120.0)


def test_minutes_clip_to_the_window(tmp_path):
    db = _db(tmp_path, sessions=[
        {"id": "old", "dir": "C:\\Github", "created": L(d=24, h=8),
         "last": L(d=24, h=9)},                       # ended before since: skipped
        {"id": "straddle", "dir": "C:\\Github", "created": L(h=8),
         "last": L(h=10)},                            # 30 of 120 min inside
        {"id": "live", "dir": "C:\\Github", "created": L(h=11),
         "last": L(h=13)},                            # future tail clipped to now
    ])
    out = devin_sessions.ledger(db, L(h=9, mi=30), L())
    inter = out["by_kind"]["interactive"]
    assert inter["sessions"] == 2
    assert inter["minutes"] == pytest.approx(30.0 + 60.0)


def test_tokens_sum_assistant_nodes_and_dedup_request_id(tmp_path):
    db = _db(
        tmp_path,
        sessions=[{"id": "s", "dir": "C:\\Github", "created": L(h=8), "last": L(h=11)}],
        nodes=[
            {"session": "s", "node": 1, "ts": L(h=9), "request_id": "r1",
             "metrics": {"input_tokens": 100, "output_tokens": 10,
                         "cache_read_tokens": 5, "cache_creation_tokens": 2}},
            {"session": "s", "node": 2, "ts": L(h=9), "request_id": "r1",
             "metrics": {"input_tokens": 100, "output_tokens": 10}},  # same request: once
            {"session": "s", "node": 3, "ts": L(h=9), "metrics": {}},  # empty metrics: 0
            {"session": "s", "node": 4, "ts": L(h=9),
             "metrics": {"input_tokens": None, "output_tokens": "x"}},  # null/bad: 0
            {"session": "s", "node": 5, "ts": L(h=9), "role": "user",
             "metrics": {"input_tokens": 999}},                       # not assistant
            {"session": "s", "node": 6, "ts": L(d=24, h=9),
             "metrics": {"input_tokens": 999}},                       # before since
        ])
    out = devin_sessions.ledger(db, L(h=0), L())
    inter = out["by_kind"]["interactive"]
    assert inter["assistant_nodes"] == 4            # the user row is not assistant
    assert inter["input_tokens"] == 100             # r1 counted once
    assert inter["output_tokens"] == 10
    assert inter["cache_read_tokens"] == 5
    assert inter["cache_creation_tokens"] == 2


def test_by_model_prefers_generation_model_then_session_model(tmp_path):
    db = _db(
        tmp_path,
        sessions=[{"id": "s", "dir": "C:\\Github", "model": "swe-2-high",
                   "created": L(h=8), "last": L(h=11)}],
        nodes=[
            {"session": "s", "node": 1, "ts": L(h=9),
             "generation_model": "swe-2-high-late",
             "metrics": {"input_tokens": 50}},
            {"session": "s", "node": 2, "ts": L(h=9, mi=30),
             "metrics": {"input_tokens": 20}},
        ])
    out = devin_sessions.ledger(db, L(h=0), L())
    assert out["by_model"]["swe-2-high-late"]["input_tokens"] == 50
    assert out["by_model"]["swe-2-high"]["input_tokens"] == 20


def test_limit_events_only_error_and_system_roles(tmp_path):
    db = _db(
        tmp_path,
        sessions=[{"id": "s", "dir": "C:\\Github", "created": L(h=8), "last": L(h=11)}],
        nodes=[
            {"session": "s", "node": 1, "ts": L(h=9), "role": "tool",
             "content": "usage limit"},                              # a file listing
            {"session": "s", "node": 2, "ts": L(h=9), "role": "assistant",
             "content": "I hit Slack's rate limit exceeded"},        # report prose
            {"session": "s", "node": 3, "ts": L(h=9), "role": "user",
             "content": "quota exceeded"},
            {"session": "s", "node": 4, "ts": L(h=10), "role": "error",
             "content": "Error: usage limit reached, resets 6pm"},
            {"session": "s", "node": 5, "ts": L(d=24, h=9), "role": "error",
             "content": "out of credits"},                           # before since
        ])
    lims = devin_sessions.limit_events(db, L(h=0))
    assert len(lims) == 1
    assert lims[0].kind == "devin"
    assert lims[0].ts == L(h=10)
    assert lims[0].reset_at == L(h=18).replace(second=0, microsecond=0)
    assert lims[0].text.startswith("Error: usage limit")
    assert lims[0].source == "error"


def test_limit_events_ignores_continuation_summary_system_nodes(tmp_path):
    """A role="system" node that is really a conversation-continuation summary
    (metadata.summarized_from set, prose runs long) must not read as a limit
    event even when it quotes LIMIT_PATTERNS phrases while describing code -
    the 2026-09-25 false pause this regression guards against."""
    long_summary = (
        "You are continuing work from a previous conversation thread. "
        "Below is a summary of that conversation. "
        + "Earlier the retry helper decided not to retry on insufficient "
          "credits or a rate limit exceeded response from the vendor API. "
        + ("padding text describing the codebase in more detail. " * 30))
    db = _db(
        tmp_path,
        sessions=[{"id": "s", "dir": "C:\\Github", "created": L(h=8), "last": L(h=11)}],
        nodes=[
            {"session": "s", "node": 1, "ts": L(h=9), "role": "system",
             "content": long_summary, "node_meta": {"summarized_from": 4242}},
        ])
    assert devin_sessions.limit_events(db, L(h=0)) == []


def test_limit_events_ignores_long_system_context_dump(tmp_path):
    """A long, non-summary system row (e.g. a file-listing/user-actions context
    block) is not a runtime notice either - length alone must exclude it even
    without a "summarized_from" marker."""
    long_dump = ("<additional_metadata> quota exceeded appears somewhere in "
                 "this large dump of prior user actions. " * 30)
    db = _db(
        tmp_path,
        sessions=[{"id": "s", "dir": "C:\\Github", "created": L(h=8), "last": L(h=11)}],
        nodes=[
            {"session": "s", "node": 1, "ts": L(h=9), "role": "system",
             "content": long_dump},
        ])
    assert devin_sessions.limit_events(db, L(h=0)) == []


def test_limit_events_still_catches_short_system_runtime_notice(tmp_path):
    """A genuine short runtime notice on role="system" (no summarized_from,
    well under the length cap) must still produce a Limit - the gate still
    has to work."""
    db = _db(
        tmp_path,
        sessions=[{"id": "s", "dir": "C:\\Github", "created": L(h=8), "last": L(h=11)}],
        nodes=[
            {"session": "s", "node": 1, "ts": L(h=9), "role": "system",
             "content": "Usage limit reached, resets 6pm."},
        ])
    lims = devin_sessions.limit_events(db, L(h=0))
    assert len(lims) == 1
    assert lims[0].kind == "devin"
    assert lims[0].reset_at == L(h=18).replace(second=0, microsecond=0)
    assert lims[0].source == "runtime"


def test_limit_events_ignores_a_system_notice_that_only_quotes_the_phrase_mid_message(tmp_path):
    """Short, not a continuation summary, not too long - but the phrase shows up well
    into the message (report prose, not a runtime notice) and must not count."""
    db = _db(
        tmp_path,
        sessions=[{"id": "s", "dir": "C:\\Github", "created": L(h=8), "last": L(h=11)}],
        nodes=[
            {"session": "s", "node": 1, "ts": L(h=9), "role": "system",
             "content": "Earlier today a different session hit a usage limit and retried."},
        ])
    assert devin_sessions.limit_events(db, L(h=0)) == []


def test_limit_events_still_catches_error_role_regardless_of_length(tmp_path):
    """role="error" rows count with no length/summary guard - there is no
    summary shape observed on that role to filter."""
    long_error = "Error: rate limit exceeded, resets 6pm. " + ("detail " * 200)
    db = _db(
        tmp_path,
        sessions=[{"id": "s", "dir": "C:\\Github", "created": L(h=8), "last": L(h=11)}],
        nodes=[
            {"session": "s", "node": 1, "ts": L(h=9), "role": "error",
             "content": long_error},
        ])
    lims = devin_sessions.limit_events(db, L(h=0))
    assert len(lims) == 1
    assert lims[0].kind == "devin"
    assert lims[0].source == "error"


def test_report_line_shows_interactive_and_dispatched(tmp_path):
    db = _db(
        tmp_path,
        sessions=[
            {"id": "wt", "dir": "C:\\Github\\.worktrees\\AgentFlow--x",
             "created": L(h=9), "last": L(h=10)},
            {"id": "chat", "dir": "C:\\Github\\AgentFlow", "model": "swe-2-high",
             "created": L(h=8), "last": L(h=11)},
        ],
        nodes=[{"session": "chat", "node": 1, "ts": L(h=9),
                "metrics": {"input_tokens": 2500, "output_tokens": 60}}])
    seams = {"pid_alive": lambda pid: False, "log_mtime": lambda log: None,
             "read_tail": lambda log: ""}
    out = report.build({"claude_roots": [], "devin_sessions_db": db}, {}, L(), seams)
    text = report.render_text(out)
    assert "Devin: 0 runs / 0 min dispatched today" in text
    assert "interactive 1 sessions / 180 min" in text
    assert "2.5K in / 60 out" in text
    assert "(swe-2-high)" in text


def test_report_line_without_sessions_db_keeps_runs_only(tmp_path):
    seams = {"pid_alive": lambda pid: False, "log_mtime": lambda log: None,
             "read_tail": lambda log: ""}
    out = report.build({"claude_roots": []}, {}, L(), seams)
    text = report.render_text(out)
    assert "Devin: 0 runs / 0 min dispatched today" in text
    assert "interactive" not in text
