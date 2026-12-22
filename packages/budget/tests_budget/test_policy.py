from datetime import datetime, timedelta

from agentflow_budget import claude, policy


def L(y=2026, mo=9, d=23, h=12, mi=0):
    return datetime(y, mo, d, h, mi).astimezone()


def _u(**kw):
    d = {"runs_today": 0, "minutes_today": 0.0, "runs_week": 0,
         "minutes_week": 0.0, "running": 0}
    d.update(kw)
    return d


# ---- claude -----------------------------------------------------------------

def test_claude_active_limit_pauses():
    now = L(h=13)
    lim = claude.Limit(ts=L(h=12), kind="session", reset_at=L(h=14, mi=20), text="t")
    v = policy.claude([], [lim], None, now)
    assert not v.ok
    assert v.reason == "session limit hit"
    assert v.back_at == lim.reset_at


def test_claude_recent_limit_without_reset_pauses():
    now = L(h=13)
    lim = claude.Limit(ts=L(h=12, mi=30), kind="monthly spend", reset_at=None, text="t")
    v = policy.claude([], [lim], None, now)
    assert not v.ok
    assert v.reason == "monthly spend limit hit, reset unknown"
    assert v.back_at is None


def test_claude_stale_unknown_reset_does_not_pause():
    now = L(h=13)
    old = claude.Limit(ts=L(h=2), kind="session", reset_at=None, text="t")  # >5h ago
    assert policy.claude([], [old], None, now).ok


def test_claude_reserve_gate_pauses():
    now = L(h=14)
    b = claude.Block(start=L(h=13), end=L(h=18), units=80.0, limit=None)
    v = policy.claude([b], [], 100.0, now, reserve=0.7)
    assert not v.ok
    assert "80%" in v.reason
    assert v.back_at == b.end


def test_claude_ok_with_calibration_and_without():
    now = L(h=14)
    b = claude.Block(start=L(h=13), end=L(h=18), units=10.0, limit=None)
    v = policy.claude([b], [], 100.0, now)
    assert v.ok and "10%" in v.reason and v.back_at is None
    v2 = policy.claude([b], [], None, now)
    assert v2.ok and v2.reason == "no calibration yet"


# ---- weekly gate + dispatched-model choice (spec L6/L7) -------------------------

def test_claude_weekly_gate_pauses_at_the_reserve():
    reset = L(d=25, h=15)
    v = policy.claude([], [], None, L(h=12),
                      weekly={"pct": 0.85, "resets_at": reset, "official": True})
    assert not v.ok and v.back_at == reset and "85%" in v.reason


def test_claude_weekly_gate_precedes_the_block_gate():
    b = claude.Block(start=L(h=10), end=L(h=15), units=80.0, limit=None)
    weekly = {"pct": 0.9, "resets_at": L(d=25, h=15), "official": True}
    v = policy.claude([b], [], 100.0, L(h=12), weekly=weekly)
    assert not v.ok and v.back_at == L(d=25, h=15)   # the week's reset, not the block's


def test_claude_weekly_gate_below_reserve_and_without_a_pct():
    now = L(h=12)
    assert policy.claude([], [], None, now,
                         weekly={"pct": 0.5, "resets_at": None, "official": True}).ok
    v = policy.claude([], [], None, now, weekly={"pct": None, "resets_at": None})
    assert v.ok and v.reason == "no calibration yet"


def test_claude_weekly_estimate_is_advisory_never_a_pause():
    weekly = {"pct": 1.26, "resets_at": L(d=25, h=15), "official": False}
    v = policy.claude([], [], None, L(h=12), weekly=weekly)
    assert v.ok and "weekly ~126% (est.) - advisory" in v.reason


def test_claude_untagged_weekly_limit_pauses_the_lane():
    reset = L(d=25, h=15)
    lim = claude.Limit(ts=L(h=10), kind="weekly", reset_at=reset, text="t")
    v = policy.claude([], [lim], None, L(h=12))
    assert not v.ok and v.reason == "weekly limit hit" and v.back_at == reset
    assert v.families_paused == {}


