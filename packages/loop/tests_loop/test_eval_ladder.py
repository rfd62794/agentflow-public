"""Eval ladder: the family/config grouping, the floor rule and ladder run's
scaffold parity + shared D1 budget - the pure parts on fixture records, the
run side through eval_run's real budget machinery with a fake agent."""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import eval_ladder as el
from agentflow_loop import eval_run as er
from agentflow_loop import eval_tasks as et
from agentflow_loop import verify
from tests_loop.test_eval_run import Proc, agent, seams
from tests_loop.test_eval_tasks import CMD, make_repo


def recs(config, table, **kw):
    """table: {task: [True, False, ...]} -> evals.jsonl-shaped records (refused=0,
    so False reads "unresolved", not "unknown" or "infra")."""
    out = [{"task": t, "config": config, "resolved": r, "refused": 0,
            "credits": 1.0, "minutes": 10, "usd_marginal": 0.5, "exit": 0,
            "note": ""}
           for t, results in table.items() for r in results]
    for r in out:
        r.update(kw)
    return out


def test_ladder_table():
    """One rung per (family, config) with the five numbers, cheapest first -
    the free config's $0 sorts ahead of the priced one, a config with no
    priced trial sorts last, and every family's rungs carry the same fields."""
    records = (
        recs("aider:gemini/x", {"t1": [True] * 3, "t2": [True, True, False]},
             usd_marginal=0.0, minutes=8)
        + recs("devin:swe-1.5", {"t1": [True] * 3, "t2": [True] * 3},
               usd_marginal=1.2, minutes=30)
        + recs("aider:gemini/x", {"t3": [True, False, False]}, usd_marginal=0.0)
        + recs("claude:haiku", {"t3": [True] * 3}, usd_marginal=0.0)
    )
    families = {"t1": "small-fix", "t2": "small-fix", "t3": "lint-fix"}
    lad = el.ladder(records, families=families)
    assert list(lad) == ["lint-fix", "small-fix"]          # sorted by family
    # cheapest first: aider's $0.000000 before devin's $0.40/resolve
    assert [r["config"] for r in lad["small-fix"]] == \
        ["aider:gemini/x", "devin:swe-1.5"]
    rung = lad["small-fix"][0]
    assert rung["n"] == 6 and rung["resolved"] == 5 and rung["trials"] == 6
    assert rung["fair_pass1"] == round(5 / 6, 3)
    assert rung["ci95"][0] < rung["fair_pass1"] < rung["ci95"][1]
    assert rung["pass3"] == 0.5        # t1: 1.0, t2: C(2,3)/C(3,3)=0 -> mean 0.5
    assert rung["cost_per_resolved"] == 0.0 and rung["median_minutes"] == 8
    devin = lad["small-fix"][1]
    assert devin["pass3"] == 1.0 and devin["infra_share"] == 0.0
    assert devin["cost_per_resolved"] == round(6 * 1.2 / 6, 6)   # spend / resolved
    assert [r["config"] for r in lad["lint-fix"]] == \
        ["aider:gemini/x", "claude:haiku"]
    text = el.text(lad)
    assert "family: small-fix" in text and "family: lint-fix" in text
    assert "<- floor" in text


def test_ladder_pass3_is_the_per_task_mean():
    rows = recs("c", {"t1": [True] * 3, "t2": [True, True, False]})
    [rung] = el.ladder(rows, families={"t1": "f", "t2": "f"})["f"]
    # t1: C(3,3)/C(3,3) = 1; t2: C(2,3)/C(3,3) = 0 -> mean 0.5
    assert rung["pass3"] == 0.5


def test_floor_rule():
    """The cheapest config whose Wilson *lower* bound clears the bar at min_n
    fair trials - a below-floor cheap rung never wins on price alone, thin-n
    never wins on a lucky streak, and an all-failing family returns None
    (a frontier model, not the least-bad rung)."""
    families = {"t": "f"}
    thin = recs("cheap", {"t": [True] * 5}, usd_marginal=0.1)   # 5/5 but n=5 < 6
    weak = recs("cheap", {"t": [True] * 3 + [False] * 3},
                usd_marginal=0.1)            # 6 fair, lower < .5, still the cheaper rung
    strong = recs("costly", {"t": [True] * 6})
    rungs = el.ladder(thin + strong, families=families)["f"]
    assert [r["config"] for r in rungs] == ["cheap", "costly"]   # cheapest first
    assert el.floor(rungs) == "costly"                     # thin-n skipped
    rungs = el.ladder(weak + strong, families=families)["f"]
    assert el.floor(rungs) == "costly"                     # lower bound below .5 skipped
    assert el.floor(rungs, min_n=5) == "costly"
    # weak's own params: with a bar it does clear (3/6's lower bound ~0.19), it floors
    assert el.floor(rungs, min_pass=0.15) == "cheap"
    # nobody clears the bar -> None: the family needs a frontier model
    all_weak = el.ladder(weak + recs("costly", {"t": [False] * 6}),
                         families=families)["f"]
    assert el.floor(all_weak) is None
    assert "frontier" in el.text({"f": all_weak})


