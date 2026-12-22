"""The pure half of the ownership sweep (Ownership_Lease_Expiry_Directive):
settings parsing, the judge's three rules in order, and the reassign plan.
Everything in and out is a value - no seam, no clock, no filesystem."""
from datetime import datetime, timedelta

from agentflow_loop import ownership_lease as ol

NOW = datetime(2026, 10, 10, 12, 0)
OLD = NOW - timedelta(hours=20)
FRESH = NOW - timedelta(hours=1)


def settings(**over):
    return ol.OwnershipSettings(**over)


# --- settings: [queue] ownership_* parsing ------------------------------------


def test_settings_defaults():
    s = ol.from_queue_config({})
    assert s.stale_in_progress_hours == 6.0
    assert s.owner_offline_days == 3.0
    assert s.offline_actors == frozenset({"claude-cloud"})
    assert s.reassign_to is None


def test_settings_parse_the_configured_values():
    s = ol.from_queue_config({
        "ownership_stale_in_progress_hours": 12,
        "ownership_owner_offline_days": 7.5,
        "ownership_offline_actors": ["claude-cloud", "gone-lane"],
        "ownership_reassign_to": "devin-laptop"})
    assert s.stale_in_progress_hours == 12.0
    assert s.owner_offline_days == 7.5
    assert s.offline_actors == frozenset({"claude-cloud", "gone-lane"})
    assert s.reassign_to == "devin-laptop"


def test_settings_fall_back_on_junk_never_raise():
    s = ol.from_queue_config({
        "ownership_stale_in_progress_hours": "soon",
        "ownership_owner_offline_days": -1,
        "ownership_offline_actors": "claude-cloud",
        "ownership_reassign_to": 0})
    assert s == ol.from_queue_config({})
    # a non-dict section is the same as no section
    assert ol.from_queue_config(None) == ol.OwnershipSettings()


def test_an_explicit_actor_list_replaces_the_default_set():
    s = ol.from_queue_config({"ownership_offline_actors": ["gone-lane"]})
    assert "claude-cloud" not in s.offline_actors


# --- judge: stale in-progress ownership ---------------------------------------


def test_stale_in_progress_verdict():
    row = {"status": "In progress", "assigned_to": "devin-laptop",
           "run_alive": False, "last_run_at": OLD, "last_log_at": None}
    v = ol.judge(row, NOW, settings())
    assert v.kind == ol.STALE_IN_PROGRESS and v.reason


def test_a_live_run_is_never_stale():
    row = {"status": "In progress", "assigned_to": "devin-laptop",
           "run_alive": True, "last_run_at": OLD, "last_log_at": None}
    assert ol.judge(row, NOW, settings()).kind == ol.OK


def test_the_stale_window_is_a_strict_greater_than():
    # exactly at the boundary the proof of life still counts: ok at 6h, stale
    # past it. The log proof and the run proof share the "newest wins" rule.
    for probe in ("last_run_at", "last_log_at"):
        row = {"status": "In progress", "run_alive": False, probe: FRESH}
        assert ol.judge(row, NOW, settings()).kind == ol.OK
        row = {"status": "In progress", "run_alive": False,
               probe: NOW - timedelta(hours=6.0)}
        assert ol.judge(row, NOW, settings()).kind == ol.OK
        row = {"status": "In progress", "run_alive": False,
               probe: NOW - timedelta(hours=6.0, seconds=1)}
        assert ol.judge(row, NOW, settings()).kind == ol.STALE_IN_PROGRESS


def test_the_newest_proof_of_life_is_what_counts():
    # A stale run record with a fresh status-log entry is a row something just
    # touched - not stale. The fresh proof can come from either field.
    row = {"status": "In progress", "run_alive": False,
           "last_run_at": OLD, "last_log_at": FRESH}
    assert ol.judge(row, NOW, settings()).kind == ol.OK
    row = {"status": "In progress", "run_alive": False,
           "last_run_at": FRESH, "last_log_at": OLD}
    assert ol.judge(row, NOW, settings()).kind == ol.OK


