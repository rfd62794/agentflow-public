"""The events ledger (Since_You_Looked_Catchup): emit() refuses unknown kinds
and scrubs/clips its one-line text, rows land through the registered "events"
ledger with v + ts, and harvest() projects merge_log / death_events (and
human-signal once that sibling directive registers it) incrementally - the
cursor starts at END on a first run so it never floods."""

import json
from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import events, ledgers

NOW = datetime(2026, 10, 11, 12, 0, 0).astimezone()


def _settings(state_dir):
    return SimpleNamespace(state_dir=state_dir)


def _write(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _append(path, *lines):
    with open(path, "a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(line + "\n")


def test_emit_rejects_unknown_kind_scrubs_and_clips(tmp_path):
    assert events.emit(tmp_path, "bogus", repo="R", ref="x", text="t") is None
    token = "t" * 40
    row = events.emit(tmp_path, "merged", repo="R", ref="#1",
                      text=f"  first   {token} " + "x" * 300 + "\nsecond line")
    assert row is not None
    text = row["text"]
    assert "\n" not in text and "second" not in text and "  " not in text
    assert "<tok>" in text and token not in text and len(text) <= 160
    row = events.emit(tmp_path, "done", repo="R", ref="d", text="a" * 200)
    assert len(row["text"]) <= 160


def test_events_is_a_registered_ledger_and_rows_carry_v_and_ts(tmp_path):
    entry = ledgers.ledger("events")
    assert entry.relpath == "events.jsonl" and entry.schema_version == 1
    row = events.emit(tmp_path, "merged", repo="R", ref="#3", text="b")
    assert row["v"] == 1 and row["ts"]
    recs, bad = ledgers.read(tmp_path, "events")
    assert bad == 0 and recs == [row]
    assert events.since(tmp_path, row["ts"]) == []          # strictly after
    assert events.since(tmp_path, "2000-01-01T00:00:00+00:00") == [row]


def test_harvest_first_run_starts_at_end_and_never_floods(tmp_path):
    _write(tmp_path / "merge_log.jsonl",
           json.dumps({"timestamp": "t", "actor": "a", "repo": "R", "pr": 1,
                       "branch": "b1", "result": "merged"}),
           json.dumps({"timestamp": "t", "actor": "a", "repo": "R", "pr": 2,
                       "branch": "b2", "result": "deferred"}))
    _write(tmp_path / "dispatch_logs" / "death_events.jsonl",
           json.dumps({"at": "t", "repo": "R", "directive": "D.md",
                       "cause": "usage-limit"}))
    assert events.harvest(_settings(tmp_path)) == 0
    assert ledgers.read(tmp_path, "events")[0] == []
    cursor = json.loads((tmp_path / "events-harvest.json").read_text())
    assert cursor["merge_log"] == 2 and cursor["death_events"] == 1
    _append(tmp_path / "merge_log.jsonl",
            json.dumps({"timestamp": "t", "actor": "a", "repo": "R", "pr": 9,
                        "branch": "new", "result": "merged"}))
    assert events.harvest(_settings(tmp_path)) == 1


def test_harvest_maps_merge_log_merged_and_death_events_with_cause(tmp_path):
    events.harvest(_settings(tmp_path))                     # empty baseline
    _write(tmp_path / "merge_log.jsonl",
           json.dumps({"timestamp": "t", "actor": "a", "repo": "R", "pr": 7,
                       "branch": "directive/x", "result": "merged"}),
           json.dumps({"timestamp": "t", "actor": "a", "repo": "R", "pr": 8,
                       "branch": "held", "result": "deferred"}))
    _write(tmp_path / "dispatch_logs" / "death_events.jsonl",
           json.dumps({"at": "t", "repo": "R", "directive": "D.md",
                       "cause": "test-red"}))
    assert events.harvest(_settings(tmp_path)) == 2
    recs, _ = ledgers.read(tmp_path, "events")
    merged = next(r for r in recs if r["kind"] == "merged")
    assert merged["repo"] == "R" and merged["ref"] == "#7"
    assert merged["text"] == "directive/x"
    died = next(r for r in recs if r["kind"] == "run-died")
    assert died["ref"] == "D.md" and died["cause"] == "test-red"
    assert died["text"] == "D.md died: test-red"
    assert all(r["kind"] != "merged" or r["ref"] != "#8" for r in recs)


def test_harvest_skips_human_signal_when_unregistered_or_absent(tmp_path, monkeypatch):
    assert "human-signal" in ledgers._BY_NAME         # registered by Human_Signal
    # absent: the registered source has no file yet - nothing emitted, never raises
    assert events.harvest(_settings(tmp_path)) == 0
    assert ledgers.read(tmp_path, "events")[0] == []
    # unregistered: with the ledger out of the registry the source is skipped even
    # when its file is present
    _write(tmp_path / "human-signal.jsonl",
           json.dumps({"kind": "accept", "repo": "R", "ref": "D.md"}))
    monkeypatch.setattr(ledgers, "_BY_NAME",
                        {k: v for k, v in ledgers._BY_NAME.items() if k != "human-signal"})
    assert events.harvest(_settings(tmp_path)) == 0          # never raises
    assert ledgers.read(tmp_path, "events")[0] == []
