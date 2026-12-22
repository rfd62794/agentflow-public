"""verify_adaptive - the three phases of Verify_Adaptive_Time_Limits_Directive.

- P1 `run_watched`: the stall watchdog, the projection math (warn and
  abort), the hard ceiling, the cold-start reseed - all against a scripted
  fake Popen, a fake clock and a fake sleeper, so the suite's "progress" is
  deterministic and no real process runs.
- P2 `inconclusive`: outcome naming, the payload fields, the park ledger's
  kind/reason/tier record, and the downstream readers (merge-ready, merge
  defer, review, lane settle) treating a kill as infrastructure, never a
  defect.
- P3 the scale: scaled_measured_limit's p90/clamp/load-ratio math and the
  lane's capacity gate, with cpu_pct and the ledgers faked.

The disabled default must be byte-identical to before: one test proves
enabled=false takes the legacy procs.run_killing_tree path untouched.
"""

import os
import time
from types import SimpleNamespace

import pytest

from agentflow_loop import (doctor, merge_defer, merge_ready, procs,
                            review_step, verify, verify_adaptive, verify_lane,
                            verify_lane_skip, verify_recipe, verify_reports,
                            verify_setup_env)


@pytest.fixture(autouse=True)
def _release_held_lane_locks(monkeypatch):
    """test_verify_lane's own per-worker private lane-lock name, copied: a
    run_one test ending mid-hold must not wedge this process's next pass."""
    monkeypatch.setattr(
        verify_lane, "LOCK_NAME",
        f"agentflow-verify-lane-test-{os.getpid()}.lock")
    yield
    for holder in list(verify_lane._LOCKS):
        verify_lane._LOCKS.pop(holder).release()


@pytest.fixture
def clone(tmp_path):
    from tests_loop.test_verify_lane import make_clone
    return make_clone(tmp_path)


# ---- the scripted process -----------------------------------------------------

class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += float(s)


class _Stream:
    """One scripted pipe direction: a line exists when the clock reaches its
    time; a dead process ends the stream so the reader threads never wedge."""

    def __init__(self, events, clock, alive):
        self._events = sorted(events)
        self._clock, self._alive = clock, alive

    def __iter__(self):
        return self

    def __next__(self):
        while self._events and self._alive():
            if self._clock() >= self._events[0][0]:
                return self._events.pop(0)[1]
            time.sleep(0.0005)
        raise StopIteration


class _Proc:
    """A Popen stand-in: scripted out/err events, an optional scripted exit
    time, poll() answering like the real call."""

    def __init__(self, clock, *, exit_at=None, exit_code=0, out=(), err=()):
        self._clock, self._exit_at, self._exit_code = clock, exit_at, exit_code
        self.returncode = None
        self.pid = 4321
        self.stdout = _Stream(out, clock, lambda: self.returncode is None)
        self.stderr = _Stream(err, clock, lambda: self.returncode is None)

    def poll(self):
        if self._exit_at is not None and self._clock() >= self._exit_at:
            self.returncode = self._exit_code
        return self.returncode

    def communicate(self, timeout=None):
        return "", ""

    def wait(self, timeout=None):
        return self.returncode if self.returncode is not None else 0

    def kill(self):
        self.returncode = -9


def _watched(monkeypatch, *, out=(), err=(), exit_at=None, exit_code=0,
             timeout=100.0, cfg=None, poll_s=5.0):
    """Run run_watched against a scripted process; the fake clock only
    advances through the watcher's own sleeper, one poll_s per tick. Each
    tick yields 10ms of real time so the reader threads drain whatever the
    script made visible at this clock - otherwise the fake clock would outrun
    a real thread's scheduling and progress stamps would race."""
    clock = _Clock()
    proc = _Proc(clock, exit_at=exit_at, exit_code=exit_code,
                 out=out, err=err)
    monkeypatch.setattr(procs, "_kill_tree",
                        lambda p: setattr(p, "returncode", -9))

    def _sleep(s):
        clock.advance(s)
        time.sleep(0.01)

    code, text = verify_adaptive.run_watched(
        "fake suite", ".", shell=True, timeout=timeout,
        cfg=cfg or verify_adaptive.ADAPTIVE_DEFAULTS,
        popen=lambda *a, **k: proc, clock=clock,
        sleeper=_sleep, poll_s=poll_s)
    return code, text, proc


def _cfg(**kw):
    return {**verify_adaptive.ADAPTIVE_DEFAULTS, "enabled": True, **kw}


