"""directive_queue_mcp.costs: the per-directive cost ledger (Per_Directive_Cost_Directive.md,
2026-09-26) - classify_outcome, record_end, and supervision_touches."""

import json
from datetime import datetime

from directive_queue_mcp import config, costs, service
from tests_queue.test_service import add_directive, ws  # noqa: F401  (fixture)


# ---- classify_outcome ----------------------------------------------------------------

def test_review_is_always_review():
    assert costs.classify_outcome("Review", "devin", None) == "review"
    assert costs.classify_outcome("Review", "agentflow-tick", "anything") == "review"


def test_smart_kill_note_is_killed_even_with_the_tick_actor():
    note = "smart-kill tier B: stalled 12m; autosave committed; ended terminated"
    assert costs.classify_outcome("Blocked", "agentflow-tick", note) == "killed"


def test_tick_actor_without_a_smart_kill_note_is_died():
    note = "run pid 4242 is gone and the directive never moved; started 2026-09-26T09:00:00"
    assert costs.classify_outcome("Blocked", "agentflow-tick", note) == "died"


def test_a_self_report_or_human_block_is_blocked():
    assert costs.classify_outcome("Blocked", "devin", "cannot finish: missing fixture") == "blocked"
    assert costs.classify_outcome("Blocked", "robert-claude", "stalled by hand") == "blocked"


def test_every_other_transition_is_not_a_run_ending():
    assert costs.classify_outcome("Approved", "robert-claude", None) is None
    assert costs.classify_outcome("Queued", "agentflow-tick", None) is None
    assert costs.classify_outcome("Done", "robert-claude", None) is None
    # Blocked is only a run ending when it LEFT "In progress" - classify_outcome itself
    # doesn't see expected_status, so record_end is what gates on it (tested below).


# ---- record_end ------------------------------------------------------------------------

def test_record_end_is_a_noop_off_an_in_progress_expected_status(tmp_path):
    assert costs.record_end("DemoRepo", "P.md", "Approved", "Queued", "robert-claude",
                            None, None, datetime.now(), log_dir=tmp_path) is None
    assert not (tmp_path / costs.COSTS_FILENAME).exists()


def test_record_end_computes_wall_minutes_from_the_matching_run(tmp_path):
    run = {"agent": "devin", "model": "swe-1.5", "lane": None,
          "started": "2026-09-26T09:00:00"}
    now = datetime(2026, 9, 26, 9, 25, 0)
    rec = costs.record_end("DemoRepo", "P.md", "Review", "In progress", "devin", "done",
                           run, now, log_dir=tmp_path)
    assert rec["outcome"] == "review"
    assert rec["wall_minutes"] == 25.0
    assert rec["agent"] == "devin"
    assert rec["model"] == "swe-1.5"
    assert rec["requeue_ordinal"] == 1
    on_disk = costs.read(tmp_path)
    assert on_disk == [rec]


def test_record_end_without_a_run_record_still_counts_the_ending(tmp_path):
    """A directive that reached Review/Blocked without a matching runs.jsonl row (finished
    outside a dispatch, or the run record aged out) gets null fields, never a guess."""
    rec = costs.record_end("DemoRepo", "P.md", "Blocked", "In progress", "devin",
                           "gave up", None, datetime.now(), log_dir=tmp_path)
    assert rec["agent"] is None
    assert rec["wall_minutes"] is None
    assert rec["outcome"] == "blocked"
    assert rec["requeue_ordinal"] == 1


def test_requeue_ordinal_counts_prior_endings_for_the_same_directive(tmp_path):
    for _ in range(3):
        rec = costs.record_end("DemoRepo", "P.md", "Blocked", "In progress", "devin",
                               "died", None, datetime.now(), log_dir=tmp_path)
    assert rec["requeue_ordinal"] == 3
    # A different directive's ordinal starts fresh.
    other = costs.record_end("DemoRepo", "Q.md", "Review", "In progress", "devin", None,
                             None, datetime.now(), log_dir=tmp_path)
    assert other["requeue_ordinal"] == 1


def test_record_end_never_raises_on_a_garbage_run(tmp_path):
    assert costs.record_end("DemoRepo", "P.md", "Review", "In progress", "devin", None,
                            {"started": "not-a-timestamp"}, datetime.now(),
                            log_dir=tmp_path)["wall_minutes"] is None


def test_costs_path_defaults_beside_dispatch_log_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DISPATCH_LOG_DIR", tmp_path / "dispatch_logs")
    assert costs.costs_path() == tmp_path / "dispatch_logs" / "costs.jsonl"


# ---- supervision_touches -----------------------------------------------------------------

def test_no_approved_entry_is_zero_touches():
    assert costs.supervision_touches(("2026-09-24 09:00 · robert-claude · Draft → Queued",)) == 0


def test_a_clean_hands_off_run_between_approved_and_done_is_zero():
    log = (
        "2026-09-24 09:00 · robert-claude · Queued → Approved",
        "2026-09-24 09:01 · dispatcher · Approved → In progress — dispatched devin",
        "2026-09-24 11:00 · devin · In progress → Review — done",
        "2026-09-24 12:00 · robert-claude · Review → Done",
    )
    # Neither "dispatcher" (the launch's own note) nor "devin" (the dispatched agent
    # itself) is a DISPATCH_ACTORS member - nothing in between counts.
    assert costs.supervision_touches(log) == 0


