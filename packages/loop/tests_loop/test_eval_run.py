"""Eval phase 3: a harvested task run end to end - isolated checkout, a fake agent, the real
hidden-check grading with pytest, the credit stop and the evals.jsonl record."""

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import eval_cost
from agentflow_loop import eval_run as er
from agentflow_loop import eval_tasks as et
from agentflow_loop import verify
from directive_queue_mcp.runner import ENVIRONMENT_FACTS, PROBE_RULE
from tests_loop.test_eval_tasks import CMD, make_repo


def test_preamble_has_eval_environment_facts_before_probe_rule():
    """The eval preamble carries EVAL_ENVIRONMENT_FACTS - probes WORK under the
    eval grants, so dispatch's ENVIRONMENT_FACTS ("They are refused, and the run
    ends") would be a lie there - still ahead of PROBE_RULE."""
    preamble = er.PREAMBLE
    # EVAL_ENVIRONMENT_FACTS content checks
    assert "The environment is ready" in preamble
    assert "already installed in this worktree" in preamble
    assert "probes work but are usually wasted effort" in preamble
    assert er.EVAL_ENVIRONMENT_FACTS in preamble
    # the dispatch posture's claim no longer appears
    assert ENVIRONMENT_FACTS not in preamble
    assert "They are refused, and the run ends" not in preamble
    # Order check: the env line still comes before PROBE_RULE
    env_facts_idx = preamble.find("The environment is ready")
    probe_rule_idx = preamble.find("READ FIRST - the #1 cause of a dead run")
    assert env_facts_idx > 0 and probe_rule_idx > 0
    assert env_facts_idx < probe_rule_idx


class Proc:
    def __init__(self, code=0):
        self.code = code

    def poll(self):
        return self.code

    def kill(self):
        pass


def agent(solve=True, credits=1.5, seen=None):
    """A fake run: optionally writes the solution; records what it could see."""
    def launch(cfg, text, workdir, log_path):
        if seen is not None:
            seen.append({"text": text, "commits": subprocess.run(
                ["git", "-C", str(workdir), "rev-list", "--all", "--count"],
                capture_output=True, text=True).stdout.strip(),
                "files": sorted(p.name for p in workdir.iterdir())})
        if solve:
            (workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\n"
                                             "def double(x):\n    return x * 2\n", encoding="utf-8")
        return Proc(0)
    return launch


def seams(launch, credits=1.5, refusals=None, sessions=None, install="personal-laptop"):
    """The cost seams are inert by default: no quota poll, no plan-window read,
    no catalog - nothing in a test reaches the network or the real state dir."""
    if sessions is None:
        sessions = lambda wd: [SimpleNamespace(id="s1", credits=credits, acu=0.2,
                                               last_activity=1)]
    return er.Seams(launch=launch, prepare=None, cleanup=None,
                    sessions=sessions,
                    refusals=refusals or (lambda sid: []),
                    devin_quota=lambda: None,
                    plan_window=lambda a, b: None,
                    catalog=lambda: None,
                    install=lambda: install,
                    git=verify._git, run=verify._run, sleep=lambda s: None)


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


def test_a_solving_run_is_resolved_and_saw_no_future_and_no_grader(task, repo, tmp_path):
    seen = []
    out = er.run([task], er.Config.parse("devin:swe-1.5"), k=1, max_credits=10,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(True, seen=seen)), say=lambda s: None)
    [t] = out
    assert t.resolved and t.f2p == [1, 1] and t.p2p == [1, 1] and t.credits == 1.5
    assert seen[0]["commits"] == "1"                          # one commit: no history
    assert "check.toml" not in seen[0]["files"] and "test.patch" not in seen[0]["files"]
    assert seen[0]["text"].startswith(er.PREAMBLE) and "Add `double(x)`" in seen[0]["text"]
    [line] = (tmp_path / "out" / er.EVALS_FILE).read_text(encoding="utf-8").splitlines()
    rec = json.loads(line)
    assert rec["task"] == "add-double" and rec["config"] == "devin:swe-1.5" and rec["resolved"]


def test_a_run_that_does_nothing_is_not_resolved(task, repo, tmp_path):
    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(False)), say=lambda s: None)
    assert not t.resolved and t.f2p == [0, 1] and t.p2p == [1, 1]


def test_a_run_that_rewrites_the_tests_is_graded_by_the_hidden_ones(task, repo, tmp_path):
    def cheat(cfg, text, workdir, log_path):
        (workdir / "tests" / "test_calc.py").write_text("def test_double():\n    pass\n",
                                                        encoding="utf-8")
        return Proc(0)
    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(cheat), say=lambda s: None)
    assert not t.resolved and t.f2p == [0, 1]


