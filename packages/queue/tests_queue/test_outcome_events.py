"""directive_queue_mcp.outcome_events: the attempt-outcome ledger
(Outcome_Event_Ledger_Directive, 2026-10-18) - the ten-row classify precedence,
the best-effort end/followup writers, fold, and the registry pin."""

import json

from directive_queue_mcp import config, outcome_events as oe


def _cost_record(**over):
    rec = {"repo": "DemoRepo", "file": "P.md", "agent": "devin",
           "model": "swe-2-high", "started": "2026-10-20T09:00:00",
           "ended": "2026-10-20T09:40:00", "outcome": "blocked", "actor": "devin"}
    return {**rec, **over}


def _seed_run(log_dir, pid=4242, started="2026-10-20T09:00:00"):
    """One runs.jsonl row so runner.last_runs() can answer run_id's pid half."""
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "runs.jsonl").write_text(
        json.dumps({"repo": "DemoRepo", "file": "P.md", "agent": "devin",
                    "pid": pid, "started": started}) + "\n", encoding="utf-8")


# ---- classify: one case per precedence row --------------------------------

def test_row1_review_reaches_review_whatever_the_note_says():
    assert oe.classify("review", "devin", "refused mid-run") == \
        ("reached_review", "other", "other")


def test_row2_refused_by_run_state_or_note():
    assert oe.classify("blocked", "devin", "gave up", run_state="refused") == \
        ("refused", "harness", "refused")
    assert oe.classify("blocked", "devin", "a compound command was refused") == \
        ("refused", "harness", "refused")


def test_row3_preflight_note():
    assert oe.classify("blocked", "devin", "preflight gate failed") == \
        ("blocked", "harness", "preflight")


def test_row4_quota_note():
    for note in ("quota exhausted", "hit the rate limit", "rate-limit on the API",
                 "usage limit reached"):
        assert oe.classify("blocked", "devin", note) == \
            ("blocked", "harness", "quota")


def test_row5_killed_or_died_is_process_died():
    assert oe.classify("killed", "agentflow-tick", "smart-kill tier B") == \
        ("died", "harness", "process_died")
    assert oe.classify("died", "agentflow-tick", "run pid 1 is gone") == \
        ("died", "harness", "process_died")


def test_row6_resync_note():
    assert oe.classify("blocked", "devin", "needs a resync against main") == \
        ("blocked", "coordination", "resync")


def test_row7_conflict_or_lane_note():
    assert oe.classify("blocked", "devin", "merge conflict with main") == \
        ("blocked", "coordination", "conflict")
    assert oe.classify("blocked", "devin", "another run holds the lane") == \
        ("blocked", "coordination", "conflict")


def test_row8_tests_failed_note():
    assert oe.classify("blocked", "devin", "tests fail under 3.12") == \
        ("blocked", "builder", "tests_failed")
    assert oe.classify("blocked", "devin", "pytest is red") == \
        ("blocked", "builder", "tests_failed")


def test_row9_requeue_and_supersede_starts():
    assert oe.classify("blocked", "devin", "requeue: auto-retry after reap") == \
        ("requeued", "coordination", "other")
    assert oe.classify("blocked", "devin", "superseded by a newer dispatch") == \
        ("superseded", "coordination", "other")


def test_row10_unclassifiable_is_other_never_a_guess():
    assert oe.classify("blocked", "devin", "cannot finish: missing fixture") == \
        ("blocked", "other", "other")
    assert oe.classify("blocked", "devin", None) == ("blocked", "other", "other")


def test_the_earlier_row_wins_when_a_note_matches_two():
    # "preflight" (row 3) and "pytest" (row 8) in one note -> preflight.
    assert oe.classify("blocked", "devin",
                       "preflight failed; pytest output attached") == \
        ("blocked", "harness", "preflight")


# ---- record: the `end` event ------------------------------------------------

def test_record_writes_one_v1_end_line_with_every_field():
    log_dir = config.DISPATCH_LOG_DIR
    _seed_run(log_dir)
    row = oe.record(_cost_record(), "tests fail on lint", "running", log_dir)
    assert row["v"] == 1 and row["kind"] == "end"
    assert row["run_id"] == "4242@2026-10-20T09:00:00"
    assert row["repo"] == "DemoRepo" and row["directive"] == "P.md"
    assert row["agent"] == "devin" and row["model"] == "swe-2-high"
    assert row["install"] == config.install_name()
    assert row["started"] == "2026-10-20T09:00:00"
    assert row["ended"] == "2026-10-20T09:40:00"
    assert row["outcome"] == "blocked" and row["cause_class"] == "builder"
    assert row["cause"] == "tests_failed"
    assert "ts" in row
    assert oe.read(log_dir) == [row]