# ---- config ------------------------------------------------------------------

def test_config_defaults_and_merge():
    cfg = verify_adaptive.config_for(None)
    assert cfg["enabled"] is False and cfg["project_action"] == "warn"
    settings = SimpleNamespace(verify={"adaptive": {
        "enabled": True, "stall_s": 120, "project_action": "abort",
        "bogus_key": "x"}})
    cfg = verify_adaptive.config_for(settings)
    assert cfg["enabled"] is True and cfg["stall_s"] == 120
    assert cfg["project_action"] == "abort"
    assert "bogus_key" not in cfg
    # a bad project_action and a non-dict section fall back, never fail
    bad = verify_adaptive.config_for(SimpleNamespace(
        verify={"adaptive": {"project_action": "explode",
                             "enabled": "yes"}}))
    assert bad["project_action"] == "warn" and bad["enabled"] is True
    flat = verify_adaptive.config_for(SimpleNamespace(verify={"adaptive": 3}))
    assert flat["enabled"] is False


# ---- P1: the stall watchdog ---------------------------------------------------

def test_an_advancing_suite_is_never_killed_before_the_hard_ceiling(
        monkeypatch):
    """Progress markers keep landing; the run finishes inside its limit."""
    code, text, _ = _watched(
        monkeypatch, timeout=20,
        out=[(0, "t.test_a [10%]\n"), (5, "t.test_b [25%]\n"),
             (10, "t.test_c [60%]\n"), (15, "t.test_d [95%]\n")],
        exit_at=18, exit_code=0,
        cfg=_cfg(stall_s=15, project_min_pct=90, project_min_s=0))
    assert code == 0 and "<stalled>" not in text and "<timed out>" not in text


def test_a_frozen_suite_dies_as_stalled(monkeypatch):
    """One early marker, then silence: the watchdog kills at stall_s, long
    before the hard ceiling."""
    code, text, _ = _watched(
        monkeypatch, timeout=100,
        out=[(0, "t.test_a [40%]\n")],
        cfg=_cfg(stall_s=10, project_min_pct=90))
    assert code == "stalled"
    assert "stalled: no progress for" in text
    assert "process tree killed" in text


def test_a_marker_less_runner_stalls_on_its_own_silence(monkeypatch):
    """No `[NN%]` markers at all: the last output line is the activity
    signal, so a runner that stops printing stalls the same way."""
    code, text, _ = _watched(
        monkeypatch, timeout=100,
        out=[(0, "compiling tests...\n"), (4, "collecting 400 items\n")],
        cfg=_cfg(stall_s=10, project_min_pct=90))
    assert code == "stalled"


def test_a_marker_less_runner_that_keeps_printing_is_not_stalled(
        monkeypatch):
    code, text, _ = _watched(
        monkeypatch, timeout=30,
        out=[(0, "a\n"), (5, "b\n"), (10, "c\n"), (15, "d\n")],
        exit_at=20, exit_code=0,
        cfg=_cfg(stall_s=12, project_min_pct=90))
    assert code == 0


def test_the_hard_ceiling_still_kills(monkeypatch):
    code, text, _ = _watched(
        monkeypatch, timeout=10, out=[(0, "t.test_a [80%]\n")],
        cfg=_cfg(stall_s=0, project_min_pct=200, project_min_s=0,
                 cold_start_seed=True))
    assert code == "timeout" and "timed out after" in text
    assert "process tree killed" in text


# ---- P1: the projection -------------------------------------------------------

def test_projection_abort_kills_early_with_the_projection_in_the_note(
        monkeypatch):
    code, text, _ = _watched(
        monkeypatch, timeout=20,
        out=[(10, "t.test_a [30%]\n")],
        cfg=_cfg(stall_s=0, project_min_pct=25, project_min_s=10,
                 project_slack=1.1, project_action="abort"))
    # the marker lands at t=10: elapsed 10, pct 30 -> projected 33s > 20s x 1.1
    assert code == "projected"
    assert "projected over limit" in text and "projects 33s" in text


def test_projection_warn_marks_the_report_and_lets_the_run_finish(
        monkeypatch):
    code, text, _ = _watched(
        monkeypatch, timeout=20,
        out=[(10, "t.test_a [30%]\n"), (12, "done\n")],
        exit_at=15, exit_code=0,
        cfg=_cfg(stall_s=0, project_min_pct=25, project_min_s=10,
                 project_slack=1.1, project_action="warn"))
    assert code == 0
    assert "<projection warn: elapsed 10s at 30% projects 33s over " \
           "limit 20s>" in text
    assert verify_adaptive.projected_total_of(text.splitlines()) == 33


