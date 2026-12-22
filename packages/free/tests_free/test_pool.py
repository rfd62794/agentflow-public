"""OpenRouter account-pool splitting and its interaction with effective_cap."""

from types import SimpleNamespace

import pytest

from agentflow_free import budget, pool


def st(tmp_path, free=None):
    return SimpleNamespace(free=free if free is not None else {}, state_dir=tmp_path)


def measured(**over):
    cfg = {"requests_per_day": 1000, "installs": 2, "headroom_percent": 1}
    cfg.update(over)
    return {"pool": cfg}


def test_the_measured_two_install_pool_caps_each_install_at_495(tmp_path):
    assert pool.cap_for(st(tmp_path, measured())) == 495


def test_equal_shares_for_a_named_install_match_the_equal_split(tmp_path):
    free = measured(shares={"laptop": 1, "towera": 1}, install="laptop")
    assert pool.cap_for(st(tmp_path, free)) == 495


def test_weighted_shares_split_the_headroom_adjusted_pool(tmp_path):
    laptop = measured(shares={"laptop": 3, "towera": 1}, install="laptop")
    tower = measured(shares={"laptop": 3, "towera": 1}, install="towera")
    assert pool.cap_for(st(tmp_path, laptop)) == 742
    assert pool.cap_for(st(tmp_path, tower)) == 247


def test_a_share_table_missing_this_install_uses_the_equal_split_never_more(tmp_path):
    free = measured(installs=1, shares={"laptop": 1, "towera": 1}, install="towera")
    assert pool.cap_for(st(tmp_path, free)) == 495


@pytest.mark.parametrize("bad", [0, -2, "lots", None])
def test_a_bad_install_count_without_shares_is_treated_as_two_not_one(tmp_path, bad):
    assert pool.cap_for(st(tmp_path, measured(installs=bad))) == 495


def test_malformed_pool_numbers_fall_back_to_their_defaults(tmp_path):
    free = measured(requests_per_day="lots", headroom_percent="deep")
    assert pool.cap_for(st(tmp_path, free)) == 495
    assert pool.cap_for(st(tmp_path, measured(headroom_percent=99))) == 495


def test_no_pool_table_means_no_pool_cap(tmp_path):
    assert pool.cap_for(st(tmp_path)) is None
    assert pool.cap_for(st(tmp_path, {"limits": {}})) is None


@pytest.mark.parametrize("limits, expected", [
    ({}, (50, "default")),
    ({"openrouter_requests_per_day": 7}, (7, "configured")),
    ({"openrouter_requests_per_day": 0}, (None, "uncapped")),
], ids=["default", "configured", "uncapped"])
def test_no_pool_leaves_the_pre_existing_effective_cap_snapshot_unchanged(tmp_path, limits, expected):
    settings = st(tmp_path, {"limits": limits})
    assert pool.cap_for(settings) is None
    assert budget.effective_cap(settings, "openrouter") == expected


def test_an_explicit_uncap_does_not_lift_the_pool_cap(tmp_path):
    free = measured()
    free["limits"] = {"openrouter_requests_per_day": 0}
    assert budget.effective_cap(st(tmp_path, free), "openrouter") == (495, "pool")


def test_a_larger_explicit_cap_is_clamped_to_the_pool(tmp_path):
    free = measured()
    free["limits"] = {"openrouter_requests_per_day": 800}
    assert budget.effective_cap(st(tmp_path, free), "openrouter") == (495, "pool")


def test_a_smaller_existing_cap_stays_smaller_but_reports_the_pool_source(tmp_path):
    free = measured()
    free["limits"] = {"openrouter_requests_per_day": 100}
    assert budget.effective_cap(st(tmp_path, free), "openrouter") == (100, "pool")


def test_the_pool_never_changes_another_provider(tmp_path):
    free = measured()
    free["limits"] = {"gemini_requests_per_day": 0}
    assert budget.effective_cap(st(tmp_path, free), "gemini") == (None, "uncapped")
