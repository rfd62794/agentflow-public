"""A Devin run the devin_cli_mcp supervisor resumed under a new pid still counts as running.

Tower, 2026-09-24: Directive-005 dispatched 10:32:19 (pid 9584); the watch supervisor relaunched
devin.exe 10:33:22 (pid 16608); the tick then admitted a second run at max_concurrent_agents=1."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from directive_queue_mcp import admission, config, runner

NOW = datetime(2026, 9, 24, 10, 40)


def devin(pid, started, state="running", repo="SvcStandup", directive="Directive-005.md"):
    return SimpleNamespace(repo=repo, directive=directive, pid=pid, started=started, state=state)


def rec(pid=9584, agent="devin-tower", started="2026-09-24T10:32:19"):
    return {("svcstandup", "directive-005.md"): {"repo": "SvcStandup", "file": "Directive-005.md",
                                               "agent": agent, "pid": pid, "started": started}}


def test_a_resumed_devin_run_reads_as_its_live_pid(monkeypatch):
    monkeypatch.setattr(runner, "pid_alive", lambda pid, started=None: pid == 16608)
    monkeypatch.setattr(runner, "_proc_started", lambda pid: 1234.5)
    got = runner._follow_resumed(rec(), NOW, [devin(16608, "2026-09-24T10:32:20")])
    run = got[("svcstandup", "directive-005.md")]
    assert (run["pid"], run["proc_started"], run["resumed_from_pid"]) == (16608, 1234.5, 9584)


def test_nothing_changes_unless_it_is_that_runs_live_resume(monkeypatch):
    monkeypatch.setattr(runner, "pid_alive", lambda pid, started=None: pid in (16608, 777))
    monkeypatch.setattr(runner, "_proc_started", lambda pid: 1.0)
    cases = [
        (rec(), [devin(16608, "2026-09-24T10:32:20", state="done")]),        # supervisor finished
        (rec(), [devin(16608, "2026-09-24T09:00:00")]),                       # an older attempt
        (rec(), [devin(4242, "2026-09-24T10:33:00")]),                        # its pid is dead too
        (rec(agent="claude"), [devin(16608, "2026-09-24T10:33:00")]),         # not a Devin run
        (rec(started="2026-09-22T10:32:19"), [devin(16608, "2026-09-22T10:33:00")]),  # old record
        (rec(pid=777), [devin(16608, "2026-09-24T10:33:00")]),                # ours is alive
        (rec(), [devin(16608, "2026-09-24T10:33:00", repo="Other")]),         # another directive
    ]
    for records, store in cases:
        before = {k: dict(v) for k, v in records.items()}
        assert runner._follow_resumed(records, NOW, store) == before


def test_an_unreadable_devin_store_leaves_the_records_alone(monkeypatch):
    monkeypatch.setattr(runner, "pid_alive", lambda pid, started=None: False)

    class Boom:
        def __iter__(self):
            raise OSError("no store")

    assert runner._follow_resumed(rec(), NOW, Boom()) == rec()


def test_last_runs_follows_and_admission_holds_the_second_run(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path)
    started = (datetime.now() - timedelta(minutes=8)).isoformat(timespec="seconds")
    (tmp_path / "runs.jsonl").write_text(json.dumps(
        {"repo": "SvcStandup", "file": "Directive-005.md", "agent": "devin-tower", "pid": 9584,
         "started": started, "log": "x"}) + "\n", encoding="utf-8")
    import devin_cli_mcp.runs as devin_runs
    monkeypatch.setattr(devin_runs, "all_records",
                        lambda: [devin(16608, (datetime.now() - timedelta(minutes=7)).isoformat())])
    monkeypatch.setattr(runner, "pid_alive", lambda pid, started=None: pid == 16608)
    monkeypatch.setattr(runner, "_proc_started", lambda pid: None)
    assert runner.last_runs()[("svcstandup", "directive-005.md")]["pid"] == 16608
    seams = SimpleNamespace(
        settings=lambda: SimpleNamespace(limits=SimpleNamespace(max_concurrent_agents=1)),
        directives=lambda: [SimpleNamespace(status="In progress", repo="SvcStandup",
                                            path=tmp_path / "Directive-005.md")],
        last_runs=runner.last_runs, pid_alive=runner.pid_alive,
        resources_ok=lambda s: (True, ""), budget_hold=lambda a, s: None)
    assert admission.hold("devin-tower", seams=seams) == "1 agent(s) already running (max_concurrent_agents=1)"