def test_projection_respects_the_min_progress_and_elapsed_gates(
        monkeypatch):
    """Below min_pct the run may project wildly and still keep its ceiling."""
    code, text, _ = _watched(
        monkeypatch, timeout=30,
        out=[(0, "t.test_a [5%]\n")],          # projected 600s at t=30
        exit_at=29, exit_code=0,
        cfg=_cfg(stall_s=0, project_min_pct=25, project_min_s=10,
                 project_action="abort"))
    assert code == 0


# ---- P1: the cold-start reseed ------------------------------------------------

def test_a_no_history_run_reseeds_its_ceiling_from_its_own_progress(
        monkeypatch):
    """No measured record -> cold_start_seed: at cold_start_s the ceiling
    grows toward 1.5x the suite's projected total, capped at limit_cap_s."""
    code, text, _ = _watched(
        monkeypatch, timeout=30,
        out=[(10, "t.test_a [10%]\n"), (40, "t.test_z [40%]\n")],
        exit_at=50, exit_code=0,
        cfg=_cfg(stall_s=0, project_min_pct=90, project_min_s=0,
                 cold_start_seed=True, cold_start_s=10, limit_cap_s=200))
    # unseeded it would die at t=30; seeded to min(200, 1.5*100) it finishes
    assert code == 0


def test_reseed_never_lowers_the_ceiling(monkeypatch):
    code, text, _ = _watched(
        monkeypatch, timeout=60,
        out=[(0, "t.test_a [90%]\n")],          # projected ~11s - below 60
        exit_at=15, exit_code=0,
        cfg=_cfg(stall_s=0, project_min_pct=95, project_min_s=0,
                 cold_start_seed=True, cold_start_s=10, limit_cap_s=200))
    assert code == 0


# ---- P1: the _run seam mapping --------------------------------------------------

def test_run_seam_maps_every_kill_code_to_its_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(
        verify_adaptive, "run_watched",
        lambda *a, **k: ("stalled", "stalled: no progress for 10s"))
    code, out = verify_setup_env._run("echo hi", tmp_path, 5,
                                      adaptive=_cfg())
    assert code == 1 and out.endswith("\n<stalled>")
    monkeypatch.setattr(
        verify_adaptive, "run_watched",
        lambda *a, **k: ("projected", "projected over limit: x"))
    code, out = verify_setup_env._run("echo hi", tmp_path, 5,
                                      adaptive=_cfg())
    assert code == 1 and out.endswith("\n<projected over limit>")
    monkeypatch.setattr(
        verify_adaptive, "run_watched",
        lambda *a, **k: (0, "all green"))
    code, out = verify_setup_env._run("echo hi", tmp_path, 5,
                                      adaptive=_cfg())
    assert code == 0 and out == "all green"


def test_disabled_mode_takes_the_legacy_runner_byte_identically(
        monkeypatch, tmp_path):
    """enabled=false: the seam calls procs.run_killing_tree exactly as
    before - run_watched is never consulted."""
    seen = {}
    monkeypatch.setattr(
        procs, "run_killing_tree",
        lambda *a, **k: seen.__setitem__("called", True) or ("timeout", "x"))
    monkeypatch.setattr(
        verify_adaptive, "run_watched",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("disabled mode must never watch")))
    code, out = verify_setup_env._run(
        "echo hi", tmp_path, 5, adaptive={"enabled": False})
    assert seen["called"] is True
    assert code == 1 and out.endswith("\n<timed out>")


# ---- P2: the inconclusive shape ------------------------------------------------

def test_every_kill_reason_names_an_inconclusive_outcome():
    for reason, marker in (("timeout", "<timed out>"),
                           ("stalled", "<stalled>"),
                           ("projected_over_limit",
                            "<projected over limit>")):
        assert verify_adaptive.kill_marker(["x", marker]) == reason
        rep = verify.Report(branch="b", timed_out=True, kill_reason=reason,
                            reasons=["killed"], safe=False)
        assert verify_reports.outcome_of(rep) == "inconclusive"
        assert verify_lane_skip.killed(rep) is False     # no tail marker yet
        rep.tail = [marker]
        assert verify_lane_skip.killed(rep) is True
        assert verify_lane_skip.kill_reason(rep) == reason
    assert verify_adaptive.kill_marker(["the <timed out> word mid-line"]) \
        == "timeout"          # substring form for the tail text
    assert verify_adaptive.kill_marker_strict(
        ["the <timed out> word mid-line"]) is None        # strict: own line only


