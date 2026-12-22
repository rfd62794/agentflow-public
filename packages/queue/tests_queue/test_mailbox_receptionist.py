"""The triage view (Mailbox_Triage_Digest): every actionable message listed and
never capped, non-actionable mail counted or collapsed to newest-per-topic, and
staleness reported as a number - the returning reader's first page."""

from datetime import datetime, timezone

from directive_queue_mcp import mailbox_receptionist as rec

NOW = datetime(2026, 10, 12, 12, tzinfo=timezone.utc)
AT = "2026-10-12T10:00:00+00:00"


def _msg(i, **kw):
    return {"id": i, "mid": f"01AAA{i:07d}-x", "at": AT,
            "from": "tobor", "to": "devin-overseer", "text": f"m{i}", **kw}


def test_every_actionable_kind_is_listed():
    msgs = [_msg(i, kind=k)
            for i, k in enumerate(("request", "hold", "handoff", "verdict"), 1)]
    out = rec.triage(msgs, now=NOW)
    assert [m["kind"] for m in out["needs_action"]] == [
        "request", "hold", "handoff", "verdict"]
    assert out["fyi_count"] == 0


def test_actionable_never_capped():
    out = rec.triage([_msg(i, kind="request") for i in range(1, 151)], now=NOW)
    assert len(out["needs_action"]) == 150


def test_fyi_is_counted_not_listed():
    out = rec.triage([_msg(i, kind="fyi") for i in range(1, 41)], now=NOW)
    assert out["fyi_count"] == 40
    assert out["needs_action"] == [] and out["by_topic_latest"] == []


def test_by_topic_latest_keeps_only_newest_per_topic():
    msgs = [_msg(i, kind="fyi", topic="beat", text=f"beat {i}") for i in range(1, 4)]
    msgs += [_msg(9, mid="01BBB0000009-x", kind="fyi", topic="other", text="o"),
             _msg(10, mid="01CCC0000010-x", kind="fyi", text="no topic")]
    out = rec.triage(msgs, now=NOW)
    assert [(m["topic"], m["text"]) for m in out["by_topic_latest"]] == [
        ("other", "o"), ("beat", "beat 3")]          # one row per topic, newest first
    assert out["fyi_count"] == 3                     # 2 older "beat" copies + the untopiced


def test_stale_count_counts_old_actionable_but_keeps_them_listed():
    old = _msg(1, at="2026-10-01T00:00:00+00:00", kind="request")
    fresh = _msg(2, mid="01AAB0000002-x", at="2026-10-12T11:00:00+00:00", kind="hold")
    undated = _msg(3, mid="01AAC0000003-x", at="", kind="verdict")
    out = rec.triage([fresh, old, undated], now=NOW)
    assert [m["id"] for m in out["needs_action"]] == [1, 2, 3]
    assert out["stale_count"] == 1                   # only the 11-day-old request


def test_long_text_is_cut_with_flag():
    long = _msg(1, kind="request", text="x" * 500)
    short = _msg(2, mid="01AAB0000002-x", kind="hold", text="ok")
    first, second = rec.triage([long, short], now=NOW)["needs_action"]
    assert first["text"] == "x" * 400 and first["truncated"] is True
    assert "truncated" not in second
