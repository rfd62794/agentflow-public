"""power.py: the mode store, read-time expiry and the overlay (Power_Modes_Directive)."""

import json
import os
import subprocess
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import power
from agentflow_loop.config import PULSE_LEVELS

NOW = datetime(2026, 9, 23, 14, 30).astimezone()   # aware, matching the real callers


def s(tmp_path, **kw):
    return SimpleNamespace(state_dir=tmp_path, **kw)


def test_a_missing_state_file_is_normal(tmp_path):
    st = s(tmp_path)
    assert power.current(st, NOW) == "normal"
    assert power.read(st, NOW) is None
    assert power.overlay(st, NOW) == power.Overlay()


def test_an_unreadable_state_file_is_normal(tmp_path):
    (tmp_path / "power.json").write_text("not json {", encoding="utf-8")
    assert power.current(s(tmp_path), NOW) == "normal"
    (tmp_path / "power.json").write_text('{"mode": "bogus"}', encoding="utf-8")
    assert power.current(s(tmp_path), NOW) == "normal"   # an unknown mode is no mode


def test_an_expired_until_is_normal(tmp_path):
    st = s(tmp_path)
    power.set_mode(st, "low", for_=timedelta(minutes=90), now=NOW)
    assert power.current(st, NOW + timedelta(minutes=89)) == "low"
    assert power.current(st, NOW + timedelta(minutes=91)) == "normal"


def test_set_mode_writes_the_record_and_normal_deletes_the_file(tmp_path):
    st = s(tmp_path)
    power.set_mode(st, "low", for_=timedelta(minutes=90), set_by="cli",
                 reason="meeting", now=NOW)
    data = json.loads((tmp_path / "power.json").read_text(encoding="utf-8"))
    assert data["mode"] == "low" and data["set_by"] == "cli" and data["reason"] == "meeting"
    until = datetime.fromisoformat(data["until"]) - datetime.fromisoformat(data["since"])
    assert until == timedelta(minutes=90)
    assert power.set_mode(st, "normal", now=NOW) is None
    assert not (tmp_path / "power.json").exists()        # restored = a fresh install


def test_set_mode_without_for_writes_no_until(tmp_path):
    st = s(tmp_path)
    power.set_mode(st, "low", set_by="robert-claude", now=NOW)
    data = json.loads((tmp_path / "power.json").read_text(encoding="utf-8"))
    assert "until" not in data
    assert power.current(st, NOW + timedelta(days=30)) == "low"   # it never expires


def test_default_for_minutes_expires_a_mode_set_without_for(tmp_path):
    st = s(tmp_path, power={"default_for_minutes": 120})
    power.set_mode(st, "low", now=NOW)
    assert power.current(st, NOW + timedelta(minutes=119)) == "low"
    assert power.current(st, NOW + timedelta(minutes=121)) == "normal"


def test_an_unknown_mode_is_refused(tmp_path):
    with pytest.raises(ValueError):
        power.set_mode(s(tmp_path), "sleepy", now=NOW)
    assert not (tmp_path / "power.json").exists()


def test_low_tightens_levels_and_budget(tmp_path):
    st = s(tmp_path)
    power.set_mode(st, "low", now=NOW)
    ov = power.overlay(st, NOW)
    assert ov.levels == ("liveness",)
    assert ov.max_runs_per_day == 0 and ov.claude_reserve == 0.0
    assert ov.chat_allow is None                       # chat stays on under low


def test_paused_stops_levels_and_narrows_chat(tmp_path):
    st = s(tmp_path)
    power.set_mode(st, "paused", now=NOW)
    ov = power.overlay(st, NOW)
    assert ov.levels == () and ov.max_runs_per_day == 0 and ov.claude_reserve == 0.0
    assert ov.chat_allow == frozenset({"status", "power", "help"})


def test_full_allows_every_level_the_pulse_knows(tmp_path):
    st = s(tmp_path)
    power.set_mode(st, "full", now=NOW)
    ov = power.overlay(st, NOW)
    assert ov.levels == PULSE_LEVELS and ov.max_runs_per_day is None


def test_parse_duration_accepts_the_cli_shapes():
    assert power.parse_duration("90m") == timedelta(minutes=90)
    assert power.parse_duration("2h") == timedelta(hours=2)
    assert power.parse_duration("1h30m") == timedelta(hours=1, minutes=30)
    for bad in ("", "90", "soon", "1h30", "0m"):
        assert power.parse_duration(bad) is None


def test_status_line_names_the_mode_and_its_expiry(tmp_path):
    st = s(tmp_path)
    assert power.status_line(st, NOW).startswith("mode=normal")
    power.set_mode(st, "low", for_=timedelta(minutes=90), set_by="cli", now=NOW)
    out = power.status_line(st, NOW)
    assert out.startswith("mode=low") and "set_by=cli" in out and "until=" in out


# --- gaming: the mode, its tunable overlay and the tightened limits ---------------


