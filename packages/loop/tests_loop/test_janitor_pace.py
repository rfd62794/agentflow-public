"""Pure adaptive-pace decisions: level precedence, thresholds, budgets and
confidence, with no machine reads and no clock reads."""

from datetime import datetime

from agentflow_loop.janitor_pace import COST_CLASSES, Pace, config, cost_class, decide

WORK = datetime(2026, 12, 1, 10, 0)       # Tuesday, local time
NIGHT = datetime(2026, 12, 1, 23, 0)
WEEKEND = datetime(2026, 12, 6, 10, 0)    # Sunday


def cfg(**over):
    out = config({}, {"pass_budget_s": 90, "max_per_pass": 20})
    out.update(over)
    return out


def inputs(**over):
    row = {"drive": "C:", "free_gb": 100.0, "tier": "ok"}
    out = {"volumes": [row], "ram_free_gb": 16.0, "cpu_pct": 10.0,
           "power_mode": "normal", "on_battery": False,
           "foreground": [], "now": WORK}
    out.update(over)
    return out


def test_the_cost_class_table_is_importable_and_unlisted_is_heavy():
    assert "ledgers" in COST_CLASSES["cheap"] and "disk_pressure" in COST_CLASSES["walk"]
    assert "done_worktrees" in COST_CLASSES["heavy"]
    assert cost_class("publish_temp") == "cheap"
    assert cost_class("junction_shells") == "walk"
    assert cost_class("pc_scratch") == "heavy"
    assert cost_class("some_future_expensive_kind") == "heavy"


def test_normal_is_the_static_config_when_no_rule_fires():
    pace = decide(inputs(cpu_pct=50.0), cfg())
    assert pace.level == "normal"
    assert pace.pass_budget_s == 90
    assert pace.max_per_pass == 20
    assert pace.heavy_allowed is True
    assert pace.kind_scale == {"cheap": 1.0, "walk": 1.0, "heavy": 1.0}
    assert pace.confidence == "measured"


def test_all_inputs_unreadable_returns_static_normal_unknown():
    blank = {"volumes": None, "ram_free_gb": None, "cpu_pct": None,
             "power_mode": None, "on_battery": None, "foreground": None, "now": None}
    pace = decide(blank, cfg(pass_budget_s=123, max_per_pass=7))
    assert pace.level == "normal" and pace.confidence == "unknown"
    assert pace.pass_budget_s == 123 and pace.max_per_pass == 7
    assert pace.reasons == [] and pace.heavy_allowed is True


def test_calm_aggressive_pressure_doubles_within_the_ceiling():
    rows = [{"drive": "D:", "free_gb": 8.0, "tier": "aggressive"}]
    pace = decide(inputs(volumes=rows), cfg())
    assert pace.level == "pressure"
    assert pace.pass_budget_s == 180
    assert pace.kind_scale["walk"] == 2.0 and pace.kind_scale["heavy"] == 2.0
    assert pace.heavy_allowed is True
    assert pace.reasons == ["D: aggressive"]
    assert pace.confidence == "measured"


def test_pressure_beats_busy_for_order_but_aggressive_plus_busy_stays_at_1x():
    rows = [{"drive": "D:", "free_gb": 8.0, "tier": "aggressive"}]
    cases = [{"foreground": ["game"]}, {"power_mode": "gaming"},
             {"power_mode": "paused"}, {"cpu_pct": 95.0},
             {"foreground": ["ide"], "cpu_pct": 40.0}]
    for over in cases:
        pace = decide(inputs(volumes=rows, **over), cfg())
        assert pace.level == "pressure", over            # order and heavy kept
        assert pace.pass_budget_s == 90, over            # but no 2x boost
        assert pace.kind_scale == {"cheap": 1.0, "walk": 1.0, "heavy": 1.0}, over
        assert pace.heavy_allowed is True, over
        assert "D: aggressive" in pace.reasons, over
    game = decide(inputs(volumes=rows, cpu_pct=95.0, foreground=["game"],
                         power_mode="gaming"), cfg())
    assert game.reasons[0] == "D: aggressive" and "game session" in game.reasons


