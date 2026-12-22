"""The lane-block store (LIM-2): tmp_path state, injected `now`."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentflow_budget import lane_blocks
from agentflow_budget.lane_limit import LimitEvent, classify_spawn_death

EST = timezone(timedelta(hours=-5))
NOW = datetime(2026, 11, 25, 6, 49, 0, tzinfo=EST)
FIXTURES = Path(__file__).parent / "fixtures" / "lane_limit"


def event(reset_in_min=None, kind="free_model_rate_limit", at=NOW):
    reset = None if reset_in_min is None else at + timedelta(minutes=reset_in_min)
    return LimitEvent("devin", kind, reset, "default" if reset is None else "absolute", "x")


def stored(state_dir) -> dict:
    return json.loads(lane_blocks.store_path(state_dir).read_text(encoding="utf-8"))


def test_store_is_a_sibling_of_state_json(tmp_path):
    assert lane_blocks.store_path(tmp_path) == tmp_path / "limits" / "lane_blocks.json"


def test_lane_names():
    assert lane_blocks.lane_name("devin", True) == "devin:free"
    assert lane_blocks.lane_name("devin", False) == "devin:paid"
    assert lane_blocks.lane_name("claude", True) == "claude"


def test_record_atomic_per_lane_idempotent(tmp_path):
    text = (FIXTURES / "devin_free_3h12m.txt").read_text(encoding="utf-8")
    seen = classify_spawn_death(text, NOW)
    first = lane_blocks.record(tmp_path, "devin:free", seen, NOW, 180.0,
                               run="a.log", runs_today=3)
    # the second death path sees the same run a few seconds later
    again = lane_blocks.record(tmp_path, "devin:free", seen, NOW + timedelta(seconds=40),
                               220.0, run="a.log")
    assert first["new"] is True and again["new"] is False
    assert again["until"] == first["until"] == datetime(2026, 11, 25, 10, 1, tzinfo=EST)
    data = stored(tmp_path)
    assert list(data) == ["devin:free"]
    entry = data["devin:free"]
    assert entry["history"] == [{"at": NOW.isoformat(), "run": "a.log",
                                 "time_to_limit_s": 180.0, "runs_today_on_lane": 3}]
    assert entry["reason"] == "free_model_rate_limit" and entry["reset_source"] == "absolute"
    assert (entry["consecutive"], entry["probe"], entry["notified"]) == (0, None, None)
    assert [p.name for p in (tmp_path / "limits").iterdir()] == ["lane_blocks.json"]


def test_record_without_a_run_name_dedupes_on_the_event_time(tmp_path):
    lane_blocks.record(tmp_path, "claude", event(10), NOW, None)
    assert lane_blocks.record(tmp_path, "claude", event(10), NOW, None)["new"] is False


def test_lanes_do_not_touch_each_other(tmp_path):
    lane_blocks.record(tmp_path, "devin:free", event(60), NOW, 1, run="a")
    before = stored(tmp_path)["devin:free"]
    lane_blocks.record(tmp_path, "claude", event(5), NOW, 1, run="b")
    assert stored(tmp_path)["devin:free"] == before
    assert "devin:paid" not in stored(tmp_path)


def test_a_block_is_extended_never_shortened(tmp_path):
    lane_blocks.record(tmp_path, "devin:free", event(180), NOW, 1, run="a")
    short = lane_blocks.record(tmp_path, "devin:free", event(None), NOW, 1, run="b")
    assert short["until"] == NOW + timedelta(minutes=180)
    longer = lane_blocks.record(tmp_path, "devin:free", event(240), NOW, 1, run="c")
    assert longer["until"] == NOW + timedelta(minutes=240)
    assert len(stored(tmp_path)["devin:free"]["history"]) == 3


def test_history_keeps_the_last_twenty(tmp_path):
    for n in range(25):
        lane_blocks.record(tmp_path, "devin:free", event(1), NOW + timedelta(minutes=n), n,
                           run=f"r{n}")
    history = stored(tmp_path)["devin:free"]["history"]
    assert [h["run"] for h in history] == [f"r{n}" for n in range(5, 25)]


@pytest.mark.parametrize("default_min, cap_min, minutes", [
    (30, 360, 30),            # the defaults
    (45, 360, 45),
    (2000, 2000, 360),        # never 24 h, whatever the config says
    (90, 60, 60),             # never past the cap
    (0, 360, 30), (-5, 360, 30), ("1440", 360, 30), (True, 360, 30),
    (float("nan"), 360, 30),
])
def test_unparseable_reset_is_bounded_default(tmp_path, default_min, cap_min, minutes):
    out = lane_blocks.record(tmp_path, "devin:free", event(None), NOW, None, run="a",
                             default_min=default_min, cap_min=cap_min)
    assert out["reset_source"] == "default"
    assert out["until"] == NOW + timedelta(minutes=minutes)
    assert out["until"] - NOW < timedelta(hours=24)


def test_a_parsed_reset_is_clamped_to_the_cap(tmp_path):
    out = lane_blocks.record(tmp_path, "devin:free", event(10_000, kind="rate_limit"),
                             NOW, None, run="a")
    assert out["until"] == NOW + timedelta(minutes=360)
    huge = lane_blocks.block_until(event(10_000, kind="rate_limit"), NOW, 30, 10 ** 9)[0]
    assert huge == NOW + timedelta(minutes=lane_blocks.MAX_BLOCK_MIN)


def test_a_corrupt_store_is_moved_aside_not_overwritten(tmp_path):
    path = lane_blocks.store_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{ half a file", encoding="utf-8")
    assert lane_blocks.record(tmp_path, "claude", event(5), NOW, None, run="a")["new"]
    kept = list(path.parent.glob("lane_blocks.corrupt-*.json"))
    assert [p.read_text(encoding="utf-8") for p in kept] == ["{ half a file"]
    assert list(stored(tmp_path)) == ["claude"]


def test_an_unreadable_store_records_nothing(tmp_path):
    lane_blocks.store_path(tmp_path).mkdir(parents=True)      # a directory: OSError on read
    assert lane_blocks.record(tmp_path, "claude", event(5), NOW, None, run="a") is None
    assert lane_blocks.load(tmp_path)[1].startswith("unreadable")


def test_a_failed_write_returns_none_and_leaves_no_temp_file(tmp_path, monkeypatch):
    def refuse(src, dst):
        raise PermissionError("held open")

    monkeypatch.setattr(lane_blocks.os, "replace", refuse)
    assert lane_blocks.record(tmp_path, "claude", event(5), NOW, None, run="a") is None
    assert list((tmp_path / "limits").iterdir()) == []


def test_describe_names_lane_time_and_source():
    now = datetime.now().astimezone().replace(hour=1, minute=0, second=0, microsecond=0)
    until = now.replace(hour=10, minute=1)
    assert lane_blocks.describe("devin:free", until, "absolute", now) == \
        "devin:free blocked until 10:01 (reset parsed from the provider)"
    later = lane_blocks.describe("claude", until + timedelta(days=1), "default", now)
    assert f"{until + timedelta(days=1):%Y-%m-%d} 10:01" in later
    assert "default backoff" in later


def test_active_lifts_by_itself_and_distrusts_a_bad_store(tmp_path):
    assert lane_blocks.active(tmp_path, "claude", NOW) == (None, None)
    lane_blocks.record(tmp_path, "claude", event(10), NOW, None, run="a")
    until = NOW + timedelta(minutes=10)
    block, problem = lane_blocks.active(tmp_path, "claude", until - timedelta(seconds=1))
    assert problem is None and block["until"] == until
    assert lane_blocks.active(tmp_path, "claude", until) == (None, None)
    assert lane_blocks.active(tmp_path, "devin:free", NOW) == (None, None)
    lane_blocks.store_path(tmp_path).write_text("{", encoding="utf-8")
    block, problem = lane_blocks.active(tmp_path, "claude", NOW)
    assert block is None and problem.startswith("corrupt")


def test_a_free_model_reset_past_six_hours_is_honoured(tmp_path):
    out = lane_blocks.record(tmp_path, "devin:free", event(505), NOW, None, run="a")
    assert out["until"] == NOW + timedelta(minutes=505)
    # still bounded, and a tighter configured cap still wins
    assert lane_blocks.block_until(event(10_000), NOW)[0] == NOW + timedelta(hours=12)
    assert lane_blocks.block_until(event(505), NOW, 30, 60)[0] == NOW + timedelta(minutes=60)
    # other kinds keep the 6 h cap
    other = lane_blocks.block_until(event(505, kind="rate_limit"), NOW)[0]
    assert other == NOW + timedelta(minutes=360)