def test_the_trial_checkout_lands_next_to_the_source_repo(task, repo, tmp_path, monkeypatch):
    """Same basetemp/TMPDIR boundary rule as harvest: the trial's isolated
    checkout fetches from the task's repo, so its temp root must sit beside the
    repo - under TMPDIR it crossed the dispatch sandbox boundary.
    tempfile.tempdir is pinned aside so the check stays real when basetemp
    itself sits under %TEMP%."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(elsewhere))
    seen = []

    def launch(cfg, text, workdir, log_path):
        seen.append(Path(workdir))
        return Proc(0)

    er.run([task], er.Config("claude"), k=1, max_credits=None,
           repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
           seams=seams(launch), say=lambda s: None)
    workdir = seen[0]                                        # <temp root>/repo
    assert workdir.parent.parent == repo.resolve().parent    # the temp root is a sibling
    assert Path(tempfile.gettempdir()) not in workdir.resolve().parents


def test_the_credit_ceiling_stops_before_the_next_trial(task, repo, tmp_path):
    said = []
    out = er.run([task], er.Config("devin"), k=3, max_credits=2.0, repos={"DemoRepo": repo},
                 out_dir=tmp_path / "out", seams=seams(agent(True), credits=1.5),
                 say=said.append)
    assert len(out) == 2 and "stopped: 3.00 credits spent" in said[-1]


def test_refusals_before_any_spawn(task, repo, tmp_path):
    with pytest.raises(er.RunError, match="no Devin daily ceiling is configured"):
        er.run([task], er.Config("devin"), k=1, max_credits=None, repos={"DemoRepo": repo},
               out_dir=tmp_path, seams=seams(agent()))
    with pytest.raises(er.RunError, match="no checkout for DemoRepo"):
        er.run([task], er.Config("claude"), k=1, max_credits=None, repos={},
               out_dir=tmp_path, seams=seams(agent()))
    with pytest.raises(er.RunError, match="unknown task"):
        er.select(tmp_path / "nowhere", ids=("x",))
    assert er.Config.parse("devin:swe-1.5") == er.Config("devin", "swe-1.5")
    assert str(er.Config.parse("claude")) == "claude"


def test_config_parse_takes_the_full_axis():
    cfg = er.Config.parse("devin:swe-1.5:builder:steady-builder")
    assert cfg == er.Config("devin", "swe-1.5", "builder", "steady-builder")
    assert str(cfg) == "devin:swe-1.5:builder:steady-builder"
    assert er.Config.parse("devin::builder") == er.Config("devin", None, "builder")
    assert str(er.Config.parse("devin::builder")) == "devin::builder"
    assert str(er.Config.parse("devin")) == "devin"
    for bad in (":swe-1.5", "a:b:c:d:e"):
        with pytest.raises(er.RunError):
            er.Config.parse(bad)


def test_compose_gives_a_typed_config_the_dispatch_preamble():
    pre = er._compose(er.Config("devin", "swe-1.5", "builder", "steady-builder"))
    assert "## Agent type: builder" in pre and "## Persona: steady-builder" in pre
    assert er._compose(er.Config("devin")) == "" or "## Persona:" in er._compose(
        er.Config("devin"))                    # plain, or the type's declared default
    with pytest.raises(er.RunError, match="no persona"):
        er._compose(er.Config("devin", None, None, "no-such-persona"))


def test_a_timed_out_run_is_killed_and_still_graded(task, repo, tmp_path):
    clock = iter(range(0, 10_000, 3600))

    class Hang(Proc):
        def poll(self):
            return None
    s = seams(lambda *a: Hang())
    s.clock = lambda: next(clock)
    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None, repos={"DemoRepo": repo},
                 out_dir=tmp_path / "out", seams=s, timeout_minutes=30, say=lambda x: None)
    assert "timed out after 30 min" in t.note and not t.resolved


def test_cli_wiring_refuses_cleanly(tmp_path, capsys):
    args = SimpleNamespace(tasks=str(tmp_path), task=None, suite=None, workspace=str(tmp_path),
                           out=str(tmp_path), config="claude", k=1, max_credits=None,
                           timeout=1.0, keep=False)
    assert er.main(args) == 1 and "no tasks selected" in capsys.readouterr().out
    assert sys.executable                                    # the real python graded above


def test_d1_devin_evals_get_ten_percent_of_the_daily_runs_and_minutes(task, repo, tmp_path):
    allowance = er.Allowance.from_budget({"max_runs_per_day": 20, "max_minutes_per_day": 600})
    assert (allowance.runs, allowance.minutes) == (2, 60.0)
    assert not er.Allowance.from_budget({}).configured
    said = []
    out = er.run([task], er.Config("devin"), k=3, max_credits=None, repos={"DemoRepo": repo},
                 out_dir=tmp_path / "out", seams=seams(agent(True), credits=0.1), say=said.append,
                 allowance=allowance)
    assert len(out) == 2 and "eval share is 2 (10% of max_runs_per_day)" in said[-1]
    today = out[0].ts[:10]
    assert er.used_today(tmp_path / "out" / er.EVALS_FILE, today)[0] == 2
    again = er.run([task], er.Config("devin"), k=1, max_credits=None, repos={"DemoRepo": repo},
                   out_dir=tmp_path / "out", seams=seams(agent(True)), say=said.append,
                   allowance=allowance, today=today)
    assert again == [] and "2 Devin eval run(s) today" in said[-1]      # the day is spent


def test_d1_devin_evals_get_ten_percent_of_a_credits_ceiling(task, repo, tmp_path):
    """Spend_Ceiling: when [budget] max_credits_per_day is set, D1's 10% is also
    a credit allowance - the metered spend ceiling, not just the run proxy."""
    allowance = er.Allowance.from_budget({"max_runs_per_day": 50,
                                          "max_minutes_per_day": 1500,
                                          "max_credits_per_day": 8})
    assert (allowance.runs, allowance.minutes, allowance.credits) == (5, 150.0, 0.8)
    said = []
    out = er.run([task], er.Config("devin"), k=4, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(True), credits=0.4), say=said.append,
                 allowance=allowance)
    assert len(out) == 2                     # 0.4 + 0.4 = the share; a third would pass it
    assert "eval share is 0.8 (10% of max_credits_per_day)" in said[-1]
    today = out[0].ts[:10]
    assert er.used_today(tmp_path / "out" / er.EVALS_FILE, today)[2] == 0.8


def test_d1_credits_alone_make_an_allowance_configured(task, repo, tmp_path):
    """A credits-only [budget] bounds the batch - no --max-credits needed."""
    out = er.run([task], er.Config("devin"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(True)), say=lambda s: None,
                 allowance=er.Allowance(None, None, credits=5.0))
    assert len(out) == 1


def test_d1_caps_a_trial_at_the_minutes_left(task, repo, tmp_path, monkeypatch):
    got = []
    monkeypatch.setattr(er, "run_trial", lambda *a, timeout_minutes, **k: got.append(
        timeout_minutes) or er.Trial(task="add-double", config="devin", trial=1, minutes=45))
    er.run([task], er.Config("devin"), k=3, max_credits=None, repos={"DemoRepo": repo},
           out_dir=tmp_path / "out", seams=seams(agent()), say=lambda s: None,
           allowance=er.Allowance(None, 60.0), timeout_minutes=50)
    assert got == [50, 15]                          # 60 - 45 left for the second; then none


def test_a_stopped_batch_resumes_after_the_recorded_trials(task, repo, tmp_path):
    allowance = er.Allowance(runs=1, minutes=None)          # one Devin run a day
    first = er.run([task], er.Config("devin"), k=2, max_credits=None, repos={"DemoRepo": repo},
                   out_dir=tmp_path / "out", seams=seams(agent()), say=lambda s: None,
                   allowance=allowance, today="2026-09-24")
    assert [t.trial for t in first] == [1]
    # next day: the recorded trial counts toward k; only trial 2 runs
    second = er.run([task], er.Config("devin"), k=2, max_credits=None,
                    repos={"DemoRepo": repo}, out_dir=tmp_path / "out", seams=seams(agent()),
                    say=lambda s: None, allowance=allowance, today="2099-01-01")
    assert [t.trial for t in second] == [2]
    assert er.recorded(tmp_path / "out" / er.EVALS_FILE, "devin") == {"add-double": 2}
    assert er.run([task], er.Config("devin"), k=2, max_credits=None, repos={"DemoRepo": repo},
                  out_dir=tmp_path / "out", seams=seams(agent()), say=lambda s: None,
                  allowance=allowance, today="2099-01-02") == []      # k reached: nothing


def _devin_catalog(*free_ids, paid_ids=("swe-1-7",)):
    """A models-catalog fixture for the paid-only allowance tests: paid_ids get
    token prices, free_ids get Variant.free - the registry's own price signal."""
    from agentflow_models.catalog import Catalog, Family, Variant
    variants = [Variant(id=m, label=m, input_per_mtok=1.0, output_per_mtok=2.0)
                for m in paid_ids]
    variants += [Variant(id=m, label=m, free=True) for m in free_ids]
    return Catalog(families=(Family("SWE", "swe", variants=tuple(variants)),))


def test_a_free_devin_model_never_consumes_the_allowance(task, repo, tmp_path):
    """devin:swe-2-high is exempt by definition: a spent allowance does not
    stop it, no ceiling of any kind is required, and its own trials never
    count in used_today's paid figures."""
    catalog = _devin_catalog("swe-2-high")
    s = seams(agent(True))
    s.catalog = lambda: catalog
    out = er.run([task], er.Config.parse("devin:swe-2-high"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out", seams=s,
                 say=lambda x: None,
                 allowance=er.Allowance(runs=0, minutes=None))   # spent: paid stops here
    assert len(out) == 1
    today = out[0].ts[:10]
    assert er.used_today(tmp_path / "out" / er.EVALS_FILE, today, catalog) == (0, 0.0, 0.0)
    # ...and it needs no bound at all: unconfigured allowance, no --max-credits
    out = er.run([task], er.Config.parse("devin:swe-2-high"), k=2, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out2", seams=s,
                 say=lambda x: None)
    assert len(out) == 2


def test_paid_and_unlisted_devin_models_consume_the_allowance(task, repo, tmp_path):
    """The other half: a paid variant (swe-1-7) and a model the catalog never
    heard of stay gated - unknown fails closed, never open."""
    catalog = _devin_catalog("swe-2-high")
    s = seams(agent(True))
    s.catalog = lambda: catalog
    for model in ("swe-1-7", "swe-9-future"):
        said = []
        out = er.run([task], er.Config.parse(f"devin:{model}"), k=1, max_credits=None,
                     repos={"DemoRepo": repo}, out_dir=tmp_path / model, seams=s,
                     say=said.append, allowance=er.Allowance(runs=0, minutes=None))
        assert out == [] and "the eval share is 0" in said[-1]


def test_used_today_counts_only_paid_devin_trials(tmp_path):
    """Free-model and non-devin records are not allowance spend; a paid
    variant, a bare `devin` (the account default, which is paid) and an
    unlisted model all count."""
    catalog = _devin_catalog("swe-2-high")
    f = tmp_path / "evals.jsonl"
    recs = [
        {"config": "devin:swe-2-high", "minutes": 30.0, "credits": 0.0,
         "ts": "2026-10-06T09:00"},
        {"config": "devin:swe-2-high:builder:steady-builder", "minutes": 30.0,
         "credits": 0.0, "ts": "2026-10-06T10:00"},          # free, full config axis
        {"config": "devin:swe-1-7", "minutes": 10.0, "credits": 0.5,
         "ts": "2026-10-06T11:00"},
        {"config": "devin", "minutes": 5.0, "credits": 0.25, "ts": "2026-10-06T11:30"},
        {"config": "devin:swe-9-future", "minutes": 7.0, "credits": 0.25,
         "ts": "2026-10-06T12:00"},
        {"config": "claude:sonnet", "minutes": 60.0, "credits": 0.0,
         "ts": "2026-10-06T12:30"},
        {"config": "devin:swe-1-7", "minutes": 99.0, "credits": 9.0,
         "ts": "2026-10-05T23:00"},                          # paid but yesterday
    ]
    f.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    assert er.used_today(f, "2026-10-06", catalog) == (3, 22.0, 1.0)
    # no catalog in hand: every devin record counts - the old behaviour, fail closed
    assert er.used_today(f, "2026-10-06")[0] == 5


def test_eval_share_defaults_parses_and_falls_back():
    """[eval] share: absent key or section = the D1 default; a number in (0, 1]
    retunes; "none" uncaps. A bad value falls back to the default - loudly via
    config.load's warning, so eval_share itself stays quiet."""
    assert er.eval_share(None) == er.EVAL_SHARE
    assert er.eval_share(SimpleNamespace()) == 0.10
    assert er.eval_share(SimpleNamespace(eval={})) == 0.10
    assert er.eval_share(SimpleNamespace(eval={"share": 1.0})) == 1.0
    assert er.eval_share(SimpleNamespace(eval={"share": 0.25})) == 0.25
    assert er.eval_share(SimpleNamespace(eval={"share": "none"})) is None
    assert er.eval_share(SimpleNamespace(eval={"share": " NONE "})) is None
    for bad in ("often", "0.5", 0, -0.5, 1.5, True, [0.5]):
        assert er.eval_share(SimpleNamespace(eval={"share": bad})) == 0.10
        with pytest.raises(ValueError):
            er.parse_share(bad)


def test_the_share_knob_scales_or_lifts_the_allowance():
    budget = {"max_runs_per_day": 50, "max_minutes_per_day": 1500,
              "max_credits_per_day": 20}
    assert er.Allowance.from_budget(budget) == er.Allowance(5, 150.0, 2.0)
    assert er.Allowance.from_budget(budget, share=1.0) == \
        er.Allowance(50, 1500.0, 20.0, share=1.0)           # the full ceilings
    assert er.Allowance.from_budget(budget, share=0.5) == \
        er.Allowance(25, 750.0, 10.0, share=0.5)
    uncapped = er.Allowance.from_budget(budget, share=None)
    assert not uncapped.configured and uncapped.share is None   # "none": no eval cap


def test_share_none_uncaps_a_paid_config(task, repo, tmp_path):
    """share = "none" is deliberately no eval cap: a paid devin config needs no
    ceiling and no --max-credits, and the day's records never stop it."""
    out = er.run([task], er.Config("devin"), k=2, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(True)), say=lambda x: None,
                 allowance=er.Allowance.from_budget({"max_runs_per_day": 1},
                                                    share=None))
    assert len(out) == 2                    # a 1-of-50 share would have stopped the second
    today = out[0].ts[:10]
    out = er.run([task], er.Config("devin"), k=3, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(True)), say=lambda x: None,
                 allowance=er.Allowance.from_budget({"max_runs_per_day": 1},
                                                    share=None), today=today)
    assert len(out) == 1                    # only trial 3: k, not the allowance, is the limit


