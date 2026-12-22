"""hardware_laptop: the phase-2 laptop row normalisers and findings.

Direct tests for the module split out of hardware_health: synthetic seam
answers only, with the power mode store pointed at tmp_path - no PowerShell,
no powercfg, no nvidia-smi, no WMI.
"""

import json
from types import SimpleNamespace

from agentflow_loop import hardware_laptop as hl, power


def st(tmp_path):
    return SimpleNamespace(state_dir=tmp_path)


def one(findings, fid):
    return [f for f in findings if f["id"] == fid][0]


# --- the row normalisers -------------------------------------------------------


def test_norm_battery_is_fail_soft_and_defaults_the_cycle_count():
    assert hl._norm_battery(None) is None
    assert hl._norm_battery("charged") is None

    out = hl._norm_battery({
        "charge_pct": "87.5", "status": "1.0", "design_mwh": "57488",
        "full_charge_mwh": "unreadable", "battery_health_pct": 88,
        "cycle_count": 0,
    })
    assert out == {"charge_pct": 87.5, "status": 1, "design_mwh": 57488.0,
                   "full_charge_mwh": None, "battery_health_pct": 88.0,
                   "cycle_count": "unknown"}

    # A real count is rendered as text; only a missing/falsey one is unknown.
    assert hl._norm_battery({"cycle_count": 123})["cycle_count"] == "123"


def test_norm_power_line_accepts_only_ac_or_battery():
    assert hl._norm_power_line(" AC ") == "ac"
    assert hl._norm_power_line("Battery") == "battery"
    for raw in (None, "", "ups", 0):
        assert hl._norm_power_line(raw) is None


def test_norm_gpu_is_fail_soft_and_keeps_throttle_reasons_as_text():
    assert hl._norm_gpu(None) is None
    assert hl._norm_gpu("hot") is None

    out = hl._norm_gpu({
        "temperature_c": "87.5", "power_w": "unreadable",
        "clocks_mhz": 1500, "util_pct": "98", "memory_used_mib": None,
        "throttle_reasons": "0x0",
    })
    assert out == {"temperature_c": 87.5, "power_w": None,
                   "clocks_mhz": 1500.0, "util_pct": 98.0,
                   "memory_used_mib": None, "throttle_reasons": "0x0"}
    assert hl._norm_gpu({"throttle_reasons": ""})["throttle_reasons"] is None


def test_norm_chassis_types_keeps_numbers_and_drops_garbage():
    assert hl._norm_chassis(None) is None
    assert hl._norm_chassis("10") is None
    assert hl._norm_chassis([]) is None
    assert hl._norm_chassis(["ten", True]) is None
    assert hl._norm_chassis((8.0, 10, "ten", True, 32)) == [8, 10, 32]


def test_truth_reads_the_on_words_and_everything_else_as_off():
    for word in ("1", "true", "yes", "on", "enabled", "auto", " YES "):
        assert hl._truth(word) is True
    for word in ("0", "false", "no", "off", "disabled", "", "sometimes"):
        assert hl._truth(word) is False
    assert hl._truth(True) is True
    assert hl._truth(2) is True
    assert hl._truth(0) is False


# --- probe evidence and sampling ------------------------------------------------


def test_probes_from_row_reads_presence_not_the_readings():
    probes = hl._probes_from_row(None)
    assert probes.has_battery is False
    assert probes.has_nvidia is False
    assert probes.chassis_types is None

    row = {"battery": {"charge_pct": 50.0}, "gpu": {"temperature_c": 60.0},
           "chassis_types": [10]}
    probes = hl._probes_from_row(row)
    assert probes.has_battery is True
    assert probes.has_nvidia is True
    assert probes.chassis_types == [10]


def test_power_mode_reads_the_store_and_fails_soft(monkeypatch, tmp_path):
    (tmp_path / "power.json").write_text(json.dumps({"mode": "full"}),
                                         encoding="utf-8")
    assert hl._power_mode(st(tmp_path)) == "full"

    def boom(settings):
        raise RuntimeError("power store exploded")

    monkeypatch.setattr(power, "current", boom)
    assert hl._power_mode(st(tmp_path)) is None


def test_sample_laptop_fills_the_normalized_row_and_detects_the_class(tmp_path):
    (tmp_path / "power.json").write_text(json.dumps({"mode": "max"}),
                                         encoding="utf-8")
    answers = {
        "read_battery": {"charge_pct": "87.5", "status": "1",
                         "design_mwh": 57488, "full_charge_mwh": 50481,
                         "battery_health_pct": 88, "cycle_count": 123},
        "read_power_line": " AC ",
        "read_nvidia": {"temperature_c": "60", "power_w": 35,
                        "throttle_reasons": "0x0"},
        "read_chassis_types": (10, True),
        "read_charge_limit": 80,
    }
    calls = []

    def probe(name, *args):
        calls.append((name, args))
        return answers.get(name)

    row = {"existing": "kept"}
    hl.sample_laptop(row, st(tmp_path), probe)

    assert row["existing"] == "kept"
    assert row["battery"]["charge_pct"] == 87.5
    assert row["battery"]["status"] == 1
    assert row["battery"]["cycle_count"] == "123"
    assert row["power_line"] == "ac"
    assert row["gpu"]["temperature_c"] == 60.0
    assert row["gpu"]["throttle_reasons"] == "0x0"
    assert row["chassis_types"] == [10]
    assert row["charge_limit"] == "80"
    assert row["power_mode"] == "max"
    assert row["device_class"] == "gaming_laptop"
    assert ("read_battery", (tmp_path,)) in calls