def test_the_reason_text_says_the_suite_never_judged():
    for reason in verify_adaptive.KILL_REASONS:
        text = verify_adaptive.kill_reason_text(
            ["t.a [40%]", "<timed out>"], 9, reason)
        assert "the suite never judged the branch" in text
    assert "stalled" in verify_adaptive.stalled_reason(
        ["stalled: no progress for 12s", "x [40%]"], 9)
    proj = verify_adaptive.projected_reason(
        ["projected over limit: elapsed 10s at 30% projects 33s "
         "(limit 20s x1.1 slack)"], 20)
    assert "projects 33s" in proj and "the suite never judged" in proj


def test_a_kill_payload_carries_reason_and_projection(tmp_path):
    rep = verify.Report(branch="b", timed_out=True,
                        kill_reason="projected_over_limit",
                        projected_total_s=333.0,
                        reasons=["projected over limit"], safe=False,
                        head="a" * 40)
    payload = verify_reports.run_payload("work", "b", rep, tier="full")
    assert payload["outcome"] == "inconclusive"
    assert payload["kill_reason"] == "projected_over_limit"
    assert payload["projected_total_s"] == 333.0
    assert payload["safe"] is False
    green = verify_reports.run_payload(
        "work", "b", verify.Report(branch="b", safe=True, line="ok"))
    assert "kill_reason" not in green and "projected_total_s" not in green


def test_downstream_readers_treat_inconclusive_as_unverified_never_a_defect(
        tmp_path):
    rep = verify.Report(branch="feat", head="a" * 40, safe=False,
                        timed_out=True, kill_reason="stalled",
                        reasons=["stalled: no progress for 900s; the suite "
                                 "never judged the branch"])
    # merge-ready holds the PR, it does not call it not-safe
    out, view, _ = merge_ready.assess_pr(
        SimpleNamespace(verify=lambda b, base: rep,
                        # reviewed: the review half is test_merge_review.py's
                        review_hold=lambda branch, head, view: None,
                        default_branch=lambda: "main",
                        directive_status=lambda b: None),
        "o/r", {"number": 7, "title": "t", "headRefName": "feat",
                "headRefOid": "a" * 40, "baseRefName": "main"},
        view={"files": [], "comments": [], "headRefOid": "a" * 40,
              "isDraft": False, "baseRefName": "main"})
    assert out.action == "held" and "inconclusive" in out.detail
    # the defer gate names the inconclusive record, not "not safe"
    facts = merge_defer.MergeFacts(
        repo="work", actor="robert", is_draft=False, base="main",
        expected_base="main", mergeable="MERGEABLE",
        head="a" * 40, verified_sha="a" * 40, files=[], diff="",
        comment_bodies=[], branch="feat",
        report={"safe": False, "outcome": "inconclusive",
                "kill_reason": "stalled", "sha": "a" * 40})
    assert "inconclusive" in (merge_defer._first_reason(facts) or "")
    # the review step never sends an inconclusive report back
    payload = verify_reports.run_payload("work", "feat", rep)
    assert review_step.reviewable(payload) is False
    # and the cache only ever takes a safe pass record
    assert payload["outcome"] != "safe"


def test_an_inconclusive_stored_report_does_not_settle_the_row(tmp_path):
    sd = tmp_path / "sd"
    rep = verify.Report(branch="feat", head="a" * 40, safe=False,
                        timed_out=True, kill_reason="timeout",
                        reasons=["timed out"])
    verify_reports.save_report(
        sd, "work", "feat", "a" * 40,
        verify_reports.run_payload("work", "feat", rep))
    c = verify_lane.Candidate(repo="work", file="D.md", path=None,
                              branch="feat", base_branch="main",
                              sha="a" * 40, sha_source="head_commit")
    assert verify_lane._reported(sd, c) is False


# ---- P2: the park ledger --------------------------------------------------------

