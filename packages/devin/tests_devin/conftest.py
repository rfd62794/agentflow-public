"""A fixture sessions.db with the real schema and a real refusal record.

The refusal shape below is copied from an actual run (session gossamer-overcoat,
2026-09-19) that died when an interpreter-probing shell loop was rejected.
"""

import json
import sqlite3

import pytest

# Install isolation under any rootdir: the checkout-root conftest is outside
# confcutdir when this package dir is the pytest rootdir, so the scrub loads
# from here - see directive_queue_mcp.testing.
from directive_queue_mcp.testing import (  # noqa: F401 - fixtures
    _background_helper_guard,
    _helper_leak_detector,
    _no_install_config,
    _no_live_fastpath_peers,
    helper_launches,
    pytest_collection_modifyitems,
    pytest_configure,
    pytest_sessionfinish,
    pytest_sessionstart,
    pytest_terminal_summary,
    pytest_testnodedown,
)


@pytest.fixture(autouse=True)
def _no_exitwatch_spawn(monkeypatch):
    """recover.attempt spawns a detached exit watcher on each resume leg's new
    pid; tests fake the launch, so a real watcher would sit on a pid that does
    not exist (or write a stray .exit.json). Stub the spawn; the call-site
    coverage lives in test_recover's own assertions."""
    try:
        from directive_queue_mcp import exitwatch
    except ImportError:
        return
    monkeypatch.setattr(exitwatch, "spawn", lambda *a, **kw: False)


@pytest.fixture
def fake_sessions_db(tmp_path, monkeypatch):
    path = tmp_path / "sessions.db"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, working_directory TEXT, backend_type TEXT, model TEXT,
            agent_mode TEXT, created_at INTEGER, last_activity_at INTEGER, title TEXT,
            main_chain_id INTEGER, shell_last_seen_index INTEGER, cogs_json TEXT,
            workspace_dirs TEXT, hidden INTEGER, metadata TEXT
        );
        CREATE TABLE message_nodes (
            row_id INTEGER PRIMARY KEY, session_id TEXT, node_id INTEGER,
            parent_node_id INTEGER, chat_message TEXT, created_at INTEGER, metadata TEXT
        );
        """
    )

    def add_session(sid, workdir, activity, title="t", model="swe-2-high", credits=0,
                    acu=0.0, tokens=None):
        # tokens: {uid: count} lands as the response_dimensions rollup that sits
        # beside total_credit_cost in a real sessions.metadata blob.
        meta = {"total_credit_cost": credits, "total_acu_cost": acu}
        if tokens:
            meta["response_dimensions"] = [
                {"uid": uid, "kind": {"CumulativeMetric": {"value": value}}}
                for uid, value in tokens.items()]
        con.execute(
            "INSERT INTO sessions (id, working_directory, model, last_activity_at, title, metadata)"
            " VALUES (?,?,?,?,?,?)",
            (sid, str(workdir), model, activity, title, json.dumps(meta)),
        )
        con.commit()

    def add_turn(sid, node_id, message):
        con.execute(
            "INSERT INTO message_nodes (session_id, node_id, chat_message, created_at)"
            " VALUES (?,?,?,?)",
            (sid, node_id, json.dumps(message), 0),
        )
        con.commit()

    def add_refusal(sid, node_id, command, call_id="exec:0#abc"):
        add_turn(sid, node_id, {
            "role": "assistant",
            "content": "trying something",
            "tool_calls": [{"id": call_id, "name": "exec",
                            "arguments": {"command": command}}],
        })
        add_turn(sid, node_id + 1, {
            "role": "tool",
            "content": "Tool execution was rejected by the user",
            "tool_call_id": call_id,
            "metadata": {"extensions": {
                "chisel/tool_failure": {"reason": {"Rejected": {"interactive": True}}}}},
        })

    def add_write_refusal(sid, node_id, file_path, call_id="write:0#xyz"):
        """A refused `write` tool call. Observed shape from a real run: the
        arguments are file_path + content, with no `command` key at all, so an
        extractor that only reads arguments.command reports these as unknown."""
        add_turn(sid, node_id, {
            "role": "assistant",
            "content": "writing a helper",
            "tool_calls": [{"id": call_id, "name": "write",
                            "arguments": {"file_path": file_path, "content": "x = 1"}}],
        })
        add_turn(sid, node_id + 1, {
            "role": "tool",
            "content": "Tool execution was rejected by the user",
            "tool_call_id": call_id,
            "metadata": {"extensions": {
                "chisel/tool_failure": {"reason": {"Rejected": {"interactive": True}}}}},
        })

    monkeypatch.setenv("DH_SESSIONS_DB", str(path))
    from devin_cli_mcp import config, registry
    import importlib

    importlib.reload(config)
    importlib.reload(registry)

    db = type("DB", (), {})()
    db.path = path
    db.add_session = add_session
    db.add_turn = add_turn
    db.add_refusal = add_refusal
    db.add_write_refusal = add_write_refusal
    yield db
    con.close()
