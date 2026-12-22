"""usage.per_model against a synthetic sessions.db with the real schema -
same tables and JSON metadata as tests_devin's conftest. Read-only, never a
real database."""

import json
import sqlite3

import pytest

from agentflow_models import usage


@pytest.fixture
def db(tmp_path):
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

    def add_session(sid, model=None, credits=0.0, acu=0.0, metadata=None):
        if metadata is None and (credits or acu):
            metadata = {"total_credit_cost": credits, "total_acu_cost": acu}
        meta = json.dumps(metadata) if isinstance(metadata, dict) else metadata
        con.execute(
            "INSERT INTO sessions (id, model, metadata) VALUES (?,?,?)",
            (sid, model, meta))
        con.commit()

    def add_node(sid, node_id, tokens=None, meta_col=None):
        msg = {"role": "assistant", "content": "x"}
        if tokens is not None:
            msg["metadata"] = {"num_tokens": tokens}
        con.execute(
            "INSERT INTO message_nodes (session_id, node_id, chat_message, metadata)"
            " VALUES (?,?,?,?)",
            (sid, node_id, json.dumps(msg),
             json.dumps(meta_col) if meta_col is not None else None))
        con.commit()
    db = type("DB", (), {})()
    db.path = path
    db.add_session = add_session
    db.add_node = add_node
    yield db
    con.close()


def test_rollup_per_model(db):
    db.add_session("s1", model="swe-2-high", credits=1.5, acu=0.5)
    db.add_session("s2", model="swe-2-high", credits=2.0, acu=1.0)
    db.add_session("s3", model="claude-sonnet-5-high", credits=4.25, acu=2.0)
    db.add_node("s1", 1, meta_col={"num_tokens": 1000})
    db.add_node("s1", 2, meta_col={"num_tokens": 500})
    # The fallback shape: num_tokens inside the chat_message JSON's metadata.
    db.add_node("s2", 1, tokens=250)
    db.add_node("s3", 1, meta_col={"num_tokens": 9000})

    out = usage.per_model(db.path)
    assert set(out) == {"swe-2-high", "claude-sonnet-5-high"}
    swe = out["swe-2-high"]
    assert swe.sessions == 2
    assert swe.tokens == 1750
    assert swe.credits == pytest.approx(3.5)
    assert swe.acu == pytest.approx(1.5)
    assert out["claude-sonnet-5-high"].tokens == 9000
    assert out["claude-sonnet-5-high"].credits == pytest.approx(4.25)


def test_missing_metadata_counts_zero(db):
    db.add_session("s1", model="swe-2-medium")            # metadata NULL
    db.add_session("s2", model="swe-2-medium", metadata="not json")
    db.add_node("s1", 1)                                 # no tokens anywhere
    out = usage.per_model(db.path)
    swe = out["swe-2-medium"]
    assert swe.sessions == 2
    assert swe.tokens == 0
    assert swe.credits == 0.0
    assert swe.acu == 0.0


def test_modelless_session_is_unknown(db):
    db.add_session("s1", model=None, credits=1.0)
    out = usage.per_model(db.path)
    assert out[usage.UNKNOWN].sessions == 1
    assert out[usage.UNKNOWN].credits == 1.0


def test_missing_file_and_schema_drift(tmp_path):
    assert usage.per_model(tmp_path / "gone.db") == {}
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    assert usage.per_model(empty) == {}


def test_no_metadata_column(tmp_path):
    """An older message_nodes without the metadata column still reads tokens
    out of the chat_message JSON."""
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, metadata TEXT);"
        "CREATE TABLE message_nodes (session_id TEXT, node_id INTEGER,"
        " chat_message TEXT);")
    con.execute("INSERT INTO sessions (id, model) VALUES ('s1', 'swe-2-max')")
    con.execute(
        "INSERT INTO message_nodes (session_id, node_id, chat_message)"
        " VALUES ('s1', 1, ?)",
        (json.dumps({"role": "assistant", "metadata": {"num_tokens": 77}}),))
    con.commit()
    con.close()
    assert usage.per_model(path)["swe-2-max"].tokens == 77
