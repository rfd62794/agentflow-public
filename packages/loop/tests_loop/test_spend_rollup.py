"""agentflow budget tree/directives/remaining (Agent_Totals_Rollup_Directive): the loop glue
over tmp_path fixtures only - budget.json rows, runs.jsonl and a workspace of directives."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_budget import lineage, rollup
from agentflow_loop import devin_meter, spend
from tests_loop.test_tick import settings

NOW = datetime(2026, 9, 24, 12, 0).astimezone()


@pytest.fixture(autouse=True)
def _no_live_meter_reads(monkeypatch):
    """Rollup tests use tmp_path stores; never the network or the real CLI db."""
    monkeypatch.setattr(devin_meter, "quota",
                        lambda _b: {"available": False, "error": "test seam"})
    monkeypatch.setattr(devin_meter, "sessions_db", lambda _b: None)

LOG = ("- 2026-09-24 09:00 · robert-claude · Queued → Approved\n"
       "- 2026-09-24 09:01 · dispatcher · Approved → In progress — dispatched devin\n")


def block(status="In progress", parent=None):
    rows = [f"| Status | {status} |", "| Assigned to | devin |"]
    if parent:
        rows += [f"| Parent | {parent} |", "| Depth | 1 |"]
    return ("<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
            + "\n".join(rows) + "\n\n**Status log**\n" + LOG + "<!-- queue:end -->\n")


def fixture(tmp_path, budget=None):
    s = settings(tmp_path)
    s.dispatch_logs = s.state_dir / "dispatch_logs"
    s.budget = budget or {}
    d = s.workspace / "AgentFlow" / "docs" / "directives"
    d.mkdir(parents=True)
    (d / "Parent_Directive.md").write_text("# p\n\n" + block(), encoding="utf-8")
    (d / "Child_Directive.md").write_text("# c\n\n" + block(parent="Parent_Directive.md"),
                                          encoding="utf-8")
    parent_slug = lineage.directive_slug("AgentFlow", "Parent_Directive.md")
    child_slug = lineage.directive_slug("AgentFlow", "Child_Directive.md")
    s.state_dir.mkdir(parents=True, exist_ok=True)
    ts = (NOW - timedelta(hours=1)).isoformat()
    usages = [{"ts": ts, "msg_id": "m1", "model": "claude-x", "units": 100, "session_id": "run",
               "kind": "dispatched", "source": "claude", "work_id": child_slug,
               "input_tokens": 1_000_000},
              {"ts": ts, "msg_id": "m2", "model": "claude-x", "units": 40, "session_id": "run",
               "kind": "subagent", "source": "claude", "parent_id": "run",
               "parent_confidence": "linked", "work_id": child_slug},
              {"ts": (NOW - timedelta(days=3)).isoformat(), "msg_id": "m3", "model": "claude-x",
               "units": 9, "session_id": "old", "source": "claude", "work_id": "session:old"}]
    (s.state_dir / "budget.json").write_text(json.dumps({"v": 3, "usages": usages}),
                                             encoding="utf-8")
    s.dispatch_logs.mkdir(parents=True)
    (s.dispatch_logs / "runs.jsonl").write_text(json.dumps(
        {"repo": "AgentFlow", "file": "Parent_Directive.md", "agent": "devin", "pid": 1,
         "started": "2026-09-24T09:01:30", "log": "L"}) + "\n", encoding="utf-8")
    seams = SimpleNamespace(log_mtime=lambda log: datetime(2026, 9, 24, 9, 31, 30).astimezone())
    return s, seams, parent_slug, child_slug


def test_rollup_inputs_join_rows_runs_and_parent_links(tmp_path):
    s, seams, parent_slug, child_slug = fixture(tmp_path)
    rows, parents = spend.rollup_inputs(s, NOW, seams=seams)
    assert parents == {child_slug: parent_slug}
    devin = [r for r in rows if r.source == "devin"]
    assert len(devin) == 1 and devin[0].amount == 30 and devin[0].parent == "robert-claude"
    own, incl = rollup.work_totals(rows, parent_slug, parents)
    assert {k: v.amount for k, v in own.by_source.items()} == {"devin/min": 30}
    assert {k: v.amount for k, v in incl.by_source.items()} == \
        {"claude/units": 140, "devin/min": 30}
    rows_24h, _ = spend.rollup_inputs(s, NOW, "24h", seams=seams)
    assert sum(r.amount for r in rows_24h if r.source == "claude") == 140   # m3 is older


def test_protected_repos_are_never_read(tmp_path):
    s, seams, *_ = fixture(tmp_path)
    s.protected = frozenset({"ProtectedLists"})
    p = s.workspace / "ProtectedLists" / "docs" / "directives"
    p.mkdir(parents=True)
    (p / "X.md").write_text(block(parent="Y.md"), encoding="utf-8")
    parents, logs = spend._directive_index(s)
    assert not any(k[0] == "protectedlists" for k in logs)
    assert len(parents) == 1


def test_prices_from_the_models_snapshot_give_est_usd(tmp_path):
    s, seams, _, child_slug = fixture(tmp_path)
    (s.state_dir / "models").mkdir()
    from agentflow_models import inventory
    (s.state_dir / "models" / inventory.SNAPSHOT_NAME).write_text(json.dumps({"families": [
        {"name": "X", "id": "x", "variants": [
            {"id": "claude-x", "label": "X", "input_per_mtok": 2.0, "output_per_mtok": 8.0}]}]}),
        encoding="utf-8")
    rows, parents = spend.rollup_inputs(s, NOW, seams=seams)
    line = rollup.spent_line(rows, child_slug, parents)
    assert line == "spent: claude 140 units est. $2.00"


def test_no_budget_keys_means_no_remaining_lines(tmp_path):
    s, seams, *_ = fixture(tmp_path)
    rows, _ = spend.rollup_inputs(s, NOW, seams=seams)
    assert spend.remaining_lines(s, rows) == []
    assert spend.remaining_text(s, NOW) == "no budgets configured (uncapped)"


def test_actor_and_devin_budgets(tmp_path):
    s, seams, *_ = fixture(tmp_path, budget={
        "devin_budget_usd": 100,
        "actor": {"cloud-claude": {"usd": 250, "reported_usd": 40.5},
                  "robert-claude": {"usd": 50, "sources": ["claude"]},
                  "no-cap": {"sources": ["claude"]}}})
    rows = [rollup.Row("claude", "a", "", "w", "units", 1, est_usd=2.5),
            rollup.Row("claude", "b", "", "w", "units", 1, est_usd=None)]
    caps, specs = spend.budgets(s)
    assert caps == {"devin": 100, "cloud-claude": 250, "robert-claude": 50}
    acc = spend.accrued(s, rows, specs, devin_credits=lambda: 7.0)
    assert acc == {"devin": None, "cloud-claude": 40.5, "robert-claude": 2.5}
    s.budget["devin_usd_per_credit"] = 2.0
    assert spend.accrued(s, rows, specs, devin_credits=lambda: 7.0)["devin"] == 14.0
    lines = spend.remaining_lines(s, rows)
    assert "cloud-claude: remaining $209.50 of $250.00 (accrued est. $40.50)" in lines
    assert not any(l.startswith("no-cap") for l in lines)


def test_refresh_puts_the_rollup_in_the_picture_and_text_shows_remaining(tmp_path, monkeypatch):
    s, seams, *_ = fixture(tmp_path, budget={"actor": {"cloud-claude": {"usd": 250,
                                                                        "reported_usd": 10}}})
    s.budget["claude_roots"] = [str(tmp_path / "none")]
    fake = SimpleNamespace(pid_alive=lambda pid: False, log_mtime=seams.log_mtime,
                           read_tail=lambda log: "")
    pic = spend.refresh(s, NOW, seams=fake)
    assert pic["rollup"]["remaining"] == \
        ["cloud-claude: remaining $240.00 of $250.00 (accrued est. $10.00)"]
    assert {a["agent"] for a in pic["rollup"]["agents"]} == {"run", "robert-claude", "old"}
    monkeypatch.setattr(spend, "current", lambda settings, now=None: pic)
    assert "remaining budgets:\ncloud-claude: remaining $240.00" in spend.text(s, NOW)


def test_a_broken_rollup_never_costs_the_picture(tmp_path, monkeypatch):
    s, seams, *_ = fixture(tmp_path)
    s.budget["claude_roots"] = [str(tmp_path / "none")]
    monkeypatch.setattr(spend, "rollup_picture", lambda *a, **k: 1 / 0)
    fake = SimpleNamespace(pid_alive=lambda pid: False, log_mtime=seams.log_mtime,
                           read_tail=lambda log: "")
    pic = spend.refresh(s, NOW, seams=fake)
    assert pic["agents"] and "division by zero" in pic["rollup"]["error"]


def test_resolve_work_accepts_a_slug_a_repo_file_or_a_bare_file(tmp_path):
    s, _, parent_slug, _ = fixture(tmp_path)
    assert spend._resolve_work(s, parent_slug) == parent_slug
    assert spend._resolve_work(s, "AgentFlow:Parent_Directive.md") == parent_slug
    assert spend._resolve_work(s, "Parent_Directive.md") == parent_slug


def test_anomalies_reach_the_overseer_brief_once_per_condition(tmp_path):
    s, seams, parent_slug, child_slug = fixture(tmp_path, budget={"retry_floor": 0})
    s.brief_file = s.state_dir / "brief.md"
    # Parent_Directive is In progress with one devin run; add a retry -> 1 retry > floor 0.
    with (s.dispatch_logs / "runs.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"repo": "AgentFlow", "file": "Parent_Directive.md",
                             "agent": "devin", "started": "2026-09-24T10:00:00",
                             "log": "L"}) + "\n")
    rows, idx = spend._inputs(s, NOW, "7d", seams=seams)
    assert idx.status[parent_slug] == "In progress"
    signals = spend.anomaly_rows(s, rows, idx.status, NOW)
    assert any(t.startswith(f"retries: {parent_slug}") for t in signals)
    text = s.brief_file.read_text(encoding="utf-8")
    assert "budget-anomaly: retries:" in text and text.count("\n") == 1
    spend.anomaly_rows(s, rows, idx.status, NOW)                      # still true: silent
    assert s.brief_file.read_text(encoding="utf-8") == text
    spend.anomaly_rows(s, [], idx.status, NOW)                        # cleared
    spend.anomaly_rows(s, rows, idx.status, NOW)                      # recurs: news again
    assert s.brief_file.read_text(encoding="utf-8").count("retries:") == 2


def test_no_anomaly_writes_nothing(tmp_path):
    s, seams, *_ = fixture(tmp_path)
    s.brief_file = s.state_dir / "brief.md"
    rows, idx = spend._inputs(s, NOW, "7d", seams=seams)
    assert spend.anomaly_rows(s, rows, idx.status, NOW) == []
    assert not s.brief_file.exists()