def _limits(**kw):
    base = dict(max_concurrent_agents=3, min_free_ram_gb=4.0, max_cpu_pct=0,
                agent_cpu_pct=25, agent_ram_gb=3.0, solo_hours="",
                budget_reserve_minutes=60, cpu_sample_seconds=60,
                skip_on_battery=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _settings(tmp_path, mode=None, power_cfg=None, **limits):
    st = SimpleNamespace(state_dir=tmp_path, limits=_limits(**limits),
                         power=power_cfg or {})
    if mode:
        power.set_mode(st, mode, now=NOW)
    return st


def test_gaming_is_a_mode_and_its_overlay_skips_only_full(tmp_path):
    assert "gaming" in power.MODES
    st = s(tmp_path)
    power.set_mode(st, "gaming", now=NOW)
    ov = power.overlay(st, NOW)
    assert "full" not in ov.levels
    assert set(ov.levels) == set(PULSE_LEVELS) - {"full"}
    assert ov.gaming_max_concurrent_agents == 2
    assert ov.gaming_min_free_ram_gb == 4.0
    assert ov.gaming_max_cpu_pct == 60 and ov.gaming_agent_cpu_pct == 25
    # everything else stays None: devin runs in the cloud, chat stays fully routed
    assert ov.max_runs_per_day is None and ov.claude_reserve is None
    assert ov.chat_allow is None


def test_the_gaming_overlay_reads_per_install_power_overrides(tmp_path):
    st = _settings(tmp_path, mode="gaming",
                   power_cfg={"gaming_max_concurrent_agents": 3})
    ov = power.overlay(st, NOW)
    assert ov.gaming_max_concurrent_agents == 3          # the one override applied
    assert ov.gaming_min_free_ram_gb == 4.0 and ov.gaming_max_cpu_pct == 60


def test_the_gaming_overlay_keeps_defaults_for_missing_or_unparsable_keys(tmp_path):
    st = _settings(tmp_path, mode="gaming",
                   power_cfg={"gaming_max_concurrent_agents": "lots",
                              "gaming_max_cpu_pct": "soon"})
    ov = power.overlay(st, NOW)
    assert ov.gaming_max_concurrent_agents == 2 and ov.gaming_max_cpu_pct == 60


def test_gaming_limits_is_the_same_object_outside_gaming(tmp_path):
    st = _settings(tmp_path)                             # normal
    assert power.gaming_limits(st, NOW) is st.limits
    st = _settings(tmp_path, mode="low")                 # a non-gaming mode too
    assert power.gaming_limits(st, NOW) is st.limits


def test_gaming_limits_tightens_the_four_fields_and_passes_the_rest(tmp_path):
    st = _settings(tmp_path, mode="gaming")
    lim = power.gaming_limits(st, NOW)
    assert lim is not st.limits                          # a copy, not the configured object
    assert lim.max_concurrent_agents == 2                # min(3, 2)
    assert lim.min_free_ram_gb == 4.0                    # max(4.0, 4.0)
    assert lim.max_cpu_pct == 60                         # unset (0) -> the overlay ceiling on
    assert lim.agent_cpu_pct == 25                       # max(25, 25)
    assert lim.agent_ram_gb == 3.0 and lim.solo_hours == ""
    assert lim.budget_reserve_minutes == 60 and lim.cpu_sample_seconds == 60
    assert lim.skip_on_battery is False


def test_gaming_limits_never_opens_a_configured_zero_ceiling(tmp_path):
    st = _settings(tmp_path, mode="gaming", max_concurrent_agents=0)
    assert power.gaming_limits(st, NOW).max_concurrent_agents == 0


def test_gaming_limits_respects_a_stricter_configured_cpu_ceiling(tmp_path):
    st = _settings(tmp_path, mode="gaming", max_cpu_pct=40)
    assert power.gaming_limits(st, NOW).max_cpu_pct == 40


def test_gaming_limits_raises_a_laxer_ram_floor_and_agent_pct(tmp_path):
    st = _settings(tmp_path, mode="gaming", min_free_ram_gb=2.0, agent_cpu_pct=10)
    lim = power.gaming_limits(st, NOW)
    assert lim.min_free_ram_gb == 4.0 and lim.agent_cpu_pct == 25


def test_gaming_limits_falls_back_unchanged_when_the_mode_is_unreadable(tmp_path):
    """A settings without state_dir has no power.json to read: limits pass through."""
    st = SimpleNamespace(limits=_limits())
    assert power.gaming_limits(st, NOW) is st.limits


def test_priority_flags_is_zero_outside_gaming_and_below_normal_under_it(tmp_path):
    st = s(tmp_path)
    assert power.priority_flags(st, NOW) == 0
    power.set_mode(st, "gaming", now=NOW)
    expected = subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
    assert power.priority_flags(st, NOW) == expected


def test_priority_flags_never_raises_on_an_unreadable_settings():
    assert power.priority_flags(SimpleNamespace(), NOW) == 0


# --- max: the timed boost (Max_Power_Mode_Directive) ------------------------------
#
# max RAISES limits where every other mode tightens: the configured agent count
# stops being the ceiling and the RAM/CPU slot probes decide, bounded only by
# the hard floors (HARD_MAX_AGENTS / HARD_MIN_FREE_RAM_GB / HARD_MAX_CPU_PCT) and
# an optional [power] max_concurrent_agents pin.


def _max(tmp_path, power_cfg=None, **limits):
    """_settings() plus a real `power max --for 2h` record."""
    st = _settings(tmp_path, power_cfg=power_cfg, **limits)
    power.set_mode(st, "max", for_=timedelta(hours=2), set_by="cli", now=NOW)
    return st


def test_max_is_a_mode_and_its_overlay_never_touches_budgets(tmp_path):
    assert "max" in power.MODES
    st = _max(tmp_path)
    ov = power.overlay(st, NOW)
    assert ov.levels == PULSE_LEVELS                      # every level the pulse knows
    # test 8: budgets pass through untouched under max
    assert ov.max_runs_per_day is None and ov.claude_reserve is None
    assert ov.chat_allow is None


def test_under_max_budget_ceilings_stay_the_configured_values(tmp_path):
    """spend.cfg() only tightens on overlay values; max's are all None."""
    from agentflow_loop import spend
    st = _max(tmp_path)
    st.name = "t"
    st.budget = {"max_runs_per_day": 400, "claude_reserve": 0.7}
    st.state_file = tmp_path / "state.json"
    st.dispatch_logs = tmp_path / "dispatch_logs"
    cfg = spend.cfg(st)
    assert cfg["devin_ceilings"]["max_runs_per_day"] == 400
    assert cfg["claude_reserve"] == 0.7


def test_mode_limits_under_max_smart_adjusts_the_agent_ceiling(tmp_path):
    """The configured count stops being the ceiling: the slot probes decide,
    bounded by HARD_MAX_AGENTS or a [power] pin."""
    st = _max(tmp_path, max_concurrent_agents=4)
    assert power.mode_limits(st, NOW).max_concurrent_agents == power.HARD_MAX_AGENTS
    st = _max(tmp_path, power_cfg={"max_concurrent_agents": 5}, max_concurrent_agents=4)
    assert power.mode_limits(st, NOW).max_concurrent_agents == 5       # a human pin caps it
    st = _max(tmp_path, power_cfg={"max_concurrent_agents": 100}, max_concurrent_agents=4)
    assert power.mode_limits(st, NOW).max_concurrent_agents == 32      # clamped to the hard bound
    st = _max(tmp_path, power_cfg={"max_concurrent_agents": "lots"}, max_concurrent_agents=4)
    assert power.mode_limits(st, NOW).max_concurrent_agents == 32      # unparsable -> the bound


def test_mode_limits_under_max_never_opens_a_configured_zero(tmp_path):
    st = _max(tmp_path, max_concurrent_agents=0)
    assert power.mode_limits(st, NOW).max_concurrent_agents == 0       # "no local dispatch" stays


def test_mode_limits_under_max_raises_the_ram_floor_only_to_1_5(tmp_path):
    st = _max(tmp_path, min_free_ram_gb=4.0)
    assert power.mode_limits(st, NOW).min_free_ram_gb == 4.0           # configured stands
    st = _max(tmp_path, power_cfg={"max_min_free_ram_gb": 2.0}, min_free_ram_gb=4.0)
    assert power.mode_limits(st, NOW).min_free_ram_gb == 2.0           # may be lowered
    st = _max(tmp_path, power_cfg={"max_min_free_ram_gb": 0.5}, min_free_ram_gb=4.0)
    assert power.mode_limits(st, NOW).min_free_ram_gb == 1.5           # never below the hard floor
    st = _max(tmp_path, power_cfg={"max_min_free_ram_gb": "soon"}, min_free_ram_gb=4.0)
    assert power.mode_limits(st, NOW).min_free_ram_gb == 4.0           # unparsable -> configured


def test_mode_limits_under_max_always_carries_a_cpu_ceiling(tmp_path):
    st = _max(tmp_path, max_cpu_pct=0)
    assert power.mode_limits(st, NOW).max_cpu_pct == 90                # unset -> 90 under max
    st = _max(tmp_path, power_cfg={"max_max_cpu_pct": 100}, max_cpu_pct=0)
    assert power.mode_limits(st, NOW).max_cpu_pct == 95                # clamped to the hard cap
    st = _max(tmp_path, power_cfg={"max_max_cpu_pct": 70}, max_cpu_pct=0)
    assert power.mode_limits(st, NOW).max_cpu_pct == 70
    st = _max(tmp_path, power_cfg={"max_max_cpu_pct": 0}, max_cpu_pct=0)
    assert power.mode_limits(st, NOW).max_cpu_pct == 90                # never unset under max


def test_mode_limits_under_max_passes_the_other_fields_through(tmp_path):
    st = _max(tmp_path, agent_ram_gb=1.5, agent_cpu_pct=10, solo_hours="09:00-17:00",
              budget_reserve_minutes=30, cpu_sample_seconds=30, skip_on_battery=True)
    lim = power.mode_limits(st, NOW)
    assert lim is not st.limits
    assert lim.agent_ram_gb == 1.5 and lim.agent_cpu_pct == 10
    assert lim.solo_hours == "09:00-17:00" and lim.budget_reserve_minutes == 30
    assert lim.cpu_sample_seconds == 30 and lim.skip_on_battery is True


def test_gaming_limits_is_the_mode_limits_alias(tmp_path):
    st = _settings(tmp_path, mode="gaming")
    assert power.gaming_limits(st, NOW) == power.mode_limits(st, NOW)
    st = _max(tmp_path)
    assert power.gaming_limits(st, NOW).max_concurrent_agents == 32


def test_max_requires_for_and_never_falls_back_to_default_for_minutes(tmp_path):
    st = _settings(tmp_path, power_cfg={"default_for_minutes": 120})
    with pytest.raises(ValueError, match="--for"):
        power.set_mode(st, "max", now=NOW)
    assert not (tmp_path / "power.json").exists()                       # nothing written


def test_max_for_over_the_cap_refuses_naming_it(tmp_path):
    st = _settings(tmp_path)
    with pytest.raises(ValueError, match="8h"):                         # the default cap
        power.set_mode(st, "max", for_=timedelta(hours=9), now=NOW)
    st = _settings(tmp_path, power_cfg={"max_for_hours": 2})
    with pytest.raises(ValueError, match="2h"):
        power.set_mode(st, "max", for_=timedelta(hours=3), now=NOW)
    st = _settings(tmp_path, power_cfg={"max_for_hours": 30})
    with pytest.raises(ValueError, match="24h"):                        # the cap itself is capped
        power.set_mode(st, "max", for_=timedelta(hours=25), now=NOW)


def test_a_valid_max_expires_back_to_normal_via_read(tmp_path):
    st = _max(tmp_path)
    assert power.current(st, NOW) == "max"
    assert power.current(st, NOW + timedelta(hours=1)) == "max"
    assert power.current(st, NOW + timedelta(hours=3)) == "normal"
    assert power.read(st, NOW + timedelta(hours=3)) is None


def test_beat_minutes_is_3_under_max_and_5_otherwise(tmp_path):
    st = s(tmp_path)
    assert power.beat_minutes(st, NOW) == 5                             # normal
    power.set_mode(st, "low", now=NOW)
    assert power.beat_minutes(st, NOW) == 5                             # every non-max mode
    power.set_mode(st, "max", for_=timedelta(hours=2), now=NOW)
    assert power.beat_minutes(st, NOW) == 3
    power.set_mode(st, "normal", now=NOW)
    assert power.beat_minutes(st, NOW) == 5                             # leaving max says 5 again


def test_beat_minutes_reads_the_power_keys_and_holds_the_floor(tmp_path):
    st = _max(tmp_path, power_cfg={"max_beat_minutes": 10, "beat_minutes": 7})
    assert power.beat_minutes(st, NOW) == 10                            # max_beat_minutes under max
    power.set_mode(st, "normal", now=NOW)
    assert power.beat_minutes(st, NOW) == 7                             # beat_minutes otherwise
    st = _max(tmp_path, power_cfg={"max_beat_minutes": 0.5})
    assert power.beat_minutes(st, NOW) == 2                             # the configured floor holds
    st = _max(tmp_path, power_cfg={"max_beat_minutes": "fast"})
    assert power.beat_minutes(st, NOW) == 3                             # unparsable -> the default


def test_status_line_shows_max_until_and_the_beat(tmp_path):
    st = _max(tmp_path)
    line = power.status_line(st, NOW)
    assert "mode=MAX" in line and "until=" in line and "beat=3m" in line
    # a different install dir (no power.json) reads normal with the 5m beat
    assert power.status_line(s(tmp_path / "other"), NOW) == "mode=normal beat=5m"


def test_limits_line_names_the_effective_figures(tmp_path):
    st = _max(tmp_path, power_cfg={"max_min_free_ram_gb": 1.5})
    line = power.limits_line(st, NOW, live_agents=7)
    assert "agents 7" in line and "ram floor 1.5" in line and "cpu ceiling 90%" in line


def test_read_raw_returns_a_record_read_filters_out(tmp_path):
    """A stored mode this binary does not know (a newer version's record, like
    `overseer` was to the build that first shipped read_raw) is invisible to
    read() but still a human's record - the liveness manual check uses read_raw
    so auto-detect never clobbers it."""
    st = s(tmp_path)
    (tmp_path / "power.json").write_text(json.dumps(
        {"mode": "stealth", "set_by": "robert-claude", "since": NOW.isoformat()}),
        encoding="utf-8")
    assert power.read(st, NOW) is None and power.current(st, NOW) == "normal"
    assert power.read_raw(st, NOW)["mode"] == "stealth"


# --- overseer: Claude-only mode, gaming's tightenings plus zero local Devin ----


def test_overseer_is_a_mode_and_its_overlay_skips_full_and_zeroes_devin(tmp_path):
    assert "overseer" in power.MODES
    st = s(tmp_path)
    power.set_mode(st, "overseer", now=NOW)
    ov = power.overlay(st, NOW)
    assert "full" not in ov.levels
    assert set(ov.levels) == set(PULSE_LEVELS) - {"full"}
    assert ov.gaming_max_concurrent_agents == 2
    assert ov.gaming_min_free_ram_gb == 4.0
    assert ov.gaming_max_cpu_pct == 60 and ov.gaming_agent_cpu_pct == 25
    # the one thing gaming never sets: no local Devin dispatch at all
    assert ov.max_runs_per_day == 0
    assert ov.claude_reserve is None and ov.chat_allow is None


def test_the_overseer_overlay_reads_its_own_power_overrides(tmp_path):
    st = _settings(tmp_path, mode="overseer",
                   power_cfg={"overseer_max_concurrent_agents": 3})
    ov = power.overlay(st, NOW)
    assert ov.gaming_max_concurrent_agents == 3          # overseer_* key, shared field
    assert ov.gaming_min_free_ram_gb == 4.0 and ov.gaming_max_cpu_pct == 60


def test_overseer_overrides_never_touch_the_gaming_overlay(tmp_path):
    st = _settings(tmp_path, mode="gaming",
                   power_cfg={"overseer_max_concurrent_agents": 3,
                              "gaming_max_concurrent_agents": 1})
    ov = power.overlay(st, NOW)
    assert ov.gaming_max_concurrent_agents == 1          # gaming's own key applied
    assert ov.gaming_min_free_ram_gb == 4.0              # overseer_* keys ignored here


def test_the_overseer_overlay_keeps_defaults_for_missing_or_unparsable_keys(tmp_path):
    st = _settings(tmp_path, mode="overseer",
                   power_cfg={"overseer_max_concurrent_agents": "lots",
                              "overseer_max_cpu_pct": "soon"})
    ov = power.overlay(st, NOW)
    assert ov.gaming_max_concurrent_agents == 2 and ov.gaming_max_cpu_pct == 60


def test_gaming_limits_tightens_under_overseer_exactly_like_gaming(tmp_path):
    st = _settings(tmp_path, mode="overseer")
    lim = power.gaming_limits(st, NOW)
    assert lim is not st.limits                          # a copy, not the configured object
    assert lim.max_concurrent_agents == 2                # min(3, 2)
    assert lim.min_free_ram_gb == 4.0                    # max(4.0, 4.0)
    assert lim.max_cpu_pct == 60                         # unset (0) -> the overlay ceiling on
    assert lim.agent_cpu_pct == 25                       # max(25, 25)
    assert lim.agent_ram_gb == 3.0 and lim.solo_hours == ""
    assert lim.budget_reserve_minutes == 60 and lim.cpu_sample_seconds == 60
    assert lim.skip_on_battery is False


def test_gaming_limits_under_overseer_never_opens_a_configured_zero_ceiling(tmp_path):
    st = _settings(tmp_path, mode="overseer", max_concurrent_agents=0)
    assert power.gaming_limits(st, NOW).max_concurrent_agents == 0


def test_gaming_limits_under_overseer_respects_a_stricter_configured_cpu_ceiling(tmp_path):
    st = _settings(tmp_path, mode="overseer", max_cpu_pct=40)
    assert power.gaming_limits(st, NOW).max_cpu_pct == 40


def test_priority_flags_stays_zero_under_overseer(tmp_path):
    """The foreground-game priority drop is gaming-only; overseer never sets it."""
    st = s(tmp_path)
    power.set_mode(st, "overseer", now=NOW)
    assert power.priority_flags(st, NOW) == 0


# --- who may set it: may_set is both doors' one rule (Power_Authority_Parity) ---
#
# The MCP `power` tool and `agentflow power` used to check different things -
# the MCP refused an actor the CLI then let through. may_set() is the shared
# answer now; these tests pin the four actor classes, the "overseer" shorthand,
# the delegated setter's reason and the record's set_by_actor.


def _auth(tmp_path, *, name="t", humans=("robert-claude",), setters=()):
    """A settings for the authority tests: [approvers] humans + [power] setters."""
    return SimpleNamespace(state_dir=tmp_path, name=name,
                           approvers=tuple(humans), power={"setters": list(setters)})


def test_may_set_admits_roberts_human_shaped_actors(tmp_path):
    st = _auth(tmp_path, humans=())
    for actor in ("robert-claude", "robert-claude-tower",
                  "robert-claude-laptop", "robert-claude-cleanroom",
                  "tobor-chat", "robert-slack"):
        assert power.may_set(st, actor) == (True, ""), actor
    st = _auth(tmp_path, humans=("robert",))            # an approver name too
    assert power.may_set(st, "robert") == (True, "")


def test_may_set_admits_a_named_setter_and_refuses_everyone_else(tmp_path):
    st = _auth(tmp_path, setters=["devin-tower-overseer"])
    assert power.may_set(st, "devin-tower-overseer") == (True, "")
    ok, msg = power.may_set(st, "devin")
    assert ok is False
    assert msg == "setting the power mode is Robert's; actor 'devin' may only read it"


def test_may_set_overseer_shorthand_resolves_this_installs_delegate(tmp_path, monkeypatch):
    """setters = ["overseer"] grants the overseer-shaped names THIS install
    declares in docs/identity/<install>.actors - never a foreign name, and
    nothing at all when the shorthand is absent."""
    from agentflow_loop import config as loop_config
    repo = tmp_path / "repo"
    (repo / "docs" / "identity").mkdir(parents=True)
    (repo / "docs" / "identity" / "t.actors").write_text(
        "t\nrobert-claude-t\nclaude-t-overseer\n", encoding="utf-8")
    monkeypatch.setattr(loop_config, "REPO_ROOT", repo)
    st = _auth(tmp_path, setters=["overseer"])
    assert power.may_set(st, "claude-t-overseer") == (True, "")
    assert power.may_set(st, "devin-overseer") == (True, "")  # every overseer kind alike
    assert power.may_set(st, "devin-foreign-ide")[0] is False  # a foreign non-overseer name
    assert power.may_set(st, "devin")[0] is False
    st = _auth(tmp_path)                                     # shorthand not listed
    assert power.may_set(st, "claude-t-overseer")[0] is False


def test_set_checked_refuses_an_unlisted_actor_before_writing(tmp_path):
    st = _auth(tmp_path)
    out = power.set_checked(st, "low", actor="devin", set_by="cli", now=NOW)
    assert "error" in out and "may only read it" in out["error"]
    assert not (tmp_path / "power.json").exists()


def test_set_checked_requires_a_delegated_setters_reason(tmp_path):
    """reason stays required for a non-human setter, quoting Robert's command;
    a human actor needs none."""
    st = _auth(tmp_path, setters=["devin-tower-b"])
    out = power.set_checked(st, "low", actor="devin-tower-b",
                            set_by="mcp:devin-tower-b", now=NOW)
    assert "error" in out and "reason" in out["error"] and "quoting Robert" in out["error"]
    assert not (tmp_path / "power.json").exists()
    out = power.set_checked(st, "low", actor="devin-tower-b",
                            set_by="mcp:devin-tower-b",
                            reason="Robert 15:02: low", now=NOW)
    assert out["mode"] == "low" and "mode=low" in out["status"]
    out = power.set_checked(s(tmp_path / "other"), "low", actor="robert-claude",
                            set_by="cli", now=NOW)
    assert out["mode"] == "low"


def test_power_json_carries_set_by_actor_beside_the_door(tmp_path):
    st = _auth(tmp_path)
    out = power.set_checked(st, "low", actor="robert-claude-tower", set_by="cli", now=NOW)
    assert out["mode"] == "low"
    data = json.loads((tmp_path / "power.json").read_text(encoding="utf-8"))
    assert data["set_by"] == "cli" and data["set_by_actor"] == "robert-claude-tower"


def test_status_line_names_the_actor_and_the_door(tmp_path):
    st = s(tmp_path)
    power.set_mode(st, "low", set_by="cli", set_by_actor="robert-claude-tower", now=NOW)
    assert "set_by=robert-claude-tower via cli" in power.status_line(st, NOW)
    power.set_mode(st, "low", set_by="mcp:devin-overseer",
                   set_by_actor="devin-overseer", now=NOW)
    assert "set_by=devin-overseer via mcp" in power.status_line(st, NOW)
    # a record without the field keeps the old provenance rendering
    power.set_mode(st, "low", set_by="remote:laptop:robert-claude", now=NOW)
    assert "set_by=remote:laptop:robert-claude" in power.status_line(st, NOW)


# --- the CLI door: `agentflow power` applies the same rule --------------------


def _cli_config(tmp_path, monkeypatch, setters=()):
    """A minimal agentflow.toml cli.main can load (same shape as
    test_cli.write_config) plus a `[power] setters` row when given."""
    ws = tmp_path / "ws"
    ws.mkdir()
    rows = "".join(f'"{a}", ' for a in setters)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[budget]
claude_roots = []
devin_sessions_db = "{(tmp_path / 'no-such-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-such-modelcatalog.db').as_posix()}"
[power]
setters = [{rows}]
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    for var in ("DQ_ACTOR", "AGENTFLOW_AGENT", "AGENTFLOW_DISPATCHED"):
        monkeypatch.delenv(var, raising=False)   # the actor is set per test, never ambient
    return tmp_path / "state"


def test_cli_power_refuses_an_unlisted_agent_actor(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    state = _cli_config(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTFLOW_AGENT", "devin-tower-b")
    assert cli.main(["power", "low"]) == 2
    err = capsys.readouterr().err
    assert "setting the power mode is Robert's" in err and "devin-tower-b" in err
    assert not (state / "power.json").exists()


def test_cli_power_admits_a_listed_setter_only_with_a_reason(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    state = _cli_config(tmp_path, monkeypatch, setters=["devin-tower-b"])
    monkeypatch.setenv("AGENTFLOW_AGENT", "devin-tower-b")
    assert cli.main(["power", "low"]) == 2          # a delegated setter needs --reason
    assert "reason" in capsys.readouterr().err
    assert not (state / "power.json").exists()
    assert cli.main(["power", "low", "--reason", "Robert 15:02: low"]) == 0
    data = json.loads((state / "power.json").read_text(encoding="utf-8"))
    assert data["set_by"] == "cli" and data["set_by_actor"] == "devin-tower-b"


def test_cli_power_robert_at_a_keyboard_needs_no_reason(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    state = _cli_config(tmp_path, monkeypatch)
    assert cli.main(["power", "low"]) == 0          # no agent env: robert-claude
    data = json.loads((state / "power.json").read_text(encoding="utf-8"))
    assert data["set_by"] == "cli" and data["set_by_actor"] == "robert-claude"


# --- named config profiles: [power.profiles.<name>] (Config_Profiles_Directive) -
#
# A profile is a config-defined mode: the same eight Overlay fields a built-in
# carries, resolvable through known_modes/set_mode/read/current/overlay/
# status_line exactly like one. Built-ins win a name collision - the config
# entry is ignored and config.load() warns (tested in test_config.py).


def _profiled(tmp_path, profiles):
    return SimpleNamespace(state_dir=tmp_path, power={"profiles": profiles})


def test_known_modes_is_builtins_then_config_names(tmp_path):
    assert power.known_modes(s(tmp_path)) == power.MODES          # no [power]
    st = _profiled(tmp_path, {"relocate": {}, "overnight": {}})
    assert power.known_modes(st) == power.MODES + ("relocate", "overnight")


def test_a_config_defined_profile_resolves_like_a_builtin(tmp_path):
    st = _profiled(tmp_path, {"relocate": {"levels": ["liveness", "flow"],
                                           "max_runs_per_day": 0,
                                           "claude_reserve": 0.0}})
    assert "relocate" in power.known_modes(st) and "relocate" not in power.MODES
    power.set_mode(st, "relocate", now=NOW)
    assert power.current(st, NOW) == "relocate"
    ov = power.overlay(st, NOW)
    assert ov.levels == ("liveness", "flow")
    assert ov.max_runs_per_day == 0 and ov.claude_reserve == 0.0
    assert ov.chat_allow is None                         # chat stays fully routed
    assert "mode=relocate" in power.status_line(st, NOW)
    power.set_mode(st, "normal", now=NOW)                # restoring works too
    assert power.current(st, NOW) == "normal"


def test_a_profile_may_set_the_limits_fields_and_chat_allow(tmp_path):
    st = _profiled(tmp_path, {"deck": {"levels": ["liveness"],
                                       "chat_allow": ["status"],
                                       "gaming_max_concurrent_agents": 1,
                                       "gaming_min_free_ram_gb": 8.0,
                                       "gaming_max_cpu_pct": 50,
                                       "gaming_agent_cpu_pct": 10}})
    power.set_mode(st, "deck", now=NOW)
    ov = power.overlay(st, NOW)
    assert ov.chat_allow == frozenset({"status"})
    assert ov.gaming_max_concurrent_agents == 1 and ov.gaming_min_free_ram_gb == 8.0
    assert ov.gaming_max_cpu_pct == 50.0 and ov.gaming_agent_cpu_pct == 10.0


def test_a_profile_with_unset_and_unknown_keys_leaves_them_alone(tmp_path):
    st = _profiled(tmp_path, {"thin": {"levels": ["liveness"], "bogus_key": 7}})
    power.set_mode(st, "thin", now=NOW)
    ov = power.overlay(st, NOW)
    assert ov.levels == ("liveness",)
    assert ov.max_runs_per_day is None and ov.claude_reserve is None
    assert ov.chat_allow is None and ov.gaming_max_cpu_pct is None


def test_a_profile_named_like_a_builtin_is_ignored(tmp_path):
    """Built-ins win a name collision: the config entry is dead config -
    agentflow.toml can never silently redefine `paused`'s meaning."""
    st = _profiled(tmp_path, {"paused": {"levels": ["flow"], "max_runs_per_day": 9}})
    power.set_mode(st, "paused", now=NOW)
    ov = power.overlay(st, NOW)
    assert ov.levels == () and ov.max_runs_per_day == 0    # the built-in's values
    assert ov.chat_allow == power.PAUSED_ALLOW
    assert power.known_modes(st).count("paused") == 1


def test_a_profile_of_unparsable_values_is_a_no_op_overlay(tmp_path):
    """Fail-soft like the gaming_* keys: a stale or half-edited toml must never
    break the power path - unparsable values simply set no field."""
    st = _profiled(tmp_path, {"odd": {"levels": "liveness",           # not a list
                                      "max_runs_per_day": "many",
                                      "gaming_max_cpu_pct": "soon"}})
    power.set_mode(st, "odd", now=NOW)
    assert power.overlay(st, NOW) == power.Overlay()


def test_a_stored_profile_mode_reads_normal_once_the_config_drops_it(tmp_path):
    """A profile the toml no longer defines is no mode, same as a stored mode a
    newer version wrote - while read_raw still sees the human's record."""
    st = _profiled(tmp_path, {"relocate": {"levels": ["liveness"]}})
    power.set_mode(st, "relocate", now=NOW)
    st.power = {}                                        # profile removed
    assert power.current(st, NOW) == "normal"
    assert power.read_raw(st, NOW)["mode"] == "relocate"


# --- adaptive: a recorded mode whose effective overlay slides on capacity -------
#
# The recorded mode is always `adaptive`; the record's `effective` field is the
# built-in-shaped overlay currently in force. The step is fed already-measured
# signals (free RAM and CPU), so these tests never touch the real machine.


def _adaptive(tmp_path, power_cfg=None, **limits):
    cfg = {"adaptive_enter_s": 60, "adaptive_exit_s": 120,
           "adaptive_floor_free_ram_gb": 4.0, "adaptive_room_free_ram_gb": 8.0,
           "adaptive_pressure_cpu_pct": 80.0, "adaptive_room_cpu_pct": 50.0}
    cfg.update(power_cfg or {})
    st = _settings(tmp_path, power_cfg=cfg, **limits)
    power.set_mode(st, "adaptive", set_by="cli", now=NOW)
    return st


def test_adaptive_is_a_mode_and_starts_on_the_normal_effective_overlay(tmp_path):
    assert "adaptive" in power.MODES
    st = _adaptive(tmp_path)
    rec = power.read(st, NOW)
    assert rec["mode"] == "adaptive" and rec["effective"] == "normal"
    assert power.current(st, NOW) == "adaptive"
    assert power.effective_mode(st, NOW) == "normal"
    assert power.overlay(st, NOW) == power.Overlay()
    assert power.status_line(st, NOW).startswith("mode=adaptive(normal)")


def test_adaptive_target_reads_the_ram_and_cpu_bands(tmp_path):
    st = _adaptive(tmp_path)
    assert power._adaptive_target(st, 3.9, 10.0) == "low"       # below the RAM floor
    assert power._adaptive_target(st, 8.5, 85.0) == "low"       # CPU pressure wins
    assert power._adaptive_target(st, 5.0, 10.0) == "normal"    # between the RAM bands
    assert power._adaptive_target(st, 8.5, 70.0) == "normal"    # too busy for full
    assert power._adaptive_target(st, 8.5, 20.0) == "full"      # room on both signals


def test_adaptive_full_and_low_effective_overlays_and_limits(tmp_path):
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": 0, "adaptive_exit_s": 0})
    power.adaptive_step(st, {}, 8.5, 20.0, NOW)
    assert power.effective_mode(st, NOW) == "full"
    ov = power.overlay(st, NOW)
    assert ov.levels == PULSE_LEVELS and ov.max_runs_per_day is None

    power.adaptive_step(st, {}, 3.0, 20.0, NOW + timedelta(seconds=1))
    assert power.effective_mode(st, NOW + timedelta(seconds=1)) == "low"
    ov = power.overlay(st, NOW + timedelta(seconds=1))
    assert ov.levels == ("liveness",)
    assert ov.max_runs_per_day == 0 and ov.claude_reserve == 0.0
    assert ov.gaming_max_concurrent_agents == 1
    assert ov.gaming_min_free_ram_gb == 4.0
    assert ov.gaming_max_cpu_pct == 50 and ov.gaming_agent_cpu_pct == 20
    lim = power.mode_limits(st, NOW + timedelta(seconds=1))
    assert lim.max_concurrent_agents == 1                       # min(3, 1)
    assert lim.min_free_ram_gb == 4.0
    assert lim.max_cpu_pct == 50                                # unset -> the ceiling on
    assert lim.agent_cpu_pct == 25                              # the configured 25 is stricter


def test_adaptive_overlay_reads_its_own_power_overrides(tmp_path):
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": 0,
                                        "adaptive_max_concurrent_agents": 2,
                                        "adaptive_max_cpu_pct": "soon"})
    power.adaptive_step(st, {}, 3.0, 20.0, NOW)
    ov = power.overlay(st, NOW)
    assert ov.gaming_max_concurrent_agents == 2                 # the one override applied
    assert ov.gaming_max_cpu_pct == 50                          # unparsable keeps the default


def test_adaptive_pressure_sequence_holds_slides_back_and_writes_once(tmp_path, monkeypatch):
    st = _adaptive(tmp_path)
    real_write = power._write_record
    writes = []

    def counted(path, rec):
        writes.append(dict(rec))
        return real_write(path, rec)

    monkeypatch.setattr(power, "_write_record", counted)
    state = {}
    power.adaptive_step(st, state, 3.0, 20.0, NOW)
    power.adaptive_step(st, state, 3.0, 20.0, NOW + timedelta(seconds=59))
    assert power.effective_mode(st, NOW + timedelta(seconds=59)) == "normal"
    assert writes == []                                          # still inside enter_s

    lines = power.adaptive_step(st, state, 3.0, 20.0, NOW + timedelta(seconds=61))
    assert lines and "normal->low" in lines[0]
    assert len(writes) == 1                                      # the one transition write
    rec = power.read(st, NOW + timedelta(seconds=61))
    assert rec["mode"] == "adaptive" and rec["effective"] == "low"
    assert rec["set_by"] == "cli" and rec["slid_by"] == "auto-adaptive"
    assert "free_ram_gb=3.0" in rec["slide_reason"] and "cpu_pct=20.0" in rec["slide_reason"]
    assert rec["since"] == NOW.isoformat()                       # the mode's own start is preserved
    assert rec["effective_since"] == (NOW + timedelta(seconds=61)).isoformat()

    power.adaptive_step(st, state, 3.0, 20.0, NOW + timedelta(seconds=62))
    assert len(writes) == 1                                      # same band: no tickly rewrite

    clear = NOW + timedelta(seconds=62)
    power.adaptive_step(st, state, 8.5, 20.0, clear)
    power.adaptive_step(st, state, 8.5, 20.0, clear + timedelta(seconds=119))
    assert power.effective_mode(st, clear + timedelta(seconds=119)) == "low"
    assert len(writes) == 1                                      # still inside exit_s
    lines = power.adaptive_step(st, state, 8.5, 20.0, clear + timedelta(seconds=121))
    assert lines and "low->full" in lines[0]
    assert len(writes) == 2
    assert power.effective_mode(st, clear + timedelta(seconds=121)) == "full"


@pytest.mark.parametrize("mode", ["paused", "max"])
def test_adaptive_slide_reread_aborts_when_a_human_record_lands_during_the_probes(
        tmp_path, mode):
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": 0, "adaptive_exit_s": 0})

    def human_write_then_cpu():
        if mode == "max":
            power.set_mode(st, "max", for_=timedelta(hours=1), set_by="cli", now=NOW)
        else:
            power.set_mode(st, mode, set_by="cli", now=NOW)
        return 20.0

    assert power.adaptive_step(st, {}, 3.0, human_write_then_cpu, NOW) == []
    rec = power.read(st, NOW)
    assert rec["mode"] == mode and rec["set_by"] == "cli"


@pytest.mark.parametrize("mode", ["paused", "max"])
def test_adaptive_step_clears_its_state_and_never_probes_max_or_paused_records(
        tmp_path, mode):
    st = _settings(tmp_path)
    if mode == "max":
        power.set_mode(st, "max", for_=timedelta(hours=2), set_by="cli", now=NOW)
    else:
        power.set_mode(st, mode, set_by="cli", now=NOW)
    state = {"adaptive": {"target": "low", "since": NOW.isoformat()}}

    def boom():
        raise AssertionError("signals must not be probed outside adaptive")

    assert power.adaptive_step(st, state, boom, boom, NOW + timedelta(hours=1)) == []
    assert "adaptive" not in state
    rec = power.read(st, NOW + timedelta(hours=1))
    assert rec["mode"] == mode and rec["set_by"] == "cli"


def test_adaptive_reentry_starts_a_fresh_hold_even_with_stale_state(tmp_path):
    st = _adaptive(tmp_path)
    state = {}
    power.adaptive_step(st, state, 3.0, 20.0, NOW)
    old_record_since = state["adaptive"]["record_since"]
    power.set_mode(st, "paused", set_by="cli", now=NOW + timedelta(seconds=10))
    assert power.adaptive_step(st, state, 3.0, 20.0,
                               NOW + timedelta(seconds=20)) == []
    assert "adaptive" not in state

    reentered = NOW + timedelta(seconds=30)
    power.set_mode(st, "adaptive", set_by="cli", now=reentered)
    state["adaptive"] = {"target": "low", "direction": "tighten", "band": "normal",
                         "since": (NOW - timedelta(hours=6)).isoformat(),
                         "at": reentered.isoformat(), "record_since": old_record_since}
    assert power.adaptive_step(st, state, 3.0, 20.0, reentered) == []
    assert state["adaptive"]["record_since"] != old_record_since
    assert state["adaptive"]["since"] == reentered.isoformat()
    power.adaptive_step(st, state, 3.0, 20.0, reentered + timedelta(seconds=59))
    assert power.effective_mode(st, reentered + timedelta(seconds=59)) == "normal"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "nan", "inf"])
def test_adaptive_non_finite_holds_fall_back_to_the_defaults(tmp_path, bad):
    """nan never compares as elapsed and inf pins the overlay forever, so a
    non-finite enter/exit hold is invalid config and keeps the built-in default."""
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": bad, "adaptive_exit_s": bad})
    cfg = st.power
    assert power._adaptive_hold(cfg, "adaptive_enter_s", power.ADAPTIVE_ENTER_S_DEFAULT) \
        == power.ADAPTIVE_ENTER_S_DEFAULT
    assert power._adaptive_hold(cfg, "adaptive_exit_s", power.ADAPTIVE_EXIT_S_DEFAULT) \
        == power.ADAPTIVE_EXIT_S_DEFAULT

    enter = power.ADAPTIVE_ENTER_S_DEFAULT
    state = {}
    power.adaptive_step(st, state, 3.0, 20.0, NOW)
    power.adaptive_step(st, state, 3.0, 20.0, NOW + timedelta(seconds=enter - 1))
    assert power.effective_mode(st, NOW + timedelta(seconds=enter - 1)) == "normal"
    lines = power.adaptive_step(st, state, 3.0, 20.0, NOW + timedelta(seconds=enter + 1))
    assert lines and "normal->low" in lines[0]


def test_adaptive_hold_resets_after_a_sampling_gap(tmp_path):
    st = _adaptive(tmp_path, power_cfg={"adaptive_max_gap_s": 120})
    state = {}
    power.adaptive_step(st, state, 3.0, 20.0, NOW)
    power.adaptive_step(st, state, 3.0, 20.0, NOW + timedelta(seconds=30))

    resumed = NOW + timedelta(seconds=200)       # 170s after the last sample
    assert power.adaptive_step(st, state, 3.0, 20.0, resumed) == []
    assert power.effective_mode(st, resumed) == "normal"
    assert state["adaptive"]["since"] == resumed.isoformat()

    power.adaptive_step(st, state, 3.0, 20.0, resumed + timedelta(seconds=59))
    assert power.effective_mode(st, resumed + timedelta(seconds=59)) == "normal"
    lines = power.adaptive_step(st, state, 3.0, 20.0, resumed + timedelta(seconds=61))
    assert lines and "normal->low" in lines[0]
    assert power.effective_mode(st, resumed + timedelta(seconds=61)) == "low"


def test_adaptive_slide_keeps_who_set_adaptive_and_why(tmp_path):
    """A slide is not a new mode: the human's set_by/set_by_actor/reason stay,
    so status_line still says who put the install in adaptive and why; the
    slide's own provenance lands in separate slid_* fields."""
    st = _settings(tmp_path, power_cfg={"adaptive_enter_s": 0, "adaptive_exit_s": 0,
                                        "adaptive_floor_free_ram_gb": 4.0})
    power.set_mode(st, "adaptive", set_by="cli", set_by_actor="robert-claude-tower",
                   reason="away for the evening", now=NOW)
    at = NOW + timedelta(seconds=5)
    lines = power.adaptive_step(st, {}, 3.0, 20.0, at)
    assert lines and "normal->low" in lines[0]
    rec = power.read(st, at)
    assert rec["effective"] == "low"
    assert rec["set_by"] == "cli"
    assert rec["set_by_actor"] == "robert-claude-tower"
    assert rec["reason"] == "away for the evening"
    assert rec["slid_by"] == "auto-adaptive" and rec["slid_at"] == at.isoformat()
    assert "free_ram_gb=3.0" in rec["slide_reason"]
    line = power.status_line(st, at)
    assert line.startswith("mode=adaptive(low) ")
    assert "set_by=robert-claude-tower via cli" in line
    assert "reason=away for the evening" in line
    assert "slid=" in line
    assert power.mode_label(st, at) == "adaptive(low)"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_limit_float_rejects_non_finite_limits(tmp_path, bad):
    st = _settings(tmp_path, min_free_ram_gb=bad, max_cpu_pct=bad)
    assert power._limit_float(st, "min_free_ram_gb", 4.0) == 4.0
    assert power._limit_float(st, "max_cpu_pct", 0.0) == 0.0
    # An inf floor would read every RAM figure as pressure (and an inf CPU
    # ceiling would hide all pressure); with the defaults roomy readings are full.
    assert power._adaptive_target(st, 12.0, 20.0) == "full"
    assert power._adaptive_target(st, 12.0, 85.0) == "low"


def test_adaptive_max_gap_is_floored_by_the_liveness_interval(tmp_path):
    """A liveness cadence slower than adaptive_max_gap_s would reset the hold on
    every tick; the effective gap is never under 2.5 liveness intervals."""
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": 600,
                                        "adaptive_max_gap_s": 600})
    st.pulse = SimpleNamespace(liveness_minutes=(15.0, 15.0))
    assert power._adaptive_max_gap(st, st.power) == 2.5 * 15 * 60
    state = {}
    power.adaptive_step(st, state, 3.0, 20.0, NOW)
    lines = power.adaptive_step(st, state, 3.0, 20.0, NOW + timedelta(minutes=15))
    assert lines and "normal->low" in lines[0]
    assert power.effective_mode(st, NOW + timedelta(minutes=15)) == "low"


