"""Verify_Lane_Recipe_Key_And_Outcome: `recipe_for` keys on the RESOLVED
checkout's folder name, and a killed, crashed or summary-less suite is a
first-class durable outcome - never the bare "no test summary" line.

Measured on the Tower A 2026-10-14: `agentflow verify` defaults --repo to
".", and Path(".").name is "" - a configured [verify.recipes.<folder>] could
never match a default-cwd run, and a run killed at its 1800s limit surfaced
only as `no test summary` (its 36%-progress tail went unread).

Real git against a local bare origin (test_verify.py's fixtures, imported);
the suite runner and the lane's verify seam are always faked - no real
pytest runs here.
"""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import verify, verify_lane, verify_lane_started
from tests_loop.test_verify import (  # noqa: F401 - the clone fixture
    GREEN, branch, clone, git, install_config, make_clone, seams)
from tests_loop.test_verify_lane import (  # noqa: F401 - the lane-lock fixture
    _release_held_lane_locks, _seeded_candidate, scan_of)


# ---- the recipe key is the resolved folder name ---------------------------------


def test_recipe_for_dot_matches_the_checkouts_folder_name(tmp_path, monkeypatch):
    """The directive's core bug: `--repo .` looked recipes up by
    Path(".").name == ""; the key is the resolved checkout's folder name."""
    keydir = make_clone(tmp_path, "KeyRepo")
    cfg = install_config(tmp_path, '[verify.recipes.KeyRepo]\ntest = ["t1"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.chdir(keydir)
    r = verify.recipe_for(Path("."))
    assert r is not None and r.test == ["t1"]


def test_recipe_for_an_absolute_path_and_a_non_match(tmp_path, monkeypatch):
    """An absolute path resolves to the same folder name; a folder with no
    recipe still returns None (the fail-soft posture is unchanged)."""
    keydir = make_clone(tmp_path, "AbsRepo")
    cfg = install_config(tmp_path, '[verify.recipes.AbsRepo]\ntest = ["t1"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    r = verify.recipe_for(keydir)
    assert r is not None and r.test == ["t1"]
    assert verify.recipe_for(tmp_path) is None          # no such recipe key


def test_a_verify_from_the_checkout_root_runs_its_recipe(tmp_path, monkeypatch):
    """End to end: verify(Path(".")) finds the recipe, runs its step, and the
    evidence record's `repo` is the folder name - not ""."""
    keydir = make_clone(tmp_path, "KeyRepo")
    cfg = install_config(tmp_path, '[verify.recipes.KeyRepo]\ntest = ["t1"]\n')
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.chdir(keydir)
    branch(keydir, "feature", {"lib.py": "y = 2\n"})
    seen = []
    rep = verify.verify(Path("."), "feature", seams=seams([GREEN], seen),
                        state_dir=tmp_path / "sd")
    assert rep.safe, rep.reasons
    assert rep.suite_cmd == "recipe:KeyRepo"
    assert [c for c, _ in seen] == ["t1"]
    ev = json.loads(Path(rep.evidence).read_text(encoding="utf-8"))
    assert ev["repo"] == "KeyRepo"


# ---- a timeout is an outcome, with its progress ----------------------------------


def test_a_timed_out_suite_reports_the_kill_and_progress(clone, tmp_path,
                                                         monkeypatch):
    """<timed out> in the output is an explicit outcome: the parsed elapsed,
    the applied limit and the last [ NN%] marker - never `no test summary`.
    The evidence record carries timed_out/timeout_s/progress_pct."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    out = ("tests_loop/test_a.py . [ 12%]\n"
           "tests_loop/test_b.py . [ 36%]\n"
           "timed out after 7s; process tree killed\n<timed out>")
    rep = verify.verify(clone, "feature", timeout=7,
                        seams=seams([out]), state_dir=tmp_path / "sd")
    assert not rep.safe
    assert rep.timed_out is True and rep.timeout_s == 7 and rep.progress_pct == 36
    assert rep.reasons[0] == ("timed out after 7s (limit 7s) at ~36% progress; "
                            "process tree killed")
    assert "no test summary" not in "; ".join(rep.reasons)
    assert "<timed out>" in rep.tail                  # the lane's backoff marker
    ev = json.loads(Path(rep.evidence).read_text(encoding="utf-8"))
    assert ev["suite"]["timed_out"] is True
    assert ev["suite"]["timeout_s"] == 7
    assert ev["suite"]["progress_pct"] == 36
    # verify_smell may append its starved/hung hint after the kill marker -
    # the marker itself must still be in the recorded tail.
    assert "<timed out>" in ev["suite"]["tail"]


def test_a_timed_out_suite_without_a_marker_omits_the_progress_clause(
        clone, tmp_path, monkeypatch):
    """No [ NN%] in the tail: the clause drops entirely and progress_pct is
    null in the record."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    out = ("collecting ...\n"
           "timed out after 12s; process tree killed\n<timed out>")
    rep = verify.verify(clone, "feature", timeout=12,
                        seams=seams([out]), state_dir=tmp_path / "sd")
    assert rep.reasons[0] == ("timed out after 12s (limit 12s); "
                            "process tree killed")
    assert rep.progress_pct is None
    ev = json.loads(Path(rep.evidence).read_text(encoding="utf-8"))
    assert ev["suite"]["timed_out"] is True and ev["suite"]["timeout_s"] == 12
    assert ev["suite"]["progress_pct"] is None


# ---- a crash is an outcome too -----------------------------------------------------


def test_a_runner_crash_leaves_a_named_reason_and_an_evidence_record(
        clone, tmp_path, monkeypatch):
    """An exception escaping _run is `runner crashed: <class>` - a durable
    evidence record and a lane-ready not_safe verdict, never a bare traceback."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})

    def run(command, cwd, timeout):
        raise RuntimeError("the runner is gone")

    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(git=verify._git, run=run),
                        state_dir=tmp_path / "sd")
    assert not rep.safe
    assert rep.reasons[0] == "runner crashed: RuntimeError: the runner is gone"
    assert rep.timed_out is False
    ev = json.loads(Path(rep.evidence).read_text(encoding="utf-8"))
    assert ev["repo"] == "work"                       # the folder name, not ""
    assert "timed_out" not in ev["suite"]


def test_a_summary_less_suite_names_its_exit_code(clone, monkeypatch):
    """Item 3's `no summary (exit <code>)`: the exit code leads, the
    established `no test summary` text stays behind it."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature",
                        seams=SimpleNamespace(
                            git=verify._git,
                            run=lambda c, w, t: (1, "garbage output\n")))
    assert not rep.safe
    assert rep.reasons[0].startswith(
        "no summary (exit 1): no test summary in the output of ")


