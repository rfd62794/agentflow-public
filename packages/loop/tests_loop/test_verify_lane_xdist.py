"""verify_lane's xdist-calibration hooks (idle-pass offer, drift note)."""

import pytest
from types import SimpleNamespace

from agentflow_loop import verify, verify_lane, verify_lane_xdist, xdist_calibration
from tests_loop.test_verify_lane import branch, clone, directive, scan_of  # noqa: F401


def test_an_idle_pass_offers_pending_xdist_calibrations(tmp_path,
                                                      monkeypatch):
    """The pick-is-None branch hands the pass to run_pending: at most one
    pending calibration per pass, the lane's holder and a `calibrate` seam
    (when the lane's seams carry one) passed through."""
    calls = []
    monkeypatch.setattr(
        verify_lane_xdist.xdist_calibrate_run, "run_pending",
        lambda *a, **k: calls.append((a, k)) or {"enabled": True})
    seams = SimpleNamespace(scan=lambda root: [], git=verify._git,
                            free_ram=lambda: 20.0,
                            calibrate=SimpleNamespace(marker="seam"))
    sd = tmp_path / "sd"
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is None
    assert len(calls) == 1
    (ws, got_sd, holder, settings), kw = calls[0]
    assert (ws, got_sd, holder) == (tmp_path, sd, "t")
    assert kw["seams"].marker == "seam"


def test_an_idle_pass_without_a_calibrate_seam_passes_none(tmp_path,
                                                         monkeypatch):
    calls = []
    monkeypatch.setattr(
        verify_lane_xdist.xdist_calibrate_run, "run_pending",
        lambda *a, **k: calls.append(k) or None)
    seams = SimpleNamespace(scan=lambda root: [], git=verify._git,
                            free_ram=lambda: 20.0)
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "t",
                               seams=seams) is None
    assert calls[0]["seams"] is None


def test_a_verified_run_notes_the_test_total_for_xdist_drift(
        clone, tmp_path, monkeypatch):
    """After save_report the lane feeds the suite's own counts to
    note_run_total - the >20% drift check that re-pends a decided record."""
    noted = []
    monkeypatch.setattr(
        verify_lane_xdist.xdist_calibration, "note_run_total",
        lambda sd, repo, total: noted.append((sd, repo, total)))
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    rep = verify.Report(
        branch="feat", safe=True, line="safe-merge: ok",
        counts={"passed": 9, "failed": 0, "skipped": 1, "error": 0})
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda repo_root, branch, base, expected_sha=None: rep)
    sd = tmp_path / "sd"
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is not None
    assert noted == [(sd, "work", 10)]


def test_a_targeted_report_leaves_the_calibration_record_alone(
        clone, tmp_path, monkeypatch):  # noqa: F811 - the fixture
    """A targeted run collects a slice of the suite: its total would read as
    >20% drift and re-queue a heavy calibration, so only a full-tier report
    feeds note_run_total."""
    monkeypatch.setattr(verify_lane, "_classify",
                        lambda *a, **k: ("targeted", "uv run pytest -q t.py",
                                         ["lib.py"]))
    branch(clone, "feat", {"lib.py": "y = 2\n"})
    directive(clone, "D.md", branch_name="feat")
    rep = verify.Report(
        branch="feat", safe=True, line="safe-merge: ok",
        counts={"passed": 9, "failed": 0, "skipped": 1, "error": 0})
    seen_tiers = []
    seams = SimpleNamespace(
        scan=scan_of(("work", clone / "docs" / "directives" / "D.md")),
        git=verify._git, free_ram=lambda: 20.0,
        verify=lambda *a, **k: seen_tiers.append(a[4]) or rep)
    sd = tmp_path / "sd"
    decided = {"enabled": True, "n": 4, "tests": 1000, "pending": False}
    xdist_calibration.save(sd, "work", decided)
    assert verify_lane.run_one(tmp_path, sd, "t", seams=seams) is not None
    assert seen_tiers == ["targeted"]               # the targeted path ran
    assert xdist_calibration.load(sd, "work") == decided


def test_note_total_counts_only_full_tier_runs(tmp_path, monkeypatch):
    noted = []
    monkeypatch.setattr(verify_lane_xdist.xdist_calibration, "note_run_total",
                        lambda sd, repo, total: noted.append(total))
    rep = SimpleNamespace(counts={"passed": 3, "skipped": 1})
    for tier in ("targeted", "docs"):
        verify_lane_xdist.note_total(tmp_path, "r", rep, tier)
    assert noted == []
    verify_lane_xdist.note_total(tmp_path, "r", rep, "full")
    assert noted == [4]


@pytest.mark.parametrize("bad", [
    {"counts": {"passed": 0, "error": 1}, "suite_exit": 2},       # import error
    {"counts": {"passed": 9, "failed": 1}, "suite_exit": 1},      # red run
    {"counts": {"passed": 3}, "timed_out": True},                 # partial
    {"counts": {"passed": 3}, "resource_kill": True},             # governor kill
    {"counts": {"passed": 3}, "cached": {"by": "x", "at": "y"}},  # cache hit
    {"counts": {"passed": 3}, "suite_cmd": "recipe:work"},        # summed steps
    {"counts": {"passed": 3}, "verify_error": "no tests ran"},
], ids=["error", "red", "timeout", "kill", "cached", "recipe", "verify-error"])
def test_note_total_ignores_runs_that_did_not_measure_the_suite(tmp_path,
                                                                monkeypatch, bad):
    """A red, erroring, partial, cached or multi-step full run is not a suite
    size: counting it would re-pend a heavy calibration for nothing."""
    noted = []
    monkeypatch.setattr(verify_lane_xdist.xdist_calibration, "note_run_total",
                        lambda sd, repo, total: noted.append(total))
    verify_lane_xdist.note_total(tmp_path, "r", SimpleNamespace(**bad), "full")
    assert noted == []


def test_a_not_declared_record_is_not_re_pended_by_every_full_run(tmp_path):
    """tests 0 has nothing to drift from - outgrown() is what re-queues it."""
    rec = {"enabled": False, "reason": "pytest-xdist not declared", "tests": 0,
           "pending": False}
    xdist_calibration.save(tmp_path, "r", dict(rec))
    xdist_calibration.note_run_total(tmp_path, "r", 500)
    assert xdist_calibration.load(tmp_path, "r")["pending"] is False


def test_a_raising_run_pending_leaves_the_idle_pass_result(tmp_path,
                                                          monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("calibration exploded")
    monkeypatch.setattr(verify_lane_xdist.xdist_calibrate_run, "run_pending",
                        boom)
    seams = SimpleNamespace(scan=lambda root: [], git=verify._git,
                            free_ram=lambda: 20.0)
    assert verify_lane.run_one(tmp_path, tmp_path / "sd", "t",
                               seams=seams) is None