def test_a_critical_volume_still_doubles_even_when_busy():
    rows = [{"drive": "C:", "free_gb": 2.0, "tier": "critical"}]
    pace = decide(inputs(volumes=rows, cpu_pct=95.0, foreground=["game"]), cfg())
    assert pace.level == "pressure" and pace.pass_budget_s == 180
    assert pace.kind_scale["heavy"] == 2.0


def test_pressure_without_a_load_reading_keeps_the_static_budget():
    rows = [{"drive": "C:", "free_gb": 2.0, "tier": "critical"}]
    blank = inputs(volumes=rows, ram_free_gb=None, cpu_pct=None)
    pace = decide(blank, cfg())
    assert pace.level == "pressure" and pace.heavy_allowed is True
    assert pace.pass_budget_s == 90
    assert pace.kind_scale == {"cheap": 1.0, "walk": 1.0, "heavy": 1.0}
    # one load reading is enough to loosen
    assert decide({**blank, "cpu_pct": 10.0}, cfg()).pass_budget_s == 180
    assert decide({**blank, "ram_free_gb": 16.0}, cfg()).pass_budget_s == 180


def test_pressure_critical_ram_still_forbids_heavy():
    rows = [{"drive": "C:", "free_gb": 3.0, "tier": "critical"}]
    pace = decide(inputs(volumes=rows, ram_free_gb=2.0), cfg())
    assert pace.level == "pressure" and pace.heavy_allowed is False
    assert any(r.startswith("ram 2GB") for r in pace.reasons)


def test_a_pressure_tier_is_readable_even_when_free_gb_is_missing():
    rows = [{"drive": "C:", "free_gb": None, "tier": "critical"}]
    blank = {"volumes": rows, "ram_free_gb": None, "cpu_pct": None,
             "power_mode": None, "on_battery": None, "foreground": None, "now": None}
    pace = decide(blank, cfg())
    assert pace.level == "pressure" and pace.confidence == "partial"


def test_pressure_ceiling_stays_below_the_flow_hard_stop():
    pace = decide(inputs(volumes=[{"drive": "D:", "free_gb": 5, "tier": "critical"}]),
                  cfg(pass_budget_s=250, ceiling_s=300))
    assert pace.pass_budget_s == 300
    pace = decide(inputs(volumes=[{"drive": "D:", "free_gb": 5, "tier": "critical"}]),
                  cfg(pass_budget_s=250, ceiling_s=900))
    assert pace.pass_budget_s == 300 and pace.ceiling_s == 300      # hard clamp


def test_busy_from_cpu_power_game_and_low_ram():
    cases = [
        ({"cpu_pct": 70.0}, "cpu 70%"),
        ({"power_mode": "paused"}, "power paused"),
        ({"power_mode": "gaming"}, "power gaming"),
        ({"foreground": ["game"]}, "game session"),
        ({"ram_free_gb": 3.9}, "ram 3.9GB"),
    ]
    for over, reason in cases:
        pace = decide(inputs(**over), cfg())
        assert pace.level == "busy", over
        assert pace.pass_budget_s == 45 and pace.heavy_allowed is False
        assert pace.kind_scale == {"cheap": 0.5, "walk": 0.0, "heavy": 0.0}
        assert any(reason in r for r in pace.reasons), (over, pace.reasons)


def test_work_hours_ide_is_busy_only_when_cpu_is_above_the_quiet_threshold():
    busy = decide(inputs(foreground=["ide"], cpu_pct=40.0), cfg())
    assert busy.level == "busy"
    assert busy.reasons[-2:] == ["work window", "ide session"]
    calm = decide(inputs(foreground=["ide"], cpu_pct=30.0), cfg())
    assert calm.level == "normal"
    outside = decide(inputs(foreground=["ide"], cpu_pct=40.0, now=NIGHT), cfg())
    assert outside.level != "busy"


def test_power_overseer_and_media_are_not_busy_by_themselves():
    pace = decide(inputs(power_mode="overseer", foreground=["media"], cpu_pct=50), cfg())
    assert pace.level == "normal"


