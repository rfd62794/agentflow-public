"""The Repair Detection System's five stall detectors (Pulse_Tiered_Scheduler).

Each detector is read-only arithmetic over a signal the harness already
records - inbox trigger ages, levels.json's dispatch_skipped streak, verify
request TTLs, unpushed queue-status commits, the pulse log's stale_worktrees
counts. The seams are injected: nothing here fetches, pushes or writes state,
and a signal that cannot be read yields no finding rather than a guessed
stall.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import inbox, stall_checks

NOW = datetime(2026, 11, 16, 12, 0)


def _settings(tmp_path, **kw):
    sd = tmp_path / "state"
    base = dict(state_dir=sd, inbox=sd / "inbox", done=sd / "done",
                log_file=sd / "agentflow.log", pulse=SimpleNamespace(
                    flow_minutes=(5, 5)))
    base.update(kw)
    return SimpleNamespace(**base)


def _quiet(tmp_path, **kw):
    """doctor_checks with every detector starved of input except the one the
    test feeds - each kwarg overrides that detector's seam."""
    settings = kw.pop("settings", _settings(tmp_path))
    args = dict(now=kw.pop("now", NOW),
                claude_ok=lambda s, now: kw.get("claude_ok_v", True),
                pending=lambda: kw.get("pending_v", []),
                git=lambda repo, *a: kw.get("git_v", (128, "")),
                open_verify=lambda s: kw.get("verify_v", []),
                worktree_counts=kw.get("counts_v", []))
    return stall_checks.doctor_checks(settings, **args)


def _trigger(st_, kind, *, age_min=0, **fields):
    trig = inbox.new_trigger(kind, NOW - timedelta(minutes=age_min),
                             fields.pop("key", "k"), False, **fields)
    return inbox.write(trig, st_.inbox)


# --- inbox age: queue-kind triggers unclaimed past the fallback window --------

def test_an_old_unclaimed_queue_trigger_is_a_finding(tmp_path):
    """The 14-hour drain starvation's exact signal: a review/triage trigger
    sitting past FALLBACK_AFTER_MIN while claude is not paused."""
    st_ = _settings(tmp_path)
    _trigger(st_, "review", age_min=60, repo="R", file="X.md")
    rows = _quiet(tmp_path, settings=st_)
    assert rows == [(False, "stall: inbox: 1 queue trigger(s) unclaimed past "
                            "25 min - intake starved")]


def test_a_fresh_trigger_and_a_paused_claude_are_not_stalls(tmp_path):
    """Intake cannot be starving work it just saw, and a budget gate holding
    the drain is policy, not a stall - the finding is gated on claude_ok."""
    st_ = _settings(tmp_path)
    _trigger(st_, "review", age_min=5, repo="R", file="X.md")
    assert _quiet(tmp_path, settings=st_) == []

    st2 = _settings(tmp_path / "paused")
    _trigger(st2, "review", age_min=60, repo="R", file="X.md")
    assert _quiet(tmp_path, settings=st2, claude_ok_v=False) == []


def test_a_non_queue_kind_trigger_is_not_the_drain_stall(tmp_path):
    """question/memory/exited triggers have their own consumers - only the
    queue kinds the janitor owns count toward an intake-starved finding."""
    st_ = _settings(tmp_path)
    _trigger(st_, "question", age_min=60, key="q")
    assert _quiet(tmp_path, settings=st_) == []


# --- dispatch_skipped: the queue lane's own recorded streak --------------------

def test_a_dispatch_skip_streak_is_a_finding(tmp_path):
    """levels.json's dispatch_skipped row reaching the streak threshold names
    the gate's own reason - the starved lane, read back."""
    st_ = _settings(tmp_path)
    st_.state_dir.mkdir(parents=True)
    (st_.state_dir / "levels.json").write_text(json.dumps(
        {"dispatch_skipped": {"streak": 3,
                              "reason": "devin budget gate: dispatch_ok=false"}}),
        encoding="utf-8")
    rows = _quiet(tmp_path, settings=st_)
    assert rows == [(False, "stall: dispatch: queue step skipped 3 passes "
                            "in a row (devin budget gate: dispatch_ok=false) "
                            "- dispatch starved")]


def test_a_one_off_dispatch_skip_is_not_a_finding(tmp_path):
    st_ = _settings(tmp_path)
    st_.state_dir.mkdir(parents=True)
    (st_.state_dir / "levels.json").write_text(json.dumps(
        {"dispatch_skipped": {"streak": 1, "reason": "another tick"}}),
        encoding="utf-8")
    assert _quiet(tmp_path, settings=st_) == []