def test_record_without_a_run_record_uses_none_at_ended():
    log_dir = config.DISPATCH_LOG_DIR          # no runs.jsonl at all
    row = oe.record(_cost_record(outcome="review"), None, None, log_dir)
    assert row["run_id"] == "none@2026-10-20T09:40:00"
    assert row["outcome"] == "reached_review"


# ---- followup ----------------------------------------------------------------

def test_followup_merged_then_bounced_keys_off_the_latest_end():
    log_dir = config.DISPATCH_LOG_DIR
    _seed_run(log_dir)
    end = oe.record(_cost_record(outcome="review"), "done", None, log_dir)
    merged = oe.followup("DemoRepo", "P.md", "Done", log_dir)
    assert merged["kind"] == "followup" and merged["run_id"] == end["run_id"]
    assert merged["review_verdict"] == "merged" and merged["bounced"] is False
    for status in ("In progress", "Blocked"):
        fup = oe.followup("DemoRepo", "P.md", status, log_dir)
        assert fup["review_verdict"] == "bounced" and fup["bounced"] is True


def test_followup_writes_nothing_without_an_end():
    log_dir = config.DISPATCH_LOG_DIR
    assert oe.followup("DemoRepo", "P.md", "Done", log_dir) is None
    assert oe.read(log_dir) == []


def test_followup_ignores_a_non_verdict_status():
    log_dir = config.DISPATCH_LOG_DIR
    oe.record(_cost_record(outcome="review"), "done", None, log_dir)
    assert oe.followup("DemoRepo", "P.md", "Queued", log_dir) is None
    assert [e["kind"] for e in oe.read(log_dir)] == ["end"]


def test_writes_append_never_rewrite():
    log_dir = config.DISPATCH_LOG_DIR
    first = oe.record(_cost_record(), "gave up", None, log_dir)
    oe.followup("DemoRepo", "P.md", "Done", log_dir)
    lines = oe.read(log_dir)
    assert len(lines) == 2 and lines[0] == first


# ---- failure posture ------------------------------------------------------------

def test_a_failing_write_returns_none_without_raising(tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")   # events_path's parent is a file
    assert oe.record(_cost_record(), None, None, blocker) is None
    assert oe.followup("DemoRepo", "P.md", "Done", blocker) is None


def test_a_malformed_prior_file_is_tolerated():
    log_dir = config.DISPATCH_LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / oe.EVENTS_FILENAME).write_text("not json\n{also not\n",
                                              encoding="utf-8")
    row = oe.record(_cost_record(outcome="review"), "done", None, log_dir)
    assert row is not None
    fup = oe.followup("DemoRepo", "P.md", "Done", log_dir)
    assert fup is not None and fup["run_id"] == row["run_id"]


# ---- fold ---------------------------------------------------------------------

def test_fold_merges_the_latest_followup_into_its_end():
    end = {"kind": "end", "run_id": "1@t", "outcome": "reached_review"}
    bounced = {"kind": "followup", "run_id": "1@t",
               "review_verdict": "bounced", "bounced": True}
    merged = {"kind": "followup", "run_id": "1@t",
              "review_verdict": "merged", "bounced": False}
    assert oe.fold([end, bounced, merged]) == [
        {**end, "review_verdict": "merged", "bounced": False}]


def test_fold_tolerates_malformed_entries_and_an_orphan_followup():
    end = {"kind": "end", "run_id": "1@t"}
    out = oe.fold([end, "garbage", {"kind": "end"},
                   {"kind": "followup", "run_id": "nobody",
                    "review_verdict": "merged", "bounced": False}])
    assert out == [{**end, "review_verdict": None, "bounced": None}]


# ---- registry pin ------------------------------------------------------------

def test_schema_version_matches_the_ledger_registry():
    from agentflow_loop import ledgers
    entry = ledgers.ledger("dispatch_logs/outcome_events")
    assert entry.schema_version == oe.SCHEMA_VERSION
    assert entry.relpath == "dispatch_logs/outcome_events.jsonl"
    assert entry.owner_module == "directive_queue_mcp.outcome_events"
