"""agentflow report cost: build()/render_text()/main() over real tmp files - costs.jsonl,
subagent-tags.jsonl and a directive's own queue block, exactly as the live install writes
and reads them (Per_Directive_Cost_Directive.md, 2026-09-26)."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import cost_report
from directive_queue_mcp import queue_block as qb

NOW = datetime(2026, 9, 26, 20, 0, 0)


def write_costs(log_dir: Path, records: list[dict]) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "costs.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def write_directive(workspace: Path, repo: str, filename: str, log: tuple[str, ...],
                    status: str = "Review", parent: str | None = None,
                    policy: str | None = None) -> Path:
    path = workspace / repo / "docs" / "directives" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Phase 1\n\n" + qb.render(
        qb.QueueState(status=status, assigned_to="devin", parent=parent, policy=policy,
                      log=log)) + "\n", encoding="utf-8")
    return path


def write_order(workspace: Path, repo: str, slug: str, status: str = "open") -> Path:
    """One docs/orders/<slug>.md in the shape order_file.parse_order reads -
    test_triage's own fixture block."""
    path = workspace / repo / "docs" / "orders" / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""# order {slug}

<!-- order:start -->
## Order

| Field | Value |
|---|---|
| Promise | {slug} |
| Acceptance | - |
| Delivery | - |
| Status | {status} |
| Level | - |
| Children | - |
| Opened at | 2026-09-01T09:00:00 |

**Decisions**
<!-- order:end -->
""", encoding="utf-8")
    return path


def _settings(tmp_path, ws: Path, log_dir: Path, **kw) -> SimpleNamespace:
    """The attributes build()'s new `settings` parameter reaches for:
    harness_picture's workspace/log_dir/state_dir, peers' collective specs, and
    the [harness] self-work keys (test_self_work's own fixture shape)."""
    base = dict(workspace=ws, state_dir=tmp_path / "state", log_dir=log_dir,
                harness={}, collective={})
    base.update(kw)
    return SimpleNamespace(**base)


DEMO_LOG = (
    "2026-09-26 09:00 · robert-claude · Queued → Approved",
    "2026-09-26 09:01 · dispatcher · Approved → In progress — dispatched devin",
    "2026-09-26 10:00 · agentflow-tick · In progress → Blocked — run pid gone",
    "2026-09-26 10:01 · agentflow-tick · Blocked → Queued — auto-retry: run pid gone",
    "2026-09-26 10:02 · agentflow-tick · Queued → Approved",
    "2026-09-26 10:03 · dispatcher · Approved → In progress — dispatched devin",
    "2026-09-26 12:00 · devin · In progress → Review — done",
)


@pytest.fixture
def ws(tmp_path):
    return tmp_path / "ws"


def test_build_groups_runs_by_directive_and_sums_wall_minutes(tmp_path, ws):
    write_directive(ws, "DemoRepo", "Phase_1_Directive.md", DEMO_LOG)
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "Phase_1_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T10:00:00",
         "wall_minutes": 59.0, "outcome": "died", "requeue_ordinal": 1},
        {"repo": "DemoRepo", "file": "Phase_1_Directive.md", "agent": "devin",
         "started": "2026-09-26T10:03:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 117.0, "outcome": "review", "requeue_ordinal": 2},
    ])
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               agent_leases_file=tmp_path / "state" / "agent-leases.json",
                               log_dir=log_dir)
    assert len(report.directives) == 1
    d = report.directives[0]
    assert (d.repo, d.file) == ("DemoRepo", "Phase_1_Directive.md")
    assert d.runs == 2
    assert d.requeues == 1
    assert d.outcome == "review"                       # the most recent run
    assert d.wall_minutes_by_agent == {"devin": 176.0}  # 59 + 117
    # DEMO_LOG's requeue cycle: the tick's Blocked, its auto-retry Queued, and its own
    # re-Approval all fall strictly between the first Approved and (there being no Done
    # yet) the end of the log - three agentflow-tick touches.
    assert d.supervision_touches == 3
    assert d.tagged_subagents == 0
    assert report.total_wall_minutes_by_agent == {"devin": 176.0}
    assert report.total_requeues == 1
    assert report.total_supervision_touches == 3
    assert report.outcomes == {"review": 1}