def test_floor_uses_the_wilson_lower_bound_not_the_point_rate():
    """6/8 resolved is a 75% point rate but its Wilson lower bound sits below
    50% - the floor must not take it (the bar reads the interval, not the
    average)."""
    rows = recs("mid", {"t": [True] * 6 + [False] * 2})
    [rung] = el.ladder(rows, families={"t": "f"})["f"]
    assert rung["fair_pass1"] == 0.75
    assert rung["ci95"][0] < 0.5                     # the point is below the bar
    assert el.floor([rung]) is None


def test_records_join_through_role_when_the_task_map_misses():
    """A record whose task the families map does not name falls back to its
    own role stamp (eval_matrix's convention); a map entry still wins."""
    rows = recs("c", {"mapped": [True], "unmapped": [True]}, role="small-fix")
    lad = el.ladder(rows, families={"mapped": "lint-fix"})
    assert "lint-fix" in lad and "small-fix" in lad


def test_live_by_family_joins_on_the_harvest_naming():
    rows = [
        {"directive": "Small_Fix_Probe_Rule_Directive.md", "agent": "devin-tower",
         "model": "swe-2-high", "lane": ""},
        {"directive": "Small_Fix_Quiet_Behind_Directive.md", "agent": "devin-tower",
         "model": "swe-2-high", "lane": ""},
        {"directive": "Review_Verdict_Gate_Directive.md", "agent": "claude-laptop",
         "model": "claude-sonnet-5", "lane": "sonnet"},
        {"directive": "Unrelated_Directive.md", "agent": "devin",
         "model": "swe-2-high", "lane": ""},
    ]
    live = el.live_by_family(rows, {"t": "small-fix", "u": "review-verdict"})
    assert live["small-fix"] == {"devin:swe-2-high": 2}
    assert live["review-verdict"] == {"claude:sonnet": 1}
    assert "Unrelated_Directive.md" not in str(live)


# ---- ladder run: parity and the shared budget ---------------------------------


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path)


@pytest.fixture
def task(repo, tmp_path):
    h, files = et.harvest(repo, "HEAD", command=CMD, runs=1,
                          seams=SimpleNamespace(git=verify._git, run=verify._run))
    et.write(tmp_path / "tasks", h, files)
    [t] = er.select(tmp_path / "tasks")
    return t


def test_run_parity_and_budget(task, repo, tmp_path):
    """A mixed scaffold refuses before any trial; a clean one shares the day's
    eval share across configs - the second config stops where the first left
    the allowance, and the report says how far each got."""
    configs = [er.Config.parse("devin:swe-1.5:builder:steady-builder"),
               er.Config.parse("devin:swe-2")]
    refused = el.check_parity(configs)
    assert refused and "parity" in refused
    with pytest.raises(er.RunError, match="parity"):
        el.ladder_run(configs, [task], k=1, max_credits=None,
                      repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                      seams=seams(agent(True)))
    # bare devin configs share one scaffold: ("builder", None) both sides
    configs = [er.Config.parse("devin:swe-1.5"), er.Config.parse("devin:swe-2")]
    assert el.check_parity(configs) is None
    # The D1 share is the ledger's paid-devin count, not per config: two runs
    # allowed today, k=2 each, so config two finds the share already spent.
    allowance = er.Allowance(runs=2, minutes=None)
    out = el.ladder_run(configs, [task], k=2, max_credits=None,
                        repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                        seams=seams(agent(True)), allowance=allowance,
                        say=lambda s: None)
    assert [(e["config"], e["trials"], e["wanted"]) for e in out["configs"]] == \
        [("devin:swe-1.5", 2, 2), ("devin:swe-2", 0, 2)]
    assert out["configs"][1]["note"].startswith("stopped:")
    assert out["stopped"] == out["configs"][1]["note"]
    # evals.jsonl holds exactly the two trials the share allowed
    lines = (tmp_path / "out" / er.EVALS_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert {json.loads(ln)["config"] for ln in lines} == {"devin:swe-1.5"}


def test_main_reports_and_json(tmp_path, capsys):
    f = tmp_path / "evals.jsonl"
    rows = recs("aider:gemini/x", {"t1": [True] * 6}, usd_marginal=0.0)
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    tasks_dir = tmp_path / "tasks" / "t1"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "task.toml").write_text(
        'id = "t1"\nrepo = "R"\nfamily = "small-fix"\n', encoding="utf-8")
    args = SimpleNamespace(ladder_cmd=None, file=str(f), tasks=str(tmp_path / "tasks"),
                           families=None, json=False)
    assert el.main(args) == 0
    out = capsys.readouterr().out
    assert "family: small-fix" in out and "<- floor" in out
    args.families = "other-family"
    assert el.main(args) == 0
    assert "small-fix" not in capsys.readouterr().out
    args.families, args.json = None, True
    assert el.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["small-fix"][0]["config"] == "aider:gemini/x"