def test_adaptive_max_gap_keeps_a_larger_configured_value(tmp_path):
    st = _adaptive(tmp_path, power_cfg={"adaptive_max_gap_s": 3600})
    st.pulse = SimpleNamespace(liveness_minutes=(2.0, 2.0))
    assert power._adaptive_max_gap(st, st.power) == 3600


def test_adaptive_tightening_clock_is_continuous_across_tighter_targets(tmp_path):
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": 0, "adaptive_exit_s": 0})
    power.adaptive_step(st, {}, 8.5, 20.0, NOW)
    assert power.effective_mode(st, NOW) == "full"
    st.power["adaptive_enter_s"] = 60
    state = {}
    start = NOW + timedelta(seconds=1)

    power.adaptive_step(st, state, 3.0, 20.0, start)                       # low target
    power.adaptive_step(st, state, 5.0, 20.0, start + timedelta(seconds=20))  # normal
    power.adaptive_step(st, state, 3.0, 20.0, start + timedelta(seconds=40))  # low again
    lines = power.adaptive_step(st, state, 5.0, 20.0, start + timedelta(seconds=61))
    assert lines and "full->normal" in lines[0]
    assert power.effective_mode(st, start + timedelta(seconds=61)) == "normal"


def test_adaptive_loosening_clock_is_continuous_across_looser_targets(tmp_path):
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": 0})
    power.adaptive_step(st, {}, 3.0, 20.0, NOW)
    assert power.effective_mode(st, NOW) == "low"
    state = {}
    start = NOW + timedelta(seconds=1)

    lines = []
    for i in range(5):                                       # normal/full alternating
        at = start + timedelta(seconds=30 * i)
        lines += power.adaptive_step(st, state, 12.0, 55.0 if i % 2 else 45.0, at)
    assert len(lines) == 1 and "low->normal" in lines[0]     # held on a full sample
    assert power.effective_mode(st, at) == "normal"