def test_the_park_carries_reason_and_tier_and_still_parks_by_key(tmp_path):
    sd = tmp_path / "sd"
    now = time.time()
    verify_lane_skip.record_timeout(sd, "work", "feat", "abc", now,
                                    reason="stalled", tier="full")
    assert verify_lane_skip.backed_off(sd, "work", "feat", "abc", now + 1)
    assert verify_lane_skip.park_reason(sd, "work", "feat", "abc") == "stalled"
    entry = verify_lane_skip._load(sd)["work\tfeat\tabc"]
    assert entry["kind"] == "inconclusive" and entry["tier"] == "full"
    # a moved head is a different key; a non-kill outcome clears the park
    assert not verify_lane_skip.backed_off(sd, "work", "feat", "def", now + 1)
    verify_lane_skip.clear_timeout(sd, "work", "feat", "abc")
    assert not verify_lane_skip.backed_off(sd, "work", "feat", "abc", now + 1)


def test_a_stale_head_carries_an_inconclusive_park_forward(tmp_path):
    sd = tmp_path / "sd"
    now = time.time()
    verify_lane_skip.record_timeout(sd, "work", "feat", "abc", now,
                                    reason="projected_over_limit")
    verify_lane_skip.record_stale_head(sd, "work", "feat", "abc", "def", now)
    assert verify_lane_skip.backed_off(sd, "work", "feat", "abc", now + 1)
    assert verify_lane_skip.stale_backed_off(sd, "work", "feat", "abc", now + 1)
    verify_lane_skip.clear_timeout(sd, "work", "feat", "abc")
    assert not verify_lane_skip.backed_off(sd, "work", "feat", "abc", now + 1)
    assert verify_lane_skip.stale_backed_off(sd, "work", "feat", "abc", now + 1)


def test_an_inconclusive_report_allows_a_request_refiling_after_the_park():
    fresh = {"outcome": "inconclusive",
             "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S",
                                         time.gmtime())}
    assert verify_adaptive.inconclusive_retry_due(
        fresh, backoff_s=10) is False
    old = {"outcome": "inconclusive", "checked_at": "2000-01-01T00:00:00"}
    assert verify_adaptive.inconclusive_retry_due(old, backoff_s=10) is True
    assert verify_adaptive.inconclusive_retry_due(
        {"outcome": "not_safe"}) is False


# ---- P3: the scale --------------------------------------------------------------

def _result(repo="work", tier="full", duration=100.0, safe=True, **kw):
    return {"type": "result", "repo": repo, "tier": tier, "safe": safe,
            "duration_s": duration, **kw}


def test_scaled_measured_limit_p90_floor_and_cap():
    cfg = _cfg(limit_cap_s=9000, history_runs=5)
    records = [_result(duration=d) for d in (100, 200, 3000, 4000, 4000)]
    # p90 of 5 -> 4000; ratio 1 (no run_records -> baseline None)
    limit = verify_adaptive.scaled_measured_limit(
        records, "work", "full", 1800, cpu_pct=0, cfg=cfg)
    assert limit == int(min(9000, max(1800, 1.5 * 4000)) + 0.5) == 6000
    # the floor: a short suite's measured limit never drops below default
    tiny = [_result(duration=10)]
    assert verify_adaptive.scaled_measured_limit(
        tiny, "work", "full", 1800, cpu_pct=0, cfg=cfg) == 1800
    # the cap: a huge p90 clamps at limit_cap_s
    huge = [_result(duration=100_000)]
    assert verify_adaptive.scaled_measured_limit(
        huge, "work", "full", 1800, cpu_pct=0, cfg=cfg) == 9000
    # no usable record -> None (the cold-start seed covers it at run time)
    assert verify_adaptive.scaled_measured_limit(
        [_result(safe=False), _result(repo="other")], "work", "full",
        1800, cfg=cfg) is None
    assert verify_adaptive.scaled_measured_limit(
        [_result(cached=True)], "work", "full", 1800, cfg=cfg) is None


