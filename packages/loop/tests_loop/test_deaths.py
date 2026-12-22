"""deaths.py: the `eval deaths` post-mortem reporter (Process_Died_Diagnosis).

Fixture ledgers stand in for the install's dispatch-log dir: runs.jsonl
records and kill markers, death_events.jsonl, and <log>.exit.json files a
watcher would have written. The OS and liveness seams are injected - no real
process control, no wevtutil, and the whole module is read-only by contract.
"""

import json
from types import SimpleNamespace

from agentflow_loop import deaths, scorecard


def _rec(repo="AgentFlow", file="D.md", pid=1, started="2026-09-29T01:30:00",
         agent="devin", log=None, **kw):
    rec = {"repo": repo, "file": file, "agent": agent, "pid": pid,
           "started": started, "log": str(log or "")}
    rec.update(kw)
    return rec


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _exit_json(log, **fields):
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("log output\n", encoding="utf-8")
    (log.parent / f"{log.name}.exit.json").write_text(json.dumps(fields),
                                                    encoding="utf-8")


def _attempt(file="D.md", started="2026-09-29 01:30", outcome="blocked",
             ended="2026-09-29 02:55", cause="process_died", repo="AgentFlow"):
    return scorecard.Attempt(repo=repo, directive=file, agent="devin", install="-",
                             model="m", agent_type="-", started=started,
                             outcome=outcome, ended=ended, cause=cause)


def _collect(tmp_path, records, markers=(), events=(), attempts=(), **kw):
    _write(tmp_path / "runs.jsonl", [*records, *markers])
    if events:
        _write(tmp_path / "death_events.jsonl", list(events))
    seams = dict(attempts=list(attempts), devin_records=[],
                 pid_alive=lambda r: False, diagnose=lambda p: "",
                 wevtutil=lambda *a, **k: None)
    seams.update(kw)
    return deaths.collect(tmp_path, **seams)


# ---- the population: what counts as an unreported death ---------------------


def test_a_dead_run_with_no_evidence_is_silent(tmp_path):
    """The baseline class: dead pid, no marker, no exit record, no diagnosis -
    the row carries the last words and their byte offset."""
    log = tmp_path / "run.log"
    log.write_text("line one\nlast thing\n", encoding="utf-8")
    rows = _collect(tmp_path, [_rec(log=log)],
                    attempts=[_attempt()])

    assert len(rows) == 1
    row = rows[0]
    assert row.kind == "silent"
    assert row.last_line == "last thing"
    assert row.last_offset == log.read_bytes().index(b"last thing")
    assert row.bound is not None                            # the log's mtime bounds the death


def test_the_runtime_uses_the_best_available_bound(tmp_path):
    """No exit record and no log: the attempt's end stamp is the bound, so
    'how long did it run' is still answered."""
    rows = _collect(tmp_path, [_rec()], attempts=[_attempt()])
    assert rows[0].runtime_min == 85                        # 01:30 -> 02:55 (attempt end)


def test_a_still_running_pid_is_not_a_death(tmp_path):
    rows = _collect(tmp_path, [_rec()], pid_alive=lambda r: True)
    assert rows == []


def test_a_review_attempt_means_the_run_reported(tmp_path):
    rows = _collect(tmp_path, [_rec()], attempts=[_attempt(outcome="review")])
    assert rows == []


def test_a_record_without_a_pid_is_not_a_row(tmp_path):
    rows = _collect(tmp_path, [_rec(pid=0), _rec(pid=None), _rec(pid=7)])
    assert [r.pid for r in rows] == [7]


# ---- classification ----------------------------------------------------------


def test_a_smart_kill_marker_is_deliberate_not_silent(tmp_path):
    """The misclassification test: smart_kill/ended markers on the ledger mean
    the harness killed the run on purpose - deliberate, never silent."""
    rec, marker = _rec(pid=9), {"repo": "AgentFlow", "file": "D.md", "pid": 9,
                                "smart_kill": "zombie", "ended": "2026-09-29T02:55:00"}
    rows = _collect(tmp_path, [rec], markers=[marker])

    assert rows[0].kind == "deliberate"
    assert "harness-self-kill" in deaths._verdict(rows)


