"""disk_pressure: the pure tier function and the [janitor.disk] resolution.

Boundary-exact and injected throughout - no real volume read, no real
profile probe, no real config file except the one strict-load test's tmp
copy.
"""

from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import config, disk_pressure as dp
from agentflow_loop import hardware_health

BOUNDS = {"volume": "C:", "ok_gb": 20.0, "aggressive_gb": 15.0,
          "critical_gb": 10.0, "temp_output_hours": 24.0}


# --- dispatch_floor_gb(settings): [janitor.disk] dispatch_min_free_gb ----------


def _floor(value):
    return dp.dispatch_floor_gb(SimpleNamespace(janitor={"disk": {"dispatch_min_free_gb": value}}))


def test_dispatch_floor_default_and_override():
    assert dp.dispatch_floor_gb(SimpleNamespace(janitor={})) == dp.DISPATCH_MIN_FREE_GB == 60.0
    assert dp.dispatch_floor_gb(SimpleNamespace()) == 60.0
    assert _floor(40) == 40.0
    assert _floor(45.5) == 45.5
    assert _floor(0) == 0.0                       # zero turns the floor off


def test_dispatch_floor_bad_values_keep_the_default_never_raise():
    for bad in ("forty", "40", "1_0", "4e1", "  40 ", "1e400", None, True, False, -1, -0.5,
                float("nan"), float("inf"), float("-inf"), 10**400, [], {}):
        assert _floor(bad) == 60.0, bad
    assert dp.dispatch_floor_gb(SimpleNamespace(janitor={"disk": "oops"})) == 60.0
    assert dp.dispatch_floor_gb(SimpleNamespace(janitor="oops")) == 60.0


# --- tier(free, cfg): the boundary table ---------------------------------------


def test_tier_boundaries():
    assert dp.tier(20.0, BOUNDS) == "ok"             # free >= ok_gb
    assert dp.tier(19.99, BOUNDS) == "housekeeping"
    assert dp.tier(15.0, BOUNDS) == "housekeeping"   # free >= aggressive_gb
    assert dp.tier(14.99, BOUNDS) == "aggressive"
    assert dp.tier(10.0, BOUNDS) == "aggressive"     # free >= critical_gb
    assert dp.tier(9.99, BOUNDS) == "critical"
    assert dp.tier(0.0, BOUNDS) == "critical"


def test_an_unreadable_reading_is_ok_never_a_guess():
    assert dp.tier(None, BOUNDS) == "ok"
    assert dp.tier("?", BOUNDS) == "ok"


# --- free_gb(volume, reader): the injected reader ---------------------------------


def test_free_gb_reads_the_injected_number():
    assert dp.free_gb("C:", lambda _v: 42.5) == 42.5


def test_free_gb_mines_a_volumes_table_for_the_drive():
    rows = [{"drive": "C:", "free_gb": 11.9}, {"drive": "D:", "free_gb": 5.0}]
    assert dp.free_gb("C:", lambda _v: rows) == 11.9
    assert dp.free_gb("D:", lambda _v: rows) == 5.0
    assert dp.free_gb("E:", lambda _v: rows) is None


def test_free_gb_is_none_when_the_reader_cannot_answer():
    def boom(_v):
        raise OSError("wmi down")
    assert dp.free_gb("C:", boom) is None
    assert dp.free_gb("C:", lambda _v: None) is None
    assert dp.free_gb("C:", lambda _v: True) is None       # bool: not a reading
    assert dp.free_gb("C:", lambda _v: [{"drive": "C:"}]) is None


# --- config(settings): [janitor.disk] over the device profile ----------------------


def test_config_defaults_come_from_the_device_profile():
    """No [janitor.disk], no probe evidence and no [hardware] override -> the
    detected desktop profile's 50/20 bounds, midpoint 35."""
    cfg = dp.config(SimpleNamespace(janitor={}))
    assert cfg["volume"] == "C:"
    assert cfg["ok_gb"] == 50 and cfg["critical_gb"] == 20
    assert cfg["aggressive_gb"] == 35
    assert cfg["temp_output_hours"] == 24


def test_config_a_laptop_profile_gives_laptop_bounds():
    st = SimpleNamespace(janitor={}, hardware={"device_class": "laptop"})
    cfg = dp.config(st)
    assert (cfg["ok_gb"], cfg["aggressive_gb"], cfg["critical_gb"]) == (20, 15, 10)


def test_config_profile_failure_falls_back_to_20_15_10(monkeypatch):
    def boom(_settings):
        raise OSError("profile store gone")
    monkeypatch.setattr(hardware_health, "thresholds", boom)
    cfg = dp.config(SimpleNamespace(janitor={}))
    assert (cfg["ok_gb"], cfg["aggressive_gb"], cfg["critical_gb"]) == (20, 15, 10)


def test_config_explicit_janitor_disk_keys_win_over_the_profile():
    st = SimpleNamespace(janitor={"disk": {"volume": "D:", "ok_gb": 7,
                                           "aggressive_gb": 5, "critical_gb": 2,
                                           "temp_output_hours": 6}},
                         hardware={"device_class": "laptop"})
    cfg = dp.config(st)
    assert cfg == {"volume": "D:", "ok_gb": 7, "aggressive_gb": 5,
                   "critical_gb": 2, "temp_output_hours": 6}


def test_config_a_partial_disk_section_mixes_with_the_profile():
    st = SimpleNamespace(janitor={"disk": {"ok_gb": 30}},
                         hardware={"device_class": "laptop"})
    cfg = dp.config(st)
    assert cfg["ok_gb"] == 30                     # explicit
    assert cfg["critical_gb"] == 10               # profile's crit
    assert cfg["aggressive_gb"] == 20             # midpoint of the resolved pair


# --- config.load: [janitor.disk] under strict validation ----------------------------

GOOD = """
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[repos]
protected = []
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
"""


def test_janitor_disk_loads_under_strict_validation(tmp_path):
    """[janitor] is a permissive passthrough, so [janitor.disk] and
    [janitor.kinds] disk_pressure need no _KNOWN_KEYS registration - a temp
    copy of a toml carrying them must load clean under strict validation."""
    text = GOOD + ('\n[janitor]\nenabled = true\ndry_run = true\n'
                   '[janitor.kinds]\ndisk_pressure = false\n'
                   '[janitor.disk]\nvolume = "C:"\nok_gb = 20\n'
                   'aggressive_gb = 15\ncritical_gb = 10\n')
    ws = tmp_path / "ws"
    ws.mkdir()
    p = tmp_path / "agentflow.toml"
    p.write_text(text.format(ws=ws.as_posix(),
                             sd=Path(tmp_path / "state").as_posix()),
                 encoding="utf-8")
    s = config.load(p)                             # no ConfigError
    assert s.janitor["disk"]["ok_gb"] == 20
    assert s.janitor["disk"]["volume"] == "C:"
    assert s.janitor["kinds"]["disk_pressure"] is False