@pytest.mark.parametrize("start_cpu, moved_cpu, spike_cpu, band", [
    (20.0, 70.0, 95.0, "full->normal"),       # tightening: one low sample at expiry
    (95.0, 70.0, 20.0, "low->normal"),        # loosening: one full sample at expiry
])
def test_adaptive_slide_goes_to_the_nearest_band_of_the_streak(
        tmp_path, start_cpu, moved_cpu, spike_cpu, band):
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": 0, "adaptive_exit_s": 0})
    power.adaptive_step(st, {}, 12.0, start_cpu, NOW)
    st.power.update(adaptive_enter_s=60, adaptive_exit_s=60)
    state = {}
    start = NOW + timedelta(seconds=1)

    for seconds in (0, 30):
        assert power.adaptive_step(st, state, 12.0, moved_cpu,
                                   start + timedelta(seconds=seconds)) == []
    lines = power.adaptive_step(st, state, 12.0, spike_cpu, start + timedelta(seconds=61))
    assert lines and band in lines[0]
    assert power.effective_mode(st, start + timedelta(seconds=61)) == "normal"


def test_adaptive_step_never_touches_a_non_adaptive_record(tmp_path):
    st = _settings(tmp_path)
    power.set_mode(st, "low", set_by="robert-claude", now=NOW)

    def boom():
        raise AssertionError("signals must not be probed outside adaptive")

    assert power.adaptive_step(st, {}, boom, boom, NOW + timedelta(hours=1)) == []
    rec = power.read(st, NOW + timedelta(hours=1))
    assert rec["mode"] == "low" and rec["set_by"] == "robert-claude"


