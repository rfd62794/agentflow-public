"""dead_agents_newest.split_newest plus the sweep's treatment of superseded
records: runs.jsonl is append-only (one line per dispatch, never pruned),
so only the newest record per (repo, file) row says anything about the
row's liveness. Older lines are counted once as "superseded" - never
reported dead, never ghosts, never offered to the tier evaluation."""

from datetime import datetime

from agentflow_loop import dead_agents, dead_agents_newest
from tests_loop import test_dead_agents as tda

NOW = datetime(2026, 10, 1, 15, 0, 0)


def rec(repo="AgentFlow", file="X_Directive.md", pid=1234,
        started="2026-10-01T12:00:00", **kw):
    return {"repo": repo, "file": file, "pid": pid, "started": started, **kw}


def test_split_newest_keeps_the_latest_started_per_row():
    old = rec(pid=111, started="2026-10-01T08:00:00")
    new = rec(pid=222, started="2026-10-01T12:00:00")
    other = rec(file="Y_Directive.md", pid=333, started="2026-10-01T09:00:00")
    newest, superseded = dead_agents_newest.split_newest([old, other, new])
    assert newest == [new, other]
    assert superseded == 1


def test_split_newest_counts_superseded():
    recs = [rec(pid=1, started="2026-10-01T08:00:00"),
            rec(pid=2, started="2026-10-01T09:00:00"),
            rec(pid=3, started="2026-10-01T10:00:00"),
            rec(pid=4, started="2026-10-01T10:00:00"),
            {"pid": 5, "started": "2026-10-01T11:00:00"}]
    newest, superseded = dead_agents_newest.split_newest(recs)
    assert superseded == 3
    assert newest == [recs[3], recs[4]]


def test_old_record_whose_pid_is_now_someone_elses_is_not_a_ghost(tmp_path):
    """The old record's pid number alive under a new owner: if it were
    judged it would read as a ghost - superseded records are never judged."""
    old = rec(pid=8880, started="2026-10-01T08:00:00")
    new = rec(pid=27760, started="2026-10-01T12:00:00")
    sm = tda.seams(tmp_path, records=[old, new],
                   record_alive=lambda r: r["pid"] == 27760,
                   pid_alive=lambda pid, proc_started=None: True,
                   directives={("AgentFlow", "X_Directive.md"): tda.d("Done")})
    out = dead_agents.sweep(tda.settings(tmp_path), now=NOW, seams=sm)
    assert out["ghosts"] == [] and out["dead_in_progress"] == []
    assert out["superseded"] == 1


def test_audit_line_carries_superseded(tmp_path):
    st = tda.settings(tmp_path)
    old = rec(pid=8880, started="2026-10-01T08:00:00")
    new = rec(pid=27760, started="2026-10-01T12:00:00")
    sm = tda.seams(tmp_path, records=[old, new],
                   record_alive=lambda r: r["pid"] == 27760)
    dead_agents.sweep(st, now=NOW, seams=sm)
    recs = tda.audit(tmp_path)
    assert len(recs) == 1 and recs[0]["superseded"] == 1
