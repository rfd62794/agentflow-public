"""reviewer_independence: the [dispatch] independent_lane + reviewer_model
knob - resolution, and the warn-only rows doctor shows."""

from agentflow_loop import reviewer_independence


def test_the_knob_off_keeps_the_cheap_then_default_resolution():
    assert reviewer_independence.reviewer_model({}) == ""
    assert reviewer_independence.reviewer_model({"default_model": "swe-2-high"}) == "swe-2-high"
    assert reviewer_independence.reviewer_model(
        {"cheap_model": "swe-2-medium", "default_model": "swe-2-high"}) == "swe-2-medium"
    # reviewer_model alone does nothing while independent_lane is false
    assert reviewer_independence.reviewer_model(
        {"reviewer_model": "swe-1", "default_model": "swe-2-high"}) == "swe-2-high"


def test_the_knob_on_resolves_reviewer_model_then_falls_back():
    assert reviewer_independence.reviewer_model(
        {"independent_lane": True, "reviewer_model": "swe-1",
         "default_model": "swe-2-high"}) == "swe-1"
    assert reviewer_independence.reviewer_model(
        {"independent_lane": True, "reviewer_model": "",
         "cheap_model": "swe-2-medium", "default_model": "swe-2-high"}) == "swe-2-medium"


def test_equal_slugs_warn_distinct_slugs_do_not():
    rows = reviewer_independence.check({"default_model": "swe-2-high"})
    assert rows == [(True, "reviewer independence: reviewer model == builder model "
                           "(swe-2-high); set [dispatch] independent_lane and "
                           "reviewer_model")]
    assert reviewer_independence.check(
        {"cheap_model": "swe-2-medium", "default_model": "swe-2-high"}) == []
    assert reviewer_independence.check(
        {"independent_lane": True, "reviewer_model": "swe-1",
         "default_model": "swe-2-high"}) == []


def test_independent_lane_with_an_empty_reviewer_model_warns():
    rows = reviewer_independence.check(
        {"independent_lane": True, "reviewer_model": "",
         "cheap_model": "swe-2-medium", "default_model": "swe-2-high"})
    assert len(rows) == 1 and rows[0][0] is True
    assert "independent_lane is true but reviewer_model is empty" in rows[0][1]


def test_every_row_is_warn_only():
    for dispatch in ({}, {"default_model": "swe-2-high"},
                     {"independent_lane": True, "reviewer_model": "",
                      "default_model": "swe-2-high"}):
        assert all(ok for ok, _ in reviewer_independence.check(dispatch))
