"""Eval economics: the §3 cost table per config and task size, fully loaded
cost with subscriptions amortized per install, and the routing table."""

import json

from agentflow_loop import eval_economics as ee
from agentflow_loop import eval_stats


def rec(task, config, resolved, usd=None, quota=None, install="personal-laptop",
        label="personal", refused=0, minutes=10.0, ts="2026-09-26T10:00"):
    return {"task": task, "config": config, "trial": 1, "resolved": resolved,
            "refused": refused, "minutes": minutes, "usd_marginal": usd,
            "quota_pct": quota, "install": install, "account_label": label,
            "exit": 0, "note": "", "ts": ts}


def test_by_config_marginal_excludes_unresolved_and_never_divides_by_zero():
    rows = [
        rec("a", "aider:gemini", True, usd=0.0),
        rec("a", "aider:gemini", True, usd=0.0),
        rec("a", "devin:paid", True, usd=0.5, quota=2.0),
        rec("b", "devin:paid", True, usd=1.5, quota=4.0),
        rec("b", "devin:paid", False, usd=9.9, quota=9.0),   # unresolved: excluded
        rec("c", "devin:unpriced", True, usd=None),
        rec("d", "devin:never", False, usd=2.0),
    ]
    out = ee.by_config(rows)
    free = out["aider:gemini"]
    assert free["usd_per_passed"] == 0.0          # free is 0.0, not missing
    paid = out["devin:paid"]
    assert (paid["tasks"], paid["trials"], paid["resolved"]) == (2, 3, 2)
    assert paid["usd_per_passed"] == 1.0           # (0.5 + 1.5) / 2 resolved
    assert paid["quota_per_passed"] == 3.0
    assert paid["median_minutes"] == 10.0
    assert paid["failures"] == {"unresolved": 1}
    unpriced = out["devin:unpriced"]
    assert unpriced["usd_per_passed"] is None and unpriced["cost_unknown"] == 1
    never = out["devin:never"]
    assert never["resolved"] == 0 and never["usd_per_passed"] is None  # no /0
    assert never["usd_per_passed_loaded"] is None


def test_by_config_failure_causes_group_non_resolved_trials():
    rows = [
        rec("a", "devin:x", False, refused=2),                       # refused
        rec("a", "devin:x", False, refused=0, minutes=0.5),          # unresolved
        {"task": "a", "config": "devin:x", "resolved": False},       # unknown
    ]
    out = ee.by_config(rows)
    assert out["devin:x"]["failures"] == {"refused": 1, "unresolved": 1, "unknown": 1}


def test_by_config_and_size_buckets_on_human_minutes():
    tasks = {"small-t": {"human_minutes": 5, "family": ""},
             "med-t": {"human_minutes": 60, "family": ""},
             "edge-t": {"human_minutes": 15, "family": ""}}   # the threshold itself: small
    rows = [rec("small-t", "devin:x", True, usd=0.2),
            rec("med-t", "devin:x", True, usd=0.8),
            rec("edge-t", "devin:x", True, usd=0.1),
            rec("gone-t", "devin:x", True, usd=0.4)]          # no task.toml: unknown
    out = ee.by_config_and_size(rows, tasks)
    assert set(out) == {("devin:x", "small"), ("devin:x", "medium"),
                      ("devin:x", "unknown")}
    assert out[("devin:x", "small")]["tasks"] == 2            # small-t + edge-t
    assert out[("devin:x", "small")]["usd_per_passed"] == 0.15
    assert out[("devin:x", "medium")]["usd_per_passed"] == 0.8
    assert out[("devin:x", "unknown")]["usd_per_passed"] == 0.4


def test_fully_loaded_is_unset_without_prices_and_a_number_with_them():
    rows = [rec("a", "devin:paid", True, usd=0.5, install="tower-b"),
            rec("b", "devin:paid", True, usd=1.5, install="tower-b")]
    # no [economics] price: the spec's unset, never 0 and never a guess
    assert ee.by_config(rows)["devin:paid"]["usd_per_passed_loaded"] == "unset"
    out = ee.by_config(rows, {"devin_monthly_usd": 100})
    # marginal 1.0 + $100 amortized over the 2 resolved devin trials on
    # tower-b (the plan's finished tasks in the window) = 51.0
    assert out["devin:paid"]["usd_per_passed_loaded"] == 51.0
    # a config without a subscription (aider) amortizes nothing: loaded = marginal
    free_rows = [rec("a", "aider:gemini", True, usd=0.0)]
    assert ee.by_config(free_rows)["aider:gemini"]["usd_per_passed_loaded"] == 0.0


