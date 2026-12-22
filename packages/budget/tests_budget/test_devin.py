import json
from datetime import datetime, timedelta

import pytest

from agentflow_budget import devin


def L(y=2026, mo=9, d=23, h=12, mi=0):
    """Wednesday 2026-09-23, aware local time."""
    return datetime(y, mo, d, h, mi).astimezone()


def _write_runs(path, recs):
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")


def test_usage_today_week_split_and_running(tmp_path):
    now = L()  # Wed 12:00 local
    runs = tmp_path / "runs.jsonl"
    _write_runs(runs, [
        {"repo": "AgentFlow", "file": "A.md", "agent": "devin", "pid": 1,
         "started": "2026-09-23T09:00:00", "log": "a.log"},   # today, running
        {"repo": "AgentFlow", "file": "B.md", "agent": "devin", "pid": 2,
         "started": "2026-09-21T10:00:00", "log": "b.log"},   # Monday -> this week only
        {"repo": "AgentFlow", "file": "C.md", "agent": "devin", "pid": 3,
         "started": "2026-09-20T10:00:00", "log": "c.log"},   # Sunday -> neither bucket
        {"repo": "AgentFlow", "file": "D.md", "agent": "claude", "pid": 4,
         "started": "2026-09-23T08:00:00", "log": "d.log"},   # not devin -> ignored
        {"repo": "AgentFlow", "file": "E.md", "agent": "devin", "pid": 5,
         "started": "2026-09-23T07:00:00", "log": "missing.log"},  # no mtime -> 0 min
    ])
    pid_alive = lambda pid: pid == 1
    mtimes = {"b.log": datetime(2026, 9, 21, 12, 0).astimezone(),
              "c.log": datetime(2026, 9, 20, 11, 0).astimezone()}
    u = devin.usage(runs, now, pid_alive, mtimes.get)
    assert u["runs_today"] == 2
    assert u["minutes_today"] == pytest.approx(180.0)   # running run only; missing log -> 0
    assert u["runs_week"] == 3
    assert u["minutes_week"] == pytest.approx(180.0 + 120.0)
    assert u["running"] == 1


def test_usage_missing_file_is_zeros(tmp_path):
    u = devin.usage(tmp_path / "nope.jsonl", L(), lambda p: False, lambda l: None)
    assert u == {"runs_today": 0, "minutes_today": 0, "runs_week": 0,
                 "minutes_week": 0, "running": 0}


def test_usage_log_mtime_unreadable_is_zero(tmp_path):
    runs = tmp_path / "runs.jsonl"
    _write_runs(runs, [{"agent": "devin", "pid": 9, "started": "2026-09-23T09:00:00",
                      "log": "x.log"}])
    u = devin.usage(runs, L(), lambda p: False, lambda l: None)
    assert u["minutes_today"] == 0


def test_limits_pattern_with_reset(tmp_path):
    runs = tmp_path / "runs.jsonl"
    _write_runs(runs, [{"agent": "devin", "pid": 1, "started": "2026-09-23T09:00:00",
                      "log": "a.log"}])
    tails = {"a.log": "Error: rate limit exceeded, resets 6pm (America/New_York)"}
    lims = devin.limits(runs, L(h=0), tails.get)
    assert len(lims) == 1
    assert lims[0].kind == "devin"
    assert lims[0].reset_at == L(h=18).replace(second=0, microsecond=0)


def test_limits_pattern_without_reset_and_old_run_skipped(tmp_path):
    runs = tmp_path / "runs.jsonl"
    _write_runs(runs, [
        {"agent": "devin", "pid": 1, "started": "2026-09-23T09:00:00", "log": "a.log"},
        {"agent": "devin", "pid": 2, "started": "2026-09-10T09:00:00", "log": "b.log"},
        {"agent": "claude", "pid": 3, "started": "2026-09-23T09:00:00", "log": "c.log"},
    ])
    tails = {"a.log": "devin says out of credits", "b.log": "usage limit hit",
             "c.log": "quota exceeded"}
    lims = devin.limits(runs, L(d=23, h=0), tails.get)
    assert len(lims) == 1
    assert lims[0].reset_at is None
    assert lims[0].ts == L(h=9)


def test_limits_ignores_report_prose_mentions(tmp_path):
    """A run's report prose naming a third-party API's rate limit is not a
    Devin billing limit — 2026-09-21's 24 h false pause came from exactly this."""
    runs = tmp_path / "runs.jsonl"
    _write_runs(runs, [
        {"agent": "devin", "pid": 1, "started": "2026-09-23T09:00:00", "log": "a.log"},
        {"agent": "devin", "pid": 2, "started": "2026-09-23T09:30:00", "log": "b.log"},
    ])
    tails = {"a.log": "without it the serve loop would hit Slack's Tier-3 rate limit",
             "b.log": "the remaining GitHub API quota is low"}
    assert devin.limits(runs, L(h=0), tails.get) == []


def test_usage_alive_pid_with_stale_log_is_not_running(tmp_path):
    """Windows recycles pids: a live pid whose log went stale long ago is a
    dead run, and its minutes stop at the last write."""
    now = L()  # Wed 12:00 local
    runs = tmp_path / "runs.jsonl"
    _write_runs(runs, [{"agent": "devin", "pid": 1,
                        "started": "2026-09-23T09:00:00", "log": "a.log"}])
    stale = datetime(2026, 9, 23, 9, 30).astimezone()  # 2.5 h ago > 60 min grace
    u = devin.usage(runs, now, lambda p: True, lambda l: stale)
    assert u["running"] == 0
    assert u["minutes_today"] == pytest.approx(30.0)


def test_limits_clean_logs_and_missing_tail(tmp_path):
    runs = tmp_path / "runs.jsonl"
    _write_runs(runs, [{"agent": "devin", "pid": 1, "started": "2026-09-23T09:00:00",
                      "log": "a.log"}])
    assert devin.limits(runs, L(h=0), lambda l: "all good") == []
    assert devin.limits(tmp_path / "nope.jsonl", L(h=0), lambda l: "quota") == []
