import json
import sqlite3
import urllib.error
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest

from agentflow_budget import devin_track
from agentflow_models.catalog import Catalog, Family, Variant


def L(h=12, mi=0):
    return datetime(2026, 9, 25, h, mi).astimezone()   # Friday


def _resp(obj):
    return BytesIO(json.dumps(obj).encode())


def _creds(tmp_path, key="devin-session-token$abc"):
    path = tmp_path / "credentials.toml"
    path.write_text(
        f'windsurf_api_key = "{key}"\n'
        'api_server_url = "https://server.codeium.com"\n'
        'devin_webapp_host = "app.devin.ai"\n', encoding="utf-8")
    return path


QUOTA_BODY = {"is_quota_plan": True, "has_quota_allocation": True,
              "daily_percentage": 12, "weekly_percentage": 34,
              "daily_reset_at": "2026-09-26T00:00:00-08:00",
              "weekly_reset_at": "2026-09-27T00:00:00-08:00",
              "overage_balance": -2.5, "hide_daily_quota": False}

STATUS_BODY = {"userStatus": {
    "teamsTier": "TEAMS_TIER_DEVIN_PRO",
    "planStatus": {
        "planInfo": {"planName": "Pro", "teamsTier": "TEAMS_TIER_DEVIN_PRO",
                     "isDevin": True, "billingStrategy": "BILLING_STRATEGY_QUOTA",
                     "hideDailyQuota": False,
                     "devinInfo": {"orgId": "org-abc", "isAdmin": True,
                                   "requestUsageAction": {"label": "ask admin"}}},
        "planStart": "2026-09-22T21:16:08Z", "planEnd": "2026-10-22T21:16:08Z",
        "dailyQuotaRemainingPercent": 88, "weeklyQuotaRemainingPercent": 66,
        "overageBalanceMicros": "-2500000",
        "dailyQuotaResetAtUnix": "1790409600",
        "weeklyQuotaResetAtUnix": "1790496000"}}}


def _write_db(path: Path, sessions, nodes=()):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, "
                "working_directory TEXT, backend_type TEXT, model TEXT, "
                "agent_mode TEXT, created_at INTEGER, last_activity_at INTEGER, "
                "title TEXT, main_chain_id INTEGER, shell_last_seen_index INTEGER, "
                "cogs_json TEXT, workspace_dirs TEXT, hidden INTEGER DEFAULT 0, "
                "metadata TEXT)")
    con.execute("CREATE TABLE message_nodes (row_id INTEGER PRIMARY KEY "
                "AUTOINCREMENT, session_id TEXT, node_id INTEGER, "
                "parent_node_id INTEGER, chat_message TEXT, created_at INTEGER, "
                "metadata TEXT, UNIQUE(session_id, node_id))")
    con.executemany("INSERT INTO sessions (id, working_directory, model, "
                    "created_at, last_activity_at, metadata) "
                    "VALUES (?,?,?,?,?,?)", sessions)
    con.executemany("INSERT INTO message_nodes (session_id, node_id, "
                    "chat_message, created_at, metadata) VALUES (?,?,?,?,?)", nodes)
    con.commit()
    con.close()


def _dim_meta(input_t=None, output_t=None, cached=None, model=None, msgs=None):
    dims = []
    for uid, val in (("input_tokens", input_t), ("output_tokens", output_t),
                     ("cached_input_tokens", cached),
                     ("agent_messages", msgs)):
        if val is not None:
            dims.append({"uid": uid, "kind": {"CumulativeMetric": {"value": val}}})
    if model is not None:
        dims.append({"uid": "model", "kind": {"Metric": {"value": model}}})
    return json.dumps({"response_dimensions": dims})


# --- credentials ------------------------------------------------------------

def test_load_credentials_reads_toml(tmp_path):
    c = devin_track.load_credentials(_creds(tmp_path))
    assert c == {"api_key": "devin-session-token$abc",
                 "api_server": "https://server.codeium.com",
                 "webapp_host": "https://app.devin.ai"}


def test_load_credentials_missing_and_broken(tmp_path):
    assert devin_track.load_credentials(tmp_path / "nope.toml") is None
    bad = tmp_path / "bad.toml"
    bad.write_text("not toml [[[", encoding="utf-8")
    assert devin_track.load_credentials(bad) is None
    nokey = tmp_path / "nokey.toml"
    nokey.write_text('api_server_url = "x"\n', encoding="utf-8")
    assert devin_track.load_credentials(nokey) is None


