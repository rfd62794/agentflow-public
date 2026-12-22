"""verify_lane_fit: the RAM fit walk - a deferred candidate is skipped, not
the end of the pass (2026-10-10's evening of one `scan-deferred: ram` line and
nothing else)."""

from types import SimpleNamespace

from agentflow_loop import verify_lane_fit


def _c(repo="work", branch="feat"):
    return SimpleNamespace(repo=repo, branch=branch)


def test_fits_is_a_plain_gb_comparison():
    assert verify_lane_fit.fits(6.0, 6.0)
    assert not verify_lane_fit.fits(6.0, 5.9)
    assert verify_lane_fit.fits(3.0, 3.0, 1.5)       # the floor is not a reserve
    assert verify_lane_fit.fits("2", "3")


def test_the_first_fitting_candidate_wins_and_the_walk_stops():
    needs = {"big": (9.0, "full"), "mid": (1.0, "targeted")}
    seen = []

    def need_for(c):
        seen.append(c.branch)
        return needs[c.branch]

    picked = verify_lane_fit.next_fitting(
        [_c(branch="big"), _c(branch="mid"), _c(branch="late")],
        need_for=need_for, free=4.0, log=lambda line: None)
    assert picked.branch == "mid"
    assert seen == ["big", "mid"]                  # "late" was never measured


def test_each_deferred_candidate_gets_one_log_line_in_todays_text():
    needs = {"a": (9.0, "full"), "b": (8.0, "docs")}
    logged = []
    picked = verify_lane_fit.next_fitting(
        [_c(repo="R1", branch="a"), _c(repo="R2", branch="b")],
        need_for=lambda c: needs[c.branch], free=4.0, log=logged.append)
    assert picked is None
    assert logged == [
        "scan-deferred: ram (R1/a tier=full needs 9 GB, free 4 GB)",
        "scan-deferred: ram (R2/b tier=docs needs 8 GB, free 4 GB)"]


def test_none_fit_returns_none_and_every_candidate_is_logged():
    logged = []
    picked = verify_lane_fit.next_fitting(
        [_c(branch="x"), _c(branch="y")],
        need_for=lambda c: (10.0, "full"), free=2.0, log=logged.append)
    assert picked is None and len(logged) == 2


def _walk(measured, tier, free, floor=1.5):
    from agentflow_loop.verify_ledger import footprint_need_gb
    logged = []
    need = footprint_need_gb(measured, tier)
    pick = verify_lane_fit.next_fitting(
        [_c(branch="x")], need_for=lambda c: (need, tier), free=free,
        floor=floor, log=logged.append)
    return pick, logged


def test_an_unmeasured_full_suite_fits_at_3_free_and_defers_at_2_9():
    assert _walk(None, "full", 3.0)[0] is not None
    pick, logged = _walk(None, "full", 2.9)
    assert pick is None
    assert logged == ["scan-deferred: ram (work/x tier=full needs 3 GB, "
                      "free 2.9 GB)"]


def test_a_measurement_raises_the_full_need_but_never_lowers_it():
    assert _walk(4.0, "full", 3.9)[0] is None            # measured 4.0 -> needs 4.0
    assert _walk(4.0, "full", 4.0)[0] is not None
    assert _walk(1.0, "full", 2.9)[0] is None            # measured 1.0 -> still 3.0
    assert _walk(1.0, "full", 3.0)[0] is not None


def test_scoped_tiers_keep_measured_or_2_gb():
    assert _walk(None, "targeted", 2.0)[0] is not None
    assert _walk(1.0, "docs", 1.0, floor=0.5)[0] is not None


def test_a_gaming_floor_defers_a_3_gb_suite_at_5_9_free():
    assert _walk(None, "full", 5.9, floor=6.0)[0] is None
    assert _walk(None, "full", 6.0, floor=6.0)[0] is not None