def test_quiet_outside_work_hours_scales_budget_and_count():
    pace = decide(inputs(now=NIGHT, foreground=["browser"], cpu_pct=12.0), cfg())
    assert pace.level == "quiet"
    assert pace.pass_budget_s == 180
    assert pace.max_per_pass == 60
    assert pace.kind_scale["walk"] == 2.0
    assert "outside work window" in pace.reasons


def test_quiet_on_a_nonwork_day_and_when_window_is_disabled():
    assert decide(inputs(now=WEEKEND), cfg()).level == "quiet"
    assert decide(inputs(now=WORK), cfg(work_hours="")).level == "quiet"


def test_quiet_requires_readable_foreground_battery_and_volumes():
    for over in ({"foreground": None}, {"on_battery": None},
                 {"volumes": [{"drive": "C:", "free_gb": None, "tier": "ok"}]},
                 {"volumes": [{"drive": "C:", "free_gb": 9, "tier": "housekeeping"}]},
                 {"on_battery": True}, {"foreground": ["ide"]}):
        pace = decide(inputs(now=NIGHT, **over), cfg())
        assert pace.level == "normal", over


def test_none_inputs_remove_dependent_rules_and_confidence_is_partial():
    rows = [{"drive": "C:", "free_gb": None, "tier": "ok"}]
    pace = decide(inputs(volumes=rows, foreground=None, on_battery=None), cfg())
    assert pace.level == "normal" and pace.confidence == "partial"
    assert decide(inputs(cpu_pct=None), cfg()).level in {"normal", "quiet"}


def test_budget_floor_ceiling_and_count_property_table():
    rows = [{"drive": "D:", "free_gb": 5.0, "tier": "aggressive"}]
    cases = [
        # busy never exceeds the static budget, even under the floor
        ({"cpu_pct": 90}, cfg(pass_budget_s=10, floor_s=20), 10),
        ({"cpu_pct": 90}, cfg(pass_budget_s=90, floor_s=20), 45),
        ({"cpu_pct": 90}, cfg(pass_budget_s=30, floor_s=20), 20),
        # pressure/quiet may exceed static, within [floor, ceiling]
        ({"volumes": rows}, cfg(pass_budget_s=2, floor_s=20), 20),
        ({"volumes": rows}, cfg(pass_budget_s=250, ceiling_s=300), 300),
        ({"now": NIGHT}, cfg(pass_budget_s=1000, ceiling_s=300), 300),
        # normal never exceeds static either
        ({"cpu_pct": 50}, cfg(pass_budget_s=10, floor_s=20), 10),
        ({"cpu_pct": 50}, cfg(pass_budget_s=1000, ceiling_s=300), 300),
    ]
    for over, one_cfg, expected in cases:
        pace = decide(inputs(**over), one_cfg)
        assert pace.pass_budget_s == expected, (over, pace)
        assert pace.pass_budget_s <= pace.ceiling_s <= 300
        assert pace.max_per_pass >= 1
    zero_max = decide(inputs(cpu_pct=50), cfg(max_per_pass=0))
    assert zero_max.max_per_pass >= 1


def test_only_pressure_and_quiet_may_exceed_the_static_budget():
    for static in (5, 10, 90):
        for over in ({"cpu_pct": 95.0}, {"cpu_pct": 50.0}, {"foreground": ["game"]},
                     {"power_mode": "paused"}, {"ram_free_gb": 1.0}):
            pace = decide(inputs(**over), cfg(pass_budget_s=static))
            assert pace.level in ("busy", "normal")
            assert pace.pass_budget_s <= static, (static, over, pace.pass_budget_s)


def test_unknown_inputs_return_exactly_the_static_budget_even_below_the_floor():
    blank = {"volumes": None, "ram_free_gb": None, "cpu_pct": None,
             "power_mode": None, "on_battery": None, "foreground": None, "now": None}
    for static in (5, 10, 1000):
        pace = decide(blank, cfg(pass_budget_s=static, floor_s=20, ceiling_s=300))
        assert pace.pass_budget_s == static and pace.confidence == "unknown"


