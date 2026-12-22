"""outcomes.per_model: synthetic runs.jsonl joined to fake run records.
No real dispatch log, no real harness store."""

import json
import os

import pytest

from agentflow_models import outcomes


def _record(log=None, repo="DemoRepo", directive="d.md", model="swe-2-high",
            state="verified", started="2026-09-23T10:00:00", pid=1):
    return {"log": log, "repo": repo, "directive": directive, "model": model,
            "state": state, "started": started, "pid": pid}


def _write_runs(tmp_path, records):
    path = tmp_path / "runs.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return path


def _launch(log, repo="DemoRepo", file="d.md", agent="devin", pid=1,
            started="2026-09-23T10:00:00"):
    return {"repo": repo, "file": file, "agent": agent, "pid": pid,
            "started": started, "log": log}


# The same log file spelled two ways, as the dispatch log and the harness store
# write it: case and separators differ on Windows; case and ./ segments on POSIX.
if os.name == "nt":
    A_LAUNCHED, A_RECORDED, B_LOG = "C:/logs/a.log", "c:\\logs\\a.log", "C:/logs/b.log"
else:
    A_LAUNCHED, A_RECORDED, B_LOG = "/logs/a.log", "/LOGS/./a.log", "/logs/b.log"


def test_join_on_log(tmp_path):
    runs = _write_runs(tmp_path, [
        _launch(A_LAUNCHED, pid=10),
        _launch(B_LOG, pid=20, file="e.md"),
    ])
    records = [
        _record(log=A_RECORDED, model="swe-2-high", state="verified", pid=10),
        _record(log=B_LOG, directive="e.md",
                model="swe-2-medium", state="failed_verification", pid=20),
    ]
    out = outcomes.per_model(runs, records)
    assert out["swe-2-high"].runs == 1
    assert out["swe-2-high"].states == {"verified": 1}
    assert out["swe-2-medium"].states == {"failed_verification": 1}


def test_fallback_join_on_repo_directive(tmp_path):
    """No log on the record (older shape): the (repo, file) pair still joins,
    nearest `started` wins when a directive ran twice."""
    runs = _write_runs(tmp_path, [
        _launch("C:/logs/old.log", started="2026-09-20T09:00:00", pid=1),
        _launch("C:/logs/new.log", started="2026-09-23T09:00:00", pid=2),
    ])
    records = [
        _record(log=None, model="swe-2-medium", state="stalled",
                started="2026-09-20T09:00:05", pid=1),
        _record(log=None, model="swe-2-high", state="verified",
                started="2026-09-23T09:00:05", pid=2),
    ]
    out = outcomes.per_model(runs, records)
    assert out["swe-2-medium"].states == {"stalled": 1}
    assert out["swe-2-high"].states == {"verified": 1}


def test_success_ratio_and_terminal_states(tmp_path):
    runs = _write_runs(tmp_path, [
        _launch(f"C:/logs/{n}.log", pid=n) for n in range(1, 6)
    ])
    records = [
        _record(log=f"C:/logs/{n}.log", pid=n, state=state)
        for n, state in enumerate(
            ["verified", "verified", "failed_verification", "stalled",
             "refused"], start=1)
    ]
    out = outcomes.per_model(runs, records)
    o = out["swe-2-high"]
    assert o.runs == 5
    assert o.terminal == 5
    assert o.success == pytest.approx(0.4)


def test_running_is_not_terminal(tmp_path):
    runs = _write_runs(tmp_path, [_launch("C:/logs/1.log")])
    out = outcomes.per_model(runs, [_record(log="C:/logs/1.log", state="running")])
    assert out["swe-2-high"].terminal == 0
    assert out["swe-2-high"].success is None


def test_markers_and_unmatched_lines_skipped(tmp_path):
    kill_marker = {"repo": "DemoRepo", "file": "d.md", "agent": "devin",
                   "pid": 1, "log": "C:/logs/1.log",
                   "ended": "2026-09-23T11:00:00", "smart_kill": "tier 1"}
    claude_run = _launch("C:/logs/c.log", agent="claude", pid=99)
    unmatched = _launch("C:/logs/nothing.log", pid=55)
    runs = _write_runs(tmp_path,
                       [_launch("C:/logs/1.log"), kill_marker, claude_run,
                        unmatched])
    out = outcomes.per_model(
        runs, [_record(log="C:/logs/1.log", state="verified")])
    assert out["swe-2-high"].runs == 1  # the marker does not double-count


def test_missing_runs_file_and_no_records(tmp_path):
    assert outcomes.per_model(tmp_path / "gone.jsonl", []) == {}
    runs = _write_runs(tmp_path, [_launch("C:/logs/1.log")])
    assert outcomes.per_model(runs, []) == {}


def test_report_text():
    from agentflow_models.usage import Usage
    usage_by = {
        "swe-2-high": Usage(model="swe-2-high", sessions=3, tokens=1_300_000,
                            credits=1.5, acu=0.75),
    }
    out_by = {
        "swe-2-high": outcomes.Outcome(
            model="swe-2-high", runs=4,
            states={"verified": 3, "stalled": 1}),
        "swe-2-medium": outcomes.Outcome(
            model="swe-2-medium", runs=2, states={"running": 2}),
    }
    text = outcomes.report_text(usage_by, out_by)
    assert "model" in text.splitlines()[0]
    swe = next(l for l in text.splitlines() if l.startswith("swe-2-high"))
    assert "1.3M" in swe and "1.50" in swe and "3/4 (75%)" in swe
    med = next(l for l in text.splitlines() if l.startswith("swe-2-medium"))
    assert "-" in med  # no terminal runs yet -> no rate


def test_report_text_empty():
    assert outcomes.report_text({}, {}) == "no usage or run data yet"
