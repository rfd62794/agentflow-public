import json
from datetime import datetime

import pytest

from agentflow_budget import wakes


def L(y=2026, mo=9, d=23, h=12, mi=0):
    """Wednesday 2026-09-23, aware local time."""
    return datetime(y, mo, d, h, mi).astimezone()


def test_record_appends_one_line_per_wake(tmp_path):
    path = tmp_path / "state" / "wake-minutes.jsonl"      # parent need not exist
    trig = {"id": "20260923-090000-review-ab12cd34", "kind": "review"}
    wakes.record(path, trig, datetime(2026, 9, 23, 9, 0), 12.5)
    wakes.record(path, trig, datetime(2026, 9, 23, 10, 0), 0.0)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    rec = json.loads(lines[0])
    assert rec["agent"] == "claude" and rec["kind"] == "review"
    assert rec["id"] == trig["id"]
    assert rec["started"] == "2026-09-23T09:00:00" and rec["minutes"] == 12.5


def test_minutes_today_sums_today_and_ignores_earlier_days(tmp_path):
    path = tmp_path / "wake-minutes.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in [
        {"agent": "claude", "kind": "review", "started": "2026-09-23T08:00:00", "minutes": 30.0},
        {"agent": "claude", "kind": "triage", "started": "2026-09-23T11:00:00", "minutes": 7.5},
        {"agent": "claude", "kind": "review", "started": "2026-09-22T23:00:00", "minutes": 90.0},
        {"agent": "claude", "minutes": 50.0},                       # no started: skipped
        {"agent": "claude", "started": "2026-09-23T10:00:00"},      # no minutes: 0
    ]), encoding="utf-8")
    assert wakes.minutes_today(path, L()) == pytest.approx(37.5)


def test_minutes_today_missing_file_and_malformed_lines(tmp_path):
    assert wakes.minutes_today(tmp_path / "nope.jsonl", L()) == 0.0
    path = tmp_path / "wake-minutes.jsonl"
    path.write_text(
        "not json\n[1, 2]\n"
        + json.dumps({"agent": "claude", "started": "2026-09-23T09:00:00",
                      "minutes": "bad"}) + "\n"
        + json.dumps({"agent": "claude", "started": "2026-09-23T09:00:00",
                      "minutes": 5}) + "\n",
        encoding="utf-8")
    assert wakes.minutes_today(path, L()) == 5.0