def test_gaming_auto_detect_outranks_adaptive_and_never_resurrects_it(tmp_path):
    st = _adaptive(tmp_path)
    state = {}
    power.auto_game_step(st, state, True, "fullscreen (QUNS=3)", NOW)
    power.auto_game_step(st, state, True, "fullscreen (QUNS=3)",
                         NOW + timedelta(seconds=61))
    rec = power.read(st, NOW + timedelta(seconds=61))
    assert rec["mode"] == "gaming" and rec["set_by"] == "auto-detect"
    assert "was adaptive(normal)" in rec["reason"]

    clear = NOW + timedelta(seconds=62)
    power.auto_game_step(st, state, False, "no signal", clear)
    power.auto_game_step(st, state, False, "no signal", clear + timedelta(seconds=301))
    assert power.current(st, clear + timedelta(seconds=301)) == "normal"
    assert power.adaptive_step(st, {}, 3.0, 20.0,
                               clear + timedelta(seconds=400)) == []
    assert power.current(st, clear + timedelta(seconds=400)) == "normal"


def test_status_line_shows_the_adaptive_effective_overlay(tmp_path):
    st = _adaptive(tmp_path, power_cfg={"adaptive_enter_s": 0, "adaptive_exit_s": 0})
    assert power.status_line(st, NOW).startswith("mode=adaptive(normal)")
    power.adaptive_step(st, {}, 8.5, 20.0, NOW)
    line = power.status_line(st, NOW)
    assert line.startswith("mode=adaptive(full)")
    assert "since=" in line and "beat=" in line