def test_share_1_0_takes_the_full_daily_ceilings(task, repo, tmp_path):
    out = er.run([task], er.Config("devin"), k=3, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(True)), say=lambda x: None,
                 allowance=er.Allowance.from_budget({"max_runs_per_day": 2}, share=1.0))
    assert len(out) == 2                    # 100% of 2 runs/day


def test_a_named_suite_file_selects_tasks_in_its_order(task, tmp_path):
    (tmp_path / "suites").mkdir()
    (tmp_path / "suites" / "first.txt").write_text("# a comment\nadd-double  # the one\n\n",
                                                   encoding="utf-8")
    assert [t["id"] for t in er.select(tmp_path / "tasks", suite="first")] == ["add-double"]
    assert [t["id"] for t in er.select(tmp_path / "tasks", suite="capability")] == ["add-double"]
    (tmp_path / "suites" / "bad.txt").write_text("nope\n", encoding="utf-8")
    with pytest.raises(er.RunError, match="unknown task"):
        er.select(tmp_path / "tasks", suite="bad")


def test_the_baseline_suite_names_real_tasks():
    """The suite file's ids all resolve to real tasks - a resolution check, so
    contract gating is off (gap coverage lives in test_eval_contract)."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[3] / "docs" / "evals" / "tasks"
    assert len(er.select(root, suite="baseline-1", include_contract_gaps=True)) == 10


def test_preamble_carries_dispatch_rules():
    assert "no && or ; chains" in er.PREAMBLE
    assert "Never probe with an interpreter" in er.PREAMBLE
    assert er.PREAMBLE.endswith("\n\n---\n\n")


def test_the_eval_devin_config_grants_the_probe_rules_and_a_dispatch_one_does_not(
        task, repo, tmp_path, monkeypatch):
    """_default_launch writes the trial's .devin.json through the queue's own
    write_devin_config with EVAL_EXTRA_ALLOW; the same writer with no extra_allow
    (what a dispatch builds) keeps the refusal posture."""
    from directive_queue_mcp import runner
    spawned = {}

    def fake_launch(command, cwd, log_path, *, extra_env=None):
        spawned["log_path"] = Path(log_path)
        return Proc(0)

    monkeypatch.setattr(runner, "resolve_cli", lambda agent: "devin")
    monkeypatch.setattr(runner, "launch", fake_launch)
    er.run([task], er.Config("devin"), k=1, max_credits=10,
           repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
           seams=seams(er._default_launch), say=lambda x: None)
    allow = json.loads(spawned["log_path"].with_suffix(".devin.json")
                       .read_text(encoding="utf-8"))["permissions"]["allow"]
    for rule in er.EVAL_EXTRA_ALLOW:
        assert rule in allow

    dispatch = tmp_path / "dispatch.devin.json"
    runner.write_devin_config(dispatch, repo)                     # no extra_allow
    dispatch_allow = json.loads(
        dispatch.read_text(encoding="utf-8"))["permissions"]["allow"]
    for rule in er.EVAL_EXTRA_ALLOW:
        assert rule not in dispatch_allow


def test_the_trial_record_and_log_header_carry_the_timeout_cap(task, repo, tmp_path):
    def loud(cfg, text, workdir, log_path):
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("agent output line\n", encoding="utf-8")
        return Proc(0)

    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(loud), timeout_minutes=30, say=lambda x: None)
    assert t.limit_minutes == 30
    rec = json.loads(
        (tmp_path / "out" / er.EVALS_FILE).read_text(encoding="utf-8").splitlines()[0])
    assert rec["limit_minutes"] == 30
    lines = Path(t.log).read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# limit_minutes 30" and lines[1] == "agent output line"


def test_trial_records_refusals(task, repo, tmp_path):
    s = seams(agent(False), credits=0,
              refusals=lambda sid: ["exec git log && git branch: Rejected"])
    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out", seams=s,
                 say=lambda x: None)
    assert t.refused == 1
    assert t.note.startswith("refused: exec git log")


def test_trial_without_refusals(task, repo, tmp_path):
    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(False)), say=lambda x: None)
    assert t.refused == 0 and t.note == ""


def test_the_allowance_comes_from_the_enforced_ceilings_not_the_raw_table(tmp_path):
    from agentflow_loop import config
    from tests_loop.test_config import GOOD, write
    # the default state_dir (<tmp>/state) trips the outside-the-checkout guard
    # when basetemp sits inside the checkout; REPO_ROOT.parent never does
    s = config.load(write(tmp_path, GOOD,                    # no [budget] table at all
                          sd=config.REPO_ROOT.parent / "af-eval-state"))
    assert er._ceilings(s)["max_runs_per_day"] == 50         # spend.cfg's default applies
    assert er.Allowance.from_budget(er._ceilings(s)) == er.Allowance(5, 150.0)
    assert er.Allowance.from_budget({"max_runs_per_day": 50,
                                     "max_minutes_per_day": 1500}) == er.Allowance(5, 150.0)
    assert er._ceilings(None) == {}


# --- aider:<model> configs and the cost fields ---------------------------------

def test_config_parse_accepts_aider_and_round_trips():
    cfg = er.Config.parse("aider:gemini/gemini-3.8-flash")
    assert cfg == er.Config("aider", "gemini/gemini-3.8-flash")
    assert str(cfg) == "aider:gemini/gemini-3.8-flash"
    assert str(er.Config.parse("aider")) == "aider"
    assert er.Config.parse("aider::builder") == er.Config("aider", None, "builder")


def test_an_aider_trial_uses_the_shared_launch_and_never_the_queue(
        task, repo, tmp_path, monkeypatch):
    """The eval aider launch is free_run's message-file write + argv through
    runner.launch's ordinary Popen - and none of free_run.run's lifecycle: no
    set_status, no push, no mailbox. runner.resolve_cli/build_command would
    explode on 'aider' anyway, so a wiring slip fails loudly here."""
    from agentflow_loop import free_run
    from directive_queue_mcp import runner, service

    spawned = {}
    queue_writes = []
    git_calls = []

    def fake_spawn(command, cwd, log_path, *, extra_env=None):
        message = Path(command[command.index("--message-file") + 1])
        spawned.update(argv=list(command), env=dict(extra_env or {}),
                       message=message.read_text(encoding="utf-8"))
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text(
            "Tokens: 9.9k sent, 1.1k received. "
            "Cost: $0.03 message, $0.07 session.\n", encoding="utf-8")
        return Proc(0)

    def die(name):
        def refused(*a, **k):
            raise AssertionError(f"{name} called from the aider eval path")
        return refused

    monkeypatch.setattr(runner, "launch", fake_spawn)
    monkeypatch.setattr(runner, "resolve_cli", die("resolve_cli"))
    monkeypatch.setattr(runner, "build_command", die("build_command"))
    monkeypatch.setattr(service, "set_status",
                        lambda *a, **k: queue_writes.append((a, k)))
    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(
        state_dir=tmp_path / "state", secrets_file=None,
        free={"code_models": ["gemini/gemini-3.8-flash", "groq/qwen/qwen3.8-27b"],
              "aider_bin": "aider"}))

    s = seams(er._default_launch, sessions=lambda wd: [])
    real_git = s.git
    s.git = lambda cwd, *args: git_calls.append(args) or real_git(cwd, *args)

    [t] = er.run([task], er.Config.parse("aider:gemini/gemini-3.8-flash"), k=1,
                 max_credits=None, repos={"DemoRepo": repo},
                 out_dir=tmp_path / "out", seams=s, say=lambda x: None)

    argv = spawned["argv"]
    assert argv[0] == "/fake/aider"
    assert argv[argv.index("--model") + 1] == "gemini/gemini-3.8-flash"
    for flag in free_run.AIDER_FLAGS:
        assert flag in argv
    assert er.PREAMBLE in spawned["message"] and "Add `double(x)`" in spawned["message"]
    assert spawned["env"]["PYTHONIOENCODING"] == "utf-8"
    assert queue_writes == []
    assert not any(call[0] == "push" for call in git_calls)
    assert t.usd_marginal == 0.07                    # aider's own session report
    assert t.quota_pct is None                       # free-tier keys have no window
    assert t.install == "personal-laptop" and t.account_label == "personal"
    assert t.credits == 0.0 and t.acu == 0.0


def test_an_aider_trial_without_a_cost_line_reports_unknown_not_free(
        task, repo, tmp_path, monkeypatch):
    from directive_queue_mcp import runner

    def fake_spawn(command, cwd, log_path, *, extra_env=None):
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("no cost line here\n", encoding="utf-8")
        return Proc(0)

    monkeypatch.setattr(runner, "launch", fake_spawn)
    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(
        state_dir=tmp_path / "state", secrets_file=None,
        free={"code_models": ["groq/qwen/qwen3.8-27b"]}))
    [t] = er.run([task], er.Config.parse("aider:groq/qwen/qwen3.8-27b"), k=1,
                 max_credits=None, repos={"DemoRepo": repo},
                 out_dir=tmp_path / "out",
                 seams=seams(er._default_launch, sessions=lambda wd: []),
                 say=lambda x: None)
    assert t.usd_marginal is None and t.quota_pct is None


TOKEN = "sk-abcdefghijklmnopqrstuvwxyz123456"


def test_an_aider_trial_message_is_scrubbed_before_the_write(
        task, repo, tmp_path, monkeypatch):
    """The eval aider message file leaves through aider's own read of it, never
    client.ask - a token shape in the directive text is masked on the write."""
    from directive_queue_mcp import runner

    spawned = {}

    def fake_spawn(command, cwd, log_path, *, extra_env=None):
        message = Path(command[command.index("--message-file") + 1])
        spawned["message"] = message.read_text(encoding="utf-8")
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("", encoding="utf-8")
        return Proc(0)

    monkeypatch.setattr(runner, "launch", fake_spawn)
    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(
        state_dir=tmp_path / "state", secrets_file=None,
        free={"code_models": ["gemini/gemini-3.8-flash"], "aider_bin": "aider"}))

    er.run([dict(task, directive=f"Add the thing; key {TOKEN}")],
           er.Config.parse("aider:gemini/gemini-3.8-flash"), k=1,
           max_credits=None, repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
           seams=seams(er._default_launch, sessions=lambda wd: []),
           say=lambda x: None)
    assert TOKEN not in spawned["message"] and "[redacted]" in spawned["message"]
    assert er.PREAMBLE in spawned["message"]


def test_a_native_free_trial_prompt_is_scrubbed_and_labelled(
        task, repo, tmp_path, monkeypatch):
    """A `free:` trial scrubs its text at the eval boundary before client.ask
    (which scrubs it again), and the trial's source repo names the usage row."""
    from agentflow_free import call_meta, client

    seen = {}

    def fake_ask(lane_cfg, text, *, kind, settings=None, read_secret=None):
        seen["text"] = text
        seen["kind"] = kind
        seen["repo"] = call_meta.current_repo()
        return True, "the answer", {"provider": "gemini", "model": "g-model"}

    monkeypatch.setattr(client, "ask", fake_ask)
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(
        state_dir=tmp_path / "state", secrets_file=None,
        free={"providers": ["gemini"], "models": {"gemini": "g-model"}}))

    er.run([dict(task, directive=f"Add the thing; key {TOKEN}")],
           er.Config.parse("free:gemini"), k=1, max_credits=None,
           repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
           seams=seams(er._default_launch, sessions=lambda wd: []),
           say=lambda x: None)
    assert seen["kind"] == "eval"
    assert TOKEN not in seen["text"] and "[redacted]" in seen["text"]
    assert seen["repo"] == "DemoRepo"


