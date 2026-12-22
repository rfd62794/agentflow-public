"""The `mail-sync:` doctor block: per-transport carry times and the backlog -
red only when the outbox has mail and every transport has gone stale."""

import json
from datetime import datetime, timedelta, timezone

from agentflow_loop import mailbox_sync_health as health


def _write(state_dir, data):
    (state_dir / "mail-sync.json").write_text(json.dumps(data), encoding="utf-8")


def test_no_file_means_no_rows(tmp_path):
    assert health.rows(tmp_path) == []


def test_a_healthy_mesh_rows_are_green(tmp_path):
    now = datetime.now(timezone.utc)
    _write(tmp_path, {"transports": {
        "local": {"last_ok": now.isoformat(), "carries": 3},
        "relay": {"last_ok": now.isoformat(), "carries": 3},
        "hub": {"last_error": "unreachable", "failures": 2}},
        "pending": []})
    ok, text = health.rows(tmp_path)[0]
    assert ok and "backlog 0" in text
    detail = health.rows(tmp_path)[1:]                  # per-transport lines
    assert any(ok and "local" in line for ok, line in detail)


def test_red_only_when_all_transports_stale_and_backlog_exists(tmp_path):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=45)).isoformat()
    _write(tmp_path, {"transports": {
        "local": {"last_ok": now.isoformat(), "carries": 4},
        "relay": {"last_ok": old, "carries": 1},
        "hub": {}},
        "pending": ["01HXYZ-a", "01HXYZ-b"]})
    rows = health.rows(tmp_path, {}, now=now)
    assert rows[0][0] is False and rows[0][1].startswith("mail-sync:")

    # a fresh relay carry flips it back to green even with the same backlog
    _write(tmp_path, {"transports": {
        "local": {"last_ok": now.isoformat(), "carries": 4},
        "relay": {"last_ok": now.isoformat(), "carries": 2}},
        "pending": ["01HXYZ-a", "01HXYZ-b"]})
    assert health.rows(tmp_path, {}, now=now)[0][0] is True

    # and an empty backlog is green even with no carries at all
    _write(tmp_path, {"transports": {"local": {"last_ok": old}}, "pending": []})
    assert health.rows(tmp_path, {}, now=now)[0][0] is True


def test_stale_min_comes_from_the_replication_table(tmp_path):
    now = datetime.now(timezone.utc)
    ten_min_ago = (now - timedelta(minutes=10)).isoformat()
    _write(tmp_path, {"transports": {"local": {"last_ok": ten_min_ago},
                                   "relay": {"last_ok": ten_min_ago}},
                      "pending": ["01HXYZ-a"]})
    block = {"replication": {"stale_min": 5}}
    assert health.rows(tmp_path, block, now=now)[0][0] is False
    block = {"replication": {"stale_min": 30}}
    assert health.rows(tmp_path, block, now=now)[0][0] is True


def test_record_carry_and_note_pending_round_trip(tmp_path):
    now = datetime.now(timezone.utc)
    health.record_carry(tmp_path, "relay", ok=True, now=now)
    health.record_carry(tmp_path, "hub", ok=False, error="down", now=now)
    health.note_pending(tmp_path, "01HXYZ-x", now=now)
    health.note_pending(tmp_path, "01HXYZ-x", now=now)      # dedup
    data = json.loads((tmp_path / "mail-sync.json").read_text(encoding="utf-8"))
    assert data["transports"]["relay"]["carries"] == 1
    assert data["transports"]["hub"]["last_error"] == "down"
    assert data["pending"] == ["01HXYZ-x"]
    health.note_round(tmp_path, ok=True, outbox=3, now=now)
    data = json.loads((tmp_path / "mail-sync.json").read_text(encoding="utf-8"))
    assert data["pending"] == [] and data["outbox"] == 3
