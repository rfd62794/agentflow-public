import json
from datetime import datetime, timedelta

from agentflow_budget import snapshots


def L(y=2026, mo=9, d=23, h=12, mi=0):
    return datetime(y, mo, d, h, mi).astimezone()


def _w(pct, resets=1780000000):
    return {"pct": pct, "resets_at": resets}


def test_append_writes_the_snapshot_shape(tmp_path):
    p = tmp_path / "plan-usage.jsonl"
    assert snapshots.append(p, "s1", "claude-opus-5-5", _w(42), _w(61), now=L())
    entry = json.loads(p.read_text(encoding="utf-8").strip())
    assert entry["session_id"] == "s1" and entry["model"] == "claude-opus-5-5"
    assert entry["five_hour"] == {"pct": 42, "resets_at": 1780000000}
    assert entry["seven_day"]["pct"] == 61
    assert entry["ts"]


def test_append_only_on_change(tmp_path):
    p = tmp_path / "plan-usage.jsonl"
    now = L()
    assert snapshots.append(p, "s1", "m", _w(42), _w(61), now=now)
    # identical windows -> nothing appended
    assert not snapshots.append(p, "s1", "m", _w(42), _w(61), now=now)
    # a pct change appends
    assert snapshots.append(p, "s1", "m", _w(43), _w(61), now=now)
    # a resets_at change appends
    assert snapshots.append(p, "s1", "m", _w(43), _w(61, resets=1780001000), now=now)
    assert len(p.read_text(encoding="utf-8").splitlines()) == 3


def test_append_a_window_disappearing_is_not_a_change(tmp_path):
    # Matches the interim recorder: a window absent from the payload does not
    # count as a change (Claude Code drops a window once its reset passes).
    p = tmp_path / "plan-usage.jsonl"
    assert snapshots.append(p, "s1", "m", _w(42), _w(61), now=L())
    assert not snapshots.append(p, "s1", "m", _w(42), None, now=L())


def test_latest_and_fresh(tmp_path):
    p = tmp_path / "plan-usage.jsonl"
    now = L()
    snapshots.append(p, "s1", "m", _w(42), None, now=now - timedelta(minutes=10))
    snapshots.append(p, "s2", "m", _w(43), None, now=now - timedelta(minutes=5))
    entry, age = snapshots.latest(p, now)
    assert entry["session_id"] == "s2" and age == timedelta(minutes=5)
    assert snapshots.fresh(p, now) == entry
    # at the 30-minute edge the snapshot is no longer fresh
    stale_now = now + timedelta(minutes=25)
    assert snapshots.fresh(p, stale_now) is None
    entry, age = snapshots.latest(p, stale_now)
    assert age == timedelta(minutes=30)


def test_latest_empty_and_missing(tmp_path):
    assert snapshots.latest(tmp_path / "nope.jsonl", L()) == (None, None)
    p = tmp_path / "bad.jsonl"
    p.write_text("not json\n", encoding="utf-8")
    assert snapshots.latest(p, L()) == (None, None)


def test_trim_drops_lines_older_than_30_days_over_5000(tmp_path):
    p = tmp_path / "plan-usage.jsonl"
    now = L()
    old = (now - timedelta(days=40)).isoformat()
    lines = [json.dumps({"ts": old, "session_id": "old", "model": "m",
                         "five_hour": _w(i % 100), "seven_day": None})
             for i in range(4000)]
    lines += [json.dumps({"ts": now.isoformat(), "session_id": "new", "model": "m",
                          "five_hour": _w(i % 100), "seven_day": None})
              for i in range(1200)]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert len(p.read_text().splitlines()) == 5200
    # an identical-looking append is still deduped, and the trim runs on append
    snapshots.append(p, "s", "m", _w(1), _w(2), now=now)
    kept = p.read_text(encoding="utf-8").splitlines()
    assert len(kept) == 1201
    assert all(json.loads(l)["session_id"] in ("new", "s") for l in kept)


def test_append_never_raises_on_a_bad_last_line(tmp_path):
    p = tmp_path / "plan-usage.jsonl"
    p.write_text("{garbage\n", encoding="utf-8")
    assert snapshots.append(p, "s1", "m", _w(1), None, now=L())
