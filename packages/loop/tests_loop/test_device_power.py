"""device_power: the passive NVIDIA power-state gate.

The OS boundary is faked at `_display_devnodes` and
`_devnode_most_recent_power_state`; no test touches SetupAPI, cfgmgr32, a real
GPU, or nvidia-smi.
"""

import pytest

from agentflow_loop import device_power as dp


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(dp.os, "name", "nt")


def test_nvidia_d0_true_when_the_devnode_is_d0(monkeypatch, windows):
    monkeypatch.setattr(dp, "_display_devnodes", lambda: [123])
    monkeypatch.setattr(dp, "_devnode_most_recent_power_state", lambda devinst: 1)
    assert dp.nvidia_d0() is True


def test_nvidia_d0_false_when_the_devnode_is_asleep(monkeypatch, windows):
    monkeypatch.setattr(dp, "_display_devnodes", lambda: [123])
    monkeypatch.setattr(dp, "_devnode_most_recent_power_state", lambda devinst: 4)
    assert dp.nvidia_d0() is False


def test_nvidia_d0_false_when_any_devnode_is_asleep(monkeypatch, windows):
    states = {123: 1, 456: 4}
    monkeypatch.setattr(dp, "_display_devnodes", lambda: [123, 456])
    monkeypatch.setattr(dp, "_devnode_most_recent_power_state",
                        lambda devinst: states[devinst])
    assert dp.nvidia_d0() is False


def test_nvidia_d0_none_without_an_nvidia_devnode(monkeypatch, windows):
    power_reads = []
    monkeypatch.setattr(dp, "_display_devnodes", lambda: [])
    monkeypatch.setattr(dp, "_devnode_most_recent_power_state",
                        lambda devinst: power_reads.append(devinst))
    assert dp.nvidia_d0() is None
    assert power_reads == []


def test_nvidia_d0_none_on_an_api_failure(monkeypatch, windows):
    def boom(_devinst):
        raise OSError("cfgmgr32 unavailable")

    monkeypatch.setattr(dp, "_display_devnodes", lambda: [123])
    monkeypatch.setattr(dp, "_devnode_most_recent_power_state", boom)
    assert dp.nvidia_d0() is None

    def enum_boom():
        raise OSError("setupapi unavailable")

    monkeypatch.setattr(dp, "_display_devnodes", enum_boom)
    assert dp.nvidia_d0() is None


def test_nvidia_d0_none_off_windows_without_touching_the_os_seam(monkeypatch):
    def boom():
        raise AssertionError("SetupAPI seam touched off Windows")

    monkeypatch.setattr(dp.os, "name", "posix")
    monkeypatch.setattr(dp, "_display_devnodes", boom)
    assert dp.nvidia_d0() is None


def test_gpu_probe_allowed_truth_table(monkeypatch):
    cases = [
        (True, True, True),      # laptop, awake: probe
        (True, False, False),    # laptop, asleep: skip
        (True, None, False),     # laptop, unknown: skip
        (False, True, True),     # desktop: unchanged
        (False, False, True),
        (False, None, True),
    ]
    for is_portable, d0, expected in cases:
        monkeypatch.setattr(dp, "portable", lambda value=is_portable: value)
        monkeypatch.setattr(dp, "nvidia_d0", lambda value=d0: value)
        assert dp.gpu_probe_allowed() is expected


def test_laptop_hardware_uses_chassis_then_battery_evidence(monkeypatch):
    """portable() reuses the hardware_profile evidence through lazy imports:
    portable chassis types win first; a battery is the fallback evidence."""
    from agentflow_loop import hardware_health_io as hio

    battery_calls = []
    monkeypatch.setattr(hio, "read_chassis_types", lambda: [10])
    monkeypatch.setattr(hio, "read_battery",
                        lambda *_: battery_calls.append(1) or {})
    assert dp._laptop_hardware() is True
    assert battery_calls == []                     # chassis already answered

    monkeypatch.setattr(hio, "read_chassis_types", lambda: [3])
    assert dp._laptop_hardware() is True
    assert battery_calls == [1]
    monkeypatch.setattr(hio, "read_battery", lambda *_: None)
    assert dp._laptop_hardware() is False


def test_portable_fails_false_on_read_failure_or_off_windows(monkeypatch, windows):
    monkeypatch.setattr(dp, "_portable_cache", dp._PORTABLE_UNREAD)

    def boom():
        raise OSError("cim unavailable")

    monkeypatch.setattr(dp, "_laptop_hardware", boom)
    assert dp.portable() is False

    monkeypatch.setattr(dp, "_portable_cache", dp._PORTABLE_UNREAD)
    monkeypatch.setattr(dp.os, "name", "posix")
    assert dp.portable() is False
