"""Power_Mode_Run_Ceiling: a power-overlay ceiling names its mode in the pause
reason; a provider Limit stays distinguishable (laptop #1479 - a low-mode
"max_runs_per_day reached (9/0)" was misread as provider quota for hours).
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_budget import claude, policy
from agentflow_loop import power, spend

NOW = datetime(2026, 10, 4, 15, 0).astimezone()


def _settings(tmp_path, mode=None):
    st = SimpleNamespace(name="test", state_dir=tmp_path,
                         dispatch_logs=tmp_path / "logs",
                         budget={"max_runs_per_day": 50}, power={})
    if mode:
        power.set_mode(st, mode, now=NOW)
    return st


def test_lows_zero_is_deliberate():
    """The directive's recorded decision: low keeps max_runs_per_day=0 - same
    host-scoped intent as overseer, now documented rather than inherited."""
    assert power._OVERLAYS["low"].max_runs_per_day == 0


def test_overlay_tightened_ceiling_is_attributed(tmp_path):
    c = spend.cfg(_settings(tmp_path, "low"))
    assert c["devin_ceilings"]["max_runs_per_day"] == 0
    assert c["devin_ceiling_sources"] == {"max_runs_per_day": "low"}


def test_normal_mode_leaves_no_sources(tmp_path):
    c = spend.cfg(_settings(tmp_path))
    assert c["devin_ceilings"]["max_runs_per_day"] == 50
    assert c["devin_ceiling_sources"] == {}


def test_pause_reason_names_the_power_mode(tmp_path):
    c = spend.cfg(_settings(tmp_path, "low"))
    v = policy.devin({"runs_today": 9}, [], c["devin_ceilings"], NOW,
                     sources=c["devin_ceiling_sources"])
    assert not v.ok and v.gate == "ceiling"
    assert "power mode 'low'" in v.reason and "max_runs_per_day" in v.reason


def test_provider_limit_stays_provider_quota(tmp_path):
    c = spend.cfg(_settings(tmp_path, "low"))
    lim = claude.Limit(ts=NOW - timedelta(hours=1), kind="devin",
                       reset_at=None, text="t", source="runtime")
    v = policy.devin({"runs_today": 0}, [lim], {}, NOW,
                     sources=c["devin_ceiling_sources"])
    assert not v.ok and v.gate == "limit"
    assert "devin limit hit" in v.reason and "power mode" not in v.reason