def test_an_oom_class_exit_code_reads_as_memory_pressure(tmp_path):
    log = tmp_path / "run.log"
    _exit_json(log, exited_at="2026-09-29T02:55:31", exit_code=0xC0000017)
    rows = _collect(tmp_path, [_rec(log=log)], wevtutil=lambda *a, **k: "")

    assert rows[0].kind == "memory"
    assert "memory pressure" in deaths._verdict(rows)
    assert "0xC0000017" in deaths._evidence(rows[0])


def test_gbs_free_under_the_floor_reads_as_memory_pressure(tmp_path):
    log = tmp_path / "run.log"
    _exit_json(log, exited_at="2026-09-29T02:55:31", free_ram_gb_at_death=1.9)
    rows = _collect(tmp_path, [_rec(log=log)], wevtutil=lambda *a, **k: "")
    assert rows[0].kind == "memory"


def test_a_nonzero_exit_code_or_a_named_crash_is_a_crash(tmp_path):
    log = tmp_path / "run.log"
    _exit_json(log, exited_at="2026-09-29T02:55:31", exit_code=0xC0000005)
    rows = _collect(tmp_path, [_rec(log=log)], wevtutil=lambda *a, **k: "")
    assert rows[0].kind == "crash"

    wer = ("Event[0]:\n  Event ID: 1000\n  Date: 2026-09-29T02:55:40.000Z\n"
           "  Description:\nFaulting application name: devin.exe\n")
    other = tmp_path / "other.log"
    other.write_text("crashed\n", encoding="utf-8")          # its mtime is the death bound
    rows = _collect(tmp_path, [_rec(log=other)],
                    wevtutil=lambda log_name, q: wer if log_name == "Application" else "")
    assert rows[0].kind == "crash" and rows[0].os_crash


def test_a_clean_zero_exit_falls_through_to_silent(tmp_path):
    log = tmp_path / "run.log"
    _exit_json(log, exited_at="2026-09-29T02:55:31", exit_code=0)
    rows = _collect(tmp_path, [_rec(log=log)], wevtutil=lambda *a, **k: "")
    assert rows[0].kind == "silent"


def test_a_classified_death_is_explained_not_silent(tmp_path):
    events = [{"repo": "AgentFlow", "directive": "d.md",
               "signature": "refused_confirmation", "at": "2026-09-29T02:55:00"}]
    rows = _collect(tmp_path, [_rec()], events=events)
    assert rows[0].kind == "explained" and rows[0].classified == "refused_confirmation"


def test_a_log_diagnosis_is_explained_not_silent(tmp_path):
    rows = _collect(tmp_path, [_rec()],
                    diagnose=lambda p: "quota exhausted: agent stopped on credits")
    assert rows[0].kind == "explained" and "quota" in rows[0].diagnosis


# ---- concurrency and simultaneity ----------------------------------------------


def test_concurrency_counts_only_the_live_overlap(tmp_path):
    """Siblings = other run records plausibly alive at the death bound: B died
    before A did (A counts B as already gone), A outlived B's bound (B counts
    A alive), C started after both."""
    logs = []
    for name in "abc":
        log = tmp_path / f"{name}.log"
        logs.append(log)
    a = _rec(file="A.md", pid=1, started="2026-09-29T01:00:00", log=logs[0])
    b = _rec(file="B.md", pid=2, started="2026-09-29T02:00:00", log=logs[1])
    c = _rec(file="C.md", pid=3, started="2026-09-29T03:30:00", log=logs[2])
    _exit_json(logs[0], exited_at="2026-09-29T02:55:00")   # A dies last
    _exit_json(logs[1], exited_at="2026-09-29T02:30:00")   # B dies first
    _exit_json(logs[2], exited_at="2026-09-29T04:30:00")

    rows = {r.pid: r for r in _collect(tmp_path, [a, b, c],
                                       wevtutil=lambda *a, **k: "")}

    assert rows[1].siblings == 0    # at 02:55 B is already dead, C unborn
    assert rows[2].siblings == 1    # at 02:30 A is still alive
    assert rows[3].siblings == 0