# --- HTTP readers -------------------------------------------------------------

def test_quota_usage_normalized(tmp_path):
    seen = {}

    def opener(req, timeout):
        seen["url"] = req.full_url
        seen["auth"] = req.headers.get("Authorization")
        return _resp(QUOTA_BODY)

    c = devin_track.load_credentials(_creds(tmp_path))
    q = devin_track.quota_usage(c["webapp_host"], "org-abc", c["api_key"],
                                opener=opener)
    assert seen["url"] == "https://app.devin.ai/api/org-abc/billing/quota/usage"
    assert seen["auth"] == "Bearer devin-session-token$abc"
    assert q == {"available": True, "daily_pct": 12, "weekly_pct": 34,
                 "daily_reset_at": "2026-09-26T00:00:00-08:00",
                 "weekly_reset_at": "2026-09-27T00:00:00-08:00",
                 "overage_usd": -2.5, "hide_daily_quota": False,
                 "is_quota_plan": True}


def test_user_status_normalized(tmp_path):
    def opener(req, timeout):
        body = json.loads(req.data)
        assert body["metadata"]["apiKey"].startswith("devin-session-token$")
        assert req.headers.get("Connect-protocol-version") == "1"
        return _resp(STATUS_BODY)

    c = devin_track.load_credentials(_creds(tmp_path))
    s = devin_track.user_status(c, opener=opener)
    assert s["available"] is True
    assert s["org_id"] == "org-abc"
    assert s["plan_name"] == "Pro"
    assert s["billing_strategy"] == "BILLING_STRATEGY_QUOTA"
    assert s["daily_remaining_pct"] == 88
    assert s["weekly_remaining_pct"] == 66
    assert s["overage_usd"] == -2.5
    assert s["plan_start"] == "2026-09-22T21:16:08Z"
    assert s["usage_action"] == "ask admin"


def test_collect_quota_prefers_quota_endpoint(tmp_path):
    calls = []

    def opener(req, timeout):
        calls.append(req.full_url)
        if "billing/quota/usage" in req.full_url:
            return _resp(QUOTA_BODY)
        return _resp(STATUS_BODY)

    c = devin_track.load_credentials(_creds(tmp_path))
    q = devin_track.collect_quota(c, opener=opener)
    assert q["source"] == "quota_usage"
    assert q["daily_pct"] == 12 and q["weekly_pct"] == 34
    assert q["org_id"] == "org-abc"          # merged in from user_status
    assert len(calls) == 2                   # status (for org) + quota


def test_collect_quota_falls_back_to_user_status(tmp_path):
    def opener(req, timeout):
        if "billing/quota/usage" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, None)
        return _resp(STATUS_BODY)

    c = devin_track.load_credentials(_creds(tmp_path))
    q = devin_track.collect_quota(c, opener=opener)
    assert q["available"] and q["source"] == "user_status"
    assert q["daily_pct"] == 12.0            # 100 - 88 remaining
    assert q["weekly_pct"] == 34.0


def test_collect_quota_no_credentials():
    q = devin_track.collect_quota(None)
    assert q == {"available": False, "error": "no devin credentials"}


def test_collect_quota_both_down(tmp_path):
    def opener(req, timeout):
        raise OSError("offline")

    c = devin_track.load_credentials(_creds(tmp_path))
    q = devin_track.collect_quota(c, opener=opener)
    assert q["available"] is False
    assert "quota:" in q["error"] and "status:" in q["error"]


def test_token_never_in_output(tmp_path):
    secret = "devin-session-token$supersecretvalue0123456789"

    def opener(req, timeout):
        raise OSError("refused")

    c = devin_track.load_credentials(_creds(tmp_path, key=secret))
    q = devin_track.collect_quota(c, opener=opener)
    s = devin_track.user_status(c, opener=opener)
    assert secret not in json.dumps(q) and secret not in json.dumps(s)


def test_token_scrubbed_from_echoed_error(tmp_path):
    """A proxy reflecting the request body in its error page must not put the
    session token into the returned error string."""
    secret = "devin-session-token$echoval0000000000000000000"

    def opener(req, timeout):
        raise urllib.error.HTTPError(
            req.full_url, 502, "bad", {},
            BytesIO(f'{{"echo": "{secret}", "code": "x"}}'.encode()))

    c = devin_track.load_credentials(_creds(tmp_path, key=secret))
    s = devin_track.user_status(c, opener=opener)
    assert secret not in json.dumps(s)
    assert "***" in s["error"]


