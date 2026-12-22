from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_budget.allowance import (
    Allowance,
    DEFAULTS,
    FALLBACK,
    RESET_SOON_MINUTES,
    _fraction,
    compute,
)


def _status(five_pct=None, seven_pct=None, resets_at=None):
    five = {}
    if five_pct is not None:
        five["pct"] = five_pct
        if resets_at is not None:
            five["resets_at"] = resets_at
    seven = {}
    if seven_pct is not None:
        seven["pct"] = seven_pct
        if resets_at is not None:
            seven["resets_at"] = resets_at
    return {"agents": [{"agent": "claude", "ledgers": {"five_hour": five, "seven_day": seven}}]}


def _settings(allowance=None):
    return SimpleNamespace(allowance=allowance or {})


def test_fresh_window_gives_full_defaults():
    a = compute(_status(five_pct=10, seven_pct=10), {}, 8.0, _settings())
    # haiku takes the full haiku_max; sonnet is then clamped by max_total.
    assert a.haiku == DEFAULTS["haiku_max"]
    assert a.sonnet == DEFAULTS["max_total"] - a.haiku
    assert a.max_depth == DEFAULTS["max_depth"]


def test_throttle_band_scales_linearly():
    # Halfway between throttle_at (0.80) and stop_at (0.95): scale == 0.5
    a = compute(_status(five_pct=87.5), {}, 8.0, _settings())
    assert a.sonnet == 2
    assert a.haiku == 2


def test_stop_band_keeps_one_verification_lane():
    a = compute(_status(five_pct=95), {}, 8.0, _settings())
    assert a.sonnet == 0
    assert a.haiku == 1

    a = compute(_status(five_pct=100), {}, 8.0, _settings())
    assert a.sonnet == 0
    assert a.haiku == 1


def test_reset_soon_floors_to_throttle_when_spend_before_reset_false():
    now = datetime.now().astimezone()
    resets = (now + timedelta(minutes=10)).isoformat()
    # 50% is below throttle; without the floor it would already scale to 1.0,
    # but the floor forces the fraction up to throttle_at (0.80).
    window = {"pct": 50, "resets_at": resets}
    assert _fraction(window, now, DEFAULTS["throttle_at"], False) == pytest.approx(0.80)


def test_reset_later_does_not_floor():
    now = datetime.now().astimezone()
    resets = (now + timedelta(hours=2)).isoformat()
    window = {"pct": 50, "resets_at": resets}
    assert _fraction(window, now, DEFAULTS["throttle_at"], False) == pytest.approx(0.5)


def test_spend_before_reset_true_bypasses_floor():
    now = datetime.now().astimezone()
    resets = (now + timedelta(minutes=10)).isoformat()
    window = {"pct": 50, "resets_at": resets}
    assert _fraction(window, now, DEFAULTS["throttle_at"], True) == pytest.approx(0.5)


def test_unreadable_budget_uses_fallback():
    a = compute({"agents": []}, {}, 8.0, _settings())
    assert a.sonnet == FALLBACK["sonnet"]
    assert a.haiku == FALLBACK["haiku"]
    assert a.max_depth == FALLBACK["max_depth"]
    assert "fallback" in a.reason

    a = compute(_status(five_pct=None, seven_pct=None), {}, 8.0, _settings())
    assert a.sonnet == FALLBACK["sonnet"]
    assert a.haiku == FALLBACK["haiku"]


def test_tighter_window_wins():
    # 90% is the tighter window, so the result matches the 90%-only case.
    a = compute(_status(five_pct=50, seven_pct=90), {}, 8.0, _settings())
    b = compute(_status(five_pct=90, seven_pct=50), {}, 8.0, _settings())
    c = compute(_status(five_pct=90), {}, 8.0, _settings())
    assert a.sonnet == c.sonnet and a.haiku == c.haiku
    assert b.sonnet == c.sonnet and b.haiku == c.haiku


def test_max_total_cap_clamps_sonnet_before_haiku():
    s = _settings({"sonnet_max": 5, "haiku_max": 5, "max_total": 6})
    a = compute(_status(five_pct=10, seven_pct=10), {}, 8.0, s)
    assert a.sonnet == 1
    assert a.haiku == 5


def test_running_leases_subtract_from_allowance():
    a = compute(_status(five_pct=10, seven_pct=10),
                {"sonnet": 3, "haiku": 4}, 8.0, _settings())
    assert a.sonnet == 0
    assert a.haiku == 0


def test_reset_soon_reason_includes_resets_at():
    now = datetime.now().astimezone()
    resets = (now + timedelta(minutes=10)).isoformat()
    a = compute(_status(five_pct=50, seven_pct=50, resets_at=resets), {}, 8.0, _settings())
    assert "resets" in a.reason
