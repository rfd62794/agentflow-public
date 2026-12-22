"""test_cadence.py - the pure numbers of the cadence experiment: baseline-window
burn split by day and model, a mid-day weekly-window reset, two interleaving
models, the empty day; review-age medians odd and even; the exact transitions
claude_hand_actions counts and the ones it must not."""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from agentflow_budget import cadence

FIXTURES = Path(__file__).parent / "fixtures"
# The fixture stamps carry an explicit -04:00 offset; pinning `tz` to the same
# fixed offset makes the local-day boundaries deterministic on any machine.
TZ = timezone(timedelta(hours=-4))
D10, D11, D12 = date(2026, 10, 10), date(2026, 10, 11), date(2026, 10, 12)


def _usage(name):
    path = FIXTURES / name
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _rec(ts, actor="devin-overseer", frm="In progress", to="Review",
         note="", row="AgentFlow/A.md"):
    return {"row": row, "when": datetime.strptime(ts, "%Y-%m-%d %H:%M"),
            "actor": actor, "frm": frm, "to": to, "note": note}


# --- weekly_burn -------------------------------------------------------------

def test_weekly_burn_baseline_window_totals_31_points():
    entries = _usage("plan-usage-baseline.jsonl")
    d1 = cadence.weekly_burn(entries, D10, TZ)
    d2 = cadence.weekly_burn(entries, D11, TZ)
    assert d1.points + d2.points == 31          # 25 -> 56 across the window
    assert d1.points == 16 and d2.points == 15
    assert not d1.reset_seen and not d2.reset_seen
    # A positive step credits the LATER entry's model.
    assert d1.by_model == {"claude-fable-5-1": 16}
    assert d2.by_model == {"claude-sonnet-5-5": 15}


def test_weekly_burn_midday_window_reset():
    burn = cadence.weekly_burn(_usage("plan-usage-reset.jsonl"), D12, TZ)
    # pre-reset delta (66-60) plus the post-reset segment's last reading (9)
    assert burn.points == 15
    assert burn.reset_seen is True
    assert burn.by_model == {"claude-sonnet-5-5": 6, "claude-fable-5-1": 9}


def test_weekly_burn_two_models_interleaving():
    entries = [
        {"ts": "2026-10-10T10:00:00-04:00", "model": "claude-sonnet-5-5",
         "seven_day": {"pct": 10, "resets_at": 1}},
        {"ts": "2026-10-10T11:00:00-04:00", "model": "claude-fable-5-1",
         "seven_day": {"pct": 30, "resets_at": 1}},
        {"ts": "2026-10-10T12:00:00-04:00", "model": "claude-sonnet-5-5",
         "seven_day": {"pct": 28, "resets_at": 1}},
        {"ts": "2026-10-10T13:00:00-04:00", "model": "claude-fable-5-1",
         "seven_day": {"pct": 50, "resets_at": 1}},
    ]
    burn = cadence.weekly_burn(entries, D10, TZ)
    assert burn.points == 40                    # last 50 minus first 10
    # Only positive steps are attributed: 30->10 +20 fable, 28->50 +22 fable;
    # the 30->28 dip counts toward the total but to no model.
    assert burn.by_model == {"claude-fable-5-1": 42}


def test_weekly_burn_empty_day_and_missing_window():
    assert cadence.weekly_burn([], D10, TZ) == cadence.Burn(0.0, {}, False)
    entries = _usage("plan-usage-baseline.jsonl")
    assert cadence.weekly_burn(entries, D12, TZ) == cadence.Burn(0.0, {}, False)
    bad = [{"ts": "2026-10-10T12:00:00-04:00", "model": "x"},
           {"ts": "not-a-date", "seven_day": {"pct": 5}}]
    assert cadence.weekly_burn(bad, D10, TZ) == cadence.Burn(0.0, {}, False)


# --- review_age_hours --------------------------------------------------------

def test_review_age_hours_median_odd_and_even():
    rows = [
        _rec("2026-10-11 08:00", to="Review", row="R/a.md"),
        _rec("2026-10-11 12:00", actor="robert", frm="Review", to="Done",
             row="R/a.md"),                                  # 4h
        _rec("2026-10-11 01:00", to="Review", row="R/b.md"),
        _rec("2026-10-11 07:00", actor="robert", frm="Review", to="Done",
             row="R/b.md"),                                  # 6h
        _rec("2026-10-11 20:00", to="Review", row="R/c.md"),  # still open
    ]
    assert cadence.review_age_hours(rows, D11) == 5.0      # median of 4 and 6
    assert cadence.review_age_hours(rows[:2], D11) == 4.0  # single close
    assert cadence.review_age_hours(rows, D10) is None     # Done on another day
    assert cadence.review_age_hours([], D11) is None