def test_webapp_host_prefixed_not_lstripped(tmp_path):
    """lstrip('https://') would mangle a host like staging.devin.ai."""
    path = tmp_path / "credentials.toml"
    path.write_text('windsurf_api_key = "devin-session-token$x"\n'
                    'devin_webapp_host = "staging.devin.ai"\n',
                    encoding="utf-8")
    assert devin_track.load_credentials(path)["webapp_host"] == \
        "https://staging.devin.ai"


def test_user_status_string_quota_fields(tmp_path):
    """Connect JSON can send int64s as strings; the pct fields must coerce."""
    body = json.loads(json.dumps(STATUS_BODY))
    ps = body["userStatus"]["planStatus"]
    ps["dailyQuotaRemainingPercent"] = "88"
    ps["weeklyQuotaRemainingPercent"] = "66"

    def opener(req, timeout):
        return _resp(body)

    c = devin_track.load_credentials(_creds(tmp_path))
    s = devin_track.user_status(c, opener=opener)
    assert s["daily_remaining_pct"] == 88.0
    q = devin_track.collect_quota(c, org_id="org-abc", opener=lambda r, timeout: _resp(QUOTA_BODY))
    assert q["available"] is True


# --- sessions.db readers ------------------------------------------------------

def _base_sessions(db):
    recent = int(datetime(2026, 9, 25, 10).timestamp())
    old = int(datetime(2026, 9, 24, 10).timestamp())
    _write_db(db, [
        ("s-int", "C:\\Github\\AgentFlow", "swe-2-high", recent - 3600, recent,
         _dim_meta(input_t=1000, output_t=200, cached=5000, model="SWE-2 High")),
        ("s-disp", "C:\\Github\\.worktrees\\AgentFlow--x", "swe-2-high",
         recent - 1800, recent, None),                       # no rollup -> node scan
        ("s-old", "C:\\Github\\Old", "swe-2-high", old, old, None),
    ], [
        ("s-disp", 1, json.dumps({"role": "assistant", "metadata": {
            "generation_model": "swe-2-high", "request_id": "r1",
            "metrics": {"input_tokens": 300, "output_tokens": 50,
                        "cache_read_tokens": 900}}}), recent, None),
        ("s-disp", 2, json.dumps({"role": "assistant", "metadata": {
            "generation_model": "swe-2-high", "request_id": "r1",
            "metrics": {"input_tokens": 300, "output_tokens": 50}}}),
         recent, None),                                       # same request_id: once
        ("s-disp", 3, json.dumps({"role": "tool", "metadata": {
            "metrics": {"input_tokens": 9999}}}), recent, None),
    ])


def test_session_rollups_rollup_and_node_fallback(tmp_path):
    db = tmp_path / "sessions.db"
    _base_sessions(db)
    out = devin_track.session_rollups(
        db, L(h=0), L(h=23))
    assert out["available"] is True
    kinds = out["by_kind"]
    assert kinds["interactive"]["sessions"] == 1   # s-int; s-old is before `since`
    assert kinds["dispatched"]["sessions"] == 1
    assert kinds["interactive"]["input_tokens"] == 1000
    assert kinds["dispatched"]["input_tokens"] == 300      # request_id deduped
    assert kinds["dispatched"]["cache_read_tokens"] == 900
    # by_model keys on the session's model id, not the rollup's display label.
    assert out["by_model"]["swe-2-high"]["input_tokens"] == 1300
    assert "SWE-2 High" not in out["by_model"]


def test_session_rollups_missing_db(tmp_path):
    out = devin_track.session_rollups(tmp_path / "nope.db", L(h=0), L())
    assert out["available"] is False


def test_context_fill_reads_num_tokens_preceding(tmp_path):
    db = tmp_path / "sessions.db"
    recent = int(datetime(2026, 9, 25, 10).timestamp())
    _write_db(db, [("s1", "C:\\Github\\A", "swe-2-high", recent - 100, recent, None)],
              [("s1", 1, "{}", recent, json.dumps({"num_tokens_preceding": 80000})),
               ("s1", 2, "{}", recent, json.dumps({"num_tokens_preceding": 120000}))])
    fills = devin_track.context_fill(db)
    assert fills["sessions"] == [{"id": "s1", "model": "swe-2-high",
                                  "context_tokens": 120000,
                                  "last_activity_at": recent}]


