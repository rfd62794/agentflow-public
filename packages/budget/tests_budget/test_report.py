import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from agentflow_budget import lane_blocks, report
from agentflow_budget.lane_limit import LimitEvent


def L(y=2026, mo=9, d=23, h=12, mi=0):
    return datetime(y, mo, d, h, mi).astimezone()


def _seams(**over):
    s = {"pid_alive": lambda pid: False, "log_mtime": lambda log: None,
         "read_tail": lambda log: ""}
    s.update(over)
    return s


def _claude_root(tmp_path):
    root = tmp_path / "claude"
    root.mkdir()
    (root / "s.jsonl").write_text(json.dumps({
        "type": "assistant", "timestamp": "2026-09-23T10:00:00Z", "sessionId": "s",
        "message": {"id": "m1", "model": "claude-sonnet-4",
                    "usage": {"input_tokens": 100, "output_tokens": 10}},
    }) + "\n", encoding="utf-8")
    return root


def _openclaw_db(tmp_path):
    db = tmp_path / "modelcatalog.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE budget_limits(provider, pool, window, max_requests, source, updated_at);
        CREATE TABLE usage_events(event_key, ts_utc, provider, model, pool, source, status,
                                  tokens_in, tokens_out, cost_usd, cost_basis, task, agent);
        """
    )
    con.execute("INSERT INTO budget_limits VALUES ('openrouter','free','day',1088,'w','t')")
    con.execute("INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("k", "2026-09-23T10:00:00", "openrouter", "m", "free", "s", "ok",
                 1, 1, 0.0, "b", "t", "a"))
    con.commit()
    con.close()
    return db


def test_build_full_picture(tmp_path):
    runs = tmp_path / "runs.jsonl"
    runs.write_text(json.dumps({"agent": "devin", "pid": 1,
                                "started": "2026-09-23T09:00:00", "log": "x.log"}) + "\n",
                    encoding="utf-8")
    cfg = {"claude_roots": [_claude_root(tmp_path)], "devin_runs_file": runs,
           "openclaw_db": _openclaw_db(tmp_path), "claude_reserve": 0.7,
           "devin_ceilings": {"max_runs_per_day": 20}}
    state = {}
    out = report.build(cfg, state, L(), _seams())
    assert out["generated_at"]
    agents = {a["agent"]: a for a in out["agents"]}

    cl = agents["claude"]
    assert cl["ok"] is True
    assert cl["reason"] == "no calibration yet"   # no session-limit samples yet
    assert cl["week_units"] > 0
    assert cl["estimate"] is True

    dv = agents["devin"]
    assert dv["ok"] is True and dv["runs_today"] == 1

    tb = agents["tobor"]
    assert tb["ok"] is True
    assert tb["pools"][0]["used"] == 1
    assert isinstance(tb["pools"][0]["resets_at"], str)


def test_build_raising_reader_reports_unknown_never_pauses(tmp_path):
    cfg = {"claude_roots": [123], "devin_runs_file": {"not": "a path"},
           "openclaw_db": tmp_path / "missing.db"}
    out = report.build(cfg, {}, L(), _seams())
    agents = {a["agent"]: a for a in out["agents"]}
    assert agents["claude"]["ok"] is True
    assert agents["claude"]["reason"].startswith("unknown:")
    assert agents["devin"]["ok"] is True
    assert agents["devin"]["reason"].startswith("unknown:")
    # a missing db is not an error: empty pools, still ok
    assert agents["tobor"]["ok"] is True


def test_build_claude_pause_surfaces(tmp_path):
    root = tmp_path / "claude"
    root.mkdir()
    (root / "s.jsonl").write_text(
        json.dumps({"type": "assistant", "timestamp": "2026-09-23T10:00:00Z",
                    "sessionId": "s",
                    "message": {"id": "m1", "model": "claude-sonnet-4",
                                "usage": {"input_tokens": 100}}})
        + "\n"
        + json.dumps({"type": "assistant", "timestamp": "2026-09-23T11:00:00Z",
                      "error": "rate_limit", "isApiErrorMessage": True,
                      "message": {"content": [{"type": "text",
                                               "text": "You've hit your session limit · resets 6pm"}]}})
        + "\n", encoding="utf-8")
    out = report.build({"claude_roots": [root]}, {}, L(), _seams())
    cl = next(a for a in out["agents"] if a["agent"] == "claude")
    assert cl["ok"] is False
    assert cl["reason"] == "session limit hit"
    assert cl["back_at"]


def test_build_lifts_a_limit_once_later_usage_proves_it(tmp_path):
    # The 2026-09-25 incident: a synthetic "weekly limit" message paused every
    # Claude lane for 25 h while Opus kept answering. Later real usage lifts it.
    root = tmp_path / "claude"
    root.mkdir()
    (root / "s.jsonl").write_text(
        json.dumps({"type": "assistant", "timestamp": _utc(L(h=9)),
                    "sessionId": "s",
                    "message": {"id": "m1", "model": "claude-fable-5-1",
                                "usage": {"input_tokens": 100}}})
        + "\n"
        + json.dumps({"type": "assistant", "timestamp": _utc(L(h=10)),
                      "error": "rate_limit", "isApiErrorMessage": True,
                      "message": {"content": [{"type": "text",
                                               "text": "You've hit your weekly limit · resets Sep 26, 8am (America/New_York)"}]}})
        + "\n"
        + json.dumps({"type": "assistant", "timestamp": _utc(L(h=11)),
                      "sessionId": "s",
                      "message": {"id": "m2", "model": "claude-opus-5",
                                  "usage": {"input_tokens": 100}}})
        + "\n", encoding="utf-8")
    out = report.build({"claude_roots": [root]}, {}, L(), _seams())
    cl = _claude_agent(out)
    assert cl["ok"] is True
    assert "weekly" not in cl["reason"]


def test_build_loads_old_four_element_limit_entries(tmp_path):
    reset = L() + timedelta(days=1)
    state = {"limits": [[L(h=10).isoformat(), "weekly", reset.isoformat(),
                         "You've hit your weekly limit"]]}
    cl = _claude_agent(report.build({"claude_roots": []}, state, L(), _seams()))
    assert cl["ok"] is False and cl["reason"] == "weekly limit hit"
    assert cl["families_paused"] == {}


def test_build_passes_family_tagged_limits_to_the_row(tmp_path):
    reset = L() + timedelta(days=1)
    state = {"limits": [[L(h=10).isoformat(), "weekly", reset.isoformat(),
                         "You've hit your weekly limit", "fable"]]}
    cl = _claude_agent(report.build({"claude_roots": []}, state, L(), _seams()))
    assert cl["ok"] is True
    assert cl["families_paused"] == {"fable": reset.isoformat()}


def test_render_text_appends_families_paused_to_the_claude_line():
    status = {"agents": [
        {"agent": "claude", "ok": True, "reason": "window ~10% used",
         "back_at": None, "used_pct": 10.0, "window_end": None,
         "week_units": 0.0, "capacity": None, "estimate": True,
         "families_paused": {"fable": L(d=26, h=8).isoformat()}}]}
    text = report.render_text(status)
    assert "fable paused until 09-26 08:00" in text


def test_render_text_paused_and_counts():
    status = {"agents": [
        {"agent": "claude", "ok": False, "reason": "session limit hit",
         "back_at": L(h=18, mi=20).isoformat(), "used_pct": None, "window_end": None,
         "week_units": 0.0, "capacity": None, "estimate": True},
        {"agent": "devin", "ok": True, "reason": "within ceilings", "back_at": None,
         "ceilings": {"max_runs_per_day": 20}, "runs_today": 6, "minutes_today": 140.0,
         "runs_week": 9, "minutes_week": 300.0, "running": 1},
        {"agent": "tobor", "ok": True, "reason": "all pools within limits", "back_at": None,
         "pools": [{"provider": "openrouter", "pool": "free", "used": 812, "limit": 1088,
                    "remaining": 276, "resets_at": L(h=20).isoformat()}]},
    ]}
    text = report.render_text(status)
    assert "Claude: PAUSED - session limit hit" in text
    assert "18:20" in text
    assert "Devin: 6 runs / 140 min dispatched today (limit 20 runs)" in text
    assert "openrouter 812/1088" in text


def test_render_text_marks_a_calibrated_ceiling():
    status = {"agents": [
        {"agent": "devin", "ok": True, "reason": "within ceilings", "back_at": None,
         "ceilings": {"max_runs_per_day": 5}, "calibrated": True,
         "runs_today": 5, "minutes_today": 300.0, "runs_week": 5, "minutes_week": 300.0,
         "running": 0},
    ]}
    text = report.render_text(status)
    assert "(limit 5 runs) (calibrated)" in text


def test_render_text_uncalibrated_ceiling_has_no_marker():
    status = {"agents": [
        {"agent": "devin", "ok": True, "reason": "within ceilings", "back_at": None,
         "ceilings": {"max_runs_per_day": 20}, "runs_today": 1, "minutes_today": 10.0,
         "runs_week": 1, "minutes_week": 10.0, "running": 0},
    ]}
    text = report.render_text(status)
    assert "(limit 20 runs)" in text and "(calibrated)" not in text


def test_render_text_ok_claude_window_line():
    status = {"agents": [
        {"agent": "claude", "ok": True, "reason": "window ~45% used",
         "back_at": None, "used_pct": 45.2, "window_end": L(h=18, mi=20).isoformat(),
         "week_units": 100.0, "capacity": 200.0, "estimate": True},
    ]}
    text = report.render_text(status)
    assert "~45% of this window used (est.)" in text
    assert "window ends 18:20" in text


def test_render_text_shows_ledger_lines_under_claude():
    status = {"agents": [
        {"agent": "claude", "ok": True, "reason": "window ~10% used",
         "back_at": None, "used_pct": 10.0, "window_end": None,
         "week_units": 0.0, "capacity": None, "estimate": True,
         "ledger_lines": ["5h 42% · resets 14:00",
                          "7d 61% · resets Thu 25 Sep 15:00",
                          "families: opus 1.0K ~80%",
                          "top: abcdefgh opus 62%"]}]}
    text = report.render_text(status)
    assert "5h 42%" in text and "7d 61%" in text
    assert "families: opus 1.0K ~80%" in text and "top: abcdefgh" in text


# ---- plan ledgers: official vs estimated (spec L3) ------------------------------

def _plan_file(tmp_path, ts, five=None, seven=None):
    p = tmp_path / "plan-usage.jsonl"
    e = {"ts": ts.isoformat(), "session_id": "s", "model": "claude-opus-5-5"}
    if five is not None:
        e["five_hour"] = five
    if seven is not None:
        e["seven_day"] = seven
    p.write_text(json.dumps(e) + "\n", encoding="utf-8")
    return p


def _claude_agent(out):
    return next(a for a in out["agents"] if a["agent"] == "claude")


def _utc(local: datetime) -> str:
    """A local wall-clock time as the Z timestamp a transcript carries. The tests
    reason in local time (L() is local); a hard-coded "13:30Z" was 09:30 only in
    UTC-4, so the window tests failed on any machine in another timezone."""
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _root_at(tmp_path, ts):
    root = tmp_path / "claude"
    root.mkdir()
    (root / "s.jsonl").write_text(json.dumps({
        "type": "assistant", "timestamp": ts, "sessionId": "s",
        "message": {"id": "m1", "model": "claude-sonnet-4",
                    "usage": {"input_tokens": 100, "output_tokens": 10}},
    }) + "\n", encoding="utf-8")
    return root


def test_ledgers_official_while_the_snapshot_is_fresh(tmp_path):
    resets5 = int((L() + timedelta(hours=2)).timestamp())
    resets7 = int((L() + timedelta(days=2)).timestamp())
    plan = _plan_file(tmp_path, L() - timedelta(minutes=1),
                      {"pct": 42, "resets_at": resets5},
                      {"pct": 61, "resets_at": resets7})
    cfg = {"claude_roots": [_root_at(tmp_path, _utc(L(h=9, mi=30)))],
           "plan_usage_file": plan}
    cl = _claude_agent(report.build(cfg, {}, L(), _seams()))
    five, seven = cl["ledgers"]["five_hour"], cl["ledgers"]["seven_day"]
    assert five["official"] and five["pct"] == 42.0
    assert seven["official"] and seven["pct"] == 61.0
    assert cl["estimate"] is False
    assert "5h 42%" in cl["ledger_lines"][0]
    assert "(est.)" not in cl["ledger_lines"][0]


def test_ledgers_estimated_once_the_snapshot_ages_out(tmp_path):
    # exactly 30 minutes old is already past the fresh edge (spec: "fresher than")
    resets5 = int((L() + timedelta(hours=2)).timestamp())
    resets7 = int((L() + timedelta(days=2)).timestamp())
    plan = _plan_file(tmp_path, L() - timedelta(minutes=30),
                      {"pct": 42, "resets_at": resets5},
                      {"pct": 61, "resets_at": resets7})
    # seeded pairs keep the median stable when the stale snapshot pairs itself
    state = {"v": 2,
             "pairs": {"seven_day": {"a": 1000.0, "b": 1000.0, "c": 1000.0},
                       "five_hour": {"x": 300.0, "y": 300.0, "z": 300.0}}}
    # one message at 09:30 local: (100 in + 10*5 out) * sonnet weight = 150 units
    cfg = {"claude_roots": [_root_at(tmp_path, _utc(L(h=9, mi=30)))],
           "plan_usage_file": plan}
    cl = _claude_agent(report.build(cfg, state, L(), _seams()))
    five, seven = cl["ledgers"]["five_hour"], cl["ledgers"]["seven_day"]
    assert not five["official"] and not seven["official"]
    assert five["pct"] == pytest.approx(50.0)     # 150 / 300
    assert seven["pct"] == pytest.approx(15.0)    # 150 / 1000
    assert "(est.)" in cl["ledger_lines"][0]
    assert cl["estimate"] is True


def _stale_samples_case(tmp_path, snapshot_age):
    """150 units in the current block against a stale 10-unit capacity sample
    (~1500% estimated) while the plan snapshot reads 15%."""
    resets5 = int((L() + timedelta(hours=1, minutes=20)).timestamp())
    plan = _plan_file(tmp_path, L() - snapshot_age,
                      {"pct": 15, "resets_at": resets5},
                      {"pct": 20, "resets_at": int((L() + timedelta(days=3)).timestamp())})
    cfg = {"claude_roots": [_root_at(tmp_path, _utc(L(h=11, mi=30)))],
           "plan_usage_file": plan, "claude_reserve": 0.7}
    return _claude_agent(report.build(cfg, {"samples": {"old": 10.0}}, L(), _seams()))


def test_build_fresh_official_5h_decides_over_stale_capacity(tmp_path):
    cl = _stale_samples_case(tmp_path, timedelta(minutes=1))
    assert cl["ok"] is True
    assert cl["reason"].startswith("5h window 15% used")


def test_build_stale_official_5h_falls_back_to_the_estimate(tmp_path):
    cl = _stale_samples_case(tmp_path, timedelta(minutes=30))
    assert cl["ok"] is False
    assert cl["reason"].startswith("window ~")


# ---- sessions rollup (spec L5) ---------------------------------------------------

def _srow(ts, sid, units, model="claude-sonnet-4", kind="interactive",
          project="p", task=""):
    row = {"ts": ts.isoformat(), "msg_id": "m", "session_id": sid,
           "project": project, "model": model, "kind": kind, "units": units,
           "input_tokens": 0, "cache_creation_input_tokens": 0,
           "cache_read_input_tokens": 0, "output_tokens": 0}
    if task:
        row["task"] = task
    return row


def test_sessions_orders_by_units_and_marks_loop_fires():
    now = L()
    state = {"usages": [
        _srow(now - timedelta(hours=1), "sess-small", 100.0),
        _srow(now - timedelta(hours=2), "sess-big", 300.0,
              model="claude-opus-5", project="proj"),
        _srow(now - timedelta(hours=3), "sess-big", 100.0,
              model="claude-opus-5", project="proj"),
        _srow(now - timedelta(days=2), "sess-old", 999.0),
        _srow(now - timedelta(hours=1), "sess-loop", 50.0, kind="loop", task="t1"),
        _srow(now - timedelta(hours=1), "sess-loop", 50.0, kind="loop", task="t2"),
        _srow(now - timedelta(hours=1), "sess-loop", 50.0, kind="loop", task="t2"),
    ]}
    rows = report.sessions(state, now, "24h")
    assert [r["session_id"] for r in rows] == ["sess-big", "sess-loop", "sess-small"]
    big, loop = rows[0], rows[1]
    assert big["units"] == 400.0 and big["family"] == "opus"
    assert big["share"] == pytest.approx(400 / 650)
    assert loop["kind"] == "loop" and loop["fires"] == 2 and loop["messages"] == 3
    # the 7d span picks the older session up too, and it outranks the day rows
    assert report.sessions(state, now, "7d")[0]["session_id"] == "sess-old"


def test_render_sessions_lists_share_and_fires():
    rows = [{"session_id": "sess-loop", "project": "p", "family": "sonnet",
             "kind": "loop", "messages": 3, "units": 150.0,
             "share": 1.0, "fires": 2}]
    text = report.render_sessions(rows, "24h")
    assert "Claude sessions, last 24h" in text
    assert "sess-loop" in text and "2 fires" in text and "100%" in text
    assert report.render_sessions([], "7d") == "no Claude sessions in the last 7d"


# ---- devin spend gates: devin-usage.jsonl freshness (Spend_Ceiling) -----------

def _devin_usage(tmp_path, ts, **fields):
    p = tmp_path / "devin-usage.jsonl"
    p.write_text(json.dumps({"ts": ts.isoformat(), **fields}) + "\n",
                 encoding="utf-8")
    return p


def _devin_agent(out):
    return next(a for a in out["agents"] if a["agent"] == "devin")


def test_build_devin_fresh_spend_snapshot_drives_the_verdict(tmp_path):
    usage = _devin_usage(tmp_path, L() - timedelta(minutes=2),
                         credits_today=12.5, credits_week=40.0,
                         daily_pct=10, weekly_pct=20,
                         quota_source="quota_usage")
    cfg = {"claude_roots": [], "devin_usage_file": usage,
           "devin_ceilings": {"max_credits_per_day": 10}}
    dv = _devin_agent(report.build(cfg, {}, L(), _seams()))
    assert dv["ok"] is False and dv["gate"] == "credits"
    assert "max_credits_per_day" in dv["reason"]
    assert dv["spend_fresh"] is True
    assert dv["credits_today"] == 12.5 and dv["credits_week"] == 40.0
    assert dv["quota_daily_pct"] == 10 and dv["quota_weekly_pct"] == 20


def test_build_devin_fresh_quota_reserve_pauses(tmp_path):
    usage = _devin_usage(tmp_path, L() - timedelta(minutes=2),
                         daily_pct=85, weekly_pct=10,
                         daily_reset_at=(L() + timedelta(hours=6)).isoformat())
    cfg = {"claude_roots": [], "devin_usage_file": usage,
           "devin_quota_reserve": 0.8, "devin_ceilings": {}}
    dv = _devin_agent(report.build(cfg, {}, L(), _seams()))
    assert dv["ok"] is False and dv["gate"] == "quota"
    assert dv["back_at"] == (L() + timedelta(hours=6)).isoformat()


def test_build_devin_stale_snapshot_falls_back_and_marks_unknown(tmp_path):
    # 45 min old is past snapshots.FRESH_AFTER: the spend gates sit out and the
    # stale numbers are not shown as current.
    usage = _devin_usage(tmp_path, L() - timedelta(minutes=45),
                         credits_today=99.0, credits_week=99.0,
                         daily_pct=99, weekly_pct=99)
    cfg = {"claude_roots": [], "devin_usage_file": usage,
           "devin_ceilings": {"max_credits_per_day": 10,
                              "max_runs_per_day": 20}}
    dv = _devin_agent(report.build(cfg, {}, L(), _seams()))
    assert dv["ok"] is True and dv["gate"] == "" and dv["spend_fresh"] is False
    assert dv["credits_today"] is None and dv["quota_daily_pct"] is None
    assert dv["quota_weekly_pct"] is None


def test_render_text_shows_devin_credits_and_quota():
    status = {"agents": [
        {"agent": "devin", "ok": True, "reason": "within ceilings", "back_at": None,
         "ceilings": {}, "runs_today": 6, "minutes_today": 140.0, "runs_week": 9,
         "minutes_week": 300.0, "running": 0,
         "credits_today": 3.5, "credits_week": 12.25,
         "quota_daily_pct": 41.0, "quota_weekly_pct": 17.0}]}
    text = report.render_text(status)
    assert "credits 3.5 today / 12.25 wk" in text
    assert "quota 41% d / 17% w" in text


def test_render_text_devin_unknown_spend_says_nothing():
    status = {"agents": [
        {"agent": "devin", "ok": True, "reason": "within ceilings", "back_at": None,
         "ceilings": {}, "runs_today": 6, "minutes_today": 140.0, "runs_week": 9,
         "minutes_week": 300.0, "running": 0,
         "credits_today": None, "credits_week": None,
         "quota_daily_pct": None, "quota_weekly_pct": None}]}
    text = report.render_text(status)
    assert "credits" not in text and "quota" not in text


def test_build_devin_quota_pause_opens_the_free_lane_view(tmp_path):
    usage = _devin_usage(tmp_path, L() - timedelta(minutes=2),
                         daily_pct=10, weekly_pct=100)
    cfg = {"claude_roots": [], "devin_usage_file": usage,
           "devin_quota_reserve": 0.8, "devin_ceilings": {},
           "devin_free_models": ["swe-2-*"]}
    dv = _devin_agent(report.build(cfg, {}, L(), _seams()))
    assert dv["ok"] is False and dv["gate"] == "quota"
    assert dv["free_ok"] is True
    assert dv["free_models"] == ["swe-2-*"]


def test_build_devin_credit_ceiling_closes_both_lane_views(tmp_path):
    usage = _devin_usage(tmp_path, L() - timedelta(minutes=2),
                         daily_pct=10, weekly_pct=20,
                         credits_today=12.0, credits_week=40.0)
    cfg = {"claude_roots": [], "devin_usage_file": usage,
           "devin_quota_reserve": 0.8,
           "devin_ceilings": {"max_credits_per_day": 10},
           "devin_free_models": ["swe-2-*"]}
    dv = _devin_agent(report.build(cfg, {}, L(), _seams()))
    assert dv["ok"] is False and dv["gate"] == "credits"
    assert dv["free_ok"] is False and dv["free_reason"]


def test_render_text_paid_pause_with_free_lane_open(tmp_path):
    status = {"agents": [
        {"agent": "devin", "ok": False, "reason": "weekly quota 100% used",
         "back_at": (L() + timedelta(hours=6)).isoformat(), "free_ok": True,
         "free_models": ["swe-2-*"]}]}
    text = report.render_text(status)
    assert "Devin: paid lane PAUSED - weekly quota 100% used" in text
    assert "free SWE-2 lane open (swe-2-*)" in text


def test_render_text_free_lane_closed_reads_as_before():
    status = {"agents": [
        {"agent": "devin", "ok": False, "reason": "weekly quota 100% used",
         "back_at": None, "free_ok": False, "free_models": ["swe-2-*"]}]}
    text = report.render_text(status)
    assert "Devin: PAUSED - weekly quota 100% used" in text
    assert "free SWE-2 lane" not in text
    # a row with no free_ok at all renders identically
    status2 = {"agents": [
        {"agent": "devin", "ok": False, "reason": "weekly quota 100% used",
         "back_at": None}]}
    assert report.render_text(status2) == text


def test_tobor_is_out_only_when_every_free_pool_is():
    from unittest import mock
    now = L()
    rows = [{"provider": "openrouter", "pool": "free", "used": 1100, "limit": 1088, "remaining": 0, "resets_at": now},
            {"provider": "groq", "pool": "free", "used": 40, "limit": 1000, "remaining": 960, "resets_at": now}]
    cfg = {"claude_roots": [], "devin_runs_file": None, "openclaw_db": "x.db"}
    with mock.patch.object(report.openclaw_mod, "status", return_value=rows):
        tb = {a["agent"]: a for a in report.build(cfg, {}, now, _seams())["agents"]}["tobor"]
    assert tb["ok"] is True and "openrouter/free" in tb["reason"]
    with mock.patch.object(report.openclaw_mod, "status", return_value=[dict(r, remaining=0) for r in rows]):
        tb = {a["agent"]: a for a in report.build(cfg, {}, now, _seams())["agents"]}["tobor"]
    assert tb["ok"] is False and tb["back_at"]


def test_build_a_recorded_free_limit_closes_the_free_lane(tmp_path):
    usage = _devin_usage(tmp_path, L() - timedelta(minutes=2),
                         daily_pct=100, weekly_pct=20)
    now = L()
    event = LimitEvent("devin", "free_model_rate_limit",
                       now + timedelta(minutes=30), "absolute", "x")
    lane_blocks.record(tmp_path, "devin:free", event, now, None, run="a")
    cfg = {"claude_roots": [], "devin_usage_file": usage,
           "devin_quota_reserve": 0.8, "devin_ceilings": {},
           "devin_free_models": ["swe-2-*"], "lane_blocks_dir": tmp_path}
    out = report.build(cfg, {}, now, _seams())
    dv = _devin_agent(out)
    # free_ok reflects only the quota picture - lane_gate.hold() (lane_blocks.json)
    # stays the sole enforcer, so dispatch still sees it via LaneHold/--force/
    # lane_block_dry_run; free_blocked is the display-only signal of the hold.
    assert dv["free_ok"] is True and dv["free_blocked"] is True
    assert dv["free_reason"] == "provider limit: free_model_rate_limit"
    text = report.render_text(out)
    assert "free SWE-2 lane open" not in text and "free lane blocked until" in text

    later = report.build(cfg, {}, now + timedelta(minutes=31), _seams())
    assert _devin_agent(later)["free_blocked"] is False