def test_claude_tagged_weekly_limit_pauses_only_its_family():
    reset = L(d=25, h=15)
    lim = claude.Limit(ts=L(h=10), kind="weekly", reset_at=reset, text="t",
                       family="fable")
    v = policy.claude([], [lim], None, L(h=12))
    assert v.ok and v.families_paused == {"fable": reset}


def test_claude_family_kind_limit_pauses_only_its_family():
    reset = L(d=25, h=15)
    lim = claude.Limit(ts=L(h=10), kind="opus", reset_at=reset, text="t")
    v = policy.claude([], [lim], None, L(h=12))
    assert v.ok and v.families_paused == {"opus": reset}


def test_claude_tagged_session_limit_stays_global():
    lim = claude.Limit(ts=L(h=12), kind="session", reset_at=L(h=14), text="t",
                       family="fable")
    v = policy.claude([], [lim], None, L(h=13))
    assert not v.ok and v.reason == "session limit hit" and v.families_paused == {}


def test_claude_family_limit_without_reset_marks_the_family_unknown():
    lim = claude.Limit(ts=L(h=10), kind="weekly", reset_at=None, text="t",
                       family="fable")
    v = policy.claude([], [lim], None, L(h=12))
    assert v.ok and v.families_paused == {"fable": None}


def test_claude_family_pause_rides_a_lane_pause():
    reset = L(d=25, h=15)
    lim = claude.Limit(ts=L(h=10), kind="weekly", reset_at=reset, text="t",
                       family="fable")
    v = policy.claude([], [lim], None, L(h=12),
                      weekly={"pct": 0.85, "resets_at": reset, "official": True})
    assert not v.ok and v.families_paused == {"fable": reset}


# ---- 5h gate: a fresh official pct decides over the units/capacity estimate ------

def _five(pct, resets_at=None, official=True):
    return {"pct": pct, "resets_at": resets_at, "official": official}


def test_claude_official_5h_low_overrides_a_stale_capacity_estimate():
    # The 2026-12-03 incident: stale (pre-Max) capacity samples read the block
    # at ~114% while Anthropic's own 5h meter said 15% - the lane paused for nothing.
    b = claude.Block(start=L(h=10), end=L(h=15), units=114.0, limit=None)
    v = policy.claude([b], [], 100.0, L(h=12),
                      five_hour=_five(0.15, L(h=13, mi=20)))
    assert v.ok and v.back_at is None
    assert v.reason.startswith("5h window 15% used")
    assert "window ~114% (est.) - advisory" in v.reason


def test_claude_official_5h_at_the_reserve_pauses_until_its_reset():
    reset = L(h=13, mi=20)
    b = claude.Block(start=L(h=10), end=L(h=15), units=10.0, limit=None)
    v = policy.claude([b], [], 100.0, L(h=12), five_hour=_five(0.75, reset))
    assert not v.ok
    assert v.reason == "5h window 75% used"
    assert v.back_at == reset                     # the official reset, not the block's end


def test_claude_official_5h_below_reserve_without_calibration():
    v = policy.claude([], [], None, L(h=12), five_hour=_five(0.15, L(h=13)))
    assert v.ok and v.reason == "5h window 15% used"


def test_claude_no_official_5h_falls_back_to_units_over_capacity():
    b = claude.Block(start=L(h=10), end=L(h=15), units=80.0, limit=None)
    for five in (None, _five(None, None, official=False), _five(None)):
        v = policy.claude([b], [], 100.0, L(h=12), five_hour=five)
        assert not v.ok and v.reason == "window ~80% used" and v.back_at == b.end


