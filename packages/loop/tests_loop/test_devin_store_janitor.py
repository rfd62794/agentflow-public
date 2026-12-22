"""The `devin_store` janitor kind and the dispatch free-space floors
(AgentFlow_Devin_Store_Janitor_Directive). Every test builds its own
sessions.db under tmp_path - the real %APPDATA% store is never touched, and
every size threshold is injected, never allocated."""

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import devin_store_janitor as dsj
from agentflow_loop import disk_pressure as dp

NOW = datetime(2026, 11, 30, 16, 0, 0, tzinfo=timezone.utc)
GIB = 1024 ** 3


def _db(path: Path, *, tcs_rows=0, node_rows=0, old_tcs=0, old_nodes=0,
        long_node=False) -> None:
    """A minimal sessions.db in the real table shape: sessions.id TEXT,
    message_nodes.session_id TEXT, and the live tool_call_state shape, which
    has no created_at column (retention is newest-rowid based). `old_tcs` is
    accepted for the older call sites but cannot be represented in that schema."""
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, title TEXT, created_at INTEGER,
            last_activity_at INTEGER);
        CREATE TABLE message_nodes (
            row_id INTEGER PRIMARY KEY, session_id TEXT, node_id INTEGER,
            chat_message TEXT, created_at INTEGER);
        CREATE TABLE tool_call_state (
            session_id TEXT NOT NULL, tool_call_id TEXT NOT NULL,
            tool_call_json TEXT, tool_call_update_json TEXT,
            PRIMARY KEY (session_id, tool_call_id));
        """)
    now = int(time.time())
    con.execute("INSERT INTO sessions (id, title, created_at, last_activity_at)"
                " VALUES ('s1', 'live', ?, ?)", (now, now))
    for i in range(node_rows):
        sid = "s1" if i % 2 == 0 else "dead-session"
        age = 72 * 3600 if i < old_nodes else 0
        text = "{}"
        if long_node and i == node_rows - 1:
            text = ('{"message_id":"m","role":"assistant","content":"'
                    + "x" * 21_000 + '"}')
        con.execute("INSERT INTO message_nodes (session_id, node_id,"
                    " chat_message, created_at) VALUES (?,?,?,?)",
                    (sid, i, text, now - age))
    for i in range(tcs_rows):
        con.execute("INSERT INTO tool_call_state (session_id, tool_call_id,"
                    " tool_call_json, tool_call_update_json) VALUES (?,?,?,?)",
                    ("s1", f"c{i}", "{}", "{}"))
    con.commit()
    con.close()


def _settings(tmp_path, janitor_cfg=None):
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=tmp_path / "ws",
                           protected=frozenset(),
                           janitor=janitor_cfg or {"enabled": True,
                                                   "dry_run": False,
                                                   "kinds": {"devin_store": True},
                                                   "devin_store": {}})


def _seams(**kw):
    base = {"list_processes": lambda: [],
            "disk_free_gb": lambda _v: 100.0,
            "send_mail": lambda *a, **k: True}
    base.update(kw)
    return SimpleNamespace(**base)


def _ctx(**kw):
    ctx = {"log": True, "dry_run": False, "cfg": {}, "caps": {"count": 0, "bytes": 0},
           "gate": None, "cursors": None, "sizes": None, "progress": None}
    ctx.update(kw)
    return ctx


# --- tier boundaries (size injected, never allocated) -----------------------------


def test_tier_boundaries_at_exactly_3_and_8_gib():
    cfg = dsj.config(SimpleNamespace(janitor={"devin_store": {}}))
    assert dsj.tier({"size_bytes": cfg["warn_bytes"] - 1}, cfg) == "ok"
    assert dsj.tier({"size_bytes": cfg["warn_bytes"]}, cfg) == "warn"
    assert dsj.tier({"size_bytes": cfg["act_bytes"] - 1}, cfg) == "warn"
    assert dsj.tier({"size_bytes": cfg["act_bytes"]}, cfg) == "act"
    assert dsj.tier({"size_bytes": cfg["act_bytes"] + GIB}, cfg) == "act"


def test_config_reads_the_janitor_devin_store_section():
    cfg = dsj.config(SimpleNamespace(janitor={"devin_store": {
        "warn_gib": 2, "act_gib": 9, "tool_call_state_keep_latest": 50,
        "db_path": "x.db", "mode": "act"}}))
    assert cfg["warn_bytes"] == 2 * GIB and cfg["act_bytes"] == 9 * GIB
    assert cfg["keep_latest"] == 50 and cfg["db_path"] == "x.db"
    assert cfg["mode"] == "act"


def test_config_defaults_report_only_at_3_and_8_gib():
    cfg = dsj.config(SimpleNamespace(janitor={"devin_store": {}}))
    assert cfg["mode"] == "report"
    assert cfg["warn_bytes"] == 3 * GIB and cfg["act_bytes"] == 8 * GIB
    explicit = dsj.config(SimpleNamespace(janitor={"devin_store": "act"}))
    assert explicit["mode"] == "act"


# --- inspect ----------------------------------------------------------------------


def test_inspect_reads_size_tables_and_pragmas_read_only(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=4, node_rows=3)
    seam = SimpleNamespace(free_gb=lambda _v: 321.5, row_timeout_s=5.0)
    report = dsj.inspect(db, seam)
    assert report["size_bytes"] == db.stat().st_size
    assert report["free_gb"] == 321.5
    assert report["tables"]["tool_call_state"] == 4
    assert report["tables"]["message_nodes"] == 3
    assert report["tables"]["sessions"] == 1
    assert report["tables"]["subagent_heads"] is None      # absent table
    assert isinstance(report["page_count"], int)
    assert isinstance(report["freelist_count"], int)


def test_inspect_row_count_times_out_to_unknown_never_raises(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=5000)
    seam = SimpleNamespace(free_gb=lambda _v: None, row_timeout_s=0)
    report = dsj.inspect(db, seam)
    assert report["tables"]["tool_call_state"] == "unknown"


def test_inspect_missing_file_is_an_empty_report(tmp_path):
    report = dsj.inspect(tmp_path / "nope.db",
                         SimpleNamespace(free_gb=lambda _v: 1.0))
    assert report["size_bytes"] == 0 and report["tables"] == {}


# --- hold check -------------------------------------------------------------------


def test_hold_reason_refuses_on_session_locks(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db)
    locks = tmp_path / "session_locks"
    locks.mkdir()
    (locks / "held.lock").write_text("x", encoding="utf-8")
    assert "session_locks" in (dsj._hold_reason(db, _seams()) or "")


def test_hold_reason_refuses_on_a_live_wal(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db)
    wal = tmp_path / "sessions.db-wal"
    wal.write_bytes(b"\x00" * 32)
    assert "-wal" in (dsj._hold_reason(db, _seams()) or "")


def test_hold_reason_refuses_when_a_process_names_the_store(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db)
    seams = _seams(list_processes=lambda: [
        {"pid": 7, "ppid": 0, "name": "python.exe", "created": 0.0,
         "cmdline": f"devin --db {db}"}])
    assert "pid 7" in (dsj._hold_reason(db, seams) or "")


def test_hold_reason_refuses_any_live_devin_image(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db)
    seams = _seams(list_processes=lambda: [
        {"pid": 8, "ppid": 0, "name": "devin.exe", "created": 0.0,
         "cmdline": "devin"}])
    assert "live devin.exe" in (dsj._hold_reason(db, seams) or "")


def test_hold_reason_marks_locks_stale_when_no_devin_is_live(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db)
    locks = tmp_path / "session_locks"
    locks.mkdir()
    (locks / "held.lock").write_text("x", encoding="utf-8")
    assert "stale session_locks" in (dsj._hold_reason(db, _seams()) or "")


def test_hold_reason_clear_store_returns_none(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db)
    assert dsj._hold_reason(db, _seams()) is None


# --- the swap ---------------------------------------------------------------------


def test_swap_swaps_only_the_copy_and_keeps_the_backup(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=2000, old_tcs=4, node_rows=4)
    cfg = {"keep_latest": 3}
    result = dsj.swap(db, cfg, _seams())
    assert result["swapped"] is True
    # backup holds the ORIGINAL rows; the live file holds the slim copy
    backup = Path(result["backup"])
    assert backup.name.startswith("sessions.db.pre-janitor-")
    bcon = sqlite3.connect(backup)
    assert bcon.execute("select count(*) from tool_call_state").fetchone()[0] == 2000
    bcon.close()
    con = sqlite3.connect(db)
    # retention: old rows gone, then the keep-latest cap leaves 3
    assert con.execute("select count(*) from tool_call_state").fetchone()[0] == 3
    # dead-session message_nodes dropped inside the copy only
    assert con.execute("select count(*) from message_nodes").fetchone()[0] == 2
    con.close()
    assert not (tmp_path / "sessions.db.janitor-new").exists()
    assert result["before_bytes"] > result["after_bytes"]


def test_retention_48h_truncates_and_drops_idle_sessions(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, node_rows=4, old_nodes=2)
    now = int(time.time())
    con = sqlite3.connect(db)
    old = now - 8 * 86400
    con.execute("INSERT INTO sessions (id, title, created_at, last_activity_at)"
                " VALUES ('idle', 'old', ?, ?)", (old, old))
    con.execute("INSERT INTO message_nodes (session_id, node_id, chat_message,"
                " created_at) VALUES ('idle', 90, '{}', ?)", (now,))
    con.execute("INSERT INTO tool_call_state (session_id, tool_call_id,"
                " tool_call_json, tool_call_update_json)"
                " VALUES ('idle', 'oldc', '{}', '{}')")
    long_text = json.dumps({"message_id": "m", "role": "assistant",
                            "content": "x" * 21_000})
    con.execute("INSERT INTO message_nodes (session_id, node_id, chat_message,"
                " created_at) VALUES ('s1', 99, ?, ?)", (long_text, now))
    con.commit()
    out = dsj._apply_retention(con, {
        "keep_latest": 1000, "message_keep_hours": 48,
        "session_idle_days": 7, "chat_message_max_bytes": 20_000},
        datetime.now(timezone.utc))
    con.commit()
    assert out["sessions_idle"] == 1
    assert con.execute("select count(*) from sessions where id='idle'").fetchone()[0] == 0
    assert con.execute(
        "select count(*) from message_nodes where session_id='idle'"
    ).fetchone()[0] == 0
    cutoff = now - 48 * 3600
    assert con.execute("select count(*) from message_nodes where created_at < ?",
                       (cutoff,)).fetchone()[0] == 0
    row = con.execute("select chat_message from message_nodes where node_id=99").fetchone()
    assert row is not None and len(row[0].encode("utf-8")) <= 20_000
    assert "truncated by agentflow" in row[0]
    json.loads(row[0])                                  # still valid JSON
    con.close()


def test_swap_free_space_precheck_aborts_before_copying(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=4)
    result = dsj.swap(db, {"keep_latest": 2}, _seams(disk_free_gb=lambda _v: 0.0))
    assert result["swapped"] is False
    assert "free-space precheck" in result["held"]
    assert not list(tmp_path.glob("*.pre-janitor-*"))
    assert sqlite3.connect(db).execute(
        "select count(*) from tool_call_state").fetchone()[0] == 4


def test_free_space_precheck_requires_the_real_peak(tmp_path, monkeypatch):
    """Peak disk is 2 x the current store + 1.5 x the slim estimate (a full-size
    copy, the vacuum, and the full-size backup), not just 1.5 x the estimate."""
    gib = dsj.slim.GIB
    monkeypatch.setattr(dsj.slim, "estimate_slim_bytes", lambda con, cfg, now=None: gib)

    class BigStore(type(tmp_path)):
        def stat(self, *a, **k):
            return SimpleNamespace(st_size=10 * gib, st_mtime_ns=0)

    path = BigStore(tmp_path / "sessions.db")
    cfg = {"free_margin_bytes": 0}
    # the old rule needed 1.5 GiB; the real peak needs 2 x 10 + 1.5 = 21.5 GiB
    low = _seams(disk_free_gb=lambda _v: 20.0)
    ok = _seams(disk_free_gb=lambda _v: 22.0)
    hold = dsj.slim.free_space_precheck(None, path, cfg, low)
    assert hold is not None and "free-space precheck" in hold["held"]
    assert dsj.slim.free_space_precheck(None, path, cfg, ok) is None


def test_swap_verify_failure_aborts_before_backup(tmp_path, monkeypatch):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=4)
    monkeypatch.setattr(dsj.slim, "verify_copy", lambda _s, _d: "integrity_check: bad")
    result = dsj.swap(db, {"keep_latest": 2}, _seams())
    assert result["swapped"] is False and "verify failed" in result["held"]
    assert not list(tmp_path.glob("*.pre-janitor-*"))
    assert sqlite3.connect(db).execute(
        "select count(*) from tool_call_state").fetchone()[0] == 4


def test_backup_name_is_timestamped_and_cleanup_needs_use_evidence(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=4)
    result = dsj.swap(db, {"keep_latest": 2}, _seams())
    assert result["swapped"] is True
    backup = Path(result["backup"])
    assert "T" in backup.name and backup.name.endswith("Z")
    old_backup = tmp_path / "sessions.db.pre-janitor-20251129T000000Z"
    os.replace(backup, old_backup)
    os.replace(Path(str(backup) + ".install.json"),
               Path(str(old_backup) + ".install.json"))
    assert dsj.slim.cleanup_old_backups(db, {"backup_grace_hours": 24}) == []
    os.utime(db, None)                    # replacement store written since install
    removed = dsj.slim.cleanup_old_backups(db, {"backup_grace_hours": 24})
    assert removed and not old_backup.exists()
    assert not Path(str(old_backup) + ".install.json").exists()


def test_backup_path_collision_gets_a_unique_suffix(tmp_path):
    db = tmp_path / "sessions.db"
    stamp = datetime(2026, 11, 30, 18, 0, 0, tzinfo=timezone.utc)
    first = tmp_path / "sessions.db.pre-janitor-20261130T180000Z"
    first.write_text("taken", encoding="utf-8")
    assert dsj.slim.backup_path(db, stamp).name.endswith("T180000Z-2")


def test_swap_defers_when_the_hold_check_fails(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=3)
    locks = tmp_path / "session_locks"
    locks.mkdir()
    (locks / "x").write_text("1", encoding="utf-8")
    result = dsj.swap(db, {"keep_latest": 100}, _seams())
    assert result["swapped"] is False and "session_locks" in result["held"]
    assert sqlite3.connect(db).execute(
        "select count(*) from tool_call_state").fetchone()[0] == 3
    assert not list(tmp_path.glob("*.pre-janitor-*"))


def test_swap_recheck_catches_a_lock_that_appeared_mid_swap(tmp_path):
    """The second hold check runs after the copy is built: a lock appearing
    between the checks leaves the original untouched and the tmp removed."""
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=3)
    calls = {"n": 0}

    def lister():
        calls["n"] += 1
        # appear 'live' only once the copy exists
        if (tmp_path / "sessions.db.janitor-new").exists():
            return [{"pid": 9, "ppid": 0, "name": "devin", "created": 0.0,
                     "cmdline": f"devin {db}"}]
        return []

    result = dsj.swap(db, {"keep_latest": 100},
                      _seams(list_processes=lister))
    assert result["swapped"] is False and "pid 9" in result["held"]
    assert sqlite3.connect(db).execute(
        "select count(*) from tool_call_state").fetchone()[0] == 3
    assert not (tmp_path / "sessions.db.janitor-new").exists()
    assert not list(tmp_path.glob("*.pre-janitor-*"))


# --- the kind ---------------------------------------------------------------------


def test_kind_registered():
    from agentflow_loop import janitor
    assert "devin_store" in janitor.KINDS
    assert "devin_store" not in janitor.NOT_YET_BUILT


def test_kind_without_a_path_seam_is_inert(tmp_path):
    """No [janitor.devin_store] db_path and no devin_store_path seam: the
    kind contributes nothing - it never probes the real %APPDATA% store."""
    st = _settings(tmp_path)
    out = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, _seams(), out, _ctx())
    assert out == {"reaped": [], "reported": [], "skipped": [], "errors": []}


def test_kind_absent_store_is_a_skip(tmp_path):
    st = _settings(tmp_path, {"devin_store": {"db_path": str(tmp_path / "none.db")}})
    out = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, _seams(), out, _ctx())
    assert any("absent" in s for s in out["skipped"])


def test_kind_warn_reports_and_mails_once_a_day(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=2)
    st = _settings(tmp_path, {"devin_store": {
        "db_path": str(db), "warn_gib": 0, "act_gib": 5}})
    mails = []
    seams = _seams(send_mail=lambda *a, **k: mails.append(a) or True)
    out = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, seams, out, _ctx())
    assert any("warn" in r for r in out["reported"])
    assert len(mails) == 1
    out2 = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, seams, out2, _ctx())
    assert len(mails) == 1                              # same UTC day: no resend


def test_kind_act_swaps_and_reports_sizes(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=6, old_tcs=3)
    st = _settings(tmp_path, {"devin_store": {
        "db_path": str(db), "warn_gib": 0, "act_gib": 0,
        "tool_call_state_keep_latest": 2, "mode": "act"}})
    mails = []
    seams = _seams(send_mail=lambda *a, **k: mails.append(a) or True)
    out = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, seams, out, _ctx())
    assert any("swapped" in r for r in out["reported"])
    assert sqlite3.connect(db).execute(
        "select count(*) from tool_call_state").fetchone()[0] == 2
    assert mails                                         # the act mail went out


def test_kind_act_tier_is_report_only_until_explicit_act_mode(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=6)
    st = _settings(tmp_path, {"devin_store": {
        "db_path": str(db), "warn_gib": 0, "act_gib": 0}})
    out = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, _seams(), out, _ctx())
    assert any("report-only default" in r for r in out["reported"])
    assert sqlite3.connect(db).execute(
        "select count(*) from tool_call_state").fetchone()[0] == 6


def test_kind_stale_lock_defers_and_mails_once(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=2)
    locks = tmp_path / "session_locks"
    locks.mkdir()
    (locks / "stale.lock").write_text("x", encoding="utf-8")
    st = _settings(tmp_path, {"devin_store": {
        "db_path": str(db), "warn_gib": 0, "act_gib": 0, "mode": "act"}})
    mails = []
    seams = _seams(send_mail=lambda *a, **k: mails.append(a) or True)
    out = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, seams, out, _ctx())
    assert any("stale session_locks" in s for s in out["skipped"])
    assert len(mails) == 1
    out2 = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, seams, out2, _ctx())
    assert len(mails) == 1


def test_kind_run_lock_blocks_a_second_swap(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=2)
    st = _settings(tmp_path, {"devin_store": {
        "db_path": str(db), "warn_gib": 0, "act_gib": 0, "mode": "act"}})
    lockdir = tmp_path / "sd"
    lockdir.mkdir()
    (lockdir / dsj.RUN_LOCK_NAME).write_text('{"pid": 123, "at": 1}', encoding="utf-8")
    seams = _seams(pid_alive=lambda pid: pid == 123)
    out = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, seams, out, _ctx())
    assert any("run lock held by pid 123" in s for s in out["skipped"])
    assert sqlite3.connect(db).execute(
        "select count(*) from tool_call_state").fetchone()[0] == 2


def test_kind_dry_run_never_swaps(tmp_path):
    db = tmp_path / "sessions.db"
    _db(db, tcs_rows=6, old_tcs=3)
    st = _settings(tmp_path, {"devin_store": {
        "db_path": str(db), "warn_gib": 0, "act_gib": 0}})
    out = {"reaped": [], "reported": [], "skipped": [], "errors": []}
    dsj.devin_store(st, NOW, _seams(), out, _ctx(dry_run=True))
    assert any("would swap" in r for r in out["reported"])
    assert sqlite3.connect(db).execute(
        "select count(*) from tool_call_state").fetchone()[0] == 6


# --- the free-space floors ---------------------------------------------------------


def test_floor_hold_edges():
    assert dp.floor_hold(59.9, dp.DISPATCH_MIN_FREE_GB, "dispatch") is not None
    assert dp.floor_hold(dp.DISPATCH_MIN_FREE_GB, dp.DISPATCH_MIN_FREE_GB,
                         "dispatch") is None
    assert dp.floor_hold(dp.HEADLESS_MIN_FREE_GB - 0.1,
                         dp.HEADLESS_MIN_FREE_GB, "headless run") is not None
    assert dp.floor_hold(dp.HEADLESS_MIN_FREE_GB,
                         dp.HEADLESS_MIN_FREE_GB, "headless run") is None
    assert dp.floor_hold(None, dp.DISPATCH_MIN_FREE_GB, "dispatch") is None


def test_state_free_gb_uses_the_injected_reader(tmp_path):
    st = SimpleNamespace(state_dir=tmp_path / "sd")
    reader = lambda _v: [{"drive": "C:", "free_gb": 59.9},
                         {"drive": "D:", "free_gb": 500.0}]
    assert dp.state_free_gb(st, free_reader=reader) == 59.9
    assert dp.state_free_gb(st, free_reader=lambda _v: (_ for _ in ()).throw(
        OSError("wmi gone"))) is None


def test_admission_disk_hold_edges(tmp_path):
    from directive_queue_mcp import admission
    st = SimpleNamespace(state_dir=tmp_path / "sd", janitor={})
    low = SimpleNamespace(disk_free_gb=lambda _v: 59.9)
    assert "60 GB" in (admission._disk_hold("devin", st, low) or "")
    ok = SimpleNamespace(disk_free_gb=lambda _v: 60.0)
    assert admission._disk_hold("devin", st, ok) is None
    no_seam = SimpleNamespace()
    assert admission._disk_hold("devin", st, no_seam) is None


def test_admission_disk_hold_follows_the_configured_floor(tmp_path):
    from directive_queue_mcp import admission
    probe = SimpleNamespace(disk_free_gb=lambda _v: 50.0)
    lowered = SimpleNamespace(state_dir=tmp_path / "sd",
                              janitor={"disk": {"dispatch_min_free_gb": 40}})
    assert admission._disk_hold("devin", lowered, probe) is None       # 50 >= 40
    raised = SimpleNamespace(state_dir=tmp_path / "sd",
                             janitor={"disk": {"dispatch_min_free_gb": 55}})
    assert "55 GB" in (admission._disk_hold("devin", raised, probe) or "")
    off = SimpleNamespace(state_dir=tmp_path / "sd",
                          janitor={"disk": {"dispatch_min_free_gb": 0}})
    assert admission._disk_hold("devin", off, SimpleNamespace(
        disk_free_gb=lambda _v: 0.5)) is None                          # 0 = no floor
    typo = SimpleNamespace(state_dir=tmp_path / "sd",
                           janitor={"disk": {"dispatch_min_free_gb": "forty"}})
    assert "60 GB" in (admission._disk_hold("devin", typo, probe) or "")  # typo keeps 60


def test_headless_disk_hold_edges(tmp_path, monkeypatch):
    from agentflow_loop.pulse_steps import pacing
    st = SimpleNamespace(state_dir=tmp_path / "sd")
    monkeypatch.setattr(dp, "state_free_gb", lambda _s: 29.9)
    assert "30 GB" in (pacing._headless_disk_hold(st) or "")
    monkeypatch.setattr(dp, "state_free_gb", lambda _s: 30.0)
    assert pacing._headless_disk_hold(st) is None

    def boom(_s):
        raise OSError("probe gone")
    monkeypatch.setattr(dp, "state_free_gb", boom)
    assert pacing._headless_disk_hold(st) is None       # fail open