def test_a_static_zero_budget_means_no_cap_and_is_never_turned_into_one():
    for over in ({"cpu_pct": 95.0}, {"now": NIGHT},
                 {"volumes": [{"drive": "C:", "free_gb": 1, "tier": "critical"}]}):
        assert decide(inputs(**over), cfg(pass_budget_s=0)).pass_budget_s == 0


def test_config_hard_clamps_the_ceiling_to_300():
    from agentflow_loop.janitor_pace import MAX_CEILING_S
    assert MAX_CEILING_S == 300
    assert config({"ceiling_s": 5000}, {})["ceiling_s"] == 300
    assert decide(inputs(now=NIGHT), {"pass_budget_s": 280, "ceiling_s": 5000}).ceiling_s == 300


def test_reasons_name_the_rule_that_changed_the_pace():
    pace = decide(inputs(cpu_pct=80), cfg())
    assert isinstance(pace, Pace) and pace.reasons == ["cpu 80%"]
    quiet = decide(inputs(now=NIGHT), cfg())
    assert "volumes ok" in quiet.reasons


def test_a_missing_input_never_loosens_the_pace():
    """Fail closed: dropping any single reading may only keep or reduce the work."""
    full = inputs(now=NIGHT, cpu_pct=10.0)
    assert decide(full, cfg()).level == "quiet"
    for key in ("volumes", "cpu_pct", "foreground", "on_battery", "now"):
        pace = decide({**full, key: None}, cfg())
        assert pace.level == "normal", key
        assert pace.pass_budget_s <= 90 and pace.max_per_pass <= 20, key
        assert pace.confidence in {"partial", "measured"}, key
    # busy evidence stays busy when unrelated readings vanish
    hot = inputs(cpu_pct=95.0)
    for key in ("volumes", "foreground", "on_battery", "ram_free_gb", "power_mode"):
        assert decide({**hot, key: None}, cfg()).level == "busy", key


def test_only_measured_pressure_or_quiet_can_exceed_the_static_budget():
    rows_ok = [{"drive": "C:", "free_gb": 100.0, "tier": "ok"}]
    for now in (WORK, NIGHT, WEEKEND):
        for cpu in (None, 10.0, 50.0, 90.0):
            for fg in (None, [], ["ide"], ["game"]):
                for volumes in (None, rows_ok):
                    pace = decide(inputs(now=now, cpu_pct=cpu, foreground=fg,
                                         volumes=volumes), cfg())
                    if pace.level in ("busy", "normal"):
                        assert pace.pass_budget_s <= 90, (now, cpu, fg, volumes)
                    if pace.level == "quiet":
                        assert cpu is not None and fg is not None and volumes is not None


def test_work_window_bounds_and_overnight_windows():
    edge_in = datetime(2026, 12, 1, 9, 0)
    edge_out = datetime(2026, 12, 1, 17, 0)
    ide = {"foreground": ["ide"], "cpu_pct": 40.0}
    assert decide(inputs(now=edge_in, **ide), cfg()).level == "busy"
    assert decide(inputs(now=edge_out, **ide), cfg()).level != "busy"
    night = cfg(work_hours="22:00-06:00")
    assert decide(inputs(now=datetime(2026, 12, 1, 23, 0), **ide), night).level == "busy"
    assert decide(inputs(now=datetime(2026, 12, 1, 12, 0), **ide), night).level != "busy"


def test_configured_knobs_reach_the_decision_and_ceiling_is_clamped():
    from agentflow_loop.janitor_pace import config_for
    st = type("S", (), {"janitor": {"pace": {"busy_cpu_pct": 50, "work_hours": "",
                                              "ceiling_s": 9999, "floor_s": 5,
                                              "ram_floor_gb": 8}}})()
    got = config_for(st, {"pass_budget_s": 90, "max_per_pass": 20})
    assert got["ceiling_s"] == 300 and got["floor_s"] == 5 and got["work_hours"] == ""
    assert decide(inputs(cpu_pct=55.0), got).level == "busy"
    assert decide(inputs(ram_free_gb=7.0), got).level == "busy"
    assert decide(inputs(cpu_pct=45.0, foreground=["ide"]), got).level == "normal"
