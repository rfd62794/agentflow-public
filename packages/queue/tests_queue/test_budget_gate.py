"""The spawn-time budget gate (Agent_Totals_Gates_Directive T7/T10): approve, dispatch and
create_directive hold over-cap work - the record is written, nothing is killed."""

import json

import pytest

from directive_queue_mcp import budget_gate, service, store
from directive_queue_mcp import queue_block as qb
from tests_queue.test_service import add_directive, ws  # noqa: F401  (fixture)

SLUG = "demorepo-phase-1-directive"


def install(tmp_path, monkeypatch, toml_extra="", usd_rows=5.0, work=SLUG):
    """An AGENTFLOW_CONFIG with a state_dir holding priced usage rows charged to `work`."""
    sd = tmp_path / "state"
    (sd / "models").mkdir(parents=True)
    (sd / "models" / "models_catalog.json").write_text(json.dumps({"families": [
        {"id": "f", "variants": [{"id": "m", "input_per_mtok": 1.0, "output_per_mtok": 1.0}]}]}),
        encoding="utf-8")
    (sd / "budget.json").write_text(json.dumps({"v": 3, "usages": [
        {"ts": "2026-09-24T10:00:00+00:00", "msg_id": "x", "model": "m", "units": 1,
         "session_id": "run", "source": "claude", "work_id": work,
         "input_tokens": int(usd_rows * 1_000_000)}]}), encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nname = "t"\nstate_dir = "{sd.as_posix()}"\n' + toml_extra,
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))


def test_approve_over_the_work_cap_holds_and_launches_nothing(ws, tmp_path, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")
    install(tmp_path, monkeypatch, "[budget]\nwork_cap_usd = 5\n")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "Approved" and launched == []
    assert out["held"] == [f"[budget] work_cap_usd: {SLUG} at est. $5.00 over cap $5.00"]
    assert "approved; held for: [budget] work_cap_usd" in store.read_state(path).log[-1]


def test_approve_under_the_cap_dispatches(ws, tmp_path, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    install(tmp_path, monkeypatch, "[budget]\nwork_cap_usd = 50\n")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and len(launched) == 1


def test_absent_caps_are_uncapped_even_with_usage(ws, tmp_path, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    install(tmp_path, monkeypatch, usd_rows=1e4)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["status"] == "In progress" and "held" not in out


def test_an_approved_directive_redispatched_over_cap_stays_approved(ws, tmp_path, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude")
    install(tmp_path, monkeypatch, "[budget]\nwork_cap_usd = 1\n")
    info = service._find("DemoRepo", "Phase_1_Directive.md")
    out = service._dispatch(info, store.read_state(path))
    assert out["error"].startswith("held for budget: [budget] work_cap_usd")
    assert store.read_state(path).status == "Approved" and launched == []


def test_the_actor_budget_holds_the_actor_it_charges(ws, tmp_path, monkeypatch):
    repo, launched = ws
    add_directive(repo, "Queued", "claude")
    install(tmp_path, monkeypatch,
            '[budget.actor."claude"]\nusd = 4\nsources = ["claude"]\n')
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["held"] == ["actor budget: claude has est. $-1.00 remaining"] and launched == []


def test_create_over_cap_writes_the_child_and_holds_it(ws, tmp_path, monkeypatch):
    repo, _ = ws
    parent = add_directive(repo, "In progress", "devin", name="Parent_Directive.md")
    before = parent.read_bytes()
    install(tmp_path, monkeypatch, "[queue]\nmax_child_est_usd = 2\n",
            work="demorepo-parent-directive")
    out = service.create("DemoRepo", "piece", parent="Parent_Directive.md", status="Queued",
                         title="Piece", body="Work. <!-- est-usd: 3 -->", assigned_to="devin",
                         actor="devin")
    child = repo / "docs" / "directives" / out["file"]
    state = store.read_state(child)
    assert state.status == "Queued"                              # the record exists and waits
    assert out["held"] and "[queue] max_child_est_usd" in out["held"][0]
    assert "held for budget:" in state.log[-1]
    # The running parent is untouched apart from the ordinary spawn mirror line.
    after = store.read_state(parent)
    assert after.status == "In progress"
    assert after.log[-1].endswith(f"spawned {out['file']} by devin")
    assert len(after.log) == len(qb.parse(before.decode("utf-8")).log) + 1


def test_a_child_marker_cannot_loosen_its_parents_cap(ws, tmp_path, monkeypatch):
    repo, _ = ws
    add_directive(repo, "In progress", "devin", name="Parent_Directive.md")
    p = repo / "docs" / "directives" / "Parent_Directive.md"
    p.write_text(p.read_text(encoding="utf-8").replace(
        "# Phase 1\n", "# Phase 1\n\n<!-- est-usd-cap: 4 -->\n"), encoding="utf-8")
    install(tmp_path, monkeypatch, work="demorepo-parent-directive")
    out = service.create("DemoRepo", "piece", parent="Parent_Directive.md", status="Queued",
                         title="Piece", body="<!-- est-usd-cap: 1000 -->", assigned_to="devin",
                         actor="devin")
    assert out["held"] == ["est-usd-cap: demorepo-parent-directive at est. $5.00 over cap $4.00"]


def test_the_gate_fails_open_on_unreadable_inputs(ws, tmp_path, monkeypatch):
    repo, _ = ws
    add_directive(repo, "Queued", "claude")
    install(tmp_path, monkeypatch, "[budget]\nwork_cap_usd = 1\n")
    assert budget_gate.hold(repo, "Phase_1_Directive.md", "claude",
                            inputs=lambda root: 1 / 0) == []
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert budget_gate.hold(repo, "Phase_1_Directive.md", "claude") == []