def test_cli_power_adaptive_is_accepted(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    state = _cli_config(tmp_path, monkeypatch)
    assert cli.main(["power", "adaptive"]) == 0
    out = capsys.readouterr().out
    assert "mode=adaptive(normal)" in out
    data = json.loads((state / "power.json").read_text(encoding="utf-8"))
    assert data["mode"] == "adaptive" and data["effective"] == "normal"


# --- headroom admission hook (Headroom_Admission_Integration_Directive) ---------
#
# mode_limits() ends in ONE guarded headroom_admission.apply() call. With the
# [profile] admission flag absent, false or unparsable the call returns its
# input untouched - the outputs below must stay byte-for-byte the pre-hook
# answers, and a raising hook must never escape into the gate.


def test_mode_limits_is_unchanged_without_the_admission_flag(tmp_path):
    """Flag absent / false / "yes" all mean off: over a spread of modes the
    output equals the same install with no [profile] table at all."""
    for mode in ("normal", "gaming", "overseer", "low"):
        ref = _settings(tmp_path / f"r-{mode}", mode=mode)
        want = vars(power.mode_limits(ref, NOW))
        for profile in (None, {}, {"admission": False}, {"admission": "yes"}):
            st = _settings(tmp_path / f"{mode}-{id(profile)}", mode=mode)
            if profile is not None:
                st.profile = profile
            assert vars(power.mode_limits(st, NOW)) == want


def test_mode_limits_is_unchanged_when_the_flag_is_on_but_no_profile(tmp_path):
    """Flag on with an empty state_dir: the fold finds nothing, no app is
    running, the limits come back untouched."""
    for mode in ("normal", "gaming"):
        st = _settings(tmp_path / mode, mode=mode)
        st.profile = {"admission": True}
        ref = _settings(tmp_path / f"r-{mode}", mode=mode)
        assert vars(power.mode_limits(st, NOW)) == \
            vars(power.mode_limits(ref, NOW))


def test_mode_limits_survives_a_raising_headroom_hook(tmp_path, monkeypatch):
    """The guarded call's contract: apply() exploding changes nothing."""
    from agentflow_loop import headroom_admission

    def boom(settings, now, limits):
        raise RuntimeError("profile store dead")

    monkeypatch.setattr(headroom_admission, "apply", boom)
    st = _settings(tmp_path, mode="gaming")
    assert power.mode_limits(st, NOW).max_concurrent_agents == 2
    st2 = _settings(tmp_path, mode="gaming")
    st2.profile = {"admission": True}
    assert power.mode_limits(st2, NOW).max_concurrent_agents == 2
