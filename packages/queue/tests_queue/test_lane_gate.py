"""The lane gate (LIM-3): real admission.hold and real service paths, tmp state."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_budget import lane_blocks
from agentflow_budget.lane_limit import LimitEvent
from directive_queue_mcp import admission, config, lane_deaths, lane_gate, service, store
from directive_queue_mcp import worktree
from tests_queue.test_service import add_directive, ws  # noqa: F401 - fixture

#: Taken before conftest's autouse stub replaces service.admission.
REAL_ADMISSION = admission
FREE, PAID = "swe-2-high", "claude-opus-5"


def settings(state_dir, dry_run=False, **extra):
    limits = SimpleNamespace(lane_block_dry_run=dry_run, lane_default_backoff_min=30,
                             lane_backoff_cap_min=360, max_concurrent_agents=0)
    for key, value in extra.items():
        setattr(limits, key, value)
    return SimpleNamespace(limits=limits, budget={}, state_dir=state_dir,
                           log_file=state_dir / "agentflow.log")


def block(state_dir, lane="devin:free", minutes=60, *, at=None, source="absolute"):
    at = at or datetime.now().astimezone()
    reset = None if source == "default" else at + timedelta(minutes=minutes)
    event = LimitEvent(lane.split(":")[0], "free_model_rate_limit", reset, source, "x")
    return lane_blocks.record(state_dir, lane, event, at, None,
                              run=f"{lane}-{at.isoformat()}")


def logged(state_dir) -> str:
    path = state_dir / "agentflow.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def seams(cfg, *, budget=None, ok=(True, "")):
    return SimpleNamespace(settings=lambda: cfg, resources_ok=lambda s: ok,
                           budget_hold=lambda agent, s, model="": budget,
                           now=datetime.now, directives=lambda: [], last_runs=lambda: {})


@pytest.fixture(autouse=True)
def _no_heavy_gate(monkeypatch):
    """The heavy gate measures this machine and takes a lease; not under test."""
    monkeypatch.setattr(REAL_ADMISSION, "_heavy_hold", lambda *a: None)


# --- the gate ----------------------------------------------------------------

def test_blocked_lane_is_held_with_a_reason(tmp_path):
    block(tmp_path)
    reason = lane_gate.hold("devin", settings(tmp_path), FREE)
    assert reason.startswith("devin:free blocked until ")
    assert reason.endswith("(reset parsed from the provider)")
    assert lane_gate.is_lane_hold(reason)
    assert admission.hold("devin-tower", seams=seams(settings(tmp_path)), model=FREE) == reason


def test_a_block_lifts_by_itself_at_blocked_until(tmp_path):
    at = datetime.now().astimezone().replace(microsecond=0)
    block(tmp_path, minutes=10, at=at)
    cfg = settings(tmp_path)
    until = at + timedelta(minutes=10)
    assert lane_gate.hold("devin", cfg, FREE, now=until - timedelta(seconds=1))
    assert lane_gate.hold("devin", cfg, FREE, now=until) is None
    assert lane_gate.hold("devin", cfg, FREE, now=until + timedelta(days=3)) is None
    # nothing cleared or rewrote the store to get there
    data = json.loads(lane_blocks.store_path(tmp_path).read_text(encoding="utf-8"))
    assert data["devin:free"]["blocked_until"] == until.isoformat()


def test_an_unparsed_reset_holds_thirty_minutes_not_a_day(tmp_path):
    at = datetime.now().astimezone().replace(microsecond=0)
    block(tmp_path, at=at, source="default")
    cfg = settings(tmp_path)
    reason = lane_gate.hold("devin", cfg, FREE, now=at + timedelta(minutes=29))
    assert "reset not parsed: default backoff" in reason
    assert lane_gate.hold("devin", cfg, FREE, now=at + timedelta(minutes=30)) is None


@pytest.mark.parametrize("content", [
    "{ half a file",
    "[1, 2]",
    '{"devin:free": "nonsense"}',
    '{"devin:free": {"blocked_until": "tomorrow"}}',
    '{"devin:free": {"blocked_until": 12}}',
    '{"devin:free": {"blocked_until": "9999-12-31T23:59:59+00:00"}}',
    '{"devin:free": {"blocked_until": "9999-12-31T23:59:59"}}',
])
def test_a_corrupt_store_admits_and_logs(tmp_path, content):
    path = lane_blocks.store_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert lane_gate.hold("devin", settings(tmp_path), FREE) is None
    assert "block store corrupt" in logged(tmp_path)
    assert path.read_text(encoding="utf-8") == content          # reading never rewrites


def test_an_unreadable_store_admits_and_logs(tmp_path):
    lane_blocks.store_path(tmp_path).mkdir(parents=True)
    assert lane_gate.hold("devin", settings(tmp_path), FREE) is None
    assert "block store unreadable" in logged(tmp_path)


def test_a_failing_gate_admits(tmp_path, monkeypatch, caplog):
    block(tmp_path)
    monkeypatch.setattr(lane_blocks, "active", lambda *a: 1 / 0)
    assert lane_gate.hold("devin", settings(tmp_path), FREE) is None
    assert "gate failed; admitting" in caplog.text


@pytest.mark.parametrize("blocked, held", [
    ("devin:free", [("devin", FREE), ("devin-any", "SWE-2-Max")]),
    ("devin:paid", [("devin", PAID), ("devin-tower", "")]),
    ("claude", [("claude", "sonnet"), ("claude-tower", ""), ("claude-review-any", "opus")]),
])
def test_a_lane_is_held_only_for_its_own_provider_and_tier(tmp_path, blocked, held):
    block(tmp_path, blocked)
    cfg = settings(tmp_path)
    everyone = [("devin", FREE), ("devin-any", "SWE-2-Max"), ("devin", PAID),
                ("devin-tower", ""), ("claude", "sonnet"), ("claude-tower", ""),
                ("claude-review-any", "opus"), ("aider", ""), ("free-any", ""),
                ("antigravity", ""), ("tobor", ""), ("robert", "")]
    assert [pair for pair in everyone if lane_gate.hold(pair[0], cfg, pair[1])] == \
        [pair for pair in everyone if pair in held]


def test_dry_run_logs_would_block_and_admits(tmp_path):
    block(tmp_path)
    assert lane_gate.hold("devin", settings(tmp_path, dry_run=True), FREE) is None
    assert "lane-limit: would block devin:free until " in logged(tmp_path)
    bare = SimpleNamespace(state_dir=tmp_path, log_file=tmp_path / "agentflow.log")
    assert lane_gate.hold("devin", bare, FREE) is None           # no [limits]: dry run


def test_no_settings_or_state_dir_gates_nothing():
    assert lane_gate.hold("devin", None, FREE) is None
    assert lane_gate.hold("devin", SimpleNamespace(), FREE) is None


def test_force_bypasses_lane_gate_only(tmp_path):
    block(tmp_path)
    cfg = settings(tmp_path)
    assert admission.hold("devin", seams=seams(cfg), model=FREE)
    assert admission.hold("devin", seams=seams(cfg), model=FREE, lane_force="probe it") is None
    assert "forced: probe it" in logged(tmp_path)
    assert lane_gate.hold("devin", cfg, FREE, force="   ")       # a blank reason is no override
    # every other hold in admission.hold still holds a forced dispatch
    assert admission.hold("devin", seams=seams(cfg, ok=(False, "no RAM")), model=FREE,
                          lane_force="x") == "no RAM"
    assert admission.hold("devin", seams=seams(cfg, budget="devin budget paused: cap"),
                          model=FREE, lane_force="x") == "devin budget paused: cap"
    full = settings(tmp_path, max_concurrent_agents=1)
    busy = seams(full)
    busy.directives = lambda: 1 / 0
    assert admission.hold("devin", seams=busy, model=FREE, lane_force="x") == \
        "cannot verify how many agents are running"


# --- the dispatch path -------------------------------------------------------

@pytest.fixture
def live(ws, tmp_path, monkeypatch):                              # noqa: F811
    """The real admission module in service._dispatch, a live (not dry run)
    install and a blocked devin:free lane."""
    repo, launched = ws
    state = tmp_path / "state"
    cfg = settings(state)
    monkeypatch.setattr(service, "admission", SimpleNamespace(
        hold=lambda agent, repo=None, **kw: REAL_ADMISSION.hold(
            agent, seams(cfg), repo, **kw),
        _load_settings=lambda: None))
    monkeypatch.setattr(config, "default_model", lambda *a, **k: FREE)
    provisioned = []
    real_create = worktree.create_worktree
    monkeypatch.setattr(worktree, "create_worktree",
                        lambda *a, **k: provisioned.append(a) or real_create(*a, **k))
    block(state)
    return SimpleNamespace(repo=repo, launched=launched, state=state, cfg=cfg,
                           provisioned=provisioned)


def test_blocked_lane_held_before_provisioning(live, tmp_path):
    path = add_directive(live.repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["held"][0].startswith("devin:free blocked until ")
    assert store.read_state(path).status == "Approved"
    assert live.launched == [] and live.provisioned == []
    assert not (tmp_path / "wt" / "DemoRepo--demorepo-phase-1-directive").exists()
    assert not store.branch_exists(live.repo, "directive/demorepo-phase-1-directive")


def test_hand_dispatch_honours_block_unless_forced(live):
    path = add_directive(live.repo, "Approved", "devin")
    held = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert held["held"][0].startswith("devin:free blocked until ")
    assert live.launched == [] and store.read_state(path).status == "Approved"

    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude",
                             force="the provider already\nreset")
    assert "error" not in out, out
    assert len(live.launched) == 1
    state = store.read_state(path)
    assert state.status == "In progress"
    assert any("lane-limit override: the provider already reset" in line for line in state.log)


def test_an_approve_wip_force_does_not_bypass_the_lane(live):
    path = add_directive(live.repo, "Queued", "devin")
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude",
                          force="over the review cap")
    assert out["held"][0].startswith("devin:free blocked until ")
    assert live.launched == [] and store.read_state(path).status == "Approved"


def test_a_lane_hold_is_never_handed_to_a_peer(live, monkeypatch):
    path = add_directive(live.repo, "Approved", "devin")
    asked = []
    monkeypatch.setattr(service, "_balance_context",
                        lambda info, agent: asked.append(agent))
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["held"] and asked == []
    assert store.read_state(path).status == "Approved"


def test_the_row_dispatches_once_the_block_expires(live):
    path = add_directive(live.repo, "Approved", "devin")
    lane_blocks.store_path(live.state).unlink()
    block(live.state, minutes=1, at=datetime.now().astimezone() - timedelta(minutes=5))
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert "error" not in out, out
    assert len(live.launched) == 1 and store.read_state(path).status == "In progress"


def test_death_then_gate_end_to_end(live, monkeypatch):
    """A recorded real-shaped death holds the next dispatch of the same lane."""
    logs = Path(config.DISPATCH_LOG_DIR)
    logs.mkdir(parents=True, exist_ok=True)
    lane_blocks.store_path(live.state).unlink()
    dead = logs / "dead.log"
    dead.write_text(
        "Error: Agent error: Reached free model rate limit. Your limit will reset in 1 hour "
        "27 minutes.: {\n  \"cognition.ai/errorKind\": \"unavailable\"\n}\n", encoding="utf-8")
    lane_deaths.observe(dead, agent="devin", model=FREE, settings=live.cfg)
    path = add_directive(live.repo, "Approved", "devin")
    out = service.redispatch("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")
    assert out["held"][0].startswith("devin:free blocked until ")
    assert store.read_state(path).status == "Approved"


@pytest.mark.parametrize("held, saturated", [
    (lane_gate.LaneHold("devin:free blocked until 10:01"), False),
    ("1 agent(s) already running", True),
])
def test_a_lane_hold_is_not_saturation_for_the_cloud_route(monkeypatch, held, saturated):
    """Routing a lane-blocked row to the cloud would switch spend."""
    from agentflow_loop.cloud_agents import dispatch_launch
    cfg = SimpleNamespace(enabled=True)
    seen = {}
    monkeypatch.setattr(dispatch_launch, "_load_settings", lambda: None)
    monkeypatch.setattr(dispatch_launch.cloud_settings, "load", lambda s: cfg)
    monkeypatch.setattr(dispatch_launch, "admit", lambda s, c: (c, []))
    monkeypatch.setattr(dispatch_launch.select, "choose_where",
                        lambda role, repo, signals, c, protected:
                        seen.update(signals) or SimpleNamespace(where="local", reason="r"))
    route = dispatch_launch.route(SimpleNamespace(repo="DemoRepo"),
                                  SimpleNamespace(execute_on=None), role="builder",
                                  local_hold=lambda: held)
    assert seen["local_saturated"] is saturated
    assert route.local_hold == held and route.result is None