def test_a_claude_trial_on_a_free_pool_spec_is_scrubbed(
        task, repo, tmp_path, monkeypatch):
    """`claude:openrouter/x` (a [free] code_models slug) leaves through
    `claude -p`, not client.ask - the secrets scrub runs on the prompt before
    build_command sees it. (A bare `:free` suffix cannot be spelled in the
    agent:model:type grammar, so the free-pool spec comes from the config.)"""
    from directive_queue_mcp import runner

    captured = {}

    def fake_build(agent, cli, prompt, mcp_config, devin_config=None, model=None,
                   repo=None, filename=None, permission_mode=None):
        captured["prompt"] = prompt
        captured["model"] = model
        return [cli, "-p", prompt]

    def fake_spawn(command, cwd, log_path, *, extra_env=None):
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("", encoding="utf-8")
        return Proc(0)

    monkeypatch.setattr(runner, "build_command", fake_build)
    monkeypatch.setattr(runner, "launch", fake_spawn)
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"/fake/{agent}")
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(
        state_dir=tmp_path / "state", secrets_file=None,
        free={"providers": ["openrouter"], "code_models": ["openrouter/x"]}))

    er.run([dict(task, directive=f"Add the thing; key {TOKEN}")],
           er.Config.parse("claude:openrouter/x"), k=1, max_credits=None,
           repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
           seams=seams(er._default_launch, sessions=lambda wd: []),
           say=lambda x: None)
    assert captured["model"] == "openrouter/x"
    assert TOKEN not in captured["prompt"] and "[redacted]" in captured["prompt"]


def test_a_claude_trial_on_a_paid_lane_is_not_scrubbed(
        task, repo, tmp_path, monkeypatch):
    """The scrub is a free-lane guard: a claude:haiku trial keeps the raw text
    (its provider is not a free pool)."""
    from directive_queue_mcp import runner

    captured = {}

    def fake_build(agent, cli, prompt, mcp_config, devin_config=None, model=None,
                   repo=None, filename=None, permission_mode=None):
        captured["prompt"] = prompt
        captured["model"] = model
        return [cli, "-p", prompt]

    def fake_spawn(command, cwd, log_path, *, extra_env=None):
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("", encoding="utf-8")
        return Proc(0)

    monkeypatch.setattr(runner, "build_command", fake_build)
    monkeypatch.setattr(runner, "launch", fake_spawn)
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"/fake/{agent}")
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(
        state_dir=tmp_path / "state", secrets_file=None,
        free={"providers": ["openrouter"], "code_models": []}))

    er.run([dict(task, directive=f"Add the thing; key {TOKEN}")],
           er.Config.parse("claude:haiku"), k=1, max_credits=None,
           repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
           seams=seams(er._default_launch, sessions=lambda wd: []),
           say=lambda x: None)
    assert captured["model"] == "claude-haiku-4-5-20251001"
    assert TOKEN in captured["prompt"]


