"""The agent-type scorecard: runs, retries, first pass and est. $ per merged directive, per type."""

from datetime import datetime, timedelta

from agentflow_budget import lineage, scorecard

NOW = datetime(2026, 9, 24, 16, 0)


def run(repo, file, started, agent="claude", kind=None):
    r = {"repo": repo, "file": file, "agent": agent, "started": started.isoformat()}
    if kind:
        r["type"] = kind
    return r


def slug(repo, file):
    return lineage.directive_slug(repo, file)


def test_types_default_from_the_assignee_and_read_the_stamped_field():
    assert scorecard.run_type({"agent": "devin-laptop"}) == "builder"
    assert scorecard.run_type({"agent": "claude", "type": "reviewer"}) == "reviewer"
    assert scorecard.run_type({"agent": "tobor"}) == "specialist"


def test_a_card_counts_runs_retries_first_pass_and_cost_per_merge():
    t = NOW - timedelta(days=1)
    runs = [run("R", "A.md", t), run("R", "B.md", t), run("R", "B.md", t + timedelta(hours=1)),
            run("R", "C.md", t), run("R", "D.md", t, kind="reviewer")]
    status = {slug("R", "A.md"): "Done", slug("R", "B.md"): "Done", slug("R", "C.md"): "Done",
              slug("R", "D.md"): "Review"}
    logs = {("r", "c.md"): ["2026-09-23 10:00 · claude · Review → In progress — fix the failing test"]}
    prices = {slug("R", "A.md"): 1.0, slug("R", "B.md"): 3.0, slug("R", "C.md"): None}
    got = scorecard.cards(runs, status, logs, prices.get)
    b = got["builder"]
    assert (b.runs, b.directives, b.retries, b.merged, b.first_pass) == (4, 3, 1, 3, 1)
    assert b.pass_rate == 1 / 3                     # B retried, C bounced out of Review
    assert b.usd_per_merge == 2.0                   # C unpriced: not averaged in as $0
    assert got["reviewer"].merged == 0 and got["reviewer"].pass_rate is None
    lines = scorecard.lines(got)
    assert lines[0] == ("builder: 4 runs, 3 directives, 1 retry; 3 merged, first pass "
                        "1/3 33% [6%-79%] low n; est. $2.00 per merged directive")
    assert lines[1].endswith("0 merged, first pass -; est. n/a per merged directive")


def test_ctx_tokens_per_merged_directive_join_the_column():
    """The ctx column: tokens(slug) - context.tokens_by_work incl. children -
    counted only over merged directives, like the $ column's priced count."""
    t = NOW - timedelta(days=1)
    runs = [run("R", "A.md", t), run("R", "B.md", t), run("R", "C.md", t, kind="reviewer")]
    status = {slug("R", "A.md"): "Done", slug("R", "B.md"): "Done",
              slug("R", "C.md"): "Done"}
    toks = {slug("R", "A.md"): 40000, slug("R", "B.md"): 20000}
    got = scorecard.cards(runs, status, {}, lambda s: None, tokens=toks.get)
    b = got["builder"]
    assert (b.ctx_tokens, b.ctx_count) == (60000, 2)
    assert b.tokens_per_merge == 30000
    assert got["reviewer"].tokens_per_merge is None
    lines = scorecard.lines(got)
    assert lines[0].endswith("est. n/a per merged directive; 30k ctx per merged")
    assert lines[1].endswith("est. n/a per merged directive; ctx n/a")
    # no tokens callable at all -> the whole column stays absent
    no_toks = scorecard.cards(runs, status, {}, lambda s: None)
    assert scorecard.lines(no_toks)[0].endswith("est. n/a per merged directive")


def _week(start, n, first_pass, usd, kind="builder"):
    runs, status, prices, logs = [], {}, {}, {}
    for i in range(n):
        f = f"{start:%m%d}_{i}.md"
        runs.append(run("R", f, start + timedelta(hours=i), kind=kind))
        status[slug("R", f)] = "Done"
        prices[slug("R", f)] = usd
        if i >= first_pass:
            logs[("r", f.lower())] = ["x · Review → Blocked — failed"]
    return runs, status, prices, logs


def test_a_week_over_week_drop_or_doubling_is_one_attention_line_each():
    a = _week(NOW - timedelta(days=10), 20, 18, 1.0)
    b = _week(NOW - timedelta(days=3), 20, 8, 2.5)
    runs, status, prices, logs = (a[0] + b[0], {**a[1], **b[1]}, {**a[2], **b[2]}, {**a[3], **b[3]})
    found = scorecard.week_anomalies(runs, status, logs, prices.get, NOW)
    assert [x.key for x in found] == ["scorecard:builder:pass", "scorecard:builder:cost"]
    assert found[0].text == ("agent type builder: first-pass rate fell to "
                             "40% (8/20, 95% CI 22-61%) this week from "
                             "90% (18/20, 95% CI 70-97%)")
    assert "est. $2.50 per merged directive this week, 2.5x" in found[1].text


def test_too_few_merges_say_nothing():
    a = _week(NOW - timedelta(days=10), 2, 2, 1.0)
    b = _week(NOW - timedelta(days=3), 2, 0, 9.0)
    runs, status, prices, logs = (a[0] + b[0], {**a[1], **b[1]}, {**a[2], **b[2]}, {**a[3], **b[3]})
    assert scorecard.week_anomalies(runs, status, logs, prices.get, NOW) == []
