"""caps_inventory: provenance, budget edges, power overlays and policy rows.

The inventory is pure report assembly, but its inputs are messy by design: an
unreadable agentflow.toml, sections with the wrong shape, state files that may
not exist, and a backlog policy that fails closed. These tests use tmp_path
state/config files and never touch the install's live state.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from agentflow_loop import caps_inventory


def _limits(**over):
    base = dict(
        max_concurrent_agents=3, min_free_ram_gb=4.0, max_cpu_pct=90.0,
        agent_ram_gb=1.5, agent_cpu_pct=25.0, solo_hours=None,
        skip_on_battery=False, budget_reserve_minutes=60,
        max_wakes_per_day=40, max_wake_minutes_per_day=600,
        wake_reserve_minutes=60, wake_burst_minutes=90, wake_cost_minutes=15)
    base.update(over)
    return SimpleNamespace(**base)


def _settings(tmp_path, **over):
    state_dir = tmp_path / "state"
    base = dict(
        workspace=tmp_path / "ws", state_dir=state_dir,
        state_file=state_dir / "state.json", source=None, name="test-install",
        limits=_limits(),
        pulse=SimpleNamespace(overseer_max_beats_per_day=40,
                              overseer_max_beats_per_hour=6,
                              attention_gap_minutes=60),
        audit=SimpleNamespace(repos_per_day=2),
        backlog_policy_file=None, board_file=None,
        wip={}, budget={}, queue={}, delegate={}, allowance={},
        harness={}, eval={}, review={}, dispatch={},
        specialists={}, propel={}, power={})
    base.update(over)
    return SimpleNamespace(**base)


def _rows(settings):
    return {cap.name: cap for cap in caps_inventory.inventory(settings)}


def _write_power(settings, mode: str) -> None:
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    (settings.state_dir / "power.json").write_text(
        json.dumps({"mode": mode}), encoding="utf-8")


def test_inventory_marks_values_that_came_from_agentflow_toml(tmp_path):
    """`toml` provenance is about presence in the file, not merely a value on
    the settings object; an unset key remains a default even when the dataclass
    carries a value."""
    source = tmp_path / "agentflow.toml"
    source.write_text(
        "[limits]\n"
        "max_concurrent_agents = 5\n"
        "agent_cpu_pct = 30\n"
        "max_cpu_pct = 85\n"
        "min_free_ram_gb = 6.0\n\n"
        "[pulse]\n"
        "overseer_max_beats_per_day = 12\n\n"
        "[audit]\n"
        "repos_per_day = 3\n",
        encoding="utf-8")
    settings = _settings(
        tmp_path, source=source,
        limits=_limits(max_concurrent_agents=5, agent_cpu_pct=30,
                       max_cpu_pct=85, min_free_ram_gb=6.0),
        pulse=SimpleNamespace(overseer_max_beats_per_day=12,
                              overseer_max_beats_per_hour=6,
                              attention_gap_minutes=60),
        audit=SimpleNamespace(repos_per_day=3))

    rows = _rows(settings)
    assert rows["max_concurrent_agents"].value == 5
    assert rows["max_concurrent_agents"].source == "toml"
    assert rows["cpu_slot_price"].value == "30%/agent under 85%"
    assert rows["cpu_slot_price"].source == "toml"
    assert rows["min_free_ram_gb"].source == "toml"
    assert rows["overseer_beats"].value == "12/day 6/hour"
    assert rows["overseer_beats"].source == "toml"
    assert rows["audit_repos_per_day"].value == 3
    assert rows["audit_repos_per_day"].source == "toml"
    assert rows["skip_on_battery"].source == "default"


def test_missing_or_malformed_sections_fall_back_to_empty_defaults(tmp_path):
    """An unreadable toml and non-dict passthrough sections are empty input,
    not errors: the inventory still reports the documented defaults."""
    settings = _settings(
        tmp_path, source=tmp_path / "missing.toml", wip="not-a-dict",
        budget=[], queue=None, allowance="bad")

    rows = _rows(settings)
    assert rows["review_pile"].value == "smart 1-6"
    assert rows["review_pile"].source == "learned/adjuster"
    assert rows["devin_max_runs_per_day"].value == 50
    assert rows["devin_max_runs_per_day"].source == "default"
    assert rows["sonnet_max"].value == 3
    assert rows["file_overlap"].value == "hot (max 12h)"


def test_disabled_budget_turns_devin_ceilings_off_and_falsy_caps_are_uncapped(tmp_path):
    settings = _settings(
        tmp_path,
        budget={"enabled": False, "max_runs_per_day": 20,
                "devin_quota_reserve": 0.5, "work_cap_usd": 0})

    rows = _rows(settings)
    assert rows["devin_max_runs_per_day"].value == "off ([budget] enabled=false)"
    assert rows["devin_max_minutes_per_day"].value == "off ([budget] enabled=false)"
    assert rows["devin_quota_reserve"].value == "off"
    assert rows["work_cap_usd"].value == "uncapped"

    enabled = _rows(_settings(tmp_path, budget={"enabled": True}))
    assert enabled["devin_max_runs_per_day"].value == 50
    assert enabled["devin_max_runs_per_week"].value == "uncapped"


def test_actor_caps_format_configured_budgets_and_skip_incomplete_rows():
    assert caps_inventory._actor_caps({}) == "uncapped"
    budget = {
        "devin_budget_usd": 1234.5,
        "actor": {
            "claude": {"usd": 3},
            "missing-usd": {},
            "not-a-table": "ignored",
        },
    }
    assert caps_inventory._actor_caps(budget) == (
        "devin $1,234.50, claude $3.00")


def test_power_overlay_values_and_provenance_win_over_toml(tmp_path):
    """A live non-normal mode is the source of the caps it tightens; overlay
    provenance wins over both the config key and the learned/default fallback."""
    settings = _settings(
        tmp_path, budget={"max_runs_per_day": 50, "claude_reserve": 0.7})
    _write_power(settings, "overseer")

    rows = _rows(settings)
    assert rows["devin_max_runs_per_day"].value == 0
    assert rows["devin_max_runs_per_day"].source == "power-overlay"
    for name in ("max_concurrent_agents", "min_free_ram_gb",
                 "sustained_cpu_ceiling", "cpu_slot_price"):
        assert rows[name].source == "power-overlay", name

    _write_power(settings, "low")
    rows = _rows(settings)
    assert rows["claude_reserve"].value == 0.0
    assert rows["claude_reserve"].source == "power-overlay"


def test_custom_power_profiles_become_toml_mode_rows(tmp_path):
    """A [power.profiles] entry is config, so its mode row is toml-sourced and
    its overlay text shows each ceiling; an empty levels list formats as none."""
    settings = _settings(
        tmp_path,
        power={"profiles": {
            "writing": {"levels": ["liveness"], "max_runs_per_day": 2,
                        "claude_reserve": 0.1, "gaming_min_free_ram_gb": 5.0},
            "liveness-only": {"levels": []},
        }})

    rows = _rows(settings)
    writing = rows["power:writing"]
    assert writing.kind == "mode" and writing.source == "toml"
    assert writing.value == (
        "levels=liveness runs/day=2 claude_reserve=0.1 free_ram>=5GB")
    assert rows["power:liveness-only"].value == "levels=none"


def test_policy_budget_rows_come_from_the_policy_file_or_safe_defaults(tmp_path):
    path = tmp_path / "backlog_policy.yaml"
    path.write_text(
        "budget:\n"
        "  max_auto_dispatch_per_day: 7\n"
        "  min_minutes_between_dispatch: 11\n"
        "  max_open_auto_runs: 3\n",
        encoding="utf-8")

    rows = _rows(_settings(tmp_path, backlog_policy_file=path))
    assert rows["max_auto_dispatch_per_day"].value == 7
    assert rows["min_minutes_between_dispatch"].value == 11
    assert rows["max_open_auto_runs"].value == 3
    assert rows["max_auto_dispatch_per_day"].source == "toml"

    missing = _rows(_settings(
        tmp_path, backlog_policy_file=tmp_path / "missing-policy.yaml"))
    assert missing["max_auto_dispatch_per_day"].value == 12
    assert missing["min_minutes_between_dispatch"].value == 20
    assert missing["max_open_auto_runs"].value == 2
    assert missing["max_auto_dispatch_per_day"].source == "default"


def test_focus_cap_reports_a_live_board_focus(monkeypatch, tmp_path):
    from agentflow_loop import focus_state

    monkeypatch.setattr(focus_state, "load_board",
                        lambda settings: SimpleNamespace(focus="Tower"))
    rows = _rows(_settings(tmp_path))
    assert rows["focus"].value == "Tower (hard/hyper gates dispatch)"
    assert rows["focus"].kind == "gate"

    monkeypatch.setattr(focus_state, "load_board", lambda settings: None)
    rows = _rows(_settings(tmp_path))
    assert rows["focus"].value == "none set"