def test_no_proof_of_life_on_record_is_stale():
    row = {"status": "In progress", "run_alive": False,
           "last_run_at": None, "last_log_at": None}
    v = ol.judge(row, NOW, settings())
    assert v.kind == ol.STALE_IN_PROGRESS and "no proof of life" in v.reason


# --- judge: offline ownership ---------------------------------------------------


def test_an_actor_gone_for_good_is_offline_whatever_presence_says():
    for status in ("Queued", "Approved", "In progress", "Blocked"):
        row = {"status": status, "assigned_to": "claude-cloud",
               "run_alive": True, "last_seen": NOW}
        v = ol.judge(row, NOW, settings())
        assert v.kind == ol.OWNER_OFFLINE, status


def test_a_live_lane_past_the_presence_window_is_offline():
    row = {"status": "Queued", "assigned_to": "devin-tower",
           "last_seen": NOW - timedelta(days=3.1)}
    assert ol.judge(row, NOW, settings()).kind == ol.OWNER_OFFLINE
    row["last_seen"] = NOW - timedelta(days=3.0)
    assert ol.judge(row, NOW, settings()).kind == ol.OK
    row["last_seen"] = NOW - timedelta(hours=2)
    assert ol.judge(row, NOW, settings()).kind == ol.OK


def test_never_seen_is_offline_only_for_a_declared_gone_actor():
    # Presence simply does not track some actors - a None last_seen cannot
    # make a live lane offline, or every untracked assignee would churn.
    row = {"status": "Queued", "assigned_to": "devin-tower", "last_seen": None}
    assert ol.judge(row, NOW, settings()).kind == ol.OK
    row["assigned_to"] = "claude-cloud"
    assert ol.judge(row, NOW, settings()).kind == ol.OWNER_OFFLINE


def test_statuses_with_no_owner_never_verdict():
    # Review is Robert's queue and the terminal states own nothing - even an
    # assignee gone for good leaves them alone.
    for status in ("Review", "Done", "Draft", "Canceled"):
        row = {"status": status, "assigned_to": "claude-cloud"}
        assert ol.judge(row, NOW, settings()).kind == ol.OK, status


def test_unassigned_and_empty_rows_are_ok():
    for row in ({"status": "Queued"}, {"status": "In progress", "run_alive": True},
                {}, {"status": "Queued", "assigned_to": ""}):
        assert ol.judge(row, NOW, settings()).kind == ol.OK


def test_a_stale_verdict_wins_over_an_offline_one():
    # Rule order is stale-then-offline: a dead run AND a gone actor reports
    # the run first - the release path is the narrower, safer correction.
    row = {"status": "In progress", "assigned_to": "claude-cloud",
           "run_alive": False, "last_run_at": OLD, "last_log_at": None}
    assert ol.judge(row, NOW, settings()).kind == ol.STALE_IN_PROGRESS


def test_the_windows_are_configurable():
    s = settings(stale_in_progress_hours=48.0, owner_offline_days=30.0)
    row = {"status": "In progress", "run_alive": False, "last_run_at": OLD}
    assert ol.judge(row, NOW, s).kind == ol.OK
    row = {"status": "Queued", "assigned_to": "devin-tower",
           "last_seen": NOW - timedelta(days=10)}
    assert ol.judge(row, NOW, s).kind == ol.OK


# --- plan_reassign --------------------------------------------------------------


def test_plan_reassign():
    # The gone install's rows always go to the human, and no plan ever names
    # the dead actor itself or a protected lane's own dead name back.
    s = settings(reassign_to="devin-laptop")
    row = {"assigned_to": "claude-cloud"}
    assert ol.plan_reassign(row, s) == "robert"
    row = {"assigned_to": "devin-tower"}
    assert ol.plan_reassign(row, s) == "devin-laptop"
    # no configured target: the default assignee, else the human
    assert ol.plan_reassign(row, settings()) == "robert"
    assert ol.plan_reassign(row, settings(),
                            default_assignee="devin-laptop") == "devin-laptop"
    # every configured candidate IS the dead actor: the human is the
    # last-resort target, never the dead actor back
    s = settings(reassign_to="devin-tower")
    assert ol.plan_reassign({"assigned_to": "devin-tower"}, s,
                            default_assignee="devin-tower") == "robert"