def test_claude_stale_official_5h_falls_back_to_the_estimate():
    # a stale snapshot is not official (report: snapshots.FRESH_AFTER), so its
    # low pct cannot clear the estimate's pause
    b = claude.Block(start=L(h=10), end=L(h=15), units=114.0, limit=None)
    v = policy.claude([b], [], 100.0, L(h=12),
                      five_hour=_five(0.15, L(h=13, mi=20), official=False))
    assert not v.ok and v.reason == "window ~114% used" and v.back_at == b.end


def test_claude_limits_and_weekly_still_precede_the_official_5h():
    reset = L(d=25, h=15)
    v = policy.claude([], [], None, L(h=12), five_hour=_five(0.15, L(h=13)),
                      weekly={"pct": 0.85, "resets_at": reset, "official": True})
    assert not v.ok and v.back_at == reset and "weekly" in v.reason
    lim = claude.Limit(ts=L(h=12), kind="session", reset_at=L(h=14), text="t")
    v = policy.claude([], [lim], None, L(h=13), five_hour=_five(0.15, L(h=14)))
    assert not v.ok and v.reason == "session limit hit"


def _pic(pct=None, opus_pct=None):
    ledgers = {"seven_day": {"pct": pct}, "families": {}}
    if opus_pct is not None:
        ledgers["families"]["opus"] = {"pct": opus_pct}
    return {"agents": [{"agent": "claude", "ledgers": ledgers}]}


def _settings(budget=None):
    from types import SimpleNamespace
    return SimpleNamespace(budget=budget or {})


def test_claude_model_picks_opus_below_the_ceiling():
    assert policy.claude_model(_pic(pct=30), _settings()) == "opus"


def test_claude_model_drops_to_sonnet_past_the_weekly_ceiling():
    assert policy.claude_model(_pic(pct=61), _settings()) == "sonnet"
    # a configured ceiling moves the line
    assert policy.claude_model(_pic(pct=55), _settings({"opus_ceiling": 0.5})) == "sonnet"


def test_claude_model_drops_when_the_observed_opus_window_is_hot():
    assert policy.claude_model(_pic(pct=30, opus_pct=85), _settings()) == "sonnet"
    # an opus window never observed must not keep Sonnet on the bench
    assert policy.claude_model(_pic(pct=30), _settings()) == "opus"


def test_claude_model_never_picks_fable():
    for pic in (_pic(), _pic(pct=99), _pic(pct=1, opus_pct=99)):
        assert policy.claude_model(pic, _settings()) != "fable"


# ---- devin ------------------------------------------------------------------

def test_devin_day_ceiling_back_at_next_midnight():
    now = L(d=23, h=12)
    v = policy.devin(_u(runs_today=20), [], {"max_runs_per_day": 20}, now)
    assert not v.ok
    assert v.back_at.hour == 0 and v.back_at.minute == 0 and v.back_at.day == 24


def test_devin_minutes_day_ceiling():
    now = L(d=23, h=12)
    v = policy.devin(_u(minutes_today=150.0), [], {"max_minutes_per_day": 120}, now)
    assert not v.ok and v.back_at.day == 24


def test_devin_week_ceiling_back_at_next_monday():
    now = L(d=23, h=12)  # Wednesday
    v = policy.devin(_u(runs_week=10), [], {"max_runs_per_week": 10}, now)
    assert not v.ok
    assert v.back_at.weekday() == 0 and v.back_at.day == 28 and v.back_at.hour == 0


def test_devin_recent_limit_pauses():
    now = L(d=23, h=12)
    lim = claude.Limit(ts=L(d=23, h=6), kind="devin", reset_at=None, text="t")
    v = policy.devin(_u(), [lim], {}, now)
    assert not v.ok and v.back_at is None
    lim2 = claude.Limit(ts=L(d=23, h=6), kind="devin", reset_at=L(d=23, h=18), text="t")
    v2 = policy.devin(_u(), [lim2], {}, now)
    assert not v2.ok and v2.back_at == lim2.reset_at


def test_devin_limit_verdict_carries_the_limit_source():
    now = L(d=23, h=12)
    lim = claude.Limit(ts=L(d=23, h=6), kind="devin", reset_at=None, text="t", source="runtime")
    v = policy.devin(_u(), [lim], {}, now)
    assert not v.ok and v.source == "runtime"