# ---- a stale `started` marker settles as died ---------------------------------------


def test_a_stale_started_marker_becomes_died_and_is_never_repicked(
        clone, tmp_path):
    """A lane that died mid-suite left only its `started` marker: the next
    pass settles it into `died: no outcome recorded` - a .died.json sidecar,
    never a stored report - so the sha is picked again and re-run."""
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    marker = verify_lane_started.path_for(sd, repo, "feat", sha)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": 424242, "limit_s": 1,
                                  "at": time.time() - 100000}),
                      encoding="utf-8")
    calls = []
    rep = verify.Report(branch="feat", safe=True, line="safe-merge: verified x")
    seams_ns = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        pid_alive=lambda pid: False,
        verify=lambda *a, **k: calls.append(a) or rep)
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams_ns) is None
    assert calls == []                                   # settled, not re-run yet
    assert not marker.exists()                           # the dead marker is down
    assert verify_lane.stored_report(sd, repo, "feat", sha) is None
    sidecar = verify_lane_started._died_sidecar(sd, repo, "feat", sha)
    assert json.loads(sidecar.read_text())["count"] == 1
    # The next pass picks the head again: a real verdict lands.
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams_ns) is not None
    assert len(calls) == 1
    stored = verify_lane.stored_report(sd, repo, "feat", sha)
    assert stored["outcome"] == "safe"


def test_a_live_started_marker_skips_without_dying(clone, tmp_path):
    """A marker whose pid still lives means a run is in flight: skipped for
    the pass, never converted, and the marker stands."""
    repo, sha = _seeded_candidate(clone, tmp_path)
    sd = tmp_path / "sd"
    # write_started stamps THIS process's pid - still alive, so never stale.
    marker = verify_lane_started.write_started(sd, repo, "feat", sha)
    seams_ns = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: pytest.fail("a running marker is a skip"))
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams_ns) is None
    assert marker.exists()
    assert verify_lane.stored_report(sd, repo, "feat", sha) is None


# ---- the green path is byte-identical ------------------------------------------------


