"""hardware_health: the unprivileged host wear-and-heat sampler
(Hardware_Health_Sensors_Directive, phase 1).

Every OS read sits behind the `seams` namespace, so these run on synthetic
readings - no PowerShell, no real event log, no ctypes. Hostile seams (raising
readers, garbage returns) must produce "unknown" and ok findings, never an
exception and never a fail.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import config, doctor, hardware_health as hh, ledgers, levels

NOW = datetime(2026, 10, 12, 12, 0, 0).astimezone()

EVENTS_ZERO = {
    "Microsoft-Windows-Kernel-Power/41": 0,
    "EventLog/6008": 0,
    "Microsoft-Windows-WHEA-Logger/*": 0,
    "disk/7": 0,
    "disk/11": 0,
    "disk/51": 0,
    "disk/55": 0,
    "disk/129": 0,
    "disk/153": 0,
    "Microsoft-Windows-Kernel-Processor-Power/37": 0,
    "Microsoft-Windows-Kernel-Processor-Power/55": 0,
}


def seams(**kw):
    """A seams namespace over synthetic readings - each key overrides one of
    the seven readers."""
    base = dict(
        read_thermal_zones=lambda: [28.0, 30.0],
        read_cpu_performance=lambda: {"performance_pct": 107.0,
                                      "load_pct": 25.0},
        read_physical_disks=lambda: [{"name": "TestDrive", "health": "Healthy",
                                      "operational": "OK", "media": "SSD",
                                      "size_gb": 465.0}],
        read_volumes=lambda: [{"drive": "C:", "free_gb": 400.0}],
        read_event_counts=lambda hours: dict(EVENTS_ZERO),
        read_uptime_and_last_boot=lambda: {
            "last_boot": "2026-10-12T01:00:00+00:00", "uptime_h": 11.0},
        read_fan_count=lambda: 0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def st(tmp_path, hardware=None):
    return SimpleNamespace(state_dir=tmp_path, hardware=hardware or {})


def _write_rows(tmp_path, *rows, start=NOW):
    """Append pre-built rows to the ledger the way record() would."""
    for i, row in enumerate(rows):
        ledgers.append(tmp_path, hh.LEDGER_NAME, dict(row),
                       now=start + timedelta(minutes=i))


def _by_id(findings):
    out = {}
    for f in findings:
        out.setdefault(f["id"], []).append(f)
    return out


# --- sample / record ------------------------------------------------------------


def test_sample_builds_the_row_from_the_seams(tmp_path):
    row = hh.sample(st(tmp_path), seams(), NOW)
    assert row["zones_c"] == {"zone0": 28.0, "zone1": 30.0}
    assert row["cpu_perf_pct"] == 107.0 and row["cpu_load_pct"] == 25.0
    assert row["disks"][0]["health"] == "Healthy"
    assert row["volumes"] == [{"drive": "C:", "free_gb": 400.0}]
    assert row["events_7d"]["Microsoft-Windows-Kernel-Power/41"] == 0
    assert row["unexpected_or_power_cut_7d"] == 0
    assert row["uptime_h"] == 11.0 and row["fans"] == 0
    assert row["throttle_streak"] == 0


def test_record_appends_one_stamped_line_to_the_ledger(tmp_path):
    row = hh.record(st(tmp_path), seams(), NOW)
    lines = (tmp_path / "hardware-health.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 1
    written = json.loads(lines[0])
    assert written["v"] == 1
    assert written["ts"].startswith(NOW.date().isoformat())
    assert written["zones_c"] == row["zones_c"]
    assert hh.latest(st(tmp_path))["zones_c"] == row["zones_c"]


def test_the_registry_entry_matches_the_writer_literal(tmp_path):
    entry = ledgers.ledger("hardware-health")
    assert entry.relpath == "hardware-health.jsonl" == hh.SAMPLES_FILENAME
    assert entry.retention_days == 30
    assert entry.owner_module == "agentflow_loop.hardware_health"


# --- hostile seams: unknown, never an exception, never a fail --------------------


def _explode():
    def boom(*a, **k):
        raise RuntimeError("boom")
    return SimpleNamespace(**{name: boom for name in (
        "read_thermal_zones", "read_cpu_performance", "read_physical_disks",
        "read_volumes", "read_event_counts", "read_uptime_and_last_boot",
        "read_fan_count")})


def test_every_reader_raising_yields_unknown_and_all_ok(tmp_path):
    row = hh.sample(st(tmp_path), _explode(), NOW)
    assert row["zones_c"] is None and row["cpu_perf_pct"] is None
    assert row["disks"] is None and row["volumes"] is None
    assert row["events_7d"] is None
    assert row["unexpected_or_power_cut_7d"] is None
    assert row["uptime_h"] is None and row["fans"] is None
    findings = hh.assess(row, hh.thresholds(st(tmp_path)))
    assert findings and all(f["severity"] == "ok" for f in findings)
    assert any("unknown" in f["message"] for f in findings)


def test_garbage_returns_yield_unknown_not_a_fail(tmp_path):
    garbage = SimpleNamespace(
        read_thermal_zones=lambda: "hot",
        read_cpu_performance=lambda: {"performance_pct": "fast"},
        read_physical_disks=lambda: {"C:": "ok"},
        read_volumes=lambda: [42],
        read_event_counts=lambda hours: [1, 2],
        read_uptime_and_last_boot=lambda: "yesterday",
        read_fan_count=lambda: "a few",
    )
    row = hh.sample(st(tmp_path), garbage, NOW)
    assert row["zones_c"] is None and row["cpu_perf_pct"] is None
    assert row["disks"] is None and row["volumes"] is None
    findings = hh.assess(row, hh.thresholds(st(tmp_path)))
    assert all(f["severity"] == "ok" for f in findings)


def test_a_missing_seam_altogether_reads_unknown(tmp_path):
    row = hh.sample(st(tmp_path), SimpleNamespace(), NOW)
    assert row["zones_c"] is None
    assert all(f["severity"] == "ok"
               for f in hh.assess(row, hh.thresholds(st(tmp_path))))


# --- thresholds, one per finding id -----------------------------------------------


def test_thermal_zones_warn_then_fail(tmp_path):
    t = hh.thresholds(st(tmp_path))
    row = hh.sample(st(tmp_path), seams(
        read_thermal_zones=lambda: [28.0, 81.0]), NOW)
    hot = _by_id(hh.assess(row, t))["thermal_zones"]
    assert [f["severity"] for f in hot] == ["warn"] and "zone1" in hot[0]["message"]
    assert "CPU temperature" not in hot[0]["message"]   # a board zone, never that
    assert "not the CPU package" in hot[0]["message"]
    row = hh.sample(st(tmp_path), seams(
        read_thermal_zones=lambda: [95.0]), NOW)
    hot = _by_id(hh.assess(row, t))["thermal_zones"]
    assert hot[0]["severity"] == "fail"
    row = hh.sample(st(tmp_path), seams(), NOW)
    assert _by_id(hh.assess(row, t))["thermal_zones"][0]["severity"] == "ok"


def test_thermal_zones_respect_configured_lines(tmp_path):
    t = hh.thresholds(st(tmp_path, hardware={"zone_temp_warn_c": 40}))
    row = hh.sample(st(tmp_path), seams(
        read_thermal_zones=lambda: [50.0]), NOW)
    assert _by_id(hh.assess(row, t))["thermal_zones"][0]["severity"] == "warn"


def test_free_gb_warn_then_fail(tmp_path):
    t = hh.thresholds(st(tmp_path))
    row = hh.sample(st(tmp_path), seams(
        read_volumes=lambda: [{"drive": "C:", "free_gb": 400.0},
                              {"drive": "D:", "free_gb": 30.0}]), NOW)
    low = _by_id(hh.assess(row, t))["free_gb"]
    assert [f["severity"] for f in low] == ["warn"] and "D:" in low[0]["message"]
    row = hh.sample(st(tmp_path), seams(
        read_volumes=lambda: [{"drive": "C:", "free_gb": 10.0}]), NOW)
    assert _by_id(hh.assess(row, t))["free_gb"][0]["severity"] == "fail"


def test_disk_health_warn_and_fail(tmp_path):
    t = hh.thresholds(st(tmp_path))
    row = hh.sample(st(tmp_path), seams(read_physical_disks=lambda: [
        {"name": "A", "health": "Warning", "operational": "OK",
         "media": "SSD", "size_gb": 100.0}]), NOW)
    assert _by_id(hh.assess(row, t))["disk_health"][0]["severity"] == "warn"
    row = hh.sample(st(tmp_path), seams(read_physical_disks=lambda: [
        {"name": "B", "health": "Unhealthy", "operational": "Degraded",
         "media": "HDD", "size_gb": 500.0}]), NOW)
    assert _by_id(hh.assess(row, t))["disk_health"][0]["severity"] == "fail"


def test_unexpected_shutdowns_warn_with_the_power_cut_wording(tmp_path):
    t = hh.thresholds(st(tmp_path))
    events = dict(EVENTS_ZERO, **{"Microsoft-Windows-Kernel-Power/41": 1})
    row = hh.sample(st(tmp_path), seams(
        read_event_counts=lambda hours: events), NOW)
    f = _by_id(hh.assess(row, t))["unexpected_shutdowns"][0]
    assert f["severity"] == "warn"
    assert "unexpected or power-cut" in f["message"]
    # EventLog 6008 counts toward the same total; the warn line is >= 1
    events = dict(EVENTS_ZERO, **{"EventLog/6008": 1})
    row = hh.sample(st(tmp_path), seams(
        read_event_counts=lambda hours: events), NOW)
    assert _by_id(hh.assess(row, t))["unexpected_shutdowns"][0]["severity"] == "warn"
    # zero is quiet
    row = hh.sample(st(tmp_path), seams(), NOW)
    assert _by_id(hh.assess(row, t))["unexpected_shutdowns"][0]["severity"] == "ok"


def test_hardware_errors_warn_on_whea_or_disk_events(tmp_path):
    t = hh.thresholds(st(tmp_path))
    row = hh.sample(st(tmp_path), seams(
        read_event_counts=lambda hours: dict(
            EVENTS_ZERO, **{"Microsoft-Windows-WHEA-Logger/*": 2})), NOW)
    assert _by_id(hh.assess(row, t))["hardware_errors"][0]["severity"] == "warn"
    row = hh.sample(st(tmp_path), seams(
        read_event_counts=lambda hours: dict(EVENTS_ZERO, **{"disk/129": 3})),
        NOW)
    assert _by_id(hh.assess(row, t))["hardware_errors"][0]["severity"] == "warn"


def test_cpu_throttle_needs_three_consecutive_loaded_low_samples(tmp_path):
    st_ = st(tmp_path)
    t = hh.thresholds(st_)
    throttling = seams(read_cpu_performance=lambda: {
        "performance_pct": 80.0, "load_pct": 70.0})
    # two samples under the line: still ok
    hh.record(st_, throttling, NOW)
    hh.record(st_, throttling, NOW + timedelta(hours=1))
    row = hh.sample(st_, throttling, NOW + timedelta(hours=2))
    assert row["throttle_streak"] == 3
    f = _by_id(hh.assess(row, t))["cpu_throttle"][0]
    assert f["severity"] == "warn" and "3 consecutive" in f["message"]


def test_cpu_throttle_stays_ok_at_two_and_resets_on_a_clear(tmp_path):
    st_ = st(tmp_path)
    t = hh.thresholds(st_)
    throttling = seams(read_cpu_performance=lambda: {
        "performance_pct": 80.0, "load_pct": 70.0})
    hh.record(st_, throttling, NOW)
    row = hh.record(st_, throttling, NOW + timedelta(hours=1))
    assert row["throttle_streak"] == 2
    assert _by_id(hh.assess(row, t))["cpu_throttle"][0]["severity"] == "ok"
    # a fully read sample under the line breaks the run
    row = hh.record(st_, seams(), NOW + timedelta(hours=2))
    assert row["throttle_streak"] == 0


def test_cpu_throttle_needs_the_load_and_an_unknown_sample_is_neutral(tmp_path):
    st_ = st(tmp_path)
    # perf low but load low too: not throttling, and it clears the run
    low_idle = seams(read_cpu_performance=lambda: {
        "performance_pct": 80.0, "load_pct": 10.0})
    row = hh.record(st_, low_idle, NOW)
    assert row["throttle_streak"] == 0
    # an unknown read is neither for nor against - it neither counts nor resets
    throttling = seams(read_cpu_performance=lambda: {
        "performance_pct": 80.0, "load_pct": 70.0})
    blind = seams(read_cpu_performance=lambda: None)
    hh.record(st_, throttling, NOW)
    hh.record(st_, blind, NOW + timedelta(minutes=30))
    row = hh.record(st_, throttling, NOW + timedelta(hours=1))
    assert row["throttle_streak"] == 2


# --- the interval gate ------------------------------------------------------------


def test_maybe_sample_honours_the_stamp_and_the_enabled_flag(tmp_path):
    st_ = st(tmp_path)
    calls = []
    spy = seams()
    row = hh.maybe_sample(st_, NOW, seams=spy)
    assert row is not None and row["zones_c"] == {"zone0": 28.0, "zone1": 30.0}
    stamp = tmp_path / hh.STAMP_FILE
    assert stamp.exists()
    # inside the interval: no second read
    def counting():
        calls.append(1)
        return [1.0]
    spy2 = seams(read_thermal_zones=counting)
    assert hh.maybe_sample(st_, NOW + timedelta(minutes=30),
                           seams=spy2) is None
    assert calls == []
    # past the interval it samples again
    assert hh.maybe_sample(st_, NOW + timedelta(minutes=61),
                           seams=spy2) is not None
    assert calls == [1]
    # enabled = false stops it entirely
    off = st(tmp_path / "off", hardware={"enabled": False})
    assert hh.maybe_sample(off, NOW, seams=spy2) is None


def test_maybe_sample_with_no_state_dir_is_a_noop():
    assert hh.maybe_sample(SimpleNamespace(hardware={}), NOW,
                           seams=seams()) is None


# --- doctor + the verb's view -------------------------------------------------------


def test_doctor_family_one_row_per_finding_and_never_a_fail_on_unknown(tmp_path):
    st_ = st(tmp_path)
    assert hh.doctor_checks(st_) == [(True, "hardware: sample: no reading yet")]
    hh.record(st_, _explode(), NOW)
    rows = hh.doctor_checks(st_)
    assert rows and all(ok for ok, _ in rows)
    assert all(m.startswith("hardware: ") for _, m in rows)
    assert any("unknown" in m for _, m in rows)
    hh.record(st_, seams(read_thermal_zones=lambda: [95.0]), NOW)
    rows = hh.doctor_checks(st_)
    assert any(not ok and m.startswith("hardware: thermal_zones:")
               for ok, m in rows)


def test_hardware_rows_get_their_own_check_ids(tmp_path):
    assert doctor._classify("hardware: thermal_zones: zone0 95C", 1)[0] == \
        "hardware.thermal_zones"
    assert doctor._classify("hardware: sample: no reading yet", 1)[0] == \
        "hardware.sample"
    assert doctor._classify("hardware: check: unreadable (x)", 1)[0] == \
        "hardware.check"


def test_render_names_zones_without_calling_them_cpu(tmp_path):
    from agentflow_loop.cli_commands import hardware as hw_cli
    row = hh.sample(st(tmp_path), seams(), NOW)
    text = hw_cli.render(row, hh.assess(row, hh.thresholds(st(tmp_path))))
    assert "zone0 28.0C" in text and "not necessarily the CPU package" in text
    assert "unknown" not in text.split("cpu:")[1].splitlines()[0]
    blind = hw_cli.render(hh.sample(st(tmp_path), _explode(), NOW), [])
    assert "thermal zones: unknown" in blind


# --- the [hardware] config section and the attention-level wiring ---------------------


def test_the_hardware_section_is_permissive(tmp_path):
    """[hardware]: a permissive raw-dict section like [profile], registered in
    _KNOWN_SECTIONS so strict validation cannot fuzzy-match it."""
    good = (tmp_path / "agentflow.toml")
    base = _good_toml(tmp_path)
    good.write_text(base + '\n[hardware]\nenabled = false\n'
                           'interval_minutes = 30\nzone_temp_warn_c = 70\n',
                    encoding="utf-8")
    s = config.load(good)
    assert "hardware" in config._KNOWN_SECTIONS
    assert s.hardware["enabled"] is False
    assert s.hardware["interval_minutes"] == 30
    assert s.hardware["zone_temp_warn_c"] == 70
    assert s.config_warnings == ()
    good.write_text(base, encoding="utf-8")
    assert config.load(good).hardware == {}


def _good_toml(tmp_path) -> str:
    """The minimum valid agentflow.toml - workspace and state_dir are siblings
    under tmp_path (state_dir must not sit inside the workspace)."""
    return (f'[install]\nname = "test"\n'
            f'workspace = "{(tmp_path / "ws").as_posix()}"\n'
            f'state_dir = "{(tmp_path / "state").as_posix()}"\n'
            '[approvers]\nhumans = ["robert"]\n'
            '[accounts.claude]\nauth_method = "cli"\norg_id = "o"\n'
            '[accounts.devin]\nteam_id = "t"\n')


def test_attention_level_rides_the_hardware_sampler(tmp_path, monkeypatch):
    """The pulse's attention level calls the seams' hardware_sample hook once
    per pass - before the quiet-hours gate, so wear telemetry does not sleep.
    A seams namespace without it (the standing test one) is a no-op."""
    calls = []
    spy = SimpleNamespace(hardware_sample=lambda s, now: calls.append(now))
    settings = SimpleNamespace(state_dir=tmp_path,
                               log_file=tmp_path / "agentflow.log",
                               pulse=config.Pulse(levels=("attention",)))
    out = levels.attention(settings, {}, NOW.replace(hour=23), spy)
    assert out == {"skipped": "quiet hours"}      # the gate still applies
    assert calls == [NOW.replace(hour=23)]        # but the sampler ran first
    # no seam at all: attention runs unchanged
    bare = SimpleNamespace(
        notifier=lambda s: SimpleNamespace(notify=lambda *a, **k: "sent"),
        deps=lambda s: SimpleNamespace(directives=lambda: []))
    out = levels.attention(settings, {}, NOW.replace(hour=23), bare)
    assert out == {"skipped": "quiet hours"}
    # a raising hook is logged, never thrown into the level
    bad = SimpleNamespace(
        hardware_sample=lambda s, now: (_ for _ in ()).throw(RuntimeError("x")))
    out = levels.attention(settings, {}, NOW.replace(hour=23), bad)
    assert out == {"skipped": "quiet hours"}


# --- the nvidia probe gate -------------------------------------------------------


def test_read_nvidia_gate_closed_never_invokes_nvidia_smi(monkeypatch):
    from agentflow_loop import hardware_health_io as hio

    monkeypatch.setattr(hio.device_power, "gpu_probe_allowed", lambda: False)
    calls = []
    monkeypatch.setattr(hio.subprocess, "run",
                        lambda *a, **k: calls.append(("run", a))
                        or SimpleNamespace(
                            returncode=0,
                            stdout="50, 35, 1500, 98, 4096, 0x0\n"))
    assert hio.read_nvidia() is None
    assert calls == []


def test_read_nvidia_gate_open_keeps_the_csv_parse(monkeypatch):
    from agentflow_loop import hardware_health_io as hio

    monkeypatch.setattr(hio.device_power, "gpu_probe_allowed", lambda: True)
    monkeypatch.setattr(hio.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(
                            returncode=0,
                            stdout="50, 35, 1500, 98, 4096, 0x0\n"))
    assert hio.read_nvidia() == {
        "temperature_c": 50.0, "power_w": 35.0, "clocks_mhz": 1500.0,
        "util_pct": 98.0, "memory_used_mib": 4096.0,
        "throttle_reasons": "0x0"}