def test_simultaneous_deaths_read_as_one_power_event(tmp_path):
    """Two unrelated pids dead inside the window is one external event -
    the power/teardown tell, not two silent bugs."""
    log_a, log_b = tmp_path / "a.log", tmp_path / "b.log"
    _exit_json(log_a, exited_at="2026-09-29T02:55:00")
    _exit_json(log_b, exited_at="2026-09-29T02:59:00")
    rows = _collect(tmp_path, [_rec(file="A.md", pid=1, log=log_a),
                             _rec(file="B.md", pid=2, log=log_b)],
                    wevtutil=lambda *a, **k: "")

    assert {r.kind for r in rows} == {"power"}
    assert all(r.cluster for r in rows)
    assert "host/power teardown" in deaths._verdict(rows)


def test_a_wevtutil_failure_is_no_os_data_not_a_traceback(tmp_path):
    def boom(*a, **k):
        raise OSError("wevtutil not found")
    log = tmp_path / "run.log"
    _exit_json(log, exited_at="2026-09-29T02:55:00")
    rows = _collect(tmp_path, [_rec(log=log)], wevtutil=boom)

    assert len(rows) == 1 and rows[0].os_checked is False
    out = deaths.report_text(rows)
    assert "no OS data" in out


def test_os_power_events_in_the_window_classify_the_death(tmp_path):
    power = ("Event[0]:\n  Event ID: 41\n  Date: 2026-09-29T02:56:00.000Z\n"
             "  Description:\nThe system has rebooted without cleanly shutting down first.\n")
    log = tmp_path / "run.log"
    _exit_json(log, exited_at="2026-09-29T02:55:00")
    rows = _collect(tmp_path, [_rec(log=log)],
                    wevtutil=lambda log_name, q: power if log_name == "System" else "")
    assert rows[0].kind == "power" and "EventID 41" in rows[0].os_power[0]


# ---- the report ------------------------------------------------------------------


def test_a_later_record_for_the_same_directive_marks_resumes(tmp_path):
    rows = _collect(tmp_path, [_rec(pid=1, started="2026-09-29T01:00:00"),
                             _rec(pid=2, started="2026-09-29T03:00:00")])
    assert rows[0].resumes is True and rows[1].resumes is False


def test_the_table_and_verdict_render(tmp_path):
    rows = _collect(tmp_path, [_rec()])
    out = deaths.report_text(rows)
    assert "AgentFlow/D.md" in out and "silent" in out
    assert "verdict: inconclusive" in out


def test_a_fresh_checkout_reports_no_ledgers(tmp_path):
    """The command on a box with nothing yet: a 'no ledgers' line, not a crash."""
    rows = _collect(tmp_path, [])
    assert rows == []
    assert "no dead run records" in deaths.report_text(rows)


def test_eval_deaths_dispatches_to_the_reporter(tmp_path, monkeypatch, capsys):
    from agentflow_loop.cli_commands import eval as eval_cli
    from directive_queue_mcp import config as qconfig

    monkeypatch.setattr(qconfig, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset())
    args = SimpleNamespace(eval_cmd="deaths", json=False, workspace=str(tmp_path / "ws"))

    assert eval_cli.dispatch(args) == 0
    assert "no dead run records" in capsys.readouterr().out


def test_the_reporter_writes_nothing(tmp_path):
    """Pure reader like scorecard: facts in, text out. The fixture dir must
    hold exactly the ledgers the test seeded after collect + report."""
    log = tmp_path / "run.log"
    log.write_text("work\n", encoding="utf-8")
    _exit_json(tmp_path / "e.log", exited_at="2026-09-29T02:55:00")
    _collect(tmp_path, [_rec(log=log)])
    before = sorted(p.name for p in tmp_path.rglob("*") if p.is_file())

    rows = deaths.collect(tmp_path, attempts=[], devin_records=[],
                          pid_alive=lambda r: False, diagnose=lambda p: "",
                          wevtutil=lambda *a, **k: None)
    deaths.report_text(rows)

    after = sorted(p.name for p in tmp_path.rglob("*") if p.is_file())
    assert before == after
