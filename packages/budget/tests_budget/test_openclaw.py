import sqlite3
from datetime import datetime, timezone

from agentflow_budget import openclaw

_COLS = "event_key, ts_utc, provider, model, pool, source, status, tokens_in, tokens_out, cost_usd, cost_basis, task, agent"


def _db(path):
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE budget_limits(provider, pool, window, max_requests, source, updated_at);
        CREATE TABLE usage_events(event_key, ts_utc, provider, model, pool, source, status,
                                  tokens_in, tokens_out, cost_usd, cost_basis, task, agent);
        """
    )
    return con


def _event(key, ts_utc, provider="openrouter", pool="free"):
    return (key, ts_utc, provider, "m", pool, "s", "ok", 1, 1, 0.0, "b", "t", "a")


def test_status_counts_only_todays_utc_rows(tmp_path):
    db = tmp_path / "modelcatalog.db"
    con = _db(db)
    con.execute("INSERT INTO budget_limits VALUES ('openrouter','free','day',1088,'w','t')")
    con.execute("INSERT INTO budget_limits VALUES ('openrouter','free','minute',20,'w','t')")
    con.execute("INSERT INTO budget_limits VALUES ('groq','free','day',1000,'w','t')")
    for i in range(3):
        con.execute(f"INSERT INTO usage_events ({_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    _event(f"k{i}", "2026-09-21T10:00:00"))
    # yesterday UTC: must not count
    con.execute(f"INSERT INTO usage_events ({_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                _event("old", "2026-09-20T23:59:00"))
    # different pool on same provider: must not count toward 'free'
    con.execute(f"INSERT INTO usage_events ({_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                _event("paid", "2026-09-21T11:00:00", pool="paid"))
    con.commit()
    con.close()

    now_utc = datetime(2026, 9, 21, 19, 9, tzinfo=timezone.utc)
    rows = openclaw.status(db, now_utc)
    assert len(rows) == 2  # only window == 'day' rows

    orow = next(r for r in rows if r["provider"] == "openrouter")
    assert orow["used"] == 3
    assert orow["limit"] == 1088
    assert orow["remaining"] == 1085

    grow = next(r for r in rows if r["provider"] == "groq")
    assert grow["used"] == 0 and grow["remaining"] == 1000

    # resets_at is the next 00:00 UTC expressed in the local zone
    assert grow["resets_at"].tzinfo is not None
    assert grow["resets_at"].astimezone(timezone.utc).hour == 0


def test_status_missing_db_returns_empty(tmp_path):
    assert openclaw.status(tmp_path / "no.db", datetime.now(timezone.utc)) == []


def test_status_not_a_database_returns_empty(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_text("this is not sqlite", encoding="utf-8")
    assert openclaw.status(bad, datetime.now(timezone.utc)) == []