def test_repo_filter_excludes_other_repos(tmp_path, ws):
    write_directive(ws, "DemoRepo", "A_Directive.md", DEMO_LOG)
    write_directive(ws, "OtherRepo", "B_Directive.md", DEMO_LOG)
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "A_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 10.0, "outcome": "review", "requeue_ordinal": 1},
        {"repo": "OtherRepo", "file": "B_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 20.0, "outcome": "review", "requeue_ordinal": 1},
    ])
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir),
                               days=7, repo="DemoRepo",
                               agent_leases_file=tmp_path / "state" / "agent-leases.json",
                               log_dir=log_dir)
    assert [d.repo for d in report.directives] == ["DemoRepo"]


def test_days_window_excludes_older_endings(tmp_path, ws):
    write_directive(ws, "DemoRepo", "A_Directive.md", DEMO_LOG)
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "A_Directive.md", "agent": "devin",
         "started": "2026-09-01T09:00:00", "ended": "2026-09-01T10:00:00",
         "wall_minutes": 60.0, "outcome": "review", "requeue_ordinal": 1},   # 25 days old
    ])
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               agent_leases_file=tmp_path / "state" / "agent-leases.json",
                               log_dir=log_dir)
    assert report.directives == ()


def test_a_missing_directive_file_reports_unavailable_touches_not_zero(tmp_path, ws):
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "GoneRepo", "file": "Gone_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:00:00", "ended": "2026-09-26T09:30:00",
         "wall_minutes": 30.0, "outcome": "review", "requeue_ordinal": 1},
    ])
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               agent_leases_file=tmp_path / "state" / "agent-leases.json",
                               log_dir=log_dir)
    assert report.directives[0].supervision_touches is None
    assert "unavailable" in cost_report.render_text(report)


def test_tagged_subagents_count_from_the_leases_tags_ledger(tmp_path, ws):
    write_directive(ws, "DemoRepo", "Phase_1_Directive.md", DEMO_LOG)
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "Phase_1_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 10.0, "outcome": "review", "requeue_ordinal": 1},
    ])
    from agentflow_budget import lineage
    slug = lineage.directive_slug("DemoRepo", "Phase_1_Directive.md")
    leases_file = tmp_path / "state" / "agent-leases.json"
    leases_file.parent.mkdir(parents=True, exist_ok=True)
    (leases_file.parent / "subagent-tags.jsonl").write_text(
        json.dumps({"work_id": slug, "model": "sonnet", "started": "2026-09-26T11:00:00",
                    "ended": "2026-09-26T11:10:00"}) + "\n", encoding="utf-8")
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               agent_leases_file=leases_file, log_dir=log_dir)
    assert report.directives[0].tagged_subagents == 1
    assert report.total_tagged_subagents == 1


def test_render_text_smoke(tmp_path, ws):
    write_directive(ws, "DemoRepo", "A_Directive.md", DEMO_LOG)
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "A_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 10.0, "outcome": "review", "requeue_ordinal": 1},
    ])
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               agent_leases_file=tmp_path / "state" / "agent-leases.json",
                               log_dir=log_dir)
    text = cost_report.render_text(report)
    assert "DemoRepo/A_Directive.md" in text
    assert "devin 10 min" in text
    assert "Totals: 1 directives" in text


def test_no_runs_in_window_says_so(tmp_path, ws):
    log_dir = tmp_path / "logs"
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               agent_leases_file=tmp_path / "state" / "agent-leases.json",
                               log_dir=log_dir)
    assert report.directives == ()
    assert "no ended runs" in cost_report.render_text(report)