def test_review_age_uses_last_review_before_done():
    rows = [
        _rec("2026-10-10 08:00", to="Review", row="R/a.md"),
        _rec("2026-10-10 10:00", frm="Review", to="Blocked", row="R/a.md"),
        _rec("2026-10-11 06:00", to="Review", row="R/a.md"),
        _rec("2026-10-11 09:00", actor="robert", frm="Review", to="Done",
             row="R/a.md"),
    ]
    assert cadence.review_age_hours(rows, D11) == 3.0


# --- claude_hand_actions -----------------------------------------------------

def test_claude_hand_actions_counts_each_listed_transition():
    recs = [
        _rec("2026-10-11 01:00", actor="robert-claude-laptop",
             frm="Queued", to="Approved"),
        _rec("2026-10-11 02:00", actor="robert-claude-tower",
             frm="Blocked", to="Queued"),
        _rec("2026-10-11 03:00", actor="robert-claude-cleanroom",
             frm="In progress", to="Queued"),
        _rec("2026-10-11 04:00", actor="robert-claude-laptop",
             frm="Review", to="Done"),
        # -> Review by a non-builder: devin-overseer claimed R/x.md, a Claude
        # wrote its Review line.
        _rec("2026-10-11 05:00", actor="devin-overseer",
             frm="Approved", to="In progress", row="R/x.md"),
        _rec("2026-10-11 06:00", actor="robert-claude-laptop",
             frm="In progress", to="Review", row="R/x.md"),
        # A PR-open note counts once even though the same line is also a
        # non-builder -> Review.
        _rec("2026-10-11 07:00", actor="robert-claude-tower",
             frm="In progress", to="Review", note="opened PR #999",
             row="R/y.md"),
    ]
    assert cadence.claude_hand_actions(recs, D11) == 6


def test_claude_hand_actions_skips_everything_else():
    recs = [
        # Not a Claude actor, same transitions.
        _rec("2026-10-11 01:00", actor="devin-overseer",
             frm="Queued", to="Approved"),
        _rec("2026-10-11 02:00", actor="robert", frm="Review", to="Done"),
        # The builder's own -> Review: the same Claude claimed the row.
        _rec("2026-10-11 03:00", actor="robert-claude-laptop",
             frm="Approved", to="In progress", row="R/a.md"),
        _rec("2026-10-11 04:00", actor="robert-claude-laptop",
             frm="In progress", to="Review", row="R/a.md"),
        # Claude transitions that are not hand actions.
        _rec("2026-10-11 05:00", actor="robert-claude-laptop",
             frm="In progress", to="Blocked"),
        _rec("2026-10-11 06:00", actor="robert-claude-laptop",
             frm="Review", to="Blocked"),
        # A PR mention that is not an open, on the actor's own row.
        _rec("2026-10-11 07:30", actor="robert-claude-laptop",
             frm="Approved", to="In progress", row="R/z.md"),
        _rec("2026-10-11 08:00", actor="robert-claude-laptop",
             frm="In progress", to="Review", note="fixed in PR #774",
             row="R/z.md"),
        # A counted transition on another day.
        _rec("2026-10-10 08:00", actor="robert-claude-laptop",
             frm="Queued", to="Approved"),
    ]
    assert cadence.claude_hand_actions(recs, D11) == 0


def test_claude_hand_actions_builder_claim_may_sit_days_back():
    # devin-overseer claimed R/w.md the day before; a Claude moving it to
    # Review today is still a non-builder Review -> counts.
    recs = [
        _rec("2026-10-10 08:00", actor="devin-overseer",
             frm="Approved", to="In progress", row="R/w.md"),
        _rec("2026-10-11 09:00", actor="robert-claude-laptop",
             frm="In progress", to="Review", row="R/w.md"),
    ]
    assert cadence.claude_hand_actions(recs, D11) == 1


def test_claude_hand_actions_custom_actor_list():
    recs = [_rec("2026-10-11 01:00", actor="claude-x",
                 frm="Queued", to="Approved")]
    assert cadence.claude_hand_actions(recs, D11, ("claude-x",)) == 1
    assert cadence.claude_hand_actions(recs, D11) == 0