def test_load_scaling_moves_the_limit_with_the_expected_share(monkeypatch):
    """A loaded box lengthens the limit; an idle one shortens it - the fake
    resource seam (cpu_pct + the run-records list) decides the ratio."""
    cfg = _cfg(limit_cap_s=100_000, history_runs=7)
    records = [_result(duration=1000)]
    cores = os.cpu_count() or 1
    # baseline: past suites consumed mean_cpu == 50% of the box
    runs = [{"agent_kind": "verify-suite", "mean_cpu": 50.0 * cores}]
    # a small default_s so the scaled result, not the floor, is what shows
    calm = verify_adaptive.scaled_measured_limit(
        records, "work", "full", 100, cpu_pct=0,
        run_records=runs, cfg=cfg)              # expected 100% -> ratio 0.5
    busy = verify_adaptive.scaled_measured_limit(
        records, "work", "full", 100, cpu_pct=50,
        run_records=runs, cfg=cfg)              # expected 50% -> ratio 1
    saturated = verify_adaptive.scaled_measured_limit(
        records, "work", "full", 100, cpu_pct=95,
        run_records=runs, cfg=cfg)              # expected 5% -> ratio 10
    assert calm < busy < saturated
    assert busy == int(1.5 * 1000 + 0.5)
    assert verify_adaptive.scaled_measured_limit(
        records, "work", "full", 1800, cpu_pct=None,
        run_records=None, cfg=cfg) is not None  # unreadable load -> ratio 1


def test_capacity_check_refuses_a_run_the_box_cannot_fit():
    cfg = _cfg(limit_cap_s=3600, history_runs=7)
    records = [_result(duration=1000)]
    cores = os.cpu_count() or 1
    runs = [{"agent_kind": "verify-suite", "mean_cpu": 50.0 * cores}]
    # expected share 5% -> projected 1000 * (50/5) = 10000s > 3600s cap
    check = verify_adaptive.capacity_check(
        records, "work", "full", 1800, cpu_pct=95,
        run_records=runs, cfg=cfg)
    assert check["fits"] is False
    assert check["projected_s"] > check["cap_s"]
    # an idle box fits the same suite
    check = verify_adaptive.capacity_check(
        records, "work", "full", 1800, cpu_pct=0,
        run_records=runs, cfg=cfg)
    assert check["fits"] is True
    # and no history is never a refusal
    assert verify_adaptive.capacity_check(
        [], "work", "full", 1800, cpu_pct=95, run_records=runs,
        cfg=cfg)["fits"] is True


def test_measured_limit_delegates_to_the_scaled_path_when_enabled():
    settings = SimpleNamespace(
        verify={"adaptive": {"enabled": True, "limit_cap_s": 9000,
                             "history_runs": 5}},
        state_dir="nowhere-real")
    records = [_result(duration=5000)]
    got = verify_recipe.measured_limit(
        "work", settings, 1800, records=records, cpu_pct=0, run_records=[])
    assert got == int(min(9000, max(1800, 1.5 * 5000)) + 0.5) == 7500
    # disabled: the legacy newest-record path, tier-full only
    off = SimpleNamespace(verify={"adaptive": {"enabled": False}})
    got = verify_recipe.measured_limit(
        "work", off, 1800,
        records=[_result(tier="targeted", duration=99999),
                 _result(duration=2000)])
    assert got == 3000


def test_the_doctor_row_reports_state_counts_and_limits(tmp_path):
    sd = tmp_path / "sd"
    now = time.time()
    verify_lane_skip.record_timeout(sd, "work", "a", "sha1", now,
                                    reason="stalled")
    verify_lane_skip.record_timeout(sd, "work", "b", "sha2", now,
                                    reason="stalled")
    verify_lane_skip.record_timeout(sd, "work", "c", "sha3", now,
                                    reason="projected_over_limit")
    settings = SimpleNamespace(
        verify={"adaptive": {"enabled": True, "limit_cap_s": 9000}},
        state_dir=str(sd))
    rows = doctor.adaptive_limits_checks(
        settings, records=[_result(duration=500)], run_records=[],
        cpu_pct=0)
    assert len(rows) == 1 and rows[0][0] is True
    text = rows[0][1]
    assert "adaptive limits on" in text
    assert "stalled 2x" in text and "projected_over_limit 1x" in text
    assert "work/full=" in text
    off = doctor.adaptive_limits_checks(
        SimpleNamespace(verify={}, state_dir=str(sd)), records=[],
        run_records=[])
    assert "adaptive limits off" in off[0][1]


# ---- the lane's kill park (P2, through run_one) --------------------------------

