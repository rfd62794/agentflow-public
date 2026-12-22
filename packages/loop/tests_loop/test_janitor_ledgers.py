"""janitor_ledgers: the ledgers janitor kind - real ledger files under
tmp_path, real quarantine moves, and the pass caps/proof strings the kind
itself owns. ledgers.status's own row construction is pinned in test_ledgers;
these tests start from real rows wherever the kind integrates with them.
"""

import dataclasses
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor_ledgers, janitor_quarantine, ledgers

NOW = datetime(2026, 10, 12, 15, 0, 0, tzinfo=timezone.utc)


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "sd")


def ctx(dry=False, count_cap=20, bytes_cap=2_000_000_000, log=False):
    return {"dry_run": dry, "log": log,
            "cfg": {"max_per_pass": count_cap,
                    "max_bytes_per_pass": bytes_cap},
            "caps": {"count": 0, "bytes": 0}}


def out():
    return {"reaped": [], "reported": [], "skipped": [], "errors": []}


def record(days_old, **fields):
    ts = (NOW - timedelta(days=days_old)).isoformat(timespec="seconds")
    return {"v": 1, "ts": ts, **fields}


def write_ledger(state_dir, relpath, *records) -> Path:
    path = Path(state_dir) / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in records),
                    encoding="utf-8")
    return path


def run(st, context):
    o = out()
    janitor_ledgers.ledgers_kind(st, NOW, SimpleNamespace(), o, context)
    return o


def trash_dir(st) -> Path:
    return Path(st.state_dir) / "janitor" / "trash" / f"{NOW:%Y-%m-%d}"


def overdue_pair(st):
    """One old row in each of two retention-bearing ledgers."""
    beat = write_ledger(st.state_dir, "beat-ledger.jsonl",
                        record(40, kind="old"))
    events = write_ledger(st.state_dir, "overseer_events.jsonl",
                          record(10, kind="old"))
    return beat, events


def test_no_state_dir_is_an_error(tmp_path):
    o = run(SimpleNamespace(), ctx())
    assert o["errors"] == ["ledgers: no state_dir configured"]
    assert o["reaped"] == [] and o["skipped"] == []


def test_a_status_failure_is_an_error(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("disk offline")
    monkeypatch.setattr(ledgers, "status", boom)
    o = run(settings(tmp_path), ctx())
    assert o["errors"] == ["ledgers: status failed: disk offline"]
    assert o["reaped"] == [] and o["skipped"] == []


def test_a_fresh_ledger_is_left_in_place(tmp_path):
    st = settings(tmp_path)
    path = write_ledger(st.state_dir, "overseer_events.jsonl",
                        record(1, kind="event"))
    o = run(st, ctx())
    assert path.exists()
    assert o["reaped"] == [] and o["skipped"] == [] and o["errors"] == []


def test_an_age_overdue_ledger_moves_to_quarantine_and_logs_its_proof(tmp_path):
    st = settings(tmp_path)
    path = write_ledger(st.state_dir, "overseer_events.jsonl",
                        record(10, kind="event"))
    before = path.read_bytes()
    o = run(st, ctx(log=True))
    assert o["errors"] == []
    assert not path.exists()
    moved = list(trash_dir(st).iterdir())
    assert len(moved) == 1
    assert moved[0].name.startswith("overseer_events.jsonl-")
    assert moved[0].read_bytes() == before
    assert len(o["reaped"]) == 1
    line = o["reaped"][0]
    assert str(path) in line and str(moved[0]) in line
    assert "past 7d retention" in line and "over the" not in line
    assert "1 lines, oldest_ts" in line
    log_rows = [json.loads(row) for row in
                (Path(st.state_dir) / "janitor.jsonl").read_text(
                    encoding="utf-8").splitlines()]
    assert len(log_rows) == 1
    entry = log_rows[0]
    assert entry["kind"] == "ledgers" and entry["name"] == "overseer_events"
    assert entry["path"] == str(path)
    assert entry["quarantined_to"] == str(moved[0])
    assert entry["bytes"] == len(before) and entry["lines"] == 1
    assert entry["dry_run"] is False
    assert "past 7d retention" in entry["proof"]


def test_an_over_cap_ledger_names_the_byte_cap_and_marks_a_sampled_read(
        tmp_path, monkeypatch):
    cap = 1024 * 1024
    monkeypatch.setattr(ledgers, "LEDGERS", tuple(
        dataclasses.replace(entry, max_bytes=cap)
        if entry.name == "overseer_events" else entry
        for entry in ledgers.LEDGERS))
    st = settings(tmp_path)
    path = write_ledger(
        st.state_dir, "overseer_events.jsonl",
        record(1, kind="event"),
        record(1, kind="event", pad="x" * (4 * 1024 * 1024)),
        *(record(1, kind="event", n=i) for i in range(5)))
    o = run(st, ctx())
    assert o["errors"] == []
    assert not path.exists()
    assert len(o["reaped"]) == 1
    line = o["reaped"][0]
    assert "over the 1 MB cap" in line
    assert "past 7d retention" not in line
    assert "+ lines, oldest_ts" in line


def test_a_dry_run_reports_the_move_without_moving(tmp_path):
    st = settings(tmp_path)
    path = write_ledger(st.state_dir, "overseer_events.jsonl",
                        record(10, kind="event"))
    before = path.read_bytes()
    o = run(st, ctx(dry=True))
    assert path.exists() and path.read_bytes() == before
    assert not trash_dir(st).exists()
    assert len(o["reaped"]) == 1 and "overseer_events.jsonl" in o["reaped"][0]
    assert o["errors"] == []


def test_the_count_caps_skips_later_overdue_rows(tmp_path):
    st = settings(tmp_path)
    beat, events = overdue_pair(st)
    o = run(st, ctx(count_cap=1))
    assert len(o["reaped"]) == 1
    assert sum(path.exists() for path in (beat, events)) == 1
    assert any("max_per_pass reached" in line for line in o["skipped"])
    assert o["errors"] == []


def test_the_bytes_cap_skips_a_row_that_would_cross_it(tmp_path):
    st = settings(tmp_path)
    beat, events = overdue_pair(st)
    cap = beat.stat().st_size + events.stat().st_size - 1
    o = run(st, ctx(bytes_cap=cap))
    assert len(o["reaped"]) == 1
    assert sum(path.exists() for path in (beat, events)) == 1
    assert any("max_bytes_per_pass reached" in line for line in o["skipped"])
    assert o["errors"] == []


def test_a_failed_quarantine_move_is_an_error(tmp_path, monkeypatch):
    st = settings(tmp_path)
    path = write_ledger(st.state_dir, "overseer_events.jsonl",
                        record(10, kind="event"))

    # The kind moves through janitor_quarantine.quarantine_result (which keeps
    # the OSError); a move that leaves the file without one is still an error.
    def leave_file(settings, path, now, *, dry_run, alive=None):
        return str(Path(settings.state_dir) / "janitor" / "trash" / "unmoved"), None
    monkeypatch.setattr(janitor_quarantine, "quarantine_result", leave_file)
    o = run(st, ctx())
    assert path.exists()
    assert o["reaped"] == []
    assert o["errors"] == [f"ledgers: {path}: quarantine move failed: unknown error"]