def test_devin_stale_limit_and_no_ceilings_ok():
    now = L(d=23, h=12)
    stale = claude.Limit(ts=L(d=21, h=6), kind="devin", reset_at=None, text="t")
    assert policy.devin(_u(runs_today=3), [stale], {"max_runs_per_day": 20}, now).ok
    assert policy.devin(_u(runs_today=99), [], {}, now).ok


# ---- spend gates (Spend_Ceiling_Directive) -----------------------------------
# `spend` is the newest devin-usage.jsonl line; report only passes it while the
# line is under snapshots.FRESH_AFTER (30 min) old.

def test_devin_fresh_daily_quota_reserve_pauses():
    now = L(d=23, h=12)
    spend = {"daily_pct": 85.0, "weekly_pct": 10.0,
             "daily_reset_at": L(d=24, h=3).isoformat()}
    v = policy.devin(_u(), [], {}, now, spend=spend, reserve=0.8)
    assert not v.ok and v.gate == "quota"
    assert "daily quota 85% used" in v.reason
    assert v.back_at == L(d=24, h=3)          # the window's own reset


def test_devin_fresh_weekly_quota_reserve_pauses_at_next_monday():
    now = L(d=23, h=12)                                   # Wednesday
    v = policy.devin(_u(), [], {}, now,
                     spend={"weekly_pct": 90.0}, reserve=0.8)
    assert not v.ok and v.gate == "quota" and "weekly quota" in v.reason
    # a missing/past reset falls back to the computed window edge
    assert v.back_at.weekday() == 0 and v.back_at.day == 28 and v.back_at.hour == 0


def test_devin_quota_past_reset_falls_back_to_the_window_edge():
    now = L(d=23, h=12)
    spend = {"daily_pct": 90.0, "daily_reset_at": L(d=23, h=6).isoformat()}
    v = policy.devin(_u(), [], {}, now, spend=spend)
    assert not v.ok and v.back_at.day == 24 and v.back_at.hour == 0


def test_devin_hide_daily_quota_skips_daily_but_not_weekly():
    now = L(d=23, h=12)
    v = policy.devin(_u(), [], {}, now,
                     spend={"daily_pct": 99.0, "weekly_pct": 10.0,
                            "hide_daily_quota": True})
    assert v.ok
    v2 = policy.devin(_u(), [], {}, now,
                      spend={"daily_pct": 99.0, "weekly_pct": 85.0,
                             "hide_daily_quota": True})
    assert not v2.ok and "weekly quota" in v2.reason


def test_devin_fresh_credits_day_gate():
    now = L(d=23, h=12)
    v = policy.devin(_u(), [], {"max_credits_per_day": 10}, now,
                     spend={"credits_today": 12.0, "credits_week": 30.0})
    assert not v.ok and v.gate == "credits"
    assert v.reason == "max_credits_per_day reached (12/10 credits)"
    assert v.back_at.day == 24 and v.back_at.hour == 0


def test_devin_fresh_credits_week_gate_resets_monday():
    now = L(d=23, h=12)                                   # Wednesday
    v = policy.devin(_u(), [], {"max_credits_per_week": 50}, now,
                     spend={"credits_today": 1.0, "credits_week": 55.0})
    assert not v.ok and v.gate == "credits"
    assert "max_credits_per_week reached (55/50 credits)" in v.reason
    assert v.back_at.weekday() == 0 and v.back_at.day == 28


def test_devin_spend_gates_run_before_the_proxy_ceilings():
    now = L(d=23, h=12)
    v = policy.devin(_u(runs_today=99), [], {"max_runs_per_day": 20}, now,
                     spend={"daily_pct": 85.0})
    assert not v.ok and v.gate == "quota"     # the metered gate names itself