def test_context_fill_reports_newest_not_peak(tmp_path):
    """After compaction the newest fill drops; MAX() would warn forever."""
    db = tmp_path / "sessions.db"
    recent = int(datetime(2026, 9, 25, 10).timestamp())
    _write_db(db, [("s1", "C:\\Github\\A", "swe-2-high", recent - 100, recent, None)],
              [("s1", 1, "{}", recent, json.dumps({"num_tokens_preceding": 250000})),
               ("s1", 2, "{}", recent, json.dumps({"num_tokens_preceding": 30000}))])
    assert devin_track.context_fill(db)["sessions"][0]["context_tokens"] == 30000


def test_db_none_and_non_dict_json(tmp_path):
    assert devin_track.session_rollups(None, L(h=0), L())["available"] is False
    assert devin_track.context_fill(None)["available"] is False
    db = tmp_path / "sessions.db"
    recent = int(datetime(2026, 9, 25, 10).timestamp())
    _write_db(db, [
        ("bad-meta", "C:\\Github\\A", "m", recent - 10, recent, "[1,2,3]"),
        ("bad-msg", "C:\\Github\\B", "m", recent - 10, recent, None),
    ], [
        ("bad-msg", 1, '"just a string"', recent, None),
        ("bad-msg", 2, json.dumps({"role": "assistant", "metadata": "nope"}),
         recent, None),
    ])
    out = devin_track.session_rollups(db, L(h=0), L(h=23))
    assert out["available"] is True            # bad rows skipped, not fatal
    assert out["by_kind"]["interactive"]["sessions"] == 2


def test_session_rollups_degrades_when_node_totals_fails(tmp_path, monkeypatch):
    """session_rollups does not raise when the per-session fallback query fails."""
    db = tmp_path / "sessions.db"
    recent = int(datetime(2026, 9, 25, 10).timestamp())
    # Create a session without response_dimensions, so it will need _node_totals
    _write_db(db, [("s-no-dims", "C:\\Github\\.worktrees\\AgentFlow--x", "swe-2-high",
                    recent - 1800, recent, None)], [])
    # Monkeypatch _node_totals to raise sqlite3.Error
    def raise_error(con, session_id, since):
        raise sqlite3.Error("Simulated query failure")
    monkeypatch.setattr(devin_track, "_node_totals", raise_error)
    # Verify session_rollups returns without raising and treats failure as zeros
    out = devin_track.session_rollups(db, L(h=0), L(h=23))
    assert out["available"] is True
    assert out["by_kind"]["dispatched"]["sessions"] == 1
    assert out["by_kind"]["dispatched"]["input_tokens"] == 0.0
    assert out["sessions"][0]["input_tokens"] == 0.0


def test_open_ro_refuses_writes(tmp_path):
    db = tmp_path / "sessions.db"
    _base_sessions(db)
    con = devin_track._open_ro(db)
    with pytest.raises(sqlite3.OperationalError):
        con.execute("CREATE TABLE nope (x)")


def test_record_trims_to_max_lines(tmp_path, monkeypatch):
    path = tmp_path / "devin-usage.jsonl"
    path.write_text("\n".join("{}" for _ in range(6000)) + "\n", encoding="utf-8")
    monkeypatch.setattr(devin_track, "MAX_SNAPSHOT_LINES", 10)
    assert devin_track.record(path, {"daily_pct": 1}, L()) is True
    assert len(path.read_text().splitlines()) == 10


# --- record / evaluate --------------------------------------------------------

def _catalog():
    return Catalog(families=(Family(
        name="SWE-2", id="swe-2",
        variants=(Variant(id="swe-2-high", label="SWE-2 High",
                          context_tokens=262000, free=True),)),))


def test_record_appends_on_change_heartbeats_on_flat(tmp_path):
    path = tmp_path / "devin-usage.jsonl"
    snap = {"daily_pct": 10, "weekly_pct": 20, "overage_usd": 0,
            "input_tokens": 1, "output_tokens": 2}
    assert devin_track.record(path, snap, L(h=10)) is True
    assert devin_track.record(path, snap, L(h=10, mi=30)) is False   # unchanged
    assert devin_track.record(path, {**snap, "daily_pct": 11}, L(h=11)) is True
    assert devin_track.record(path, {**snap, "daily_pct": 11},
                              L(h=11) + devin_track.SNAPSHOT_HEARTBEAT
                              + timedelta(minutes=1)) is True        # heartbeat
    assert len(path.read_text().splitlines()) == 3


