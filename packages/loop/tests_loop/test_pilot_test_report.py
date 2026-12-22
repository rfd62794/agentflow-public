"""pilot_test_report: per-lane accepted rates, Wilson intervals, verdict.

Pure rows in, text out - no dispatch, no queue read. The interval numbers
are asserted against scorecard.wilson itself, so the 'imported, not
reimplemented' requirement is checked, not assumed.
"""

from agentflow_loop import pilot_test_report as report
from agentflow_loop.scorecard import wilson


def _rows(lane, n, accepted):
    return [{"directive": f"F{i}.md", "lane": lane, "accepted": i < accepted}
            for i in range(n)]


def _arms(free_lane="aider-gemini", free_n=20, free_k=0,
          control_n=20, control_k=0):
    return (_rows(free_lane, free_n, free_k)
            + _rows("swe-2-high", control_n, control_k))


def test_rate_lines_carry_count_and_wilson_interval():
    rows = _arms(free_n=20, free_k=8, control_n=20, control_k=12)
    text = report.compare(rows)
    assert "8/20" in text and "12/20" in text
    lo, hi = wilson(8, 20)
    assert f"[{lo:.0%}-{hi:.0%}]" in text        # the imported interval, verbatim
    assert "aider-gemini" in text and "swe-2-high" in text


def test_verdict_inconclusive_below_min_n():
    # one arm under 15 rows: the interval is too wide to mean anything,
    # so the verdict is inconclusive even with a huge rate gap
    text = report.compare(_arms(free_n=10, free_k=10,
                                control_n=10, control_k=0))
    assert "inconclusive" in text and "n < 15" in text


def test_verdict_inconclusive_when_intervals_overlap():
    # 50% vs 60% at n=20: the Wilson intervals overlap comfortably
    text = report.compare(_arms(free_n=20, free_k=10,
                                control_n=20, control_k=12))
    assert "inconclusive" in text and "overlap" in text


def test_verdict_names_the_free_lane_when_it_wins():
    # 20/20 vs 0/20: Wilson(20,20) ~ [.83,1.0], Wilson(0,20) ~ [0,.17] -
    # no overlap at n=20, so the verdict is allowed to speak
    text = report.compare(_arms(free_n=20, free_k=20,
                                control_n=20, control_k=0))
    assert "inconclusive" not in text
    assert "free lane" in text and "above swe-2-high" in text


def test_verdict_names_swe_2_high_when_it_wins():
    text = report.compare(_arms(free_n=20, free_k=0,
                                control_n=20, control_k=20))
    assert "inconclusive" not in text
    assert "swe-2-high accepted rate above" in text


def test_missing_control_arm_is_inconclusive():
    text = report.compare(_rows("aider-gemini", 20, 20))
    assert "inconclusive" in text


def test_several_free_lanes_pool_into_the_free_arm():
    rows = (_rows("aider-gemini", 10, 10) + _rows("aider-oss", 10, 10)
            + _rows("swe-2-high", 20, 0))
    text = report.compare(rows)
    assert "aider-gemini" in text and "aider-oss" in text
    assert "inconclusive" not in text           # pooled free n=20, gap is conclusive
    assert "above swe-2-high" in text