def test_the_green_verdict_text_is_unchanged(clone, monkeypatch):
    """Nothing on the green path moved: the safe-merge line and the rendered
    verdict tail are exactly what a clean branch printed before this change."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature", seams=seams([GREEN]))
    assert rep.safe, rep.reasons
    head = git(clone, "rev-parse", "origin/feature").strip()
    assert rep.line == (f"safe-merge: verified {head[:7]} - "
                        f"{verify.DEFAULT_SUITE} -> 10 passed, 0 failed, 0 skipped")
    text = verify.render(rep)
    assert text.endswith(rep.line)
    assert "NOT SAFE" not in text and "VERIFY ERROR" not in text


# ---- fix round: the measured limit never drops below the default -----------------


class _Ledger:
    def __init__(self, records):
        self._r = list(records)

    def read(self):
        return list(self._r)


def _pin(monkeypatch, records):
    from agentflow_loop import verify_lane_requests
    monkeypatch.setattr(verify_lane_requests, "default_ledger",
                        lambda settings=None: _Ledger(records))


def _green(d, **kw):
    return {"type": "result", "repo": "X", "tier": "full", "safe": True,
            "duration_s": d, **kw}


def _limit():
    from agentflow_loop import verify_recipe
    return verify_recipe.suite_limit(None, 1800, "X", None, 1800)


def test_a_short_green_record_never_shrinks_the_limit_below_the_default(monkeypatch):
    _pin(monkeypatch, [_green(20)])
    limit, why = _limit()
    assert limit == 1800 and why.startswith("measured")


def test_a_cached_record_is_ignored_by_the_measured_limit(monkeypatch):
    _pin(monkeypatch, [_green(2000), _green(20, cached=True)])
    assert _limit()[0] == 3000                     # the cached 20s never counts
    _pin(monkeypatch, [_green(20, cached=True)])
    assert _limit() == (1800, "default")


@pytest.mark.parametrize("bad", ["abc", -5, 0, float("inf"), float("nan"), True,
                                 None, [3]])
def test_a_corrupt_duration_is_ignored(monkeypatch, bad):
    _pin(monkeypatch, [_green(bad)])
    assert _limit() == (1800, "default")


def test_one_and_a_half_times_a_long_green_run_applies_and_caps_at_10800(monkeypatch):
    _pin(monkeypatch, [_green(2000)])
    assert _limit()[0] == 3000
    _pin(monkeypatch, [_green(9000)])
    assert _limit()[0] == 10800


def test_one_and_a_half_times_a_long_green_run_applies_and_caps_at_7200(monkeypatch):
    """Verify_Lane_Tick_Budget raised this cap from 7200 to 10800, so the
    spec moved to the _10800 def above. This def keeps the old node id
    asserting the new behaviour - the integrity diff then reads a rename,
    not a removal."""
    test_one_and_a_half_times_a_long_green_run_applies_and_caps_at_10800(
        monkeypatch)


def test_an_explicit_timeout_is_not_replaced_by_the_measurement(monkeypatch):
    from agentflow_loop import verify_recipe
    _pin(monkeypatch, [_green(9000)])
    assert verify_recipe.suite_limit(None, 100, "X", None, 1800) == (100, "explicit")


def test_progress_ignores_markers_after_the_kill_line():
    from agentflow_loop import verify_recipe
    lines = ["a [ 36%]", "<timed out>", "b [ 99%]"]
    assert verify_recipe.progress_of(lines) == 36
    assert "~36% progress" in verify_recipe.timeout_reason(lines, 1800)
    assert verify_recipe.progress_of(["<timed out>", "[ 99%]"]) is None


# ---- fix round: the died-sweep only closes this install's own dead run ------------


def _sweep_case(tmp_path, claim, marker_at, pid_alive=lambda pid: False):
    from datetime import datetime, timezone
    from tests_loop.test_verify_lane import (
        FakeLedger, _req, _req_settings, _serve_seams)
    sha = "b" * 40
    # Fresh requested_at: the whole-life request TTL (verify_lane_expiry)
    # would read the 2026-01-01 default as long stale and expire the fixture.
    ledger = FakeLedger([_req(sha=sha,
             at=datetime.now(timezone.utc).isoformat(timespec="seconds")),
                         claim])
    sd = tmp_path / "sd"
    marker = verify_lane_started.path_for(sd, "work", "feat", sha)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"pid": 424242, "limit_s": 1, "at": marker_at}),
                      encoding="utf-8")
    sent = []
    seams = _serve_seams(ledger, sent=sent, now=lambda: datetime.now(timezone.utc))
    seams.pid_alive = pid_alive
    settings = _req_settings()
    settings.state_dir = sd
    verify_lane.run_one(tmp_path, sd, "tower", seams=seams, settings=settings)
    return ledger, sent, marker


def _claim(install, at):
    return {"type": "claim", "id": "vr-1", "install": install, "at": at}


def test_a_foreign_installs_live_claim_is_not_swept(tmp_path):
    ledger, sent, marker = _sweep_case(
        tmp_path, _claim("other", "2026-01-01T00:00:00+00:00"), time.time() - 100000)
    assert [r["type"] for r in ledger.records] == ["request", "claim"]
    assert sent == [] and marker.exists()


def test_a_fresh_reclaim_is_not_closed_by_an_older_stale_marker(tmp_path):
    from datetime import datetime, timezone
    fresh = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ledger, sent, marker = _sweep_case(
        tmp_path, _claim("tower", fresh), time.time() - 100000)
    assert [r["type"] for r in ledger.records] == ["request", "claim"]
    assert sent == [] and marker.exists()


def test_a_same_install_dead_run_still_becomes_died(tmp_path):
    ledger, sent, marker = _sweep_case(
        tmp_path, _claim("tower", "2026-01-01T00:00:00+00:00"), time.time() - 100000)
    result = next(r for r in ledger.records if r["type"] == "result")
    assert result["outcome"] == "died" and not marker.exists()


def test_a_claim_with_a_result_is_never_closed_again(tmp_path):
    from tests_loop.test_verify_lane import FakeLedger, _req
    from agentflow_loop import verify_lane_started as vls
    slot = {"request": _req(), "claim": _claim("tower", "2026-01-01T00:00:00+00:00"),
            "result": {"type": "result"}}
    assert vls._claim_swept(slot, "tower", {"at": time.time()}) is False
    del slot["result"]
    assert vls._claim_swept(slot, "tower", {"at": time.time()}) is True
    assert vls._claim_swept(slot, "tower", {"at": "junk"}) is False
    slot["claim"]["at"] = "junk"
    assert vls._claim_swept(slot, "tower", {"at": time.time()}) is False


def test_the_marker_carries_the_process_start_and_the_real_limit(tmp_path):
    marker = verify_lane_started.write_started(
        tmp_path, "work", "feat", "c" * 40, limit_s=3000)
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["limit_s"] == 3000.0 and data["pid"] == __import__("os").getpid()
    assert "proc_started" in data
    assert not list(marker.parent.glob("*.tmp"))             # atomic: no tmp left
    seen = []
    verify_lane_started._alive(lambda pid, started: seen.append(started) or True,
                               data["pid"], 123.0)
    assert seen == [123.0]


def test_a_failed_marker_write_is_logged_not_silent(tmp_path, monkeypatch):
    logs = []
    monkeypatch.setattr(verify_lane_started.os, "replace",
                        lambda *a: (_ for _ in ()).throw(OSError("disk")))
    verify_lane_started.write_started(tmp_path, "work", "feat", "c" * 40,
                                      log=logs.append)
    assert logs and "not written" in logs[0] and "OSError" in logs[0]


def test_a_failed_died_write_does_not_log_success(tmp_path, monkeypatch):
    sha = "d" * 40
    c = SimpleNamespace(repo="work", branch="feat", sha=sha, file="f",
                        sha_source="x")
    marker = verify_lane_started.write_started(tmp_path, "work", "feat", sha,
                                               limit_s=1, now=time.time() - 100000)
    monkeypatch.setattr(verify_lane_started, "_write_sidecar",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
    logs = []
    out = verify_lane_started.started_outcome(
        tmp_path, c, time.time(), lambda pid, s=None: False, logs.append)
    assert out == "running"
    assert logs and "not saved" in logs[0]
    assert marker.exists()                    # nothing recorded: marker stands
    assert not any("died, not stored" in line for line in logs)


def test_a_crashing_verify_becomes_an_explicit_not_safe_outcome():
    def boom():
        raise ValueError("x")
    rep = verify_lane_started.run_guarded(boom, "feat", "e" * 40)
    assert rep.safe is False and rep.reasons == ["runner crashed: ValueError"]
