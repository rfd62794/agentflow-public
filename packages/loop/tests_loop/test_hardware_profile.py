"""hardware_profile + the phase-2 laptop seams
(Hardware_Device_Profiles_Directive).

detect_class/resolve are pure over an injected probes namespace; the health
sampler carries the same readings through injected seams - no PowerShell, no
powercfg, no nvidia-smi, no WMI anywhere in these tests.
"""

import ast
import dataclasses
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import (config, doctor, hardware_health as hh,
                            hardware_health_io as hio,
                            hardware_profile as hp)

NOW = datetime(2026, 10, 12, 12, 0, 0).astimezone()

LAPTOP_BATTERY = {"charge_pct": 87.0, "status": 1, "design_mwh": 57488,
                  "full_charge_mwh": 50481, "battery_health_pct": 88,
                  "cycle_count": "unknown"}


def probes(has_battery=None, has_nvidia=None, chassis_types=None):
    """detect_class's injected evidence: absent unless a test sets it."""
    return SimpleNamespace(has_battery=has_battery, has_nvidia=has_nvidia,
                           chassis_types=chassis_types)


def st(tmp_path, hardware=None):
    return SimpleNamespace(state_dir=tmp_path, hardware=hardware or {})


def seams(**kw):
    """Synthetic seams: a desktop-like host (no battery, no nvidia, no
    portable chassis); each key overrides one reader."""
    base = dict(
        read_thermal_zones=lambda: [28.0],
        read_cpu_performance=lambda: {"performance_pct": 107.0,
                                      "load_pct": 25.0},
        read_physical_disks=lambda: [{"name": "TestDrive", "health": "Healthy",
                                      "operational": "OK", "media": "SSD",
                                      "size_gb": 465.0}],
        read_volumes=lambda: [{"drive": "C:", "free_gb": 400.0}],
        read_event_counts=lambda hours: {},
        read_uptime_and_last_boot=lambda: {
            "last_boot": "2026-10-12T01:00:00+00:00", "uptime_h": 11.0},
        read_fan_count=lambda: 0,
        read_battery=lambda *_: None,
        read_power_line=lambda: None,
        read_nvidia=lambda: None,
        read_chassis_types=lambda: None,
        read_charge_limit=lambda: "unknown",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def laptop_seams(**kw):
    """A laptop fixture: the Devbox 5's numbers - a battery that answers, AC
    power, a portable chassis. Pass read_nvidia for the gaming class."""
    base = dict(read_battery=lambda *_: dict(LAPTOP_BATTERY),
                read_power_line=lambda: "ac",
                read_chassis_types=lambda: [10])
    base.update(kw)
    return seams(**base)


def _by_id(findings):
    out = {}
    for f in findings:
        out.setdefault(f["id"], []).append(f)
    return out


# --- detect_class ---------------------------------------------------------------

def test_detect_battery_only_is_laptop():
    assert hp.detect_class(probes(has_battery=True)) == "laptop"


def test_detect_battery_plus_nvidia_is_gaming_laptop():
    assert hp.detect_class(probes(has_battery=True, has_nvidia=True)) \
        == "gaming_laptop"


def test_detect_chassis_type_only_is_laptop_family():
    for chassis in (8, 9, 10, 14, 31, 32):
        assert hp.detect_class(probes(chassis_types=[chassis])) == "laptop"
    assert hp.detect_class(probes(chassis_types=[10], has_nvidia=True)) \
        == "gaming_laptop"
    assert hp.detect_class(probes(chassis_types=[3, 4])) == "desktop"


def test_detect_nothing_is_desktop():
    assert hp.detect_class(probes()) == "desktop"
    assert hp.detect_class(None) == "desktop"
    assert hp.detect_class(SimpleNamespace()) == "desktop"


def test_detect_garbage_probes_count_as_absent():
    garbage = probes(has_battery="yes", has_nvidia=[1],
                     chassis_types="notebook")
    assert hp.detect_class(garbage) == "desktop"
    assert hp.detect_class(probes(chassis_types=["ten", None, True])) \
        == "desktop"
    assert hp.detect_class(probes(chassis_types={"a": 10})) == "desktop"


def test_detect_a_battery_count_counts_as_present():
    assert hp.detect_class(probes(has_battery=1)) == "laptop"
    assert hp.detect_class(probes(has_battery=0)) == "desktop"


# --- resolve: the override and the merge -----------------------------------------

def test_resolve_valid_override_wins_over_detection():
    p = hp.resolve(st(Path("x"), hardware={"device_class": "laptop"}),
                   probes())
    assert p.device_class == "laptop" and p.source == "config"
    p = hp.resolve(st(Path("x"), hardware={"device_class": "desktop"}),
                   probes(has_battery=True, has_nvidia=True))
    assert p.device_class == "desktop" and p.source == "config"


def test_resolve_invalid_override_falls_back_with_a_note():
    p = hp.resolve(st(Path("x"), hardware={"device_class": "server"}),
                   probes(has_battery=True))
    assert p.device_class == "laptop" and p.source == "detected"
    assert any("device_class" in n and "server" in n for n in p.notes)


def test_resolve_explicit_keys_beat_the_profile_values():
    s = st(Path("x"), hardware={"device_class": "laptop",
                                "thermal_warn_c": 70,
                                "disk_free_crit_gb": 5,
                                "require_ac_for_full": False})
    p = hp.resolve(s, probes(has_battery=True, has_nvidia=True))
    assert p.device_class == "laptop"           # config wins over detection too
    assert p.thermal_warn_c == 70 and p.disk_free_crit_gb == 5
    assert p.require_ac_for_full is False
    assert p.thermal_hot_c == 90 and p.disk_free_warn_gb == 20  # untouched


def test_resolve_a_bad_explicit_value_keeps_the_profile_value():
    s = st(Path("x"), hardware={"device_class": "laptop",
                                "thermal_warn_c": "hot"})
    p = hp.resolve(s, probes())
    assert p.thermal_warn_c == 85
    assert any("thermal_warn_c" in n for n in p.notes)


def test_resolve_detects_gaming_laptop_from_probes():
    p = hp.resolve(st(Path("x")),
                   probes(has_battery=True, has_nvidia=True))
    assert p.device_class == "gaming_laptop" and p.source == "detected"
    assert p.gpu_checks is True


def test_profile_is_frozen():
    p = hp.resolve(st(Path("x")), probes())
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.device_class = "laptop"


# --- the PROFILES table -----------------------------------------------------------

EXPECTED = {
    "desktop": dict(thermal_warn_c=80, thermal_hot_c=90,
                    thermal_hot_sustain_minutes=5, auto_rest=False,
                    rest_power_mode="low", rest_cooldown_minutes=20,
                    battery_health_warn_pct=None, require_ac_for_full=False,
                    quiet_hours="", max_concurrent_agents=None,
                    route_heavy_verify_to_desktops=False,
                    disk_free_warn_gb=50, disk_free_crit_gb=20,
                    gpu_checks=False, long_runs_allowed=True),
    "laptop": dict(thermal_warn_c=85, thermal_hot_c=90,
                   thermal_hot_sustain_minutes=5, auto_rest=False,
                   rest_power_mode="low", rest_cooldown_minutes=20,
                   battery_health_warn_pct=80, require_ac_for_full=True,
                   quiet_hours="22:00-07:00", max_concurrent_agents=2,
                   route_heavy_verify_to_desktops=True,
                   disk_free_warn_gb=20, disk_free_crit_gb=10,
                   gpu_checks=False, long_runs_allowed=False),
    "gaming_laptop": dict(thermal_warn_c=85, thermal_hot_c=90,
                          thermal_hot_sustain_minutes=5, auto_rest=False,
                          rest_power_mode="low", rest_cooldown_minutes=20,
                          battery_health_warn_pct=80, require_ac_for_full=True,
                          quiet_hours="22:00-07:00", max_concurrent_agents=2,
                          route_heavy_verify_to_desktops=True,
                          disk_free_warn_gb=20, disk_free_crit_gb=10,
                          gpu_checks=True, long_runs_allowed=False),
}


def test_the_profile_table_pins_every_directive_value():
    assert set(hp.PROFILES) == set(EXPECTED)
    for cls, expected in EXPECTED.items():
        assert hp.PROFILES[cls] == expected
        p = hp.resolve(st(Path("x"), hardware={"device_class": cls}), probes())
        for key, value in expected.items():
            assert getattr(p, key) == value


# --- battery numbers, the honest unknowns -----------------------------------------

def test_battery_health_computes_from_the_report_numbers():
    # the Devbox 5 fixture: design 57,488 mWh, full-charge 50,481 mWh -> 88
    assert hio.battery_health_pct(57488, 50481) == 88
    assert hio.battery_health_pct(0, 100) is None
    assert hio.battery_health_pct(None, None) is None
    assert hio.battery_health_pct("junk", 5) is None


def test_cycle_count_and_charge_limit_render_unknown(tmp_path):
    row = hh.sample(st(tmp_path), laptop_seams(), NOW)
    assert row["battery"]["battery_health_pct"] == 88
    assert row["battery"]["cycle_count"] == "unknown"
    assert row["charge_limit"] == "unknown"
    assert hio.read_charge_limit() == "unknown"
    # a seam that leaves cycle_count out still renders the honest string
    row = hh.sample(st(tmp_path), seams(
        read_battery=lambda *_: {"charge_pct": 50.0}), NOW)
    assert row["battery"]["cycle_count"] == "unknown"


# --- the profile through sample/assess ---------------------------------------------

def test_the_sample_records_the_detected_class_and_probe_evidence(tmp_path):
    row = hh.sample(st(tmp_path), laptop_seams(
        read_nvidia=lambda: {"temperature_c": 50.0}), NOW)
    assert row["device_class"] == "gaming_laptop"
    assert row["chassis_types"] == [10]
    assert row["power_line"] == "ac"
    prof = hh.profile(st(tmp_path), row)
    assert prof.device_class == "gaming_laptop" and prof.source == "detected"


def test_the_profile_moves_the_thermal_and_disk_lines(tmp_path):
    laptop = st(tmp_path / "l", hardware={"device_class": "laptop"})
    desk = st(tmp_path / "d")
    # 82 C: under a laptop's 85 line, over a desktop's 80
    row = hh.sample(laptop, seams(read_thermal_zones=lambda: [82.0]), NOW)
    assert _by_id(hh.assess(row, hh.thresholds(laptop, row)))[
        "thermal_zones"][0]["severity"] == "ok"
    row = hh.sample(desk, seams(read_thermal_zones=lambda: [82.0]), NOW)
    assert _by_id(hh.assess(row, hh.thresholds(desk, row)))[
        "thermal_zones"][0]["severity"] == "warn"
    # 30 GB free: over a laptop's 20 warn line, under a desktop's 50
    vol = [{"drive": "C:", "free_gb": 30.0}]
    row = hh.sample(laptop, seams(read_volumes=lambda: vol), NOW)
    assert _by_id(hh.assess(row, hh.thresholds(laptop, row)))[
        "free_gb"][0]["severity"] == "ok"
    row = hh.sample(desk, seams(read_volumes=lambda: vol), NOW)
    assert _by_id(hh.assess(row, hh.thresholds(desk, row)))[
        "free_gb"][0]["severity"] == "warn"


def test_old_spellings_still_override_the_profile(tmp_path):
    s = st(tmp_path, hardware={"device_class": "laptop",
                               "zone_temp_warn_c": 40})
    t = hh.thresholds(s)
    assert t["zone_temp_warn_c"] == 40     # the explicit old name wins
    assert t["free_gb_warn"] == 20         # untouched: the laptop profile value


# --- the new findings ---------------------------------------------------------------

def test_battery_health_warns_under_the_profile_line(tmp_path):
    s = st(tmp_path, hardware={"device_class": "laptop"})
    row = hh.sample(s, laptop_seams(read_battery=lambda *_: {
        "charge_pct": 40.0, "status": 1, "design_mwh": 57488,
        "full_charge_mwh": 30000, "battery_health_pct": 52}), NOW)
    f = _by_id(hh.assess(row, hh.thresholds(s, row)))["battery_health"][0]
    assert f["severity"] == "warn" and "52" in f["message"]


def test_battery_health_ok_and_unknown(tmp_path):
    s = st(tmp_path, hardware={"device_class": "laptop"})
    row = hh.sample(s, laptop_seams(), NOW)
    f = _by_id(hh.assess(row, hh.thresholds(s, row)))["battery_health"][0]
    assert f["severity"] == "ok" and "88" in f["message"]
    row = hh.sample(st(tmp_path / "d"), seams(), NOW)
    f = _by_id(hh.assess(row, hh.thresholds(st(tmp_path / "d"), row)))[
        "battery_health"][0]
    assert f["severity"] == "ok" and "unknown" in f["message"]


def test_ac_power_warns_when_full_on_battery(tmp_path):
    s = st(tmp_path, hardware={"device_class": "laptop"})
    (tmp_path / "power.json").write_text(json.dumps({"mode": "full"}),
                                         encoding="utf-8")
    row = hh.sample(s, laptop_seams(read_power_line=lambda: "battery"), NOW)
    assert row["power_mode"] == "full"
    f = _by_id(hh.assess(row, hh.thresholds(s, row)))["ac_power"][0]
    assert f["severity"] == "warn" and "battery" in f["message"]


def test_ac_power_ok_on_ac_or_on_a_lower_mode(tmp_path):
    s = st(tmp_path, hardware={"device_class": "laptop"})
    (tmp_path / "power.json").write_text(json.dumps({"mode": "full"}),
                                         encoding="utf-8")
    row = hh.sample(s, laptop_seams(read_power_line=lambda: "ac"), NOW)
    assert _by_id(hh.assess(row, hh.thresholds(s, row)))[
        "ac_power"][0]["severity"] == "ok"
    # on battery but not in a full-power mode: no warn
    quiet = st(tmp_path / "q", hardware={"device_class": "laptop"})
    row = hh.sample(quiet, laptop_seams(read_power_line=lambda: "battery"),
                    NOW)
    assert _by_id(hh.assess(row, hh.thresholds(quiet, row)))[
        "ac_power"][0]["severity"] == "ok"
    # a desktop profile never asks for AC
    row = hh.sample(st(tmp_path / "d"), seams(), NOW)
    assert _by_id(hh.assess(row, hh.thresholds(st(tmp_path / "d"), row)))[
        "ac_power"][0]["severity"] == "ok"


def test_gpu_thermal_only_when_the_profile_checks(tmp_path):
    gaming = st(tmp_path, hardware={"device_class": "gaming_laptop"})
    hot = seams(read_nvidia=lambda: {"temperature_c": 87.0, "power_w": 55.0,
                                     "clocks_mhz": 1500.0, "util_pct": 98.0,
                                     "memory_used_mib": 4096.0,
                                     "throttle_reasons": "0x0"})
    row = hh.sample(gaming, hot, NOW)
    f = _by_id(hh.assess(row, hh.thresholds(gaming, row)))["gpu_thermal"][0]
    assert f["severity"] == "warn" and "87" in f["message"]
    row = hh.sample(gaming, seams(
        read_nvidia=lambda: {"temperature_c": 91.0}), NOW)
    assert _by_id(hh.assess(row, hh.thresholds(gaming, row)))[
        "gpu_thermal"][0]["severity"] == "fail"
    row = hh.sample(gaming, seams(
        read_nvidia=lambda: {"temperature_c": 60.0}), NOW)
    assert _by_id(hh.assess(row, hh.thresholds(gaming, row)))[
        "gpu_thermal"][0]["severity"] == "ok"
    # a missing read is unknown, never a fail
    row = hh.sample(gaming, seams(), NOW)
    f = _by_id(hh.assess(row, hh.thresholds(gaming, row)))["gpu_thermal"][0]
    assert f["severity"] == "ok" and "unknown" in f["message"]
    # a plain laptop asks for no gpu findings at all
    laptop = st(tmp_path / "l", hardware={"device_class": "laptop"})
    row = hh.sample(laptop, hot, NOW)
    assert "gpu_thermal" not in _by_id(
        hh.assess(row, hh.thresholds(laptop, row)))


# --- the [hardware] config keys -----------------------------------------------------

def _good_toml(tmp_path) -> str:
    """The minimum valid agentflow.toml (same shape test_hardware_health uses)."""
    return (f'[install]\nname = "test"\n'
            f'workspace = "{(tmp_path / "ws").as_posix()}"\n'
            f'state_dir = "{(tmp_path / "state").as_posix()}"\n'
            '[approvers]\nhumans = ["robert"]\n'
            '[accounts.claude]\nauth_method = "cli"\norg_id = "o"\n'
            '[accounts.devin]\nteam_id = "t"\n')


def test_a_config_with_every_new_hardware_key_loads(tmp_path):
    path = tmp_path / "agentflow.toml"
    path.write_text(_good_toml(tmp_path) + (
        '\n[hardware]\ndevice_class = "laptop"\n'
        'thermal_warn_c = 85\nthermal_hot_c = 90\n'
        'thermal_hot_sustain_minutes = 5\nauto_rest = true\n'
        'rest_power_mode = "low"\nrest_cooldown_minutes = 20\n'
        'battery_health_warn_pct = 80\nrequire_ac_for_full = true\n'
        'quiet_hours = "22:00-07:00"\nmax_concurrent_agents = 2\n'
        'route_heavy_verify_to_desktops = true\n'
        'disk_free_warn_gb = 20\ndisk_free_crit_gb = 10\n'
        'gpu_checks = true\nlong_runs_allowed = false\n'),
        encoding="utf-8")
    s = config.load(path)
    assert s.config_warnings == ()
    assert s.hardware["device_class"] == "laptop"
    assert s.hardware["gpu_checks"] is True
    assert s.hardware["quiet_hours"] == "22:00-07:00"


def test_an_old_style_hardware_config_still_loads(tmp_path):
    path = tmp_path / "agentflow.toml"
    path.write_text(_good_toml(tmp_path) +
                    '\n[hardware]\nzone_temp_warn_c = 70\nfree_gb_warn = 60\n'
                    'enabled = false\ninterval_minutes = 30\n',
                    encoding="utf-8")
    s = config.load(path)
    assert s.config_warnings == ()
    assert s.hardware["zone_temp_warn_c"] == 70
    assert s.hardware["enabled"] is False


def test_a_typoed_hardware_key_gets_a_did_you_mean(tmp_path):
    path = tmp_path / "agentflow.toml"
    path.write_text(_good_toml(tmp_path) + '\n[hardware]\nthermal_warn = 85\n',
                    encoding="utf-8")
    with pytest.raises(config.ConfigError,
                       match="did you mean 'thermal_warn_c'"):
        config.load(path)


def test_an_unknown_hardware_key_warns_without_bricking(tmp_path):
    """A key newer than this code is a doctor warning, never a load refusal -
    the [mailbox] watch lesson the strict validator encodes."""
    path = tmp_path / "agentflow.toml"
    path.write_text(_good_toml(tmp_path) +
                    '\n[hardware]\nzqxw_future = 1\n', encoding="utf-8")
    s = config.load(path)
    assert any("unknown key 'zqxw_future' in [hardware] ignored"
               in w for w in s.config_warnings)


# --- the doctor rows ------------------------------------------------------------------

def test_doctor_rows_on_a_laptop_fixture(tmp_path):
    s = st(tmp_path)
    hh.record(s, laptop_seams(), NOW)
    rows = doctor._hardware_profile_checks(s)
    msgs = [m for _ok, m in rows]
    assert all(ok for ok, _m in rows)          # unknown never fails
    assert any(m.startswith("hardware: profile: laptop (detected)")
               for m in msgs)
    assert any(m.startswith("hardware: battery:") and "88%" in m
               for m in msgs)
    assert any(m.startswith("hardware: charge_limit: unknown (vendor UI only)")
               for m in msgs)
    # and _classify gives each its own check id
    assert doctor._classify("hardware: profile: laptop (detected)", 1)[0] \
        == "hardware.profile"
    assert doctor._classify("hardware: battery: health 88% - power ac", 1)[0] \
        == "hardware.battery"
    assert doctor._classify("hardware: charge_limit: unknown (x)", 1)[0] \
        == "hardware.charge_limit"


def test_doctor_rows_on_a_desktop_fixture_show_no_battery(tmp_path):
    s = st(tmp_path)
    hh.record(s, seams(), NOW)
    rows = doctor._hardware_profile_checks(s)
    msgs = [m for _ok, m in rows]
    assert all(ok for ok, _m in rows)
    assert any(m.startswith("hardware: profile: desktop") for m in msgs)
    assert not any(m.startswith("hardware: battery:") for m in msgs)
    assert any(m.startswith("hardware: charge_limit:") for m in msgs)


def test_doctor_rows_follow_a_config_override(tmp_path):
    s = st(tmp_path, hardware={"device_class": "laptop"})
    hh.record(s, seams(), NOW)        # desktop evidence; the override wins
    msgs = [m for _ok, m in doctor._hardware_profile_checks(s)]
    assert any("laptop (config)" in m for m in msgs)
    # laptop-family shows the battery row even with no battery read - ok,
    # never a fail
    assert any(m.startswith("hardware: battery:") and "unknown" in m
               for m in msgs)


def test_doctor_profile_row_carries_the_invalid_override_note(tmp_path):
    s = st(tmp_path, hardware={"device_class": "server"})
    hh.record(s, laptop_seams(), NOW)
    msgs = [m for _ok, m in doctor._hardware_profile_checks(s)]
    assert any("laptop (detected)" in m and "device_class" in m
               for m in msgs)


# --- the module's own contract ---------------------------------------------------------

def test_hardware_profile_imports_no_io_at_import_time():
    """The resolver is pure: no hardware_health_io, subprocess, ctypes or
    power import anywhere in its source - the probes arrive already read."""
    banned = {"hardware_health_io", "subprocess", "ctypes", "power"}
    tree = ast.parse(Path(hp.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        assert not any(n.rsplit(".", 1)[-1] in banned for n in names)