def test_evaluate_quota_over_reserve_warns(tmp_path):
    db = tmp_path / "sessions.db"
    _base_sessions(db)
    quota = {"available": True, "daily_pct": 85, "weekly_pct": 30,
             "overage_usd": 0.0, "source": "quota_usage"}
    out = devin_track.evaluate(db, quota, catalog=_catalog(), now=L())
    assert out["ok"] is False
    assert any("daily quota at 85%" in w for w in out["warnings"])


def test_evaluate_overage_drift_warns(tmp_path):
    db = tmp_path / "sessions.db"
    _base_sessions(db)
    snap = tmp_path / "devin-usage.jsonl"
    snap.write_text(json.dumps({"ts": L(h=8).isoformat(), "overage_usd": -1.0})
                    + "\n", encoding="utf-8")
    quota = {"available": True, "daily_pct": 10, "weekly_pct": 10,
             "overage_usd": -2.75, "source": "quota_usage"}
    out = devin_track.evaluate(db, quota, snap_path=snap, now=L())
    assert out["drift_overage_usd"] == pytest.approx(1.75)
    assert any("extra usage billed $1.75" in w for w in out["warnings"])


def test_evaluate_context_fill_warns_near_window(tmp_path):
    db = tmp_path / "sessions.db"
    recent = int(datetime(2026, 9, 25, 10).timestamp())
    _write_db(db, [("hot", "C:\\Github\\A", "swe-2-high", recent - 10, recent, None)],
              [("hot", 1, "{}", recent,
                json.dumps({"num_tokens_preceding": 240000}))])  # 92% of 262K
    out = devin_track.evaluate(db, {"available": False, "error": "x"},
                               catalog=_catalog(), now=L())
    fills = {c["id"]: c for c in out["context"]}
    assert fills["hot"]["fill"] == pytest.approx(240000 / 262000, abs=0.001)
    assert any("hot" in w and "context" in w for w in out["warnings"])


def test_evaluate_hide_daily_suppresses_daily_line(tmp_path):
    db = tmp_path / "sessions.db"
    _base_sessions(db)
    quota = {"available": True, "daily_pct": 99, "weekly_pct": 10,
             "overage_usd": 0.0, "hide_daily_quota": True,
             "source": "user_status"}
    out = devin_track.evaluate(db, quota, now=L())
    assert not any("daily quota" in w for w in out["warnings"])


def test_render_text_smoke(tmp_path):
    db = tmp_path / "sessions.db"
    _base_sessions(db)
    quota = dict(QUOTA_BODY)
    quota.update({"available": True, "daily_pct": 12, "weekly_pct": 34,
                  "overage_usd": -2.5, "plan_name": "Pro"})
    out = devin_track.evaluate(db, quota, catalog=_catalog(), now=L())
    text = devin_track.render_text(out)
    assert "Devin quota: day 12% used" in text
    assert "week 34% used" in text
    assert "overage $2.50" in text
    assert "dispatched:" in text and "interactive:" in text


# --- credit meter (Spend_Ceiling_Directive) ------------------------------------

def _cost_meta(credits=None, acu=None, **dims):
    meta = {}
    if credits is not None:
        meta["total_credit_cost"] = credits
    if acu is not None:
        meta["total_acu_cost"] = acu
    if dims:
        meta.update(json.loads(_dim_meta(**dims)))
    return json.dumps(meta)


def test_credit_totals_bucket_by_session_start_day(tmp_path):
    """L() is Friday 2026-09-25: Monday is the 21st. A session charges its
    whole meter to the day it started (the runs.jsonl attribution), so last
    Sunday's session lands in credits_total but not credits_week."""
    db = tmp_path / "sessions.db"
    fri = int(datetime(2026, 9, 25, 9).timestamp())
    wed = int(datetime(2026, 9, 23, 9).timestamp())
    sun = int(datetime(2026, 9, 20, 9).timestamp())          # before Monday
    _write_db(db, [
        ("today", "C:\\Github\\A", "m", fri, fri, _cost_meta(3.5, 0.7)),
        ("week", "C:\\Github\\B", "m", wed, wed, _cost_meta(2.0, 0.4)),
        ("last-week", "C:\\Github\\C", "m", sun, sun, _cost_meta(10.0, 2.0)),
        ("no-cost", "C:\\Github\\D", "m", fri, fri, None),
    ])
    out = devin_track.credit_totals(db, L())
    assert out["available"] is True and out["sessions"] == 4
    assert out["credits_today"] == pytest.approx(3.5)
    assert out["acu_today"] == pytest.approx(0.7)
    assert out["credits_week"] == pytest.approx(5.5)
    assert out["credits_total"] == pytest.approx(15.5)
    assert out["acu_total"] == pytest.approx(3.1)


