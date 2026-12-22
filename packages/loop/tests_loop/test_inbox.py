import pytest
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace


from agentflow_loop import inbox

NOW = datetime(2026, 9, 19, 10, 0)


def test_trigger_round_trip_and_moves(tmp_path):
    t = inbox.new_trigger("review", NOW, "review:R/f.md@abc", True, repo="R", file="f.md")
    assert t["id"].startswith("20260919-100000-review-") and t["created"] == "2026-09-19T10:00:00"
    p = inbox.write(t, tmp_path / "inbox")
    assert inbox.pending(tmp_path / "inbox") == [p]
    c = inbox.claim(p, tmp_path / "processing")
    assert inbox.pending(tmp_path / "inbox") == [] and c.exists()
    assert inbox.find(t["id"], tmp_path / "inbox", tmp_path / "processing") == c
    d = inbox.finish(c, tmp_path / "done", {"by": "resident", "summary": "ok"})
    assert inbox.read(d)["result"]["summary"] == "ok"


def test_age_checks(tmp_path):
    t = inbox.new_trigger("triage", NOW - timedelta(minutes=30), "k", True)
    p = inbox.write(t, tmp_path / "inbox")
    assert inbox.older_than(p, NOW, 25) and not inbox.older_than(p, NOW, 40)
    c = inbox.claim(p, tmp_path / "processing")
    assert inbox.stuck(tmp_path / "processing", datetime.now(), 60) == []
    old = time.time() - 2 * 3600
    os.utime(c, (old, old))
    assert inbox.stuck(tmp_path / "processing", datetime.now(), 60) == [c]


def test_finish_is_atomic_write(tmp_path, monkeypatch):
    t = inbox.new_trigger("review", NOW, "k", True)
    p = inbox.write(t, tmp_path / "processing")
    original_data = inbox.read(p)

    call_count = [0]
    original_replace = os.replace

    def failing_replace(src, dst):
        call_count[0] += 1
        if call_count[0] == 1:  # Fail on first call (tmp -> path)
            raise OSError("Replace failed")
        return original_replace(src, dst)

    monkeypatch.setattr(inbox.os, "replace", failing_replace)

    try:
        inbox.finish(p, tmp_path / "done", {"result": "data"})
        assert False, "Should have raised OSError"
    except OSError:
        pass

    # Original file should be unchanged
    assert inbox.read(p) == original_data

    # No .tmp file should be left
    assert list((tmp_path / "processing").glob("*.tmp")) == []


def test_older_than_malformed_is_false(tmp_path):
    # Create a file with missing "created" field
    bad1 = tmp_path / "bad1.json"
    bad1.write_text('{"kind": "x"}', encoding="utf-8")
    assert inbox.older_than(bad1, NOW, 10) is False

    # Create a file with malformed "created" value
    bad2 = tmp_path / "bad2.json"
    bad2.write_text('{"created": "not-a-date"}', encoding="utf-8")
    assert inbox.older_than(bad2, NOW, 10) is False


# --- requeue-failed ---------------------------------------------------------------
# When a systemic failure (2026-09-20: a dead API key) makes every headless run fail,
# the triggers still land in done/ and their keys stay in state.handled, so the loop
# will never retry them even after the cause is fixed. This turns "unstick the day's
# failures" into one supported command instead of hand-editing state.json.


def _done_record(folder: Path, trig_id: str, kind: str, key: str, outcome: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{trig_id}.json").write_text(json.dumps({
        "id": trig_id, "kind": kind, "key": key, "result": {"by": "fallback", "outcome": outcome},
    }), encoding="utf-8")


def test_failed_keys_returns_only_keys_whose_run_did_not_succeed(tmp_path):
    _done_record(tmp_path, "a-review-1", "review", "review:R/One.md@aaa", "auth")
    _done_record(tmp_path, "b-review-2", "review", "review:R/Two.md@bbb", "timeout")
    _done_record(tmp_path, "c-memory-3", "memory", "memory:2026-09-20", "ok")
    assert inbox.failed_keys(tmp_path) == {"review:R/One.md@aaa", "review:R/Two.md@bbb"}


def test_failed_keys_can_be_limited_to_one_kind(tmp_path):
    _done_record(tmp_path, "a-review-1", "review", "review:R/One.md@aaa", "auth")
    _done_record(tmp_path, "b-exited-2", "exited", "exited:R/Two.md@bbb", "auth")
    assert inbox.failed_keys(tmp_path, kinds=("review",)) == {"review:R/One.md@aaa"}


def test_failed_keys_ignores_unreadable_and_unfinished_records(tmp_path):
    _done_record(tmp_path, "a-review-1", "review", "review:R/One.md@aaa", "auth")
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "no-result.json").write_text(json.dumps({"id": "x", "kind": "review", "key": "review:R/X.md@x"}),
                                             encoding="utf-8")
    assert inbox.failed_keys(tmp_path) == {"review:R/One.md@aaa"}


def test_failed_keys_is_empty_for_a_missing_folder(tmp_path):
    assert inbox.failed_keys(tmp_path / "nope") == set()
