"""The dead-run -> lane-block edge (LIM-2): both death paths' shared record."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_budget import lane_blocks
from directive_queue_mcp import config, lane_deaths, runner, service, store
from tests_queue.test_service import FakeProc, add_directive, ws  # noqa: F401 - fixture

LIMIT = ("Error: Agent error: Reached free model rate limit. Upgrade to Max for higher "
         "limits, or switch to a different model. Your limit will reset in 3 hours 12 "
         "minutes.: {\n  \"cognition.ai/errorKind\": \"unavailable\",\n"
         "  \"cognition.ai/retryable\": true\n}\n")
CLAUDE_LIMIT = "You've hit your session limit · resets 6pm (America/New_York)\n"


def settings(state_dir, dry_run=True):
    return SimpleNamespace(
        limits=SimpleNamespace(lane_block_dry_run=dry_run, lane_default_backoff_min=30,
                               lane_backoff_cap_min=360),
        budget={}, state_dir=state_dir, log_file=state_dir / "agentflow.log")


@pytest.fixture
def logs(tmp_path, monkeypatch):
    folder = tmp_path / "state" / "dispatch_logs"
    folder.mkdir(parents=True)
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", folder)
    return folder


def run_row(logs, name, text, *, agent="devin", started=None, **extra) -> Path:
    log = logs / name
    log.write_text(text, encoding="utf-8")
    record = {"repo": "DemoRepo", "file": "Phase_1_Directive.md", "agent": agent, "pid": 1,
              "started": (started or datetime.now() - timedelta(minutes=3)).isoformat(
                  timespec="seconds"),
              "log": str(log), "model": "swe-2-high", **extra}
    record = {key: value for key, value in record.items() if value is not None}
    with open(logs / "runs.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    return log


def stored(state_dir) -> dict:
    return json.loads(lane_blocks.store_path(state_dir).read_text(encoding="utf-8"))


def test_observe_records_time_to_limit_and_logs_would_block(logs, tmp_path):
    state = tmp_path / "state"
    started = datetime.now().replace(microsecond=0) - timedelta(minutes=5)
    log = run_row(logs, "a.log", LIMIT, started=started)
    Path(f"{log}.exit.json").write_text(json.dumps(
        {"exited_at": (started + timedelta(seconds=182)).isoformat()}), encoding="utf-8")

    out = lane_deaths.observe(log, settings=settings(state))
    assert out["lane"] == "devin:free" and out["recorded"] and out["new"]
    again = lane_deaths.observe(log, settings=settings(state))
    assert again["new"] is False

    history = stored(state)["devin:free"]["history"]
    assert [(h["run"], h["time_to_limit_s"], h["runs_today_on_lane"]) for h in history] == \
        [("a.log", 182.0, 1)]
    lines = (state / "agentflow.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "lane-limit: would block devin:free until " in lines[0]
    assert "dry run" in lines[0]


def test_a_paid_model_death_names_the_paid_lane_only(logs, tmp_path):
    log = run_row(logs, "a.log", LIMIT, model="claude-opus-5")
    lane_deaths.observe(log, settings=settings(tmp_path / "state"))
    assert list(stored(tmp_path / "state")) == ["devin:paid"]


def test_a_nudge_record_borrows_the_rows_model(logs, tmp_path):
    run_row(logs, "first.log", "ok\n")
    log = run_row(logs, "nudge.log", LIMIT, model=None, session="s")
    assert lane_deaths.observe(log, settings=settings(tmp_path / "state"))["lane"] == "devin:free"


def test_an_unknown_run_or_model_names_no_lane(logs, tmp_path):
    orphan = logs / "orphan.log"
    orphan.write_text(LIMIT, encoding="utf-8")
    assert lane_deaths.observe(orphan, settings=settings(tmp_path / "state")) is None
    modelless = run_row(logs, "m.log", LIMIT, model=None, file="Other_Directive.md")
    assert lane_deaths.observe(modelless, settings=settings(tmp_path / "state")) is None
    assert not (tmp_path / "state" / "limits").exists()


@pytest.mark.parametrize("agent, text", [
    ("devin", CLAUDE_LIMIT), ("claude", LIMIT), ("aider", LIMIT), ("free-any", CLAUDE_LIMIT),
])
def test_only_the_dying_runs_own_provider_is_recorded(logs, tmp_path, agent, text):
    log = run_row(logs, "a.log", text, agent=agent)
    assert lane_deaths.observe(log, settings=settings(tmp_path / "state")) is None
    assert not (tmp_path / "state" / "limits").exists()


def test_a_claude_death_records_the_claude_lane_synthetic(logs, tmp_path):
    log = run_row(logs, "c.log", CLAUDE_LIMIT, agent="claude-tower", model="sonnet")
    assert lane_deaths.observe(log, settings=settings(tmp_path / "state"))["lane"] == "claude"


def test_facts_gate_the_requeue_on_dry_run(logs, tmp_path, monkeypatch):
    state = tmp_path / "state"
    log = run_row(logs, "a.log", LIMIT)
    monkeypatch.setattr(lane_deaths, "load_settings", lambda: settings(state))
    assert lane_deaths.facts(log) == {}
    assert "devin:free" in stored(state)                       # still recorded
    monkeypatch.setattr(lane_deaths, "load_settings", lambda: settings(state, dry_run=False))
    assert lane_deaths.facts(log) == {"lane_limit_requeue": True}


def test_no_requeue_when_the_store_cannot_be_written(logs, tmp_path, monkeypatch):
    state = tmp_path / "state"
    log = run_row(logs, "a.log", LIMIT)
    monkeypatch.setattr(lane_deaths, "load_settings", lambda: settings(state, dry_run=False))
    lane_blocks.store_path(state).mkdir(parents=True)
    assert lane_deaths.facts(log) == {}


def test_observe_never_raises(logs, tmp_path, monkeypatch):
    assert lane_deaths.observe(None) is None
    assert lane_deaths.observe(logs / "missing.log") is None
    monkeypatch.setattr(lane_blocks, "record", lambda *a, **k: 1 / 0)
    log = run_row(logs, "a.log", LIMIT)
    assert lane_deaths.observe(log, settings=settings(tmp_path / "state")) is None


@pytest.mark.parametrize("value, dry", [
    (True, True), (False, False), ("false", True), (0, True), (None, True),
])
def test_only_a_literal_false_leaves_dry_run(value, dry):
    cfg = SimpleNamespace(limits=SimpleNamespace(lane_block_dry_run=value))
    assert lane_deaths.limit_config(cfg)[0] is dry
    assert lane_deaths.limit_config(None) == (True, 30, 360)


def test_spawn_death_on_a_limit_records_the_lane(ws, monkeypatch):  # noqa: F811
    repo, launched = ws
    path = add_directive(repo, "Queued", "claude")

    def dead_launch(cmd, cwd, log, **kw):
        launched.append((cmd, cwd))
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        Path(log).write_text(CLAUDE_LIMIT, encoding="utf-8")
        return FakeProc(4321, exit_code=1)

    monkeypatch.setattr(runner, "launch", dead_launch)
    monkeypatch.setattr(lane_deaths, "load_settings", lambda: None)
    out = service.approve("DemoRepo", "Phase_1_Directive.md", actor="robert-claude")

    assert out["status"] == "Blocked" and store.read_state(path).status == "Blocked"
    data = stored(Path(config.DISPATCH_LOG_DIR).parent)
    assert list(data) == ["claude"] and len(data["claude"]["history"]) == 1
    # the classifier path seeing the same death later adds nothing
    lane_deaths.facts(out["log_path"], "DemoRepo", "Phase_1_Directive.md")
    assert len(stored(Path(config.DISPATCH_LOG_DIR).parent)["claude"]["history"]) == 1
