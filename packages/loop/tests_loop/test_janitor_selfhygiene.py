"""Janitor self-hygiene: honest rename errors and lossless held-ledger rotation."""

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_quarantine, ledgers

NOW = datetime(2026, 9, 27, 15, 0, 0, tzinfo=timezone.utc)
CFG = {"enabled": True, "dry_run": False, "kinds": {"ledgers": True}}


def settings(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws, janitor=CFG,
                           protected=frozenset())


def seams(tmp_path):
    return SimpleNamespace(temp_root=lambda: tmp_path / "temp",
                           pid_alive=lambda pid: False,
                           list_processes=lambda: [],
                           git=lambda repo, *a: (1, ""),
                           repos=lambda: [],
                           is_protected=lambda r: False)


def write_ledger(state_dir, relpath, rows) -> Path:
    p = Path(state_dir) / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps({"v": 1, "ts": ts, "n": i}) + "\n"
                         for i, ts in enumerate(rows)), encoding="utf-8")
    return p


def log_lines(st):
    p = Path(st.state_dir) / "janitor.jsonl"
    return ([json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()
             if line.strip()] if p.exists() else [])


def test_a_refused_rename_names_the_os_error_in_the_pass_and_the_ledger(tmp_path,
                                                                        monkeypatch):
    st = settings(tmp_path)
    write_ledger(st.state_dir, "machine-samples.jsonl",
                 ["2020-01-01T00:00:00+00:00"])

    def refuse(*_args, **_kwargs):
        raise OSError(145, "fixture rename refusal detail")

    monkeypatch.setattr(janitor_quarantine.os, "rename", refuse)
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    assert out["errors"]
    assert "quarantine move failed: " in out["errors"][0]
    assert "fixture rename refusal detail" in out["errors"][0]
    row = next(r for r in log_lines(st)
               if r.get("kind") == "ledgers" and "error" in r)
    assert "fixture rename refusal detail" in row["error"]
    assert row["error"] in out["errors"][0]


def test_a_held_open_ledger_rotates_copy_then_truncate_without_losing_appends(
        tmp_path, monkeypatch):
    st = settings(tmp_path)
    path = write_ledger(st.state_dir, "machine-samples.jsonl",
                        ["2020-01-01T00:00:00+00:00"])
    original_size = path.stat().st_size

    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "simulated held-open ledger")

    monkeypatch.setattr(janitor_quarantine.os, "rename", refuse)
    monkeypatch.setattr("agentflow_loop.janitor_selfhygiene.KEEP_TAIL_BYTES", 512)
    start = threading.Barrier(2)
    written = []

    def writer():
        start.wait()
        for i in range(60):
            row = ledgers.append_path(path, "machine-samples", {"n": 1000 + i}, now=NOW)
            if row is not None:
                written.append(1000 + i)

    thread = threading.Thread(target=writer)
    thread.start()
    start.wait()
    out = janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert not out["errors"]
    assert out["reaped"]
    dest = Path(next(r for r in log_lines(st)
                     if r.get("kind") == "ledgers" and r.get("quarantined_to"))
                ["quarantined_to"])
    assert dest.exists() and path.exists()
    assert dest.stat().st_size >= original_size

    def numbers(p):
        out_rows = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row.get("n"), int) and row["n"] >= 1000:
                out_rows.append(row["n"])
        return out_rows

    seen = numbers(dest) + numbers(path)
    assert set(written).issubset(set(seen))
    assert len(written) == len(set(written))
    row = next(r for r in log_lines(st)
               if r.get("kind") == "ledgers" and r.get("quarantined_to"))
    assert row["rotated"] == "copy+truncate"


def test_an_over_cap_own_ledger_is_recorded_and_ledgers_moves_to_the_front(
        tmp_path, monkeypatch):
    import dataclasses as dc
    st = settings(tmp_path)
    log = Path(st.state_dir) / "janitor.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps({"v": 1, "ts": NOW.isoformat(), "pad": "x" * 40})
                           + "\n" for _ in range(5)), encoding="utf-8")
    monkeypatch.setattr(ledgers, "LEDGERS", tuple(
        dc.replace(entry, max_bytes=64) if entry.name == "janitor" else entry
        for entry in ledgers.LEDGERS))

    def refuse(*_args, **_kwargs):
        raise OSError(145, "not a sharing refusal")

    monkeypatch.setattr(janitor_quarantine.os, "rename", refuse)
    janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    pass_row = [r for r in log_lines(st) if r.get("kind") == "pass"][-1]
    assert pass_row["own_ledger_over_cap"] > 64
    cursors = json.loads((Path(st.state_dir) / "janitor" / "cursors.json")
                         .read_text(encoding="utf-8"))
    assert cursors["front_once"] == "ledgers"


def test_report_prints_the_error_text_from_the_pass_record(tmp_path, monkeypatch):
    from agentflow_loop import janitor_worktrees
    st = settings(tmp_path)
    write_ledger(st.state_dir, "machine-samples.jsonl",
                 ["2020-01-01T00:00:00+00:00"])

    def refuse(*_args, **_kwargs):
        raise OSError(145, "visible report refusal detail")

    monkeypatch.setattr(janitor_quarantine.os, "rename", refuse)
    janitor.janitor_pass(st, NOW, seams=seams(tmp_path))
    text = janitor_worktrees.report_text(st.state_dir, {})
    assert "visible report refusal detail" in text
