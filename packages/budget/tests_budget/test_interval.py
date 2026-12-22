"""interval.py and the scorecard rule built on it: a first-pass alert needs a full
window in both weeks AND disjoint Wilson 95% intervals; anything smaller is a quiet
"insufficient sample" note, not an alarm."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_budget import lineage, scorecard
from agentflow_budget.anomalies import Anomaly
from agentflow_budget.interval import LOW_N, low_n, rate_text, wilson

NOW = datetime(2026, 10, 20, 16, 0)


def _week(start, n, first_pass, usd=1.0):
    """n one-run directives in the week at `start`, `first_pass` of them clean."""
    runs, status, prices, logs = [], {}, {}, {}
    for i in range(n):
        f = f"{start:%m%d}_{i}.md"
        runs.append({"repo": "R", "file": f, "agent": "claude", "type": "builder",
                     "started": (start + timedelta(hours=i)).isoformat()})
        slug = lineage.directive_slug("R", f)
        status[slug] = "Done"
        prices[slug] = usd
        if i >= first_pass:
            logs[("r", f.lower())] = ["x · Review → Blocked — failed"]
    return runs, status, prices, logs


def _two_weeks(prev, cur):
    """((prev args), (cur args)) -> the merged (runs, status, prices, logs) inputs."""
    a, b = _week(*prev), _week(*cur)
    return (a[0] + b[0], {**a[1], **b[1]}, {**a[2], **b[2]}, {**a[3], **b[3]})


def test_wilson_pinned_cases():
    assert wilson(0, 0) is None
    lo, hi = wilson(20, 20)
    assert hi == 1.0 and 0.8 < lo < 0.85        # 20/20 is not "certainly 100%"
    assert (round(wilson(8, 20)[0], 3), round(wilson(8, 20)[1], 3)) == (0.219, 0.613)
    assert (round(wilson(18, 20)[0], 3), round(wilson(18, 20)[1], 3)) == (0.699, 0.972)


def test_low_n_floor_and_rate_text():
    assert LOW_N == 15
    assert low_n(14) and not low_n(15)
    assert rate_text(8, 20) == "8/20 40% [22%-61%]"
    assert rate_text(1, 3) == "1/3 33% [6%-79%]"
    assert rate_text(0, 0) == "-"


def test_loop_scorecard_reexports_the_same_wilson():
    from agentflow_loop import scorecard as loop_scorecard
    assert loop_scorecard.wilson is wilson


def test_small_windows_never_alert_but_leave_a_quiet_note():
    runs, status, prices, logs = _two_weeks((NOW - timedelta(days=10), 12, 12),
                                            (NOW - timedelta(days=3), 12, 3))
    quiet = []
    found = scorecard.week_anomalies(runs, status, logs, prices.get, NOW, quiet=quiet)
    assert found == []                                   # 100% -> 25%, but n = 12 < 15
    assert quiet == ["agent type builder: first-pass 3/12 vs 12/12: "
                     "insufficient sample (n < 15), no alert"]


def test_a_real_drop_fires_with_the_interval_in_the_text():
    runs, status, prices, logs = _two_weeks((NOW - timedelta(days=10), 20, 18),
                                            (NOW - timedelta(days=3), 20, 8))
    quiet = []
    found = scorecard.week_anomalies(runs, status, logs, prices.get, NOW, quiet=quiet)
    assert [x.text for x in found] == [
        "agent type builder: first-pass rate fell to 40% (8/20, 95% CI 22-61%) "
        "this week from 90% (18/20, 95% CI 70-97%)"]
    assert quiet == []                                   # full windows: no quiet note


def test_overlapping_intervals_do_not_alert():
    runs, status, prices, logs = _two_weeks((NOW - timedelta(days=10), 20, 14),
                                            (NOW - timedelta(days=3), 20, 11))
    quiet = []
    assert scorecard.week_anomalies(runs, status, logs, prices.get, NOW,
                                    quiet=quiet) == []   # 70% -> 55% intervals overlap
    assert quiet == []


def test_min_n_is_a_parameter():
    runs, status, prices, logs = _two_weeks((NOW - timedelta(days=10), 12, 12),
                                            (NOW - timedelta(days=3), 12, 3))
    quiet = []
    found = scorecard.week_anomalies(runs, status, logs, prices.get, NOW,
                                     min_n=12, quiet=quiet)
    assert [x.key for x in found] == ["scorecard:builder:pass"]
    assert quiet == []


def test_anomaly_min_n_comes_from_budget_config(tmp_path, monkeypatch):
    """[budget] anomaly_min_n reaches week_anomalies; the state file keeps `fired`
    readable by the old reader and records the quiet notes under `insufficient`."""
    from agentflow_loop import spend_rollup
    seen = {}

    def fake(runs, status, logs, cost, now, min_n, quiet):
        seen["min_n"] = min_n
        quiet.append("agent type builder: first-pass 3/12 vs 12/12: "
                     "insufficient sample (n < 15), no alert")
        return [Anomaly("scorecard:builder:cost", "scorecard", "a cost doubling")]

    monkeypatch.setattr(spend_rollup, "_scorecard_inputs",
                        lambda s, now: ([], {}, {}, lambda slug: None, None))
    monkeypatch.setattr(scorecard, "week_anomalies", fake)
    st = SimpleNamespace(state_dir=tmp_path / "state",
                         brief_file=tmp_path / "brief.md",
                         budget={"anomaly_min_n": 7})
    out = spend_rollup.anomaly_rows(st, [], {}, NOW)
    assert seen["min_n"] == 7 and out == ["a cost doubling"]
    saved = json.loads((st.state_dir / "budget-anomalies.json").read_text("utf-8"))
    assert saved["fired"] == ["scorecard:builder:cost"]
    assert saved["insufficient"] == ["agent type builder: first-pass 3/12 vs 12/12: "
                                     "insufficient sample (n < 15), no alert"]
