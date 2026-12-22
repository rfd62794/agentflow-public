from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import power, resources

S = SimpleNamespace(limits=SimpleNamespace(min_free_ram_gb=4.0))

NOW = datetime(2026, 9, 22, 12, 0)


def test_enough():
    ok, why = resources.enough_ram(S, free=lambda: 6.2)
    assert ok and why == ""


def test_too_little_says_how_much():
    ok, why = resources.enough_ram(S, free=lambda: 2.5)
    assert not ok and "2.5" in why and "4.0" in why


def test_real_reading_is_positive():
    assert resources.free_ram_gb() > 0


# --- resources_ok: the composite gate. Every seam is faked; no real probes run. ---


def fake_seams(store, **over):
    """A seams namespace backed by `store` (a dict standing in for state.json's "cpu"
    key), with any probe replaceable per test."""
    base = {
        "free_ram": lambda: 8.0,
        "cpu_pct": lambda: 10.0,
        "on_battery": lambda: False,
        "load_cpu": lambda path: dict(store.get("sample", {})),
        "save_cpu": lambda path, sample: store.__setitem__("sample", dict(sample)),
    }
    base.update(over)
    return SimpleNamespace(**base)


def gate_settings(**limits_kw):
    limits = {"min_free_ram_gb": 4.0}
    limits.update(limits_kw)
    return SimpleNamespace(limits=SimpleNamespace(**limits), state_file="state.json")


def boom():
    raise AssertionError("the probe must not run")


def test_ram_floor_still_gates_when_new_keys_unset():
    s = gate_settings()                      # none of the new limits keys exist
    ok, why = resources.resources_ok(s, NOW, fake_seams({}, free_ram=lambda: 2.5))
    assert not ok and "RAM" in why


def test_no_cpu_ceiling_never_samples():
    s = gate_settings()                      # max_cpu_pct unset: RAM-only, today's behaviour
    ok, _ = resources.resources_ok(s, NOW, fake_seams({}, cpu_pct=boom))
    assert ok


def test_skip_on_battery_gates_and_ac_proceeds():
    s = gate_settings(skip_on_battery=True)
    ok, why = resources.resources_ok(s, NOW, fake_seams({}, on_battery=lambda: True))
    assert not ok and "battery" in why
    ok, _ = resources.resources_ok(s, NOW, fake_seams({}, on_battery=lambda: False))
    assert ok


def test_battery_ignored_when_skip_on_battery_unset():
    s = gate_settings()                      # default false: battery state plays no part
    ok, _ = resources.resources_ok(s, NOW, fake_seams({}, on_battery=lambda: True))
    assert ok


def test_a_single_over_ceiling_sample_does_not_gate():
    store = {}
    s = gate_settings(max_cpu_pct=80, cpu_sample_seconds=60)
    ok, _ = resources.resources_ok(s, NOW, fake_seams(store, cpu_pct=lambda: 95.0))
    assert ok
    assert store["sample"]["over_since"] == NOW.isoformat(timespec="seconds")


def test_over_ceiling_inside_the_window_still_does_not_gate():
    store = {"sample": {"pct": 90.0, "at": (NOW - timedelta(seconds=30)).isoformat(timespec="seconds"),
                        "over_since": (NOW - timedelta(seconds=30)).isoformat(timespec="seconds")}}
    s = gate_settings(max_cpu_pct=80, cpu_sample_seconds=60)
    ok, _ = resources.resources_ok(s, NOW, fake_seams(store, cpu_pct=lambda: 95.0))
    assert ok