def test_malformed_levels_json_is_silent(tmp_path):
    """A truncated levels.json mid-write is an honest unknown - no finding,
    never a guessed streak."""
    st_ = _settings(tmp_path)
    st_.state_dir.mkdir(parents=True)
    (st_.state_dir / "levels.json").write_text("{dispatch_", encoding="utf-8")
    assert _quiet(tmp_path, settings=st_) == []


# --- verify wait: open requests past their own TTL -----------------------------

def test_a_verify_request_past_its_ttl_is_a_finding(tmp_path):
    """The lane's expiry pass requeues at request_timeout, so a request older
    than that is a serving pass that never ran - the HeavySlotTimeouts stall."""
    req = {"id": "v-1", "type": "request",
           "requested_at": (NOW.astimezone() - timedelta(hours=3)).isoformat()}
    rows = _quiet(tmp_path, verify_v=[req])
    assert len(rows) == 1 and not rows[0][0]
    assert "v-1" in rows[0][1] and "180 min" in rows[0][1]


def test_a_fresh_verify_request_and_an_unreadable_ledger_are_quiet(tmp_path):
    req = {"id": "v-2", "type": "request",
           "requested_at": NOW.astimezone().isoformat()}
    assert _quiet(tmp_path, verify_v=[req]) == []
    # None is the honest-unknown answer - a relay that cannot be read locally
    # says nothing rather than guessing.
    assert _quiet(tmp_path, verify_v=None) == []


# --- queue-push debt: unpushed status commits older than N flow passes ---------

def test_old_unpushed_status_commits_are_a_finding(tmp_path):
    """The 15s-push-vs-170s-hook starvation: pending_repos with @{u}..HEAD
    commits older than three flow passes means flush_pending keeps failing."""
    old = str(int(NOW.timestamp() - 4000))
    rows = _quiet(tmp_path, pending_v=["/repo/Queue"],
                  git_v=(0, f"{old}\n{int(NOW.timestamp())}\n"))
    assert len(rows) == 1 and not rows[0][0]
    assert "Queue" in rows[0][1] and "unpushed status commit(s)" in rows[0][1]


def test_recent_unpushed_commits_and_unmeasurable_repos_are_quiet(tmp_path):
    fresh = str(int(NOW.timestamp() - 60))
    assert _quiet(tmp_path, pending_v=["/repo/Q"], git_v=(0, fresh)) == \
        []
    # no upstream on record: the age cannot be said, so nothing is said.
    assert _quiet(tmp_path, pending_v=["/repo/Q"], git_v=(128, "no upstream")) == \
        []


# --- worktree creep: the pulse log's stale_worktrees history -------------------

def test_three_rising_stale_worktree_counts_are_a_finding(tmp_path):
    rows = _quiet(tmp_path, counts_v=[1, 2, 3])
    assert rows == [(False, "stall: worktrees: climbing 1 -> 2 -> 3 "
                            "over 3 passes - cleanup starved")]


def test_flat_or_falling_counts_are_not_creep(tmp_path):
    assert _quiet(tmp_path, counts_v=[1, 2, 2]) == []
    assert _quiet(tmp_path, counts_v=[3, 2, 1]) == []
    assert _quiet(tmp_path, counts_v=[1, 2]) == []
    assert _quiet(tmp_path, counts_v=[0, 0, 0]) == []


def test_pulse_worktree_counts_reads_the_log_tail(tmp_path):
    """The growth history comes out of the agentflow.log `pulse {...}`
    summary lines, oldest first - pulse-seen.json keeps no history."""
    st_ = _settings(tmp_path)
    st_.state_dir.mkdir(parents=True)
    lines = ["2026-11-16 10:00:00 pulse {\"stale_worktrees\": [\"a\"]}",
             "2026-11-16 10:05:00 other line",
             "2026-11-16 10:10:00 pulse {\"stale_worktrees\": [\"a\", \"b\"]}",
             "2026-11-16 10:15:00 pulse {\"stale_worktrees\": [\"a\", \"b\", \"c\"]}"]
    st_.log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert stall_checks._pulse_worktree_counts(st_) == [1, 2, 3]


def test_pulse_worktree_counts_survives_a_missing_log(tmp_path):
    assert stall_checks._pulse_worktree_counts(_settings(tmp_path)) == []