def test_credit_totals_missing_db(tmp_path):
    out = devin_track.credit_totals(tmp_path / "nope.db", L())
    assert out["available"] is False
    out = devin_track.credit_totals(None, L())
    assert out["available"] is False


def test_session_rollups_carry_per_session_credits(tmp_path):
    db = tmp_path / "sessions.db"
    ts = int(datetime(2026, 9, 25, 10).timestamp())
    _write_db(db, [("s", "C:\\Github\\A", "m", ts - 60, ts,
                    _cost_meta(2.5, 0.5))])
    out = devin_track.session_rollups(db, L(h=0), L(h=23))
    assert out["sessions"][0]["credits"] == 2.5
    assert out["sessions"][0]["acu"] == 0.5


def test_evaluate_snapshot_carries_credits_and_quota_resets(tmp_path):
    """The gate reads the snapshot line itself: credit buckets, the quota
    windows' own resets, and the daily-quota suppression flag."""
    db = tmp_path / "sessions.db"
    ts = int(datetime(2026, 9, 25, 9).timestamp())
    _write_db(db, [("s", "C:\\Github\\A", "m", ts, ts, _cost_meta(4.25, 0.9))])
    snap = tmp_path / "devin-usage.jsonl"
    quota = {"available": True, "daily_pct": 12, "weekly_pct": 34,
             "daily_reset_at": "2026-09-26T00:00:00-04:00",
             "weekly_reset_at": "2026-09-29T00:00:00-04:00",
             "overage_usd": 0.0, "source": "quota_usage"}
    out = devin_track.evaluate(db, quota, snap_path=snap, now=L())
    assert out["credits"]["credits_today"] == pytest.approx(4.25)
    line = json.loads(snap.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert line["credits_today"] == 4.25 and line["credits_week"] == 4.25
    assert line["credits_total"] == 4.25 and line["acu_today"] == 0.9
    assert line["daily_reset_at"] == "2026-09-26T00:00:00-04:00"
    assert line["weekly_reset_at"] == "2026-09-29T00:00:00-04:00"
    assert line["quota_source"] == "quota_usage"


def test_credit_change_appends_a_snapshot(tmp_path):
    path = tmp_path / "devin-usage.jsonl"
    snap = {"daily_pct": 10, "credits_today": 1.5, "credits_week": 1.5,
            "credits_total": 1.5}
    assert devin_track.record(path, snap, L(h=10)) is True
    assert devin_track.record(path, snap, L(h=10, mi=5)) is False
    assert devin_track.record(path, {**snap, "credits_today": 2.0},
                              L(h=10, mi=6)) is True


def test_record_heartbeat_param_shortens_the_flat_rewrite(tmp_path):
    """The loop's poll passes POLL_AFTER so an unchanged-but-fresh read still
    re-stamps the file inside the gates' 30-minute freshness window."""
    path = tmp_path / "devin-usage.jsonl"
    snap = {"daily_pct": 10, "credits_today": 1.5}
    assert devin_track.record(path, snap, L(h=10)) is True
    assert devin_track.record(path, snap, L(h=10, mi=10),
                              heartbeat=devin_track.POLL_AFTER) is False
    assert devin_track.record(path, snap, L(h=10, mi=16),
                              heartbeat=devin_track.POLL_AFTER) is True


def test_render_text_shows_the_credit_meter(tmp_path):
    db = tmp_path / "sessions.db"
    ts = int(datetime(2026, 9, 25, 10).timestamp())
    _write_db(db, [("s", "C:\\Github\\A", "m", ts, ts, _cost_meta(4.25, 0.9))])
    out = devin_track.evaluate(db, {"available": False, "error": "x"}, now=L())
    text = devin_track.render_text(out)
    assert "credits: 4.25 today / 4.25 this week / 4.25 lifetime" in text