def test_sample_laptop_with_absent_seams_is_the_honest_desktop_default(tmp_path):
    def probe(name, *args):
        return None

    row = {}
    hl.sample_laptop(row, st(tmp_path), probe)

    assert row["battery"] is None
    assert row["power_line"] is None
    assert row["gpu"] is None
    assert row["chassis_types"] is None
    assert row["charge_limit"] == "unknown"
    assert row["power_mode"] == "normal"
    assert row["device_class"] == "desktop"


# --- the profile-to-threshold mapping -------------------------------------------


def test_profile_thresholds_maps_the_profile_and_explicit_keys_win():
    prof = SimpleNamespace(
        thermal_warn_c=85, thermal_hot_c=90, disk_free_warn_gb=20,
        disk_free_crit_gb=10, thermal_hot_sustain_minutes=7,
        battery_health_warn_pct=80, require_ac_for_full=True,
        gpu_checks=True)
    defaults = {"zone_temp_warn_c": 75, "zone_temp_fail_c": 88,
                "free_gb_warn": 50, "free_gb_fail": 30,
                "thermal_hot_sustain_minutes": 5,
                "battery_health_warn_pct": None,
                "require_ac_for_full": False, "gpu_checks": False,
                "unrelated": "kept"}

    t = hl.profile_thresholds(
        prof, {"zone_temp_warn_c": 70, "free_gb_fail": 5}, defaults)

    assert t["zone_temp_warn_c"] == 70       # explicit config beats the profile
    assert t["zone_temp_fail_c"] == 90
    assert t["free_gb_warn"] == 20
    assert t["free_gb_fail"] == 5            # explicit config beats the profile
    assert t["thermal_hot_sustain_minutes"] == 7
    assert t["battery_health_warn_pct"] == 80
    assert t["require_ac_for_full"] is True
    assert t["gpu_checks"] is True
    assert t["unrelated"] == "kept"
    assert defaults["zone_temp_warn_c"] == 75       # the input is copied

    t = hl.profile_thresholds(prof, "not a dict", defaults)
    assert t["zone_temp_warn_c"] == 85


# --- laptop_findings -------------------------------------------------------------


def test_battery_health_unknown_warn_boundary_and_no_warn_line():
    t = {"battery_health_warn_pct": 80}

    f = one(hl.laptop_findings({}, t, 85, 90), "battery_health")
    assert f["severity"] == "ok" and "unknown" in f["message"]

    row = {"battery": {"battery_health_pct": 79.9}}
    f = one(hl.laptop_findings(row, t, 85, 90), "battery_health")
    assert f["severity"] == "warn" and "79.9" in f["message"]

    # The line is strict: exactly at it is not under it.
    row = {"battery": {"battery_health_pct": 80}}
    f = one(hl.laptop_findings(row, t, 85, 90), "battery_health")
    assert f["severity"] == "ok" and "80" in f["message"]

    # No configured warning line means a low number still cannot warn.
    row = {"battery": {"battery_health_pct": 10}}
    f = one(hl.laptop_findings(row, {}, 85, 90), "battery_health")
    assert f["severity"] == "ok" and "10" in f["message"]


def test_ac_power_needs_require_ac_a_full_mode_and_battery_power():
    t = {"require_ac_for_full": True}
    for mode in ("full", "max"):
        row = {"power_line": "battery", "power_mode": mode}
        f = one(hl.laptop_findings(row, t, 85, 90), "ac_power")
        assert f["severity"] == "warn" and mode in f["message"]

    ok_rows = [
        ({"power_line": "battery", "power_mode": "full"},
         {"require_ac_for_full": False}),
        ({"power_line": "ac", "power_mode": "full"}, t),
        ({"power_line": "battery", "power_mode": "normal"}, t),
        ({"power_line": None, "power_mode": "full"}, t),
    ]
    for row, thresholds in ok_rows:
        f = one(hl.laptop_findings(row, thresholds, 85, 90), "ac_power")
        assert f["severity"] == "ok"


def test_gpu_thermal_is_profile_gated_and_the_lines_are_inclusive():
    t = {"gpu_checks": True}

    f = one(hl.laptop_findings({}, t, 85, 90), "gpu_thermal")
    assert f["severity"] == "ok" and "unknown" in f["message"]

    cases = [(84.9, "ok"), (85.0, "warn"), (89.9, "warn"),
             (90.0, "fail"), (95.0, "fail")]
    for temp, severity in cases:
        row = {"gpu": {"temperature_c": temp}}
        f = one(hl.laptop_findings(row, t, 85, 90), "gpu_thermal")
        assert f["severity"] == severity
        assert f"{temp:g}" in f["message"]

    row = {"gpu": {"temperature_c": 95.0}}
    findings = hl.laptop_findings(row, {"gpu_checks": False}, 85, 90)
    assert all(f["id"] != "gpu_thermal" for f in findings)
