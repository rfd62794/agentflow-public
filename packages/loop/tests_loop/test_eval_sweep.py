"""Eval_Provider_Sweep_Runner: the budget/RAM/gaming guards, the 20%
sweep-share planning math, controls-first ordering, the grader_sanity abort
and the first-429/402 provider stop. Fakes only - no provider call, no real
trial, no machine probe (the free-RAM reading is an injected callable)."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import eval_run, eval_sweep, power
from agentflow_free import limits as free_limits, usage as free_usage

NOW = datetime(2026, 10, 8, 12, 0, 0).astimezone()

FREE_FIXTURE = {
    "providers": ["openrouter", "gemini", "groq"],
    "models": {"openrouter": "nemotron-ultra:free",
               "gemini": "gemini-3.8-flash",
               "groq": "openai/gpt-oss-120b"},
    "code_models": [],
    # The spec's provider caps, configured explicitly: absent [free.limits]
    # fails closed on much lower built-in defaults now, and these tests'
    # sweep-share math is written against the spec numbers.
    "limits": {"openrouter_requests_per_day": 990,
               "gemini_requests_per_day": 250,
               "groq_tokens_per_day": 500_000},
}

# The spec's 250/day gemini cap leaves a 50-request sweep share, which the
# control pair alone consumes exactly - tests that need a role cell actually
# planned raise the cap through [free.limits].
FREE_FIXTURE_LIMITED = {**FREE_FIXTURE,
                        "limits": {**FREE_FIXTURE["limits"],
                                   "gemini_requests_per_day": 1_000}}


def _settings(tmp_path, *, free=None, mode=None):
    st = SimpleNamespace(state_dir=tmp_path / "state",
                         free=FREE_FIXTURE if free is None else free,
                         budget={})
    st.state_dir.mkdir(parents=True, exist_ok=True)
    if mode:
        power.set_mode(st, mode, set_by="test", now=NOW)
    return st


def _task(tid, role="small-fix", k=3):
    return {"id": tid, "role": role, "k": k, "repo": "", "base_commit": "x",
            "directive": "", "check": {}, "contract": "pinned"}


def _control_pair():
    return [_task("control-always-pass", role="control", k=5),
            _task("known-fail-inverted", role="control", k=5)]


def _suite(*role_tasks):
    return _control_pair() + list(role_tasks)


def _launcher(calls, resolved_of=None):
    """A fake launcher seam: one evals.jsonl-shaped row per call, resolved by
    resolved_of (default: control-always-pass and everything else resolves,
    known-fail-inverted never does)."""
    def launch(cell, task, n):
        tid = task["id"] if isinstance(task, dict) else str(task)
        calls.append((cell.provider, tid, n))
        resolved = (tid != "known-fail-inverted" if resolved_of is None
                    else resolved_of(tid))
        return [{"task": tid, "trial": n, "config": cell.config,
                 "resolved": bool(resolved), "exit": 0, "minutes": 5.0}]
    return launch


# ---- budget_ok ------------------------------------------------------------------------

def test_budget_ok_within_the_sweep_share(tmp_path):
    st = _settings(tmp_path)
    usage = {"openrouter": {"requests": 100}}
    assert eval_sweep.budget_ok("openrouter", usage, st)


def test_budget_ok_refuses_when_real_work_ate_the_day(tmp_path):
    st = _settings(tmp_path)
    assert not eval_sweep.budget_ok(
        "openrouter", {"openrouter": {"requests": 990}}, st)
    # remaining 4 requests: 20% of what is left is under one request
    assert not eval_sweep.budget_ok(
        "openrouter", {"openrouter": {"requests": 986}}, st)
    # remaining 5: the 20% share buys exactly one
    assert eval_sweep.budget_ok(
        "openrouter", {"openrouter": {"requests": 985}}, st)


def test_budget_ok_counts_groq_in_tokens(tmp_path):
    st = _settings(tmp_path)
    usage = {"groq": {"requests": 0, "tokens_in": 400_000, "tokens_out": 99_996}}
    assert not eval_sweep.budget_ok("groq", usage, st)      # 4 tokens left
    usage = {"groq": {"requests": 0, "tokens_in": 100_000, "tokens_out": 0}}
    assert eval_sweep.budget_ok("groq", usage, st)          # 400k left


def test_budget_ok_prefers_the_configured_cap(tmp_path):
    free = {**FREE_FIXTURE, "limits": {"gemini_requests_per_day": 100}}
    st = _settings(tmp_path, free=free)
    assert not eval_sweep.budget_ok("gemini", {"gemini": {"requests": 99}}, st)
    assert eval_sweep.budget_ok("gemini", {"gemini": {"requests": 94}}, st)


def test_budget_ok_refuses_a_live_exhaustion_marker(tmp_path):
    st = _settings(tmp_path)
    free_limits.mark_exhausted(
        st.state_dir, "gemini",
        datetime.now().astimezone() + timedelta(hours=2), "429 daily")
    assert not eval_sweep.budget_ok("gemini", {}, st)


def test_budget_ok_fails_open_on_an_uncapped_provider(tmp_path):
    st = _settings(tmp_path)
    assert eval_sweep.budget_ok("vercel", {}, st)
    assert eval_sweep.budget_ok("moonshot", {}, st)


# ---- ram_ok ----------------------------------------------------------------------------

def test_ram_ok_needs_more_than_the_floor():
    assert eval_sweep.ram_ok(2.1)
    assert not eval_sweep.ram_ok(2.0)
    assert not eval_sweep.ram_ok(0.5)


# ---- plan_sweep -------------------------------------------------------------------------

def test_plan_puts_the_control_pair_first_and_sizes_the_cells(tmp_path):
    st = _settings(tmp_path)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a"), _task("b")), st, {})
    assert [c.role for c in cells] == ["control", "small-fix"]
    control, role = cells
    assert control.k == eval_sweep.CONTROL_K and control.trials == 10
    assert [t["id"] for t in control.tasks] == [
        "control-always-pass", "known-fail-inverted"]
    assert role.k == 3 and role.trials == 6 and role.expected == 30
    assert control.config == "aider:gemini/gemini-3.8-flash"


def test_plan_skips_a_provider_with_no_sweep_budget(tmp_path):
    st = _settings(tmp_path)
    usage = {"gemini": {"requests": 250}}          # the spec's daily cap, spent
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st, usage)
    assert cells and all(c.status == "skipped" for c in cells)
    assert all("sweep budget" in c.note for c in cells)


def test_plan_skips_only_the_cells_over_the_share(tmp_path):
    st = _settings(tmp_path)
    # openrouter cap 990, used 900 -> 90 left -> an 18-request sweep share:
    # the control pair needs 50 (skipped), a single role cell needs 15 (fits)
    usage = {"openrouter": {"requests": 900}}
    control, role = eval_sweep.plan_sweep(["openrouter"], _suite(_task("a")), st, usage)
    assert control.status == "skipped" and "20% sweep share" in control.note
    assert role.status == "planned"


def test_plan_marks_everything_skipped_in_gaming_mode(tmp_path):
    st = _settings(tmp_path, mode="gaming")
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st, {})
    assert cells and all(c.status == "skipped" for c in cells)
    assert all("gaming" in c.note for c in cells)


def test_plan_skips_a_provider_with_no_configured_model(tmp_path):
    st = _settings(tmp_path, free={"providers": [], "models": {}, "code_models": []})
    cells = eval_sweep.plan_sweep(["gemini"], [_task("a")], st, {})
    assert cells and all(c.status == "skipped" for c in cells)
    assert all("no free model" in c.note for c in cells)


def test_provider_names_flattens_commas_and_dedupes():
    assert eval_sweep.provider_names(
        ["Gemini", "groq,openrouter", "gemini"]) == ["gemini", "groq", "openrouter"]


# ---- run_sweep ---------------------------------------------------------------------------

def test_run_sweep_runs_the_controls_first_then_the_role_cells(tmp_path):
    st = _settings(tmp_path, free=FREE_FIXTURE_LIMITED)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a"), _task("b")), st, {})
    calls = []
    out = eval_sweep.run_sweep(cells, _launcher(calls), NOW, settings=st)
    assert calls[0] == ("gemini", "control-always-pass", 1)
    assert calls[4] == ("gemini", "control-always-pass", 5)
    assert calls[5] == ("gemini", "known-fail-inverted", 1)
    assert calls[10] == ("gemini", "a", 1)         # role cells only after controls
    assert all(c.status == "done" for c in out)


def test_run_sweep_stops_the_provider_on_429_and_moves_on(tmp_path):
    st = _settings(tmp_path, free=FREE_FIXTURE_LIMITED)
    cells = eval_sweep.plan_sweep(["gemini", "openrouter"],
                                  _suite(_task("a")), st, {})
    calls = []

    def launch(cell, task, n):
        tid = task["id"] if isinstance(task, dict) else str(task)
        calls.append((cell.provider, tid, n))
        if cell.provider == "gemini" and tid == "control-always-pass":
            return [{"task": tid, "config": cell.config, "resolved": False,
                     "exit": 0, "minutes": 2.0, "note": "gemini: HTTP 429"}]
        return [{"task": tid, "config": cell.config,
                 "resolved": tid != "known-fail-inverted",
                 "exit": 0, "minutes": 5.0}]

    out = eval_sweep.run_sweep(cells, launch, NOW, settings=st)
    gem = [c for c in out if c.provider == "gemini"]
    assert gem[0].status == "stopped" and "rate-limit-429" in gem[0].note
    assert gem[0].results[0]["sweep_class"] == "infra-lost"
    assert all(c.status == "stopped" for c in gem)
    assert [c for c in calls if c[0] == "gemini"] == [
        ("gemini", "control-always-pass", 1)]          # never retried
    assert all(c.status == "done" for c in out if c.provider == "openrouter")


def test_run_sweep_stops_on_a_402_the_same_way(tmp_path):
    st = _settings(tmp_path, free=FREE_FIXTURE_LIMITED)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st, {})
    calls = []

    def launch(cell, task, n):
        tid = task["id"] if isinstance(task, dict) else str(task)
        calls.append(tid)
        if tid == "a":
            return [{"task": tid, "config": cell.config, "resolved": False,
                     "exit": 0, "minutes": 2.0,
                     "note": "billing: 402 prepayment credits are depleted"}]
        return [{"task": tid, "config": cell.config,
                 "resolved": tid != "known-fail-inverted",
                 "exit": 0, "minutes": 5.0}]

    out = eval_sweep.run_sweep(cells, launch, NOW, settings=st)
    assert out[-1].status == "stopped" and "402" in out[-1].note


def test_run_sweep_aborts_the_role_cells_when_grader_sanity_is_red(tmp_path):
    st = _settings(tmp_path, free=FREE_FIXTURE_LIMITED)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st, {})
    calls = []
    # known-fail-inverted RESOLVES: the grader passes impossible work.
    out = eval_sweep.run_sweep(
        cells, _launcher(calls, resolved_of=lambda tid: True), NOW, settings=st)
    control, role = out
    assert control.status == "done"
    assert role.status == "aborted" and "grader_sanity" in role.note
    assert [c for c in calls if c[1] == "a"] == []


def test_run_sweep_aborts_when_the_control_never_passes(tmp_path):
    st = _settings(tmp_path, free=FREE_FIXTURE_LIMITED)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st, {})
    out = eval_sweep.run_sweep(
        cells, _launcher([], resolved_of=lambda tid: False), NOW, settings=st)
    assert out[0].status == "done"
    assert out[1].status == "aborted" and "grader_sanity" in out[1].note


def test_run_sweep_aborts_when_no_control_pair_planned(tmp_path):
    st = _settings(tmp_path)
    cells = eval_sweep.plan_sweep(["gemini"], [_task("a")], st, {})
    calls = []
    out = eval_sweep.run_sweep(cells, _launcher(calls), NOW, settings=st)
    assert out[0].status == "aborted" and "grader_sanity" in out[0].note
    assert not calls


def test_run_sweep_skips_while_gaming_mode_is_on(tmp_path):
    st = _settings(tmp_path, free=FREE_FIXTURE_LIMITED)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st, {})
    assert all(c.status == "planned" for c in cells)
    st_gaming = _settings(tmp_path, free=FREE_FIXTURE_LIMITED, mode="gaming")
    calls = []
    out = eval_sweep.run_sweep(cells, _launcher(calls), NOW, settings=st_gaming)
    assert not calls
    assert all(c.status == "skipped" and "gaming" in c.note for c in out)


def test_run_sweep_skips_under_the_ram_floor(tmp_path):
    st = _settings(tmp_path, free=FREE_FIXTURE_LIMITED)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st, {})
    calls = []
    out = eval_sweep.run_sweep(cells, _launcher(calls), NOW, settings=st,
                               free_ram=lambda: 1.2)
    assert not calls
    assert all(c.status == "skipped" and "RAM" in c.note for c in out)


def test_run_sweep_rechecks_the_live_usage_before_each_provider(tmp_path):
    st = _settings(tmp_path)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st, {})
    # real work spent the whole gemini day between the plan and the run
    for _ in range(250):
        free_usage.record(st.state_dir,
                          {"ts": NOW.isoformat(), "provider": "gemini",
                           "model": "gemini-3.8-flash", "kind": "ask",
                           "tokens_in": 0, "tokens_out": 0, "ok": True})
    calls = []
    out = eval_sweep.run_sweep(cells, _launcher(calls), NOW, settings=st)
    assert not calls
    assert all(c.status == "skipped" and "sweep share" in c.note for c in out)


def test_a_launch_refusal_stops_that_provider_only(tmp_path):
    st = _settings(tmp_path, free=FREE_FIXTURE_LIMITED)
    cells = eval_sweep.plan_sweep(["gemini", "openrouter"],
                                  _suite(_task("a")), st, {})
    calls = []

    def launch(cell, task, n):
        tid = task["id"] if isinstance(task, dict) else str(task)
        calls.append(cell.provider)
        if cell.provider == "gemini":
            raise eval_run.RunError("model is not on the free lane")
        return [{"task": tid, "config": cell.config,
                 "resolved": tid != "known-fail-inverted",
                 "exit": 0, "minutes": 5.0}]

    out = eval_sweep.run_sweep(cells, launch, NOW, settings=st)
    gem = [c for c in out if c.provider == "gemini"]
    assert gem[0].status == "stopped" and "launch refused" in gem[0].note
    assert all(c.status == "stopped" for c in gem)
    assert calls.count("gemini") == 1        # the refusal is final, no retry
    assert "openrouter" in set(calls)        # the next provider still ran
    assert all(c.status == "done" for c in out if c.provider == "openrouter")


# ---- the dry-run table ---------------------------------------------------------------------

def test_print_plan_carries_trials_expected_and_budget_per_cell(tmp_path, capsys):
    st = _settings(tmp_path)
    cells = eval_sweep.plan_sweep(["gemini"], _suite(_task("a")), st,
                                  {"gemini": {"requests": 10}})
    eval_sweep.print_plan(cells, say=print)
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "10 trials" in out and "~50 requests" in out     # the control cell
    assert "sweep share" in out                             # the provider's budget math
    assert "skipped" in out or "planned" in out
