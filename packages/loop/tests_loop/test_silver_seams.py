"""Tests for silver.py's real outside-world seams. Every test fakes or isolates
the seam behind tmp_path/monkeypatch: no real git repository, sessions.db, run
store or install state is touched."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from agentflow_loop import silver_seams
from devin_cli_mcp import config, registry, runs


def test_git_passes_the_repo_and_args_through_and_returns_git_output(tmp_path, monkeypatch):
    seen = {}

    def run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=3, stdout="branch output\n")

    monkeypatch.setattr(silver_seams.subprocess, "run", run)
    assert silver_seams._git(tmp_path, "status", "--short") == (3, "branch output\n")
    assert seen["cmd"] == ["git", "-C", str(tmp_path), "status", "--short"]
    assert seen["kwargs"]["capture_output"] is True
    assert seen["kwargs"]["text"] is True
    assert seen["kwargs"]["stdin"] is silver_seams.subprocess.DEVNULL
    assert seen["kwargs"]["timeout"] == 120


def test_git_turns_missing_stdout_into_an_empty_string(tmp_path, monkeypatch):
    monkeypatch.setattr(
        silver_seams.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=None))
    assert silver_seams._git(tmp_path, "status") == (0, "")


@pytest.mark.parametrize("failure", [
    OSError("git is not installed"),
    silver_seams.subprocess.TimeoutExpired("git", 120),
])
def test_git_fails_closed_when_git_cannot_answer(tmp_path, monkeypatch, failure):
    def run(*a, **k):
        raise failure

    monkeypatch.setattr(silver_seams.subprocess, "run", run)
    assert silver_seams._git(tmp_path, "status") == (-1, "")


def test_sessions_db_is_none_when_the_devin_package_is_missing(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def boom(name, *args, **kwargs):
        if name.startswith("devin_cli_mcp"):
            raise ImportError("no devin package on this install")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", boom)
    assert silver_seams._sessions_db() is None


def test_sessions_db_is_none_for_an_unusable_configured_path(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DB", None)
    assert silver_seams._sessions_db() is None

    monkeypatch.setattr(config, "SESSIONS_DB", tmp_path / "missing.db")
    assert silver_seams._sessions_db() is None


def test_sessions_db_is_none_when_sqlite_cannot_open_the_file(tmp_path, monkeypatch):
    path = tmp_path / "sessions.db"
    path.write_bytes(b"not a database")
    monkeypatch.setattr(config, "SESSIONS_DB", path)

    def connect(*a, **k):
        raise sqlite3.Error("cannot open")

    monkeypatch.setattr(silver_seams.sqlite3, "connect", connect)
    assert silver_seams._sessions_db() is None


def test_sessions_db_opens_an_existing_database_read_only(tmp_path, monkeypatch):
    path = tmp_path / "sessions.db"
    setup = sqlite3.connect(path)
    setup.execute("CREATE TABLE sessions (id TEXT)")
    setup.commit()
    setup.close()
    monkeypatch.setattr(config, "SESSIONS_DB", path)

    con = silver_seams._sessions_db()
    assert con is not None
    try:
        assert con.execute("SELECT id FROM sessions").fetchall() == []
        with pytest.raises(sqlite3.OperationalError):
            con.execute("CREATE TABLE no_writes (id TEXT)")
    finally:
        con.close()


def _sessions_db(path, rows):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE sessions "
        "(id TEXT, working_directory TEXT, created_at REAL, metadata TEXT)")
    con.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?)", rows)
    con.commit()
    con.close()


def test_sessions_for_matches_normalized_workdirs_and_decodes_metadata(tmp_path, monkeypatch):
    path = tmp_path / "sessions.db"
    metadata = {"response_dimensions": []}
    _sessions_db(path, [
        ("exact", r"C:\WT\A", 1.0, json.dumps(metadata)),
        ("slashes", "c:/wt/a", 2.0, None),
        ("bad-meta", r"C:\wt\a", 3.0, "not-json"),
        ("null-workdir", None, 4.0, "{}"),
        ("other", r"C:\WT\B", 5.0, "{}"),
    ])
    monkeypatch.setattr(config, "SESSIONS_DB", path)

    rows = silver_seams._sessions_for(r"C:\WT\A")
    by_id = {row["id"]: row for row in rows}
    assert set(by_id) == {"exact", "slashes", "bad-meta"}
    assert by_id["exact"]["created_at"] == 1.0
    assert by_id["exact"]["metadata"] == metadata
    assert by_id["slashes"]["metadata"] is None
    assert by_id["bad-meta"]["metadata"] is None
    assert silver_seams._sessions_for(r"C:\WT\Z") == []


def test_sessions_for_is_empty_without_a_connection(monkeypatch):
    monkeypatch.setattr(silver_seams, "_sessions_db", lambda: None)
    assert silver_seams._sessions_for(r"C:\WT\A") == []


def test_sessions_for_treats_unloadable_metadata_as_missing_and_closes(monkeypatch):
    class Result:
        def fetchall(self):
            return [("sess-1", r"C:\WT\A", 1.0, object())]

    class Conn:
        closed = False

        def execute(self, *args):
            return Result()

        def close(self):
            self.closed = True

    con = Conn()
    monkeypatch.setattr(silver_seams, "_sessions_db", lambda: con)
    assert silver_seams._sessions_for(r"C:\WT\A") == [
        {"id": "sess-1", "created_at": 1.0, "metadata": None}]
    assert con.closed


def test_sessions_for_is_empty_and_closes_when_the_query_fails(monkeypatch):
    class Broken:
        closed = False

        def execute(self, *args):
            raise sqlite3.Error("sessions table is missing")

        def close(self):
            self.closed = True

    con = Broken()
    monkeypatch.setattr(silver_seams, "_sessions_db", lambda: con)
    assert silver_seams._sessions_for(r"C:\WT\A") == []
    assert con.closed


def test_registry_and_run_store_seams_pass_their_results_through(monkeypatch):
    nodes = [{"role": "assistant", "content": "ok"}]
    failures = [SimpleNamespace(reason="Rejected")]
    records = [SimpleNamespace(agent_id="01AAA", session_id="sess-1")]
    seen = {}

    def nodes_for(session_id):
        seen["nodes"] = session_id
        return nodes

    def refusals_for(session_id):
        seen["refusals"] = session_id
        return failures

    def all_records():
        seen["records"] = True
        return records

    monkeypatch.setattr(registry, "_nodes", nodes_for)
    monkeypatch.setattr(registry, "refusals", refusals_for)
    monkeypatch.setattr(runs, "all_records", all_records)

    assert silver_seams._nodes("sess-1") is nodes
    assert silver_seams._refusals("sess-1") is failures
    assert silver_seams._run_records() is records
    assert seen == {"nodes": "sess-1", "refusals": "sess-1", "records": True}


def test_registry_and_run_store_seams_fail_closed_on_errors(monkeypatch):
    def broken(*args):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(registry, "_nodes", broken)
    monkeypatch.setattr(registry, "refusals", broken)
    monkeypatch.setattr(runs, "all_records", broken)
    assert silver_seams._nodes("sess-1") == []
    assert silver_seams._refusals("sess-1") == []
    assert silver_seams._run_records() == []


def test_default_seams_wires_the_real_helpers():
    seams = silver_seams.default_seams()
    assert seams.git is silver_seams._git
    assert seams.sessions_for is silver_seams._sessions_for
    assert seams.nodes is silver_seams._nodes
    assert seams.refusals is silver_seams._refusals
    assert seams.run_records is silver_seams._run_records
