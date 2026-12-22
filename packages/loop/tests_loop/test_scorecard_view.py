"""`agentflow budget types` over a real workspace layout: runs.jsonl + directive status logs."""

import json
from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import spend
from directive_queue_mcp import queue_block as qb


def test_budget_types_reads_runs_and_directive_statuses(tmp_path):
    ws, logs = tmp_path / "ws", tmp_path / "state" / "dispatch_logs"
    d = ws / "Repo" / "docs" / "directives"
    d.mkdir(parents=True)
    logs.mkdir(parents=True)
    for name, status in (("A_Directive.md", "Done"), ("B_Directive.md", "In progress")):
        (d / name).write_text("# x\n\n" + qb.render(qb.QueueState(status, "claude")) + "\n",
                              encoding="utf-8")
    runs = [{"repo": "Repo", "file": "A_Directive.md", "agent": "claude", "type": "builder",
             "pid": 1, "started": "2026-09-24T10:00:00", "log": "a"},
            {"repo": "Repo", "file": "B_Directive.md", "agent": "claude", "type": "reviewer",
             "pid": 2, "started": "2026-09-24T11:00:00", "log": "b"}]
    (logs / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in runs), encoding="utf-8")
    st = SimpleNamespace(workspace=ws, state_dir=tmp_path / "state", dispatch_logs=logs,
                         protected=frozenset(), budget={}, brief_file=tmp_path / "brief.md")
    out = spend.types_text(st, datetime(2026, 9, 24, 12, 0).astimezone())
    assert out.splitlines()[1:] == [
        "builder: 1 run, 1 directive, 0 retries; 1 merged, first pass 1/1 100% "
        "[21%-100%] low n; est. n/a per merged directive",
        "reviewer: 1 run, 1 directive, 0 retries; 0 merged, first pass -; est. n/a per merged directive"]
    empty = SimpleNamespace(**{**vars(st), "dispatch_logs": tmp_path / "none"})
    assert spend.types_text(empty) == "no dispatched runs recorded yet"


def test_budget_types_shows_ctx_tokens_per_merged_directive(tmp_path):
    """The ctx column joins context tokens through the spawn records' work_id:
    a headless run's flat transcript (self-bucketed session:<id>) charges its
    recorded directive slug."""
    ws, logs, sd = tmp_path / "ws", tmp_path / "state" / "dispatch_logs", tmp_path / "state"
    d = ws / "Repo" / "docs" / "directives"
    d.mkdir(parents=True)
    logs.mkdir(parents=True)
    (d / "A_Directive.md").write_text(
        "# x\n\n" + qb.render(qb.QueueState("Done", "claude")) + "\n", encoding="utf-8")
    runs = [{"repo": "Repo", "file": "A_Directive.md", "agent": "claude", "type": "builder",
             "pid": 1, "started": "2026-09-24T10:00:00", "log": "a"}]
    (logs / "runs.jsonl").write_text(json.dumps(runs[0]) + "\n", encoding="utf-8")
    # a headless transcript self-buckets; its agents.jsonl spawn record names the slug
    (sd / "budget.json").write_text(json.dumps({"v": 4, "context": {
        "sess-1": {"project": "p", "work": "session:sess-1",
                   "turns": [{"ts": "2026-09-24T10:30:00", "model": "claude-sonnet-4",
                              "context": 60000, "output": 9, "kind": "dispatched"}]}}}),
        encoding="utf-8")
    (sd / "agents.jsonl").write_text(json.dumps({
        "id": "sess-1", "parent_id": "01JPARENTAAAAAAAAAAAAAAAA", "event": "spawn",
        "work_id": "repo-a-directive", "actor": "agentflow-tick", "kind": "review",
        "model": "sonnet", "install": "x", "at": "2026-09-24T10:30:00Z"}) + "\n",
        encoding="utf-8")
    st = SimpleNamespace(workspace=ws, state_dir=sd, dispatch_logs=logs,
                         protected=frozenset(), budget={}, brief_file=tmp_path / "brief.md")
    out = spend.types_text(st, datetime(2026, 9, 24, 12, 0).astimezone())
    assert out.splitlines()[1] == (
        "builder: 1 run, 1 directive, 0 retries; 1 merged, first pass 1/1 100% "
        "[21%-100%] low n; est. n/a per merged directive; 60k ctx per merged")