def test_devin_no_spend_snapshot_falls_back_to_ceilings():
    now = L(d=23, h=12)
    v = policy.devin(_u(runs_today=25), [], {"max_runs_per_day": 20}, now,
                     spend=None)
    assert not v.ok and v.gate == "ceiling"
    # a snapshot with no measured fields behaves like absent data
    v2 = policy.devin(_u(runs_today=25), [], {"max_runs_per_day": 20}, now,
                      spend={})
    assert not v2.ok and v2.gate == "ceiling"


def test_devin_spend_under_everything_is_ok():
    v = policy.devin(_u(), [], {"max_credits_per_day": 10,
                              "max_credits_per_week": 50,
                              "max_runs_per_day": 20}, L(d=23, h=12),
                     spend={"daily_pct": 40.0, "weekly_pct": 30.0,
                            "credits_today": 2.0, "credits_week": 9.0})
    assert v.ok and v.gate == ""


# ---- free model set + free lane view (Free_Model_Quota_Gate) ------------------

def test_free_patterns_default_custom_and_empty():
    assert policy.free_patterns({}) == ("swe-2-*",)
    assert policy.free_patterns(None) == ("swe-2-*",)
    assert policy.free_patterns({"devin_free_models": ["swe-2-max", "mini-*"]}) \
        == ("swe-2-max", "mini-*")
    assert policy.free_patterns({"devin_free_models": []}) == ()  # opt-out is real


def test_is_free_model_matches_case_insensitively_and_never_empty():
    pats = policy.free_patterns({})
    assert policy.is_free_model("swe-2-high", pats)
    assert policy.is_free_model("SWE-2-Max", pats)
    assert not policy.is_free_model("adaptive", pats)
    assert not policy.is_free_model("", pats)
    assert not policy.is_free_model("swe-2-high", ())     # [] means nothing free


def test_devin_free_lane_skips_quota_but_paid_stays_paused():
    now = L(d=23, h=12)
    spend = {"weekly_pct": 100.0}
    assert policy.devin(_u(), [], {}, now, spend=spend, free_lane=True).ok
    # NEGATIVE CONTROL: the paid view of the same snapshot is still paused.
    v = policy.devin(_u(), [], {}, now, spend=spend, free_lane=False)
    assert not v.ok and v.gate == "quota"
    v2 = policy.devin(_u(), [], {}, now, spend=spend)
    assert not v2.ok and v2.gate == "quota"


def test_devin_free_lane_still_hits_credits_ceiling():
    now = L(d=23, h=12)
    v = policy.devin(_u(), [], {"max_credits_per_day": 10}, now,
                     spend={"weekly_pct": 100.0, "credits_today": 12.0},
                     free_lane=True)
    assert not v.ok and v.gate == "credits"


def test_devin_free_lane_still_hits_run_ceilings():
    now = L(d=23, h=12)
    v = policy.devin(_u(runs_today=25), [], {"max_runs_per_day": 20}, now,
                     spend={"weekly_pct": 100.0}, free_lane=True)
    assert not v.ok and v.gate == "ceiling"


def test_devin_free_lane_still_hits_a_real_limit():
    now = L(d=23, h=12)
    lim = claude.Limit(ts=L(d=23, h=6), kind="devin", reset_at=None, text="t")
    v = policy.devin(_u(), [lim], {}, now,
                     spend={"weekly_pct": 100.0}, free_lane=True)
    assert not v.ok and v.gate == "limit"


def test_devin_both_quotas_spent_waits_for_the_later_reset():
    now = L(d=23, h=12)
    spend = {"daily_pct": 100.0, "weekly_pct": 100.0,
             "daily_reset_at": L(d=24, h=3).isoformat(),
             "weekly_reset_at": L(d=28, h=3).isoformat()}
    v = policy.devin(_u(), [], {}, now, spend=spend, reserve=0.8)
    assert not v.ok and v.gate == "quota"
    assert "daily quota 100% used" in v.reason and "weekly quota 100% used" in v.reason
    assert v.back_at == L(d=28, h=3)