def test_a_devin_trial_prices_the_sessions_tokens_and_quota(task, repo, tmp_path):
    from agentflow_models.catalog import Catalog, Family, Variant
    catalog = Catalog(families=(Family("SWE", "swe", variants=(
        Variant(id="swe-1.5", label="SWE-1.5", input_per_mtok=2.0,
                output_per_mtok=8.0, cached_per_mtok=0.2),
        Variant(id="swe-2-high", label="SWE-2 High", free=True))),))
    session = SimpleNamespace(id="s1", model="swe-1.5", credits=1.5, acu=0.2,
                              last_activity=1, input_tokens=1_000_000,
                              output_tokens=100_000, cached_input_tokens=2_000_000)
    quotas = iter(({"available": True, "daily_pct": 10.0, "weekly_pct": 40.0},
                   {"available": True, "daily_pct": 12.5, "weekly_pct": 40.4}))
    s = seams(agent(True), sessions=lambda wd: [session], install="tower-b")
    s.devin_quota = lambda: next(quotas)
    s.catalog = lambda: catalog
    [t] = er.run([task], er.Config.parse("devin:swe-1.5"), k=1, max_credits=10,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out", seams=s,
                 say=lambda x: None)
    # 1M in @ $2 + 100k out @ $8 + 2M cached @ $0.2 = $3.20 of marginal tokens
    assert t.usd_marginal == 3.2
    assert t.quota_pct == 2.5                        # the daily window's move
    assert t.install == "tower-b" and t.account_label == "team"
    assert t.credits == 1.5 and t.acu == 0.2         # the old fields are untouched
    rec = json.loads(
        (tmp_path / "out" / er.EVALS_FILE).read_text(encoding="utf-8").splitlines()[0])
    assert rec["usd_marginal"] == 3.2 and rec["quota_pct"] == 2.5
    assert rec["install"] == "tower-b" and rec["account_label"] == "team"


def test_a_free_devin_model_reports_zero_marginal_never_null(task, repo, tmp_path):
    from agentflow_models.catalog import Catalog, Family, Variant
    catalog = Catalog(families=(Family("SWE", "swe", variants=(
        Variant(id="swe-2-high", label="SWE-2 High", free=True),)),))
    session = SimpleNamespace(id="s1", model="swe-2-high", credits=0.0, acu=0.0,
                              last_activity=1, input_tokens=5_000_000,
                              output_tokens=300_000, cached_input_tokens=0)
    s = seams(agent(False), sessions=lambda wd: [session])
    s.catalog = lambda: catalog
    [t] = er.run([task], er.Config.parse("devin:swe-2-high"), k=1, max_credits=10,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out", seams=s,
                 say=lambda x: None)
    assert t.usd_marginal == 0.0 and t.quota_pct is None
    assert eval_cost.devin_marginal(session, "swe-2-high", catalog) == 0.0
    assert eval_cost.devin_marginal(session, None, None) is None       # no catalog
    unknown = SimpleNamespace(id="s2", model="not-in-catalog", last_activity=1)
    assert eval_cost.devin_marginal(unknown, None, catalog) is None    # unknown model