def test_main_prints_json_when_asked(tmp_path, ws, capsys, monkeypatch):
    write_directive(ws, "DemoRepo", "A_Directive.md", DEMO_LOG)
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "A_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 10.0, "outcome": "review", "requeue_ordinal": 1},
    ])
    import directive_queue_mcp.config as qconfig
    monkeypatch.setattr(qconfig, "DISPATCH_LOG_DIR", log_dir)     # main() has no log_dir arg
    settings = _settings(tmp_path, ws, log_dir,
                         agent_leases_file=tmp_path / "state" / "agent-leases.json")
    args = SimpleNamespace(days=365 * 100, repo=None, json=True)  # any real "now" still matches
    rc = cost_report.main(settings, args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["directives"][0]["repo"] == "DemoRepo"
    assert out["directives"][0]["order_linked"] is False
    assert "self_work_share" in out and "self_work_cap" in out


def test_order_linked_yes_for_a_live_order_parent(tmp_path, ws):
    write_directive(ws, "DemoRepo", "Child_Directive.md", DEMO_LOG, parent="green-board")
    write_order(ws, "DemoRepo", "green-board", status="working")
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "Child_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 10.0, "outcome": "review", "requeue_ordinal": 1},
    ])
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               log_dir=log_dir)
    assert report.directives[0].order_linked is True
    assert "order-linked: yes" in cost_report.render_text(report)


def test_order_linked_no_for_terminal_missing_or_absent_parents(tmp_path, ws):
    write_directive(ws, "DemoRepo", "Done_Child.md", DEMO_LOG, parent="done-order")
    write_directive(ws, "DemoRepo", "Ghost_Child.md", DEMO_LOG, parent="no-such-order")
    write_directive(ws, "DemoRepo", "Orphan.md", DEMO_LOG)          # no Parent row at all
    write_order(ws, "DemoRepo", "done-order", status="shipped")     # terminal
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": name, "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 10.0, "outcome": "review", "requeue_ordinal": 1}
        for name in ("Done_Child.md", "Ghost_Child.md", "Orphan.md")
    ])
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               log_dir=log_dir)
    by_file = {d.file: d for d in report.directives}
    assert by_file["Done_Child.md"].order_linked is False    # shipped is terminal
    assert by_file["Ghost_Child.md"].order_linked is False   # parent resolves to no order
    assert by_file["Orphan.md"].order_linked is False        # no parent to resolve
    assert "order-linked: no" in cost_report.render_text(report)


def test_self_work_share_is_the_totals_level_ratio(tmp_path, ws):
    """One machine-authored (Policy row) run out of 100 total minutes -> 30%."""
    write_directive(ws, "DemoRepo", "Self_Directive.md", DEMO_LOG, policy="backlog")
    write_directive(ws, "DemoRepo", "Human_Directive.md", DEMO_LOG)
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "Self_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 30.0, "outcome": "review", "requeue_ordinal": 1},
        {"repo": "DemoRepo", "file": "Human_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 70.0, "outcome": "review", "requeue_ordinal": 1},
    ])
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               log_dir=log_dir)
    assert report.self_work_share == 0.3
    assert report.self_work_cap == 0.2
    assert report.self_work_total_minutes == 100.0
    assert "self-work: 30.0% of 100 min (cap 20%)" in cost_report.render_text(report)


def test_self_work_cap_comes_from_harness_config(tmp_path, ws):
    log_dir = tmp_path / "logs"
    write_costs(log_dir, [
        {"repo": "DemoRepo", "file": "Any_Directive.md", "agent": "devin",
         "started": "2026-09-26T09:01:00", "ended": "2026-09-26T12:00:00",
         "wall_minutes": 40.0, "outcome": "review", "requeue_ordinal": 1},
    ])
    settings = _settings(tmp_path, ws, log_dir, harness={"self_work_share_max": 0.5})
    report = cost_report.build(ws, NOW, settings=settings, days=7, log_dir=log_dir)
    assert report.self_work_cap == 0.5
    assert "cap 50%" in cost_report.render_text(report)


def test_self_work_no_data_when_the_window_has_no_minutes(tmp_path, ws):
    log_dir = tmp_path / "logs"
    report = cost_report.build(ws, NOW, settings=_settings(tmp_path, ws, log_dir), days=7,
                               log_dir=log_dir)
    assert report.self_work_share is None
    assert "self-work: no data in this window" in cost_report.render_text(report)