def test_sustained_over_ceiling_gates_and_names_the_numbers():
    store = {"sample": {"pct": 90.0, "at": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds"),
                        "over_since": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds")}}
    s = gate_settings(max_cpu_pct=80, cpu_sample_seconds=60)
    ok, why = resources.resources_ok(s, NOW, fake_seams(store, cpu_pct=lambda: 95.0))
    assert not ok and "CPU" in why and "95.0" in why and "80" in why and "60" in why


def test_a_reading_under_the_ceiling_clears_the_window():
    store = {"sample": {"pct": 90.0, "at": "2026-09-22T11:00:00",
                        "over_since": "2026-09-22T11:00:00"}}
    s = gate_settings(max_cpu_pct=80, cpu_sample_seconds=60)
    ok, _ = resources.resources_ok(s, NOW, fake_seams(store, cpu_pct=lambda: 50.0))
    assert ok and "over_since" not in store["sample"]


def test_state_json_round_trips_the_cpu_sample(tmp_path):
    from agentflow_loop import state as st
    path = tmp_path / "state.json"
    resources._save_cpu(path, {"pct": 95.0, "at": "2026-09-22T12:00:00",
                               "over_since": "2026-09-22T11:59:00"})
    loaded = st.load(path)                    # the tick's own load sees the sample
    st.save(loaded, path)                     # and its save preserves it
    assert resources._load_cpu(path)["over_since"] == "2026-09-22T11:59:00"


# --- gaming mode: same gate code, tightened [limits] inputs ---------------------


def gaming_settings(tmp_path, **limits_kw):
    """A gate_settings that is also in gaming power mode (power.json in state_dir)."""
    limits = {"min_free_ram_gb": 4.0}
    limits.update(limits_kw)
    st = SimpleNamespace(limits=SimpleNamespace(**limits), state_dir=tmp_path,
                         state_file=str(tmp_path / "state.json"), power={})
    power.set_mode(st, "gaming", now=NOW)
    return st


def test_gaming_raises_a_laxer_ram_floor(tmp_path):
    st = gaming_settings(tmp_path, min_free_ram_gb=2.0)
    ok, why = resources.enough_ram(st, free=lambda: 3.0)
    assert not ok and "4.0" in why                       # the gaming 4.0 floor, not the 2.0 config
    power.set_mode(st, "normal", now=NOW)
    ok, _ = resources.enough_ram(st, free=lambda: 3.0)
    assert ok                                            # the same reading passes under normal


def test_gaming_turns_on_the_cpu_ceiling_when_unset(tmp_path):
    """max_cpu_pct unset under normal is "no gate"; gaming's 60% ceiling switches it on."""
    st = gaming_settings(tmp_path)
    store = {"sample": {"pct": 90.0,
                        "at": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds"),
                        "over_since": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds")}}
    ok, why = resources.resources_ok(st, NOW, fake_seams(store, cpu_pct=lambda: 95.0))
    assert not ok and "95.0" in why and "60" in why


def test_gaming_tightens_a_laxer_cpu_ceiling(tmp_path):
    st = gaming_settings(tmp_path, max_cpu_pct=90, cpu_sample_seconds=60)
    store = {"sample": {"pct": 70.0,
                        "at": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds"),
                        "over_since": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds")}}
    ok, _ = resources.resources_ok(st, NOW, fake_seams(store, cpu_pct=lambda: 70.0))
    assert not ok          # 70% sustained: under the configured 90, over gaming's 60


def test_gaming_leaves_skip_on_battery_alone(tmp_path):
    st = gaming_settings(tmp_path, skip_on_battery=True)
    ok, why = resources.resources_ok(st, NOW, fake_seams({}, on_battery=lambda: True))
    assert not ok and "battery" in why                   # pass-through fields still work
    ok, _ = resources.resources_ok(st, NOW, fake_seams({}, on_battery=lambda: False))
    assert ok


# --- max mode: the same gate code fed raised-but-floored [limits] inputs -------


def max_settings(tmp_path, power_cfg=None, **limits_kw):
    """A gate_settings that is also in max power mode (power.json in state_dir).
    The boost is stamped with the real clock: enough_ram() reads the mode
    without a `now`, so a NOW-stamped record would already be expired."""
    limits = {"min_free_ram_gb": 4.0}
    limits.update(limits_kw)
    st = SimpleNamespace(limits=SimpleNamespace(**limits), state_dir=tmp_path,
                         state_file=str(tmp_path / "state.json"), power=power_cfg or {})
    power.set_mode(st, "max", for_=timedelta(hours=2))
    return st


def test_max_keeps_the_configured_ram_floor_by_default(tmp_path):
    st = max_settings(tmp_path)                          # configured 4.0 stands
    ok, why = resources.enough_ram(st, free=lambda: 3.0)
    assert not ok and "4.0" in why


def test_max_lowers_the_ram_floor_never_below_the_hard_floor(tmp_path):
    st = max_settings(tmp_path, power_cfg={"max_min_free_ram_gb": 2.0})
    ok, _ = resources.enough_ram(st, free=lambda: 2.5)
    assert ok                                            # 2.5 GB passes the lowered floor
    ok, why = resources.enough_ram(st, free=lambda: 1.9)
    assert not ok and "2.0" in why                       # the lowered floor, not the configured 4.0
    st = max_settings(tmp_path, power_cfg={"max_min_free_ram_gb": 0.5})
    ok, why = resources.enough_ram(st, free=lambda: 1.0)
    assert not ok and "1.5" in why                       # clamped at HARD_MIN_FREE_RAM_GB


def test_max_always_carries_a_cpu_ceiling(tmp_path):
    """max_cpu_pct unset under normal is 'no gate'; under max it is 90 - the
    boost never runs without a CPU guard."""
    st = max_settings(tmp_path)
    store = {"sample": {"pct": 92.0,
                        "at": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds"),
                        "over_since": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds")}}
    ok, why = resources.resources_ok(st, NOW, fake_seams(store, cpu_pct=lambda: 92.0))
    assert not ok and "92.0" in why and "90" in why


def test_max_clamps_the_cpu_ceiling_at_the_hard_cap(tmp_path):
    """A [power] max_max_cpu_pct of 100 clamps to 95: sustained 96 gates even
    though the key asked for more headroom than the hard cap allows."""
    st = max_settings(tmp_path, power_cfg={"max_max_cpu_pct": 100}, cpu_sample_seconds=60)
    store = {"sample": {"pct": 96.0,
                        "at": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds"),
                        "over_since": (NOW - timedelta(seconds=61)).isoformat(timespec="seconds")}}
    ok, why = resources.resources_ok(st, NOW, fake_seams(store, cpu_pct=lambda: 96.0))
    assert not ok and "95" in why