def test_fully_loaded_never_mixes_installs_or_forgets_them():
    mixed = [rec("a", "devin:paid", True, usd=0.5, install="tower-b"),
             rec("b", "devin:paid", True, usd=1.5, install="personal-laptop")]
    assert ee.by_config(mixed, {"devin_monthly_usd": 100})["devin:paid"][
        "usd_per_passed_loaded"] == "unset"          # two plans: never one amortization
    missing = [rec("a", "devin:paid", True, usd=0.5, install=None),
               rec("b", "devin:paid", True, usd=1.5, install="tower-b")]
    assert ee.by_config(missing, {"devin_monthly_usd": 100})["devin:paid"][
        "usd_per_passed_loaded"] == "unset"          # a trial with no install: unset
    old_shape = [rec("a", "devin:paid", True, usd=0.5)]
    del old_shape[0]["install"]                       # a pre-adapter record
    assert ee.by_config(old_shape, {"devin_monthly_usd": 100})["devin:paid"][
        "usd_per_passed_loaded"] == "unset"


def test_fully_loaded_amortizes_per_plan_across_configs():
    """The denominator is the plan's finished tasks, not one config's: two
    devin configs on the same install each carry price / (their combined
    resolved), so the shares sum to the month's subscription."""
    rows = [rec("a", "devin:p1", True, usd=0.0, install="tower-b"),
            rec("a", "devin:p1", True, usd=0.0, install="tower-b"),
            rec("b", "devin:p2", True, usd=0.0, install="tower-b"),
            rec("b", "devin:p2", True, usd=0.0, install="tower-b"),
            rec("c", "claude", True, usd=0.0, install="tower-b",
                label="team")]
    out = ee.by_config(rows, {"devin_monthly_usd": 40, "claude_monthly_usd": 100})
    assert out["devin:p1"]["usd_per_passed_loaded"] == 10.0    # 40 / 4 devin trials
    assert out["devin:p2"]["usd_per_passed_loaded"] == 10.0
    assert out["claude"]["usd_per_passed_loaded"] == 100.0     # 100 / 1 claude trial


def test_routing_picks_cheapest_above_the_floor_and_ties_go_free():
    tasks = {"s1": {"human_minutes": 5, "family": ""},
             "s2": {"human_minutes": 5, "family": ""},
             "rev": {"human_minutes": 40, "family": "review"}}
    rows = []
    # the free lane and a paid config tie on $/passed inside "small" - the tie
    # breaks toward the free lane
    rows += [rec("s1", "aider:gemini", True, usd=0.05) for _ in range(3)]
    rows += [rec("s1", "devin:paid", True, usd=0.05) for _ in range(3)]
    # cheaper but only 1 resolved: below ROUTING_FLOOR, not eligible
    rows += [rec("s2", "devin:cheap", True, usd=0.01)]
    # "review" (a family group): nothing resolves, no recommendation
    rows += [rec("rev", "devin:paid", False) for _ in range(3)]
    out = ee.routing(rows, tasks)
    by_group = {r["group"]: r for r in out}
    assert by_group["small"]["config"] == "aider:gemini"
    assert by_group["small"]["usd_per_passed"] == 0.05
    assert by_group["small"]["resolved"] == 3
    assert by_group["review"]["config"] is None
    assert "resolved" in by_group["review"]["note"]


def test_report_text_renders_the_table_and_the_routing(tmp_path, capsys):
    tasks = {"s1": {"human_minutes": 5, "family": ""}}
    rows = [rec("s1", "aider:gemini", True, usd=0.05) for _ in range(3)]
    rows += [rec("s1", "devin:paid", True, usd=0.4) for _ in range(3)]
    per_size = ee.by_config_and_size(rows, tasks)
    text = ee.report_text(per_size, ee.routing(rows, tasks))
    assert "aider:gemini" in text and "unset" in text   # no [economics] price: unset
    assert "$/pass" in text and "routing" in text
    assert "small" in text and "aider:gemini" in text.splitlines()[-1]


def test_main_json_shape_and_since_filter(tmp_path, capsys):
    f = tmp_path / "evals.jsonl"
    rows = [rec("a", "devin:old", True, usd=1.0, ts="2026-09-01T10:00"),
            rec("a", "devin:new", True, usd=2.0, ts="2026-09-27T10:00")]
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    from types import SimpleNamespace
    assert ee.main(SimpleNamespace(file=str(f), json=True, since=None)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"by_config", "by_config_and_size", "routing"}
    assert set(payload["by_config"]) == {"devin:old", "devin:new"}
    assert ee.main(SimpleNamespace(file=str(f), json=True,
                                   since="2026-09-20")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload["by_config"]) == {"devin:new"}


def test_main_plain_text_on_an_empty_file(tmp_path, capsys):
    from types import SimpleNamespace
    f = tmp_path / "evals.jsonl"
    f.write_text("", encoding="utf-8")
    assert ee.main(SimpleNamespace(file=str(f), json=False, since=None)) == 0
    assert "no eval trials yet" in capsys.readouterr().out