def test_a_killed_scan_candidate_parks_once_and_the_row_stays_unsettled(
        clone, tmp_path):
    """A `<stalled>` report behaves like a timeout ever did: the payload is
    inconclusive, the sha parks by (repo, branch, sha) with its reason, and
    the stored report does not settle the row - but the park does."""
    from tests_loop.test_verify_lane import (branch, directive, git,
                                             scan_of)  # noqa: E501
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    sha = git(clone, "rev-parse", "origin/feat").strip()
    sd = tmp_path / "sd"
    rep = verify.Report(
        branch="feat", head=sha, safe=False, timed_out=True,
        kill_reason="stalled",
        tail=["stalled: no progress for 900s; process tree killed",
              "<stalled>"],
        reasons=["stalled: no progress for 900s; the suite never judged "
                 "the branch"])
    calls = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: calls.append(a) or rep)
    payload = verify_lane.run_one(tmp_path, sd, "t", seams=seams)
    assert payload is not None and payload["outcome"] == "inconclusive"
    assert payload["kill_reason"] == "stalled"
    assert len(calls) == 1
    assert verify_lane_skip.backed_off(sd, "work", "feat", sha, time.time())
    assert verify_lane_skip.park_reason(sd, "work", "feat", sha) == "stalled"
    calls.clear()
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert calls == []


# ---- review fixes: strict marker, disabled reason text, per-marker projection --

def test_a_red_suite_printing_the_marker_text_mid_line_is_not_inconclusive(
        clone, tmp_path, monkeypatch):
    """A failing test whose output merely CONTAINS `<timed out>` stays a red
    verdict, even with [verify.adaptive] disabled (the default)."""
    from tests_loop.test_verify import install_config
    cfg = install_config(tmp_path, '[verify.recipes.work]\ntest = ["t1"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    from tests_loop.test_verify import branch
    branch(clone, "feature", {"lib.py": "y = 2\n"})

    def run(command, cwd, timeout):
        return 1, ("FAILED t.py::test_x - assert 'the <timed out> word "
                   "<stalled> mid-line'\n1 failed in 0.1s")
    rep = verify.verify(clone, "feature", timeout=9,
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert rep.timed_out is False and rep.kill_reason in (None, "")
    assert verify_reports.outcome_of(rep) != "inconclusive"


def test_the_runner_appends_its_marker_on_its_own_line(monkeypatch):
    monkeypatch.setattr(procs, "run_killing_tree",
                        lambda *a, **k: ("timeout", "partial output"))
    code, out = verify_setup_env._run(
        "echo hi", ".", 5, adaptive={"enabled": False})
    assert code == 1
    assert verify_adaptive.kill_marker_strict(out.splitlines()) == "timeout"
    assert out.splitlines()[-1] == "<timed out>"


def _timeout_recipe_report(clone, tmp_path, monkeypatch, adaptive_on):
    from tests_loop.test_verify import install_config, branch
    extra = "[verify.adaptive]\nenabled = true\n" if adaptive_on else ""
    cfg = install_config(
        tmp_path, '[verify.recipes.work]\ntest = ["t1"]\n' + extra)
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    branch(clone, "feature", {"lib.py": "y = 2\n"})

    def run(command, cwd, timeout):
        return 1, ("partial . [ 50%]\ntimed out after 9s; "
                   "process tree killed\n<timed out>")
    return verify.verify(clone, "feature", timeout=9,
                         seams=SimpleNamespace(git=verify._git, run=run))


def test_disabled_timeout_reason_is_byte_identical_to_before(
        clone, tmp_path, monkeypatch):
    rep = _timeout_recipe_report(clone, tmp_path, monkeypatch, False)
    assert rep.reasons[0] == ("timed out after 9s (limit 9s) at ~50% "
                              "progress; process tree killed")


def test_adaptive_timeout_reason_adds_the_never_judged_clause(
        clone, tmp_path, monkeypatch):
    rep = _timeout_recipe_report(clone, tmp_path, monkeypatch, True)
    assert rep.reasons[0] == ("timed out after 9s (limit 9s) at ~50% "
                              "progress; process tree killed; the suite "
                              "never judged the branch")


def test_a_suite_parked_on_one_marker_is_not_aborted_by_the_projection(
        monkeypatch):
    """One [ 50%] marker at t=10, then a long silent test: the projection ran
    once at that marker (10s at 50% -> 20s, inside the 100s ceiling) and is
    not recomputed from the growing idle time (which would project 2x
    elapsed > ceiling x slack from t~63 on)."""
    code, text, _ = _watched(
        monkeypatch, timeout=100,
        out=[(10, "t.test_a [50%]\n")],
        exit_at=90, exit_code=0,
        cfg=_cfg(stall_s=0, project_min_pct=10, project_min_s=5,
                 project_slack=1.25, project_action="abort"))
    assert code == 0 and "projected over limit" not in text