def test_a_requeue_cycle_between_approved_and_done_counts_every_touch():
    log = (
        "2026-09-24 09:00 · robert-claude · Queued → Approved",             # start (excluded)
        "2026-09-24 09:01 · dispatcher · Approved → In progress — dispatched devin",
        "2026-09-24 10:00 · agentflow-tick · In progress → Blocked — run pid gone",
        "2026-09-24 10:01 · agentflow-tick · Blocked → Queued — auto-retry: run pid gone",
        "2026-09-24 10:02 · agentflow-tick · Queued → Approved",            # a re-arrival, not the boundary
        "2026-09-24 10:03 · dispatcher · Approved → In progress — dispatched devin",
        "2026-09-24 12:00 · devin · In progress → Review — done",
        "2026-09-24 12:30 · robert-claude · Review → Done",                 # end (excluded)
    )
    # The FIRST Approved starts the window (not the last): every agentflow-tick line from
    # the requeue cycle - the reap, the retry, and its own re-Approval - falls inside it and
    # counts, exactly the intervention the benchmark's "hands-off" reading is measuring.
    assert costs.supervision_touches(log) == 3


def test_no_done_yet_counts_to_the_end_of_the_log():
    log = (
        "2026-09-24 09:00 · robert-claude · Queued → Approved",
        "2026-09-24 09:01 · dispatcher · Approved → In progress — dispatched devin",
        "2026-09-24 10:00 · robert-claude · In progress → Blocked — checking in",
    )
    assert costs.supervision_touches(log) == 1


# ---- integration: service.set_status writes the ledger -----------------------------------

def test_blocked_transition_through_service_writes_the_ledger(ws):
    """service.set_status is the one place every caller (a self-reporting dispatch, wip.py's
    dead-run reap, kill.py's sweep) ends up - hooking it there means costs.jsonl fills in
    for all three without a second call site."""
    repo, launched = ws
    add_directive(repo, "In progress", "devin")
    out = service.set_status("DemoRepo", "Phase_1_Directive.md", "Blocked", "In progress",
                             actor="devin", note="cannot finish: missing fixture")
    assert out["status"] == "Blocked"
    records = costs.read(config.DISPATCH_LOG_DIR)
    assert len(records) == 1
    assert records[0]["repo"] == "DemoRepo"
    assert records[0]["file"] == "Phase_1_Directive.md"
    assert records[0]["outcome"] == "blocked"


def test_tick_actor_reap_through_service_is_recorded_as_died(ws):
    repo, launched = ws
    add_directive(repo, "In progress", "devin")
    service.set_status("DemoRepo", "Phase_1_Directive.md", "Blocked", "In progress",
                       actor="agentflow-tick",
                       note="run pid 123 is gone and the directive never moved; started x")
    records = costs.read(config.DISPATCH_LOG_DIR)
    assert records[0]["outcome"] == "died"


def test_a_non_ending_transition_through_service_writes_nothing(ws):
    repo, launched = ws
    add_directive(repo, "Queued", "devin")
    service.set_status("DemoRepo", "Phase_1_Directive.md", "Approved", "Queued",
                       actor="robert-claude")
    assert costs.read(config.DISPATCH_LOG_DIR) == []


# ---- outcome_events hook ---------------------------------------------------------------

def test_the_outcome_hook_never_changes_record_ends_return(tmp_path):
    """The outcome_events hook rides inside record_end but is invisible to its
    contract: the run ending still returns the same costs record, a non-ending
    still returns None - and a directive leaving Review drops a followup keyed
    by its latest end's run_id."""
    from directive_queue_mcp import outcome_events
    log_dir = config.DISPATCH_LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "runs.jsonl").write_text(
        json.dumps({"repo": "DemoRepo", "file": "P.md", "agent": "devin",
                    "pid": 4242, "started": "2026-09-26T09:00:00"}) + "\n",
        encoding="utf-8")
    run = {"agent": "devin", "started": "2026-09-26T09:00:00"}
    rec = costs.record_end("DemoRepo", "P.md", "Review", "In progress", "devin",
                           "done", run, datetime(2026, 9, 26, 9, 25, 0),
                           log_dir=log_dir)
    assert rec["outcome"] == "review"           # unchanged, hook or no hook
    ends = [e for e in outcome_events.read(log_dir) if e["kind"] == "end"]
    assert ends[0]["run_id"] == "4242@2026-09-26T09:00:00"
    assert ends[0]["outcome"] == "reached_review"
    assert costs.record_end("DemoRepo", "P.md", "Done", "Review", "robert-claude",
                            None, None, datetime.now(), log_dir=log_dir) is None
    fups = [e for e in outcome_events.read(log_dir) if e["kind"] == "followup"]
    assert fups[0]["run_id"] == ends[0]["run_id"]
    assert fups[0]["review_verdict"] == "merged" and fups[0]["bounced"] is False