# --- the row shape and the isolation contract -----------------------------------

def test_a_raising_detector_never_breaks_the_others(tmp_path):
    """One detector crashing is an honest unknown for that signal only - the
    other four still report, and doctor keeps its row."""
    st_ = _settings(tmp_path)
    st_.state_dir.mkdir(parents=True)
    (st_.state_dir / "levels.json").write_text(json.dumps(
        {"dispatch_skipped": {"streak": 5, "reason": "x"}}), encoding="utf-8")

    def boom(s):
        raise RuntimeError("ledger exploded")

    rows = stall_checks.doctor_checks(
        st_, now=NOW, claude_ok=lambda s, n: True, pending=lambda: [],
        git=lambda r, *a: (1, ""), open_verify=boom, worktree_counts=[])
    assert rows == [(False, "stall: dispatch: queue step skipped 5 passes "
                            "in a row (x) - dispatch starved")]


def test_every_finding_is_a_doctor_row(tmp_path):
    """Findings arrive as (ok=False, 'stall: ...') tuples - the exact row
    shape checks.doctor_findings and the pulse debounce consume."""
    st_ = _settings(tmp_path)
    _trigger(st_, "review", age_min=60, repo="R", file="X.md")
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "levels.json").write_text(json.dumps(
        {"dispatch_skipped": {"streak": 2, "reason": "y"}}), encoding="utf-8")
    rows = _quiet(tmp_path, settings=st_)
    assert len(rows) == 2
    assert all(ok is False and line.startswith("stall: ")
               for ok, line in rows)


# --- Flow_Budget_Squeeze: a hook-slow repo's debt is read in full passes -------

def _push_debt(tmp_path, age_s, hook_slow):
    stamp = str(int(NOW.timestamp() - age_s))
    st_ = _settings(tmp_path, pulse=SimpleNamespace(flow_minutes=(5, 5),
                                                    full_minutes=(30, 30)))
    return stall_checks.doctor_checks(
        st_, now=NOW, claude_ok=lambda s, now: True,
        pending=lambda: ["/repo/Slow"], git=lambda repo, *a: (0, stamp),
        open_verify=lambda s: [], worktree_counts=[],
        hook_slow=lambda repo: hook_slow)


def test_a_deferred_hook_repo_is_not_push_debt_at_three_flow_passes(tmp_path):
    three_flow_passes_plus = 3 * 5 * 60 + 60
    assert _push_debt(tmp_path, three_flow_passes_plus, hook_slow=True) == []
    rows = _push_debt(tmp_path, three_flow_passes_plus, hook_slow=False)
    assert len(rows) == 1 and "over 3 flow passes" in rows[0][1]


def test_a_deferred_hook_repo_is_debt_past_two_full_passes(tmp_path):
    rows = _push_debt(tmp_path, 2 * 30 * 60 + 60, hook_slow=True)
    assert len(rows) == 1 and not rows[0][0]
    assert "over 2 full passes" in rows[0][1]


# --- the dirt watch: a deferred repo's state tag rides the finding ---------------

def test_a_deferred_repo_names_its_state_on_the_debt_line(tmp_path):
    """Queue_Push_Flush_Skips_Unpushable: a wedged checkout is nameable at a
    glance - the flush's pending_defer_state tag lands on the doctor row, so
    'ExampleScraper dirty' reads as a deferred wedge, not a mystery retry."""
    stamp = str(int(NOW.timestamp() - 4000))
    rows = stall_checks.doctor_checks(
        _settings(tmp_path), now=NOW, claude_ok=lambda s, now: True,
        pending=lambda: ["/repo/Wedged"], git=lambda repo, *a: (0, stamp),
        open_verify=lambda s: [], worktree_counts=[],
        push_state=lambda repo: "dirty")
    assert len(rows) == 1 and not rows[0][0]
    assert "Wedged" in rows[0][1] and "deferred: dirty" in rows[0][1]


def test_a_repo_with_no_defer_state_keeps_the_plain_line(tmp_path):
    stamp = str(int(NOW.timestamp() - 4000))
    rows = stall_checks.doctor_checks(
        _settings(tmp_path), now=NOW, claude_ok=lambda s, now: True,
        pending=lambda: ["/repo/Q"], git=lambda repo, *a: (0, stamp),
        open_verify=lambda s: [], worktree_counts=[],
        push_state=lambda repo: None)
    assert len(rows) == 1 and "deferred:" not in rows[0][1]