def test_a_claude_trial_is_marginal_zero_and_reads_the_plan_windows(
        task, repo, tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("AGENTFLOW_STATE_DIR", str(state))
    start = datetime(2026, 9, 27, 12, 0).astimezone()
    entries = [
        {"ts": (start - timedelta(hours=1)).isoformat(), "session_id": "x",
         "model": "claude-sonnet",
         "five_hour": {"pct": 10.0, "resets_at": 1},
         "seven_day": {"pct": 50.0, "resets_at": 2}},
        {"ts": (start + timedelta(minutes=30)).isoformat(), "session_id": "x",
         "model": "claude-sonnet",
         "five_hour": {"pct": 13.5, "resets_at": 1},
         "seven_day": {"pct": 50.2, "resets_at": 2}},
    ]
    (state / "plan-usage.jsonl").write_text(
        "\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    s = seams(agent(False))
    s.plan_window = eval_cost.plan_window            # the real reader, a faked log
    s.wall = lambda: start
    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out", seams=s,
                 say=lambda x: None)
    assert t.usd_marginal == 0.0                     # subscription: $0 marginal
    assert t.quota_pct == 3.5                        # five_hour moved 10 -> 13.5


def test_cost_helpers_handle_missing_and_reset_windows(tmp_path):
    assert eval_cost.quota_delta(None, {"daily_pct": 5}) is None
    assert eval_cost.quota_delta({"daily_pct": 10}, {"daily_pct": 8}) == 0.0  # reset
    assert eval_cost.quota_delta({"daily_pct": 10, "weekly_pct": 40},
                                 {"daily_pct": 11, "weekly_pct": 44,
                                  "hide_daily_quota": True}) == 4.0   # daily -> weekly
    assert eval_cost.aider_marginal(tmp_path / "nope.log") is None
    log = tmp_path / "a.log"
    log.write_text("Cost: $0.01 message, $0.01 session.\n"
                   "Tokens: 2k sent, 9 received. Cost: $0.01 message, $0.04 session.\n",
                   encoding="utf-8")
    assert eval_cost.aider_marginal(log) == 0.04     # the last, cumulative figure
    assert eval_cost.ACCOUNT_LABELS.get("personal-laptop") == "personal"
    assert eval_cost.ACCOUNT_LABELS.get("tower-b") == "team"
    assert eval_cost.ACCOUNT_LABELS.get("anything-else", "unknown") == "unknown"


# --- cheap-model configs: claude lanes, the free lane, token capture, the weekly cap ------

def test_config_parse_accepts_the_five_new_eval_configs():
    for spec in ("claude:haiku", "claude:sonnet", "free:gemini", "free:groq",
                 "free:openrouter"):
        assert str(er.Config.parse(spec)) == spec
    assert er.Config.parse("free:gemini") == er.Config("free", "gemini")
    # "free" stays an eval-only pseudo-agent - it must never be a real dispatch assignee
    from directive_queue_mcp import runner
    assert "free" not in runner.AGENTS and "free" not in runner.FREE_AGENTS


def test_task_role_loads_from_task_toml_and_defaults_to_feature(tmp_path):
    """`role` rides on task.toml so a role suite can tag its tasks; absent = 'feature'."""
    for name, role_line, want in (("roled", 'role = "review-verdict"\n',
                                   "review-verdict"),
                                  ("plain", "", "feature")):
        d = tmp_path / name
        d.mkdir()
        (d / "task.toml").write_text('id = "t"\nrepo = "r"\n' + role_line,
                                     encoding="utf-8")
        (d / "check.toml").write_text('command = "true"\n', encoding="utf-8")
        (d / "directive.md").write_text("do the thing\n", encoding="utf-8")
        assert et.load(d)["role"] == want


def _write_envelope_log(log_path, usage):
    Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    envelope = {"type": "result", "subtype": "success", "session_id": "s-eval",
                "result": "the answer", "is_error": False, "total_cost_usd": 0.0,
                "usage": usage}
    Path(log_path).write_text(json.dumps(envelope), encoding="utf-8")


def test_a_claude_trial_resolves_the_lane_slug_and_reads_envelope_tokens(
        task, repo, tmp_path, monkeypatch):
    """claude:haiku goes through _default_launch: the lane name resolves to its CLI
    slug, --output-format json is appended AFTER build_command (dispatch is
    untouched), and the envelope's usage block lands on the trial."""
    from directive_queue_mcp import runner
    spawned = {}

    def fake_launch(command, cwd, log_path, *, extra_env=None):
        spawned["argv"] = list(command)
        _write_envelope_log(log_path, {"input_tokens": 1234, "output_tokens": 56,
                                       "cache_read_input_tokens": 78,
                                       "cache_creation_input_tokens": 9})
        return Proc(0)

    monkeypatch.setattr(runner, "resolve_cli", lambda agent: "/fake/claude")
    monkeypatch.setattr(runner, "launch", fake_launch)
    [t] = er.run([task], er.Config.parse("claude:haiku"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(er._default_launch, sessions=lambda wd: []),
                 say=lambda x: None)
    argv = spawned["argv"]
    assert argv[argv.index("--model") + 1] == "claude-haiku-4-5-20251001"
    assert argv[argv.index("--output-format") + 1] == "json"
    # input only, not the billed-input convention - cache fields stay separate
    assert (t.tokens_in, t.tokens_out, t.cached_in) == (1234, 56, 78)
    assert t.usd_marginal == 0.0                     # subscription: still no marginal
    assert t.role == "feature"                       # the task carried no role key
    rec = json.loads(
        (tmp_path / "out" / er.EVALS_FILE).read_text(encoding="utf-8").splitlines()[0])
    assert (rec["tokens_in"], rec["tokens_out"], rec["cached_in"]) == (1234, 56, 78)


def test_a_claude_trial_with_a_plain_text_log_reports_unknown_tokens(
        task, repo, tmp_path, monkeypatch):
    """A claude trial whose log holds no envelope (older flags, a died run) leaves
    every token field None - missing usage is never recorded as 0."""
    from directive_queue_mcp import runner

    def fake_launch(command, cwd, log_path, *, extra_env=None):
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("plain text, no envelope here\n", encoding="utf-8")
        return Proc(0)

    monkeypatch.setattr(runner, "resolve_cli", lambda agent: "/fake/claude")
    monkeypatch.setattr(runner, "launch", fake_launch)
    [t] = er.run([task], er.Config.parse("claude:sonnet"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(er._default_launch, sessions=lambda wd: []),
                 say=lambda x: None)
    assert t.tokens_in is None and t.tokens_out is None and t.cached_in is None
    assert t.usd_marginal == 0.0


def test_claude_usage_reads_the_envelope_usage_block():
    envelope = {"result": "x", "session_id": "s",
                "usage": {"input_tokens": 10, "output_tokens": 4,
                          "cache_read_input_tokens": 3}}
    assert eval_cost.claude_usage(json.dumps(envelope)) == (10, 4, 3)
    no_usage = {"result": "x", "session_id": "s"}
    assert eval_cost.claude_usage(json.dumps(no_usage)) == (None, None, None)
    assert eval_cost.claude_usage("plain text, not json") == (None, None, None)
    assert eval_cost.claude_usage("") == (None, None, None)


def _eval_free_settings(tmp_path):
    """The install Settings a `free:<provider>` launch reads: [free] providers,
    models and limits - the shape the live agentflow.toml carries."""
    return SimpleNamespace(
        secrets_file=None, state_dir=tmp_path / "state",
        free={"providers": ["openrouter", "groq", "gemini"],
              "models": {"openrouter": "nvidia/nemotron-3-ultra-550b-a55b:free",
                         "groq": "openai/gpt-oss-120b",
                         "gemini": "gemini-3.8-flash"},
              "limits": {}})


def test_a_free_eval_trial_asks_only_the_named_provider(
        task, repo, tmp_path, monkeypatch):
    """free:gemini goes to client.ask with providers pinned to [gemini] - the lane's
    ordered fallback must not substitute another provider in an eval - and the
    response's usage lands on the trial via the .free.json sidecar."""
    from agentflow_free import client
    calls = []

    def fake_ask(lane_cfg, prompt, *, kind, settings=None, opener=None, read_secret=None):
        calls.append({"lane_cfg": lane_cfg, "kind": kind})
        return True, "the answer", {"provider": "gemini", "model": "gemini-3.8-flash",
                                    "tokens_in": 900, "tokens_out": 120,
                                    "cached_in": 30}

    monkeypatch.setattr(client, "ask", fake_ask)
    monkeypatch.setattr(er, "_settings", lambda: _eval_free_settings(tmp_path))
    [t] = er.run([task], er.Config.parse("free:gemini"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(er._default_launch, sessions=lambda wd: []),
                 say=lambda x: None)
    assert calls[0]["lane_cfg"]["providers"] == ["gemini"]
    assert calls[0]["lane_cfg"]["models"] == {"gemini": "gemini-3.8-flash"}
    assert calls[0]["kind"] == "eval"
    assert (t.tokens_in, t.tokens_out, t.cached_in) == (900, 120, 30)
    assert t.usd_marginal == 0.0                     # a genuinely free call
    sidecar = Path(t.log).with_suffix(".free.json")
    assert json.loads(sidecar.read_text(encoding="utf-8"))["ok"] is True


def test_every_free_provider_config_reaches_the_free_launch_branch(
        tmp_path, monkeypatch):
    """free:gemini / free:groq / free:openrouter all land in _default_launch's native
    free branch (agent == "free") - none falls through to build_command's
    unknown-agent RunnerError."""
    from agentflow_free import client
    asked = []

    def fake_ask(lane_cfg, prompt, *, kind, settings=None, opener=None, read_secret=None):
        provider = lane_cfg["providers"][0]
        asked.append(provider)
        return True, "an answer", {"provider": provider,
                                   "model": lane_cfg["models"][provider],
                                   "tokens_in": 1, "tokens_out": 1, "cached_in": None}

    monkeypatch.setattr(client, "ask", fake_ask)
    monkeypatch.setattr(er, "_settings", lambda: _eval_free_settings(tmp_path))
    workdir = tmp_path / "wd"
    workdir.mkdir()
    for provider in ("gemini", "groq", "openrouter"):
        proc = er._default_launch(er.Config.parse(f"free:{provider}"), "t", workdir,
                                  tmp_path / f"{provider}.log")
        assert proc.poll() == 0            # the ask already finished: _DoneProcess(0)
    assert asked == ["gemini", "groq", "openrouter"]


def test_a_free_trial_refused_by_the_budget_gate_records_unknowns(
        task, repo, tmp_path, monkeypatch):
    """When client.ask's own [free.limits] gate refuses, meta carries no token
    keys - the trial records None everywhere, not 0 and not a fabricated cost."""
    from agentflow_free import client

    def fake_ask(lane_cfg, prompt, *, kind, settings=None, opener=None, read_secret=None):
        return False, "gemini at its daily limit (250/250 requests)", \
            {"provider": "gemini", "model": "gemini-3.8-flash",
             "last_error": "gemini at its daily limit (250/250 requests)"}

    monkeypatch.setattr(client, "ask", fake_ask)
    monkeypatch.setattr(er, "_settings", lambda: _eval_free_settings(tmp_path))
    [t] = er.run([task], er.Config.parse("free:gemini"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(er._default_launch, sessions=lambda wd: []),
                 say=lambda x: None)
    assert t.tokens_in is None and t.tokens_out is None and t.cached_in is None
    assert t.usd_marginal is None                    # nothing measured: unknown, not free


def test_a_free_config_without_a_configured_provider_is_refused(
        tmp_path, monkeypatch):
    monkeypatch.setattr(er, "_settings", lambda: _eval_free_settings(tmp_path))
    with pytest.raises(er.RunError, match="needs a provider"):
        er._default_launch(er.Config.parse("free"), "do the task", tmp_path,
                           tmp_path / "x.log")
    with pytest.raises(er.RunError, match="no .free.models..bogus configured"):
        er._default_launch(er.Config.parse("free:bogus"), "do the task", tmp_path,
                           tmp_path / "x.log")


def test_used_this_week_counts_recent_trials_for_the_prefix(tmp_path):
    now = datetime.now().astimezone()
    rows = [
        {"task": "a", "config": "claude:haiku",
         "ts": (now - timedelta(days=1)).isoformat()},
        {"task": "a", "config": "claude:sonnet",
         "ts": (now - timedelta(days=6, hours=23)).isoformat()},
        {"task": "a", "config": "claude",
         "ts": (now - timedelta(days=8)).isoformat()},        # outside the window
        {"task": "a", "config": "devin:swe-1.5",
         "ts": now.isoformat()},                              # wrong prefix
        {"task": "a", "config": "claude:haiku", "ts": "junk"}, # unreadable: skipped
    ]
    f = tmp_path / "evals.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n",
                 encoding="utf-8")
    assert er.used_this_week(f, "claude", now=now) == 2
    assert er.used_this_week(f, "devin", now=now) == 1
    assert er.used_this_week(tmp_path / "missing.jsonl", "claude") == 0


def test_a_ledger_with_too_many_malformed_lines_fails_loudly(tmp_path):
    """evals.jsonl tolerates a few bad lines (a kill mid-write, a stray edit)
    but past LEDGER_MALFORMED_MAX the ledger is corrupt, not noisy - every
    reader raises RunError instead of letting allowance math run on a partial
    read."""
    from agentflow_loop import eval_review, eval_stats
    f = tmp_path / "evals.jsonl"
    good = json.dumps({"task": "t", "config": "devin:swe-1.5",
                       "ts": datetime.now().astimezone().isoformat()})
    f.write_text(good + "\n" + "\n".join(["not json"] * er.LEDGER_MALFORMED_MAX)
                 + "\n", encoding="utf-8")
    assert er.used_today(f)[0] == 1                        # at the cap: tolerated
    assert er.recorded(f, "devin:swe-1.5") == {"t": 1}
    assert eval_stats.load(f) == [json.loads(good)]
    f.write_text("\n".join([good] + ["not json"] * (er.LEDGER_MALFORMED_MAX + 1))
                 + "\n", encoding="utf-8")
    for read in (lambda: er.used_today(f),
                 lambda: er.used_this_week(f, "devin"),
                 lambda: er.recorded(f, "devin"),
                 lambda: eval_stats.load(f),
                 lambda: eval_review.load_reviews(f)):
        with pytest.raises(er.RunError, match="malformed"):
            read()


def test_claude_weekly_cap_defaults_small_and_is_configurable():
    assert er.claude_weekly_cap(None) == er.CLAUDE_EVAL_WEEKLY_DEFAULT == 20
    assert er.claude_weekly_cap(SimpleNamespace(budget={})) == 20
    assert er.claude_weekly_cap(
        SimpleNamespace(budget={"claude_eval_weekly_max": 7})) == 7
    assert er.claude_weekly_cap(
        SimpleNamespace(budget={"claude_eval_weekly_max": "junk"})) == 20
    # an explicit 0 is honored, not treated as "unset" - it disables claude evals
    assert er.claude_weekly_cap(
        SimpleNamespace(budget={"claude_eval_weekly_max": 0})) == 0


def test_a_zero_weekly_cap_disables_claude_evals(task, repo, tmp_path, monkeypatch):
    """claude_eval_weekly_max = 0 means disabled: run() stops before the first
    trial (used 0 >= cap 0), the same way max_runs_per_day = 0 disables Devin
    dispatch in a power profile."""
    monkeypatch.setattr(er, "_settings",
                        lambda: SimpleNamespace(budget={"claude_eval_weekly_max": 0}))
    said = []
    out = er.run([task], er.Config.parse("claude:haiku"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(False)), say=said.append)
    assert out == [] and "the cap is 0" in said[-1]


def test_claude_eval_configs_refuse_the_expensive_lanes(tmp_path):
    """opus/fable are the models this lane exists to compare the cheap ones
    against - a config naming either refuses before a command is ever built,
    by lane name or listed slug alike (claude_lane_for maps both)."""
    for spec in ("claude:opus", "claude:fable", "claude:claude-opus-5-5"):
        cfg = er.Config.parse(spec)
        assert er.check_claude_eval_lane(cfg) is not None
        with pytest.raises(er.RunError, match="cheap lanes"):
            er._default_launch(cfg, "t", tmp_path, tmp_path / "x.log")
    # the cheap lanes, a bare claude and an unlisted literal slug all pass
    for spec in ("claude", "claude:haiku", "claude:sonnet",
                 "claude:claude-sonnet-5", "claude:some-unlisted-slug"):
        assert er.check_claude_eval_lane(er.Config.parse(spec)) is None


def test_a_role_task_gets_the_role_preamble_without_test_instructions(
        task, repo, tmp_path):
    """A task.toml role != feature gets ROLE_PREAMBLE: same shape minus the
    'run the repo's tests' instruction - a review-verdict task is graded on its
    answer, and the test instruction only burns the trial's clock."""
    assert "Run the repo's own tests" not in er.ROLE_PREAMBLE
    assert er.ROLE_PREAMBLE.endswith("\n\n---\n\n")
    seen = []
    task["role"] = "review-verdict"
    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(False, seen=seen)), say=lambda x: None)
    assert t.role == "review-verdict"
    assert seen[0]["text"].startswith(er.ROLE_PREAMBLE)
    assert "Run the repo's own tests" not in seen[0]["text"].split("---")[0]
    # a feature task keeps the full preamble with the test instruction
    seen2 = []
    task["role"] = "feature"
    er.run([task], er.Config("claude"), k=1, max_credits=None,
           repos={"DemoRepo": repo}, out_dir=tmp_path / "out2",
           seams=seams(agent(False, seen=seen2)), say=lambda x: None)
    assert seen2[0]["text"].startswith(er.PREAMBLE)
    assert "Run the repo's own tests" in seen2[0]["text"]


def test_the_weekly_cap_stops_a_claude_eval_before_the_next_trial(
        task, repo, tmp_path, monkeypatch):
    """The claude cap mirrors the Devin allowance: say() announces the stop with the
    same message shape, and recorded trials count - a rerun after hitting the cap
    stops immediately instead of burning another trial."""
    monkeypatch.setattr(er, "_settings",
                        lambda: SimpleNamespace(budget={"claude_eval_weekly_max": 2}))
    said = []
    out = er.run([task], er.Config("claude"), k=4, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(False)), say=said.append)
    assert len(out) == 2
    assert said[-1] == ("stopped: 2 claude eval trial(s) this week, the cap is 2 "
                        "([budget] claude_eval_weekly_max)")
    again = er.run([task], er.Config("claude"), k=4, max_credits=None,
                   repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                   seams=seams(agent(False)), say=said.append)
    assert again == [] and "stopped: 2 claude eval trial(s) this week" in said[-1]


# --- the free lane's paid-model gate (Eval_No_Browser_Free_Lane, item 2) -----

def _free_settings(tmp_path, free):
    return SimpleNamespace(state_dir=tmp_path / "state", secrets_file=None,
                           free=free)


def test_check_free_model_admits_listed_and_free_marked_models(tmp_path):
    st = _free_settings(tmp_path, {
        "code_models": ["groq/qwen/qwen3.8-27b"],
        "providers": ["openrouter", "groq"],
        "models": {"openrouter": {"review": "some/model:free"}},
    })
    assert er.check_free_model(st, "groq/qwen/qwen3.8-27b") is None   # code_models
    assert er.check_free_model(st, "openrouter/x/y:free") is None     # :free marker
    assert er.check_free_model(st, "openrouter/some/model:free") is None  # models table


def test_check_free_model_refuses_unlisted_paid_models(tmp_path):
    st = _free_settings(tmp_path, {"code_models": ["groq/qwen/qwen3.8-27b"],
                                   "providers": ["openrouter", "groq"],
                                   "models": {"gemini": "gemini-3.8-flash"}})
    for paid in ("gemini/gemini-pro-latest", "gemini/some-new-flash"):
        msg = er.check_free_model(st, paid)
        assert msg and paid in msg and "not on the free lane" in msg
        assert "code_models" in msg
    # gemini is named in [free.models] but is not a configured provider here -
    # the providers filter drops it from the allowed set anyway.
    assert er.check_free_model(st, "gemini/gemini-3.8-flash") is not None


def test_free_lane_models_cover_models_table_bare_and_prefixed(tmp_path):
    """With no [free] providers the table's slugs are allowed both bare and
    provider-prefixed (the config names them either way)."""
    st = _free_settings(tmp_path, {"models": {"gemini": "gemini-3.8-flash"}})
    assert er.check_free_model(st, "gemini/gemini-3.8-flash") is None
    assert er.check_free_model(st, "gemini-3.8-flash") is None


def test_an_aider_config_without_a_model_still_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setattr(er, "_settings", lambda: _free_settings(tmp_path, {}))
    with pytest.raises(er.RunError, match="needs a model"):
        er._aider_launch(er.Config("aider"), "text", tmp_path, tmp_path / "l.log")


def test_main_refuses_a_paid_aider_model_before_any_trial(tmp_path, monkeypatch,
                                                          capsys):
    """--config aider:gemini/gemini-pro-latest dies at the gate: 'eval run
    refused:' prints and the launcher never runs - zero trials."""
    from directive_queue_mcp import runner
    monkeypatch.setattr(runner, "launch",
                        lambda *a, **k: pytest.fail("launch must never run"))
    monkeypatch.setattr(er, "_settings", lambda: _free_settings(
        tmp_path, {"code_models": ["groq/qwen/qwen3.8-27b"],
                   "providers": ["groq"]}))
    args = SimpleNamespace(tasks=str(tmp_path / "no-tasks"), task=None, suite=None,
                           workspace=str(tmp_path), out=str(tmp_path),
                           config="aider:gemini/gemini-pro-latest", k=1,
                           max_credits=None, timeout=1.0, keep=False)
    assert er.main(args) == 1
    out = capsys.readouterr().out
    assert "eval run refused:" in out and "gemini/gemini-pro-latest" in out


# --- billing/quota errors classify as infra, never a model failure (item 3) --

def _log_writing_launch(text):
    """A fake trial launch that writes `text` to the log and exits clean."""
    def launch(cfg, prompt, workdir, log_path):
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text(text, encoding="utf-8")
        return Proc(0)
    return launch


def test_a_billing_error_marks_the_aider_trial_infra_not_unresolved(
        task, repo, tmp_path):
    """The 2026-09-29 failure verbatim: gemini's 'prepayment credits are
    depleted' on an unresolved aider trial is billing: infra - the trial is
    still graded (f2p/p2p filled) but never counts as a model miss."""
    import dataclasses
    from agentflow_loop import eval_stats
    gemini_error = ("litellm.BadRequestError: Your prepayment credits are "
                    "depleted. Please go to AI Studio at "
                    "https://ai.studio/projects/x to add credits.\n")
    [t] = er.run([task], er.Config.parse("aider:openrouter/x:free"), k=1,
                 max_credits=None, repos={"DemoRepo": repo},
                 out_dir=tmp_path / "out",
                 seams=seams(_log_writing_launch(gemini_error),
                             sessions=lambda wd: []), say=lambda x: None)
    assert not t.resolved and t.f2p == [0, 1]           # graded, then overridden
    assert t.refused >= 1 and t.note.startswith("billing:")
    assert "prepayment credits" in t.note
    assert eval_stats.classify(dataclasses.asdict(t)) == ("infra", "refused")


def test_a_resolved_aider_trial_is_never_relabelled_billing(task, repo, tmp_path):
    """The override only fires when NOT resolved: a solved trial whose log
    happens to mention billing keeps resolved and gains no billing: note."""
    def solve(cfg, prompt, workdir, log_path):
        (workdir / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\n"
                                         "def double(x):\n    return x * 2\n",
                                         encoding="utf-8")
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("note: payment required somewhere\n",
                                  encoding="utf-8")
        return Proc(0)
    [t] = er.run([task], er.Config.parse("aider:openrouter/x:free"), k=1,
                 max_credits=None, repos={"DemoRepo": repo},
                 out_dir=tmp_path / "out",
                 seams=seams(solve, sessions=lambda wd: []), say=lambda x: None)
    assert t.resolved and t.refused == 0 and "billing" not in t.note


def test_a_devin_trial_is_never_scanned_for_billing(task, repo, tmp_path):
    """Only aider logs are scanned - a devin trial with a billing line in its
    log keeps its ordinary classification."""
    import dataclasses
    from agentflow_loop import eval_stats
    [t] = er.run([task], er.Config.parse("devin:swe-1.5"), k=1, max_credits=10,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(_log_writing_launch(
                     "Your prepayment credits are depleted.\n")),
                 say=lambda x: None)
    assert not t.resolved and t.refused == 0 and "billing" not in t.note
    assert eval_stats.classify(dataclasses.asdict(t)) == ("unresolved", "")


def test_an_ordinary_aider_failure_stays_unresolved(task, repo, tmp_path):
    """No billing text in the log -> no infra relabel: a real attempt the
    grader failed is 'unresolved', exactly as before. The log shows an applied
    edit: without diff evidence a ~0-minute exit-0 f2p-0 trial is 'suspect'
    (Eval_Pinned_Audit), which is the correct reading of an empty fake run."""
    import dataclasses
    from agentflow_loop import eval_stats
    [t] = er.run([task], er.Config.parse("aider:openrouter/x:free"), k=1,
                 max_credits=None, repos={"DemoRepo": repo},
                 out_dir=tmp_path / "out",
                 seams=seams(_log_writing_launch(
                                 "Applied edit to calc.py\na totally ordinary failure\n"),
                             sessions=lambda wd: []), say=lambda x: None)
    assert not t.resolved and t.refused == 0
    assert eval_stats.classify(dataclasses.asdict(t)) == ("unresolved", "")


def test_scan_log_for_billing_markers(tmp_path):
    log = tmp_path / "t.log"
    assert er.scan_log_for_billing(log) is None                    # missing file
    log.write_text("a totally ordinary failure\nboom\n", encoding="utf-8")
    assert er.scan_log_for_billing(log) is None
    log.write_text("HTTP 429 quota exceeded for model x\n", encoding="utf-8")
    assert er.scan_log_for_billing(log).startswith("HTTP 429")
    log.write_text('{"error": "insufficient_quota"}\n', encoding="utf-8")
    assert "insufficient_quota" in er.scan_log_for_billing(log)
    log.write_text("billing is required " + "x" * 300 + "\n", encoding="utf-8")
    assert len(er.scan_log_for_billing(log)) <= 200              # cut to 200


def test_an_antigravity_trial_records_agys_token_usage(task, repo, tmp_path, monkeypatch):
    """`antigravity[:model]` launches agy through antigravity_run's own argv and
    fills tokens_in/tokens_out from its JSON `usage` - never a fabricated cost."""
    from agentflow_loop import antigravity_run
    from directive_queue_mcp import config as qconfig, runner

    spawned = {}

    def fake_spawn(command, cwd, log_path, *, extra_env=None):
        spawned.update(argv=list(command), env=dict(extra_env or {}))
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text(json.dumps({"status": "SUCCESS", "usage": {
            "input_tokens": 13079, "output_tokens": 217, "thinking_tokens": 106}}),
            encoding="utf-8")
        return Proc(0)

    monkeypatch.setattr(runner, "launch", fake_spawn)
    monkeypatch.setattr(qconfig, "antigravity_cli_path", lambda *a, **k: None)
    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/{name}")
    [t] = er.run([task], er.Config.parse("antigravity:gemini-3.8-flash-low"), k=1,
                 max_credits=None, repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(er._default_launch, sessions=lambda wd: []),
                 say=lambda x: None)
    argv = spawned["argv"]
    assert argv[:2] == ["/fake/agy", "-p"]
    for flag in antigravity_run.GEMINI_AGY_ARGS:
        assert flag in argv
    assert argv[argv.index("--model") + 1] == "gemini-3.8-flash-low"
    assert t.tokens_in == 13079 and t.tokens_out == 217 + 106
    assert t.usd_marginal is None


def test_an_antigravity_trial_refuses_an_over_long_prompt(tmp_path, monkeypatch):
    """Review B: the eval path refuses the same over-long command line the
    dispatch wrapper Blocks on, before anything launches."""
    from agentflow_loop import antigravity_run
    from directive_queue_mcp import config as qconfig, runner
    monkeypatch.setattr(qconfig, "antigravity_cli_path", lambda *a, **k: None)
    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(er, "_compose", lambda cfg: "")
    monkeypatch.setattr(runner, "launch", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(er.RunError, match="prompt too long"):
        er._antigravity_launch(er.Config("antigravity"), "z" * (antigravity_run.ARGV_LIMIT + 1),
                               tmp_path, tmp_path / "l.log")


def test_an_antigravity_trial_message_is_scrubbed_before_the_write(
        task, repo, tmp_path, monkeypatch):
    """agy is handed the message text and sends it to the model itself -
    client.ask never sees it, so a token in the directive is masked on the
    eval-message write (the same exposure class as the aider message file)."""
    from directive_queue_mcp import config as qconfig, runner

    spawned = {}

    def fake_spawn(command, cwd, log_path, *, extra_env=None):
        spawned["argv"] = list(command)
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text(json.dumps({"status": "SUCCESS", "usage": {}}),
                                  encoding="utf-8")
        return Proc(0)

    monkeypatch.setattr(runner, "launch", fake_spawn)
    monkeypatch.setattr(qconfig, "antigravity_cli_path", lambda *a, **k: None)
    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(
        state_dir=tmp_path / "state", secrets_file=None, free={}))

    er.run([dict(task, directive=f"Add the thing; key {TOKEN}")],
           er.Config.parse("antigravity:gemini-3.8-flash-low"), k=1,
           max_credits=None, repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
           seams=seams(er._default_launch, sessions=lambda wd: []),
           say=lambda x: None)
    sent = spawned["argv"][spawned["argv"].index("-p") + 1]
    assert TOKEN not in sent and "[redacted]" in sent
    assert er.PREAMBLE in sent


def test_the_compose_preamble_rides_the_same_scrub(task, repo, tmp_path, monkeypatch):
    """_default_launch scrubs `_compose(cfg) + text`, not just the task text -
    a token the type/persona preamble carried is masked too (the asymmetry
    _aider_launch never had)."""
    from directive_queue_mcp import runner

    captured = {}

    def fake_build(agent, cli, prompt, mcp_config, devin_config=None, model=None,
                   repo=None, filename=None, permission_mode=None):
        captured["prompt"] = prompt
        return [cli, "-p", prompt]

    def fake_spawn(command, cwd, log_path, *, extra_env=None):
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text("", encoding="utf-8")
        return Proc(0)

    monkeypatch.setattr(runner, "build_command", fake_build)
    monkeypatch.setattr(runner, "launch", fake_spawn)
    monkeypatch.setattr(runner, "resolve_cli", lambda agent: f"/fake/{agent}")
    monkeypatch.setattr(er, "_compose", lambda cfg: f"type preamble {TOKEN} ")
    monkeypatch.setattr(er, "_settings", lambda: SimpleNamespace(
        state_dir=tmp_path / "state", secrets_file=None,
        free={"providers": ["openrouter"], "code_models": ["openrouter/x"]}))

    er.run([task], er.Config.parse("claude:openrouter/x"), k=1, max_credits=None,
           repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
           seams=seams(er._default_launch, sessions=lambda wd: []),
           say=lambda x: None)
    assert captured["prompt"].startswith("type preamble [redacted]")
    assert TOKEN not in captured["prompt"]


def test_a_locked_workdir_is_still_removed_or_logged(task, repo, tmp_path, monkeypatch, capsys):
    """Windows can hold a file in a just-finished trial's temp root; the removal is
    retried and a final failure names the leaked dir on stderr - never the silent
    ignore_errors=True leak that piled up 218 empty agentflow-eval-run-* dirs."""
    calls = []

    def locked(path, **kw):
        calls.append(Path(path))
        raise OSError(32, "being used by another process")

    monkeypatch.setattr(shutil, "rmtree", locked)
    [t] = er.run([task], er.Config("claude"), k=1, max_credits=None,
                 repos={"DemoRepo": repo}, out_dir=tmp_path / "out",
                 seams=seams(agent(True)), say=lambda s: None)
    assert t.resolved                              # the trial itself was unaffected
    assert len(calls) == 3                         # retried, then gave up loudly
    err = capsys.readouterr().err
    assert "eval: could not remove" in err and str(calls[0]) in err
