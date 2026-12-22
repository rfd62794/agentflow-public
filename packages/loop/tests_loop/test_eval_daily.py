"""Eval_Daily_Schedule: the due() gate ([evals.daily] enabled, start_hour,
once a day), the provider rotation, the max_provider_fraction retune, the
append-only daily.jsonl summary line (transient skips stay due, budget
skips consume the day) and the weekly Eval_Matrix.md refresh. Fakes only -
no provider call, no real trial, no machine probe (the clock is an
argument, usage comes from free_usage fixture rows or injected maps, RAM
and the matrix refresh are injected callables)."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import eval_daily, eval_sweep, power
from agentflow_free import usage as free_usage

NOW = datetime(2026, 10, 10, 3, 0, 0).astimezone()    # 03:00 - past start_hour 2

FREE_FIXTURE = {
    "providers": ["openrouter", "gemini", "groq"],
    "models": {"openrouter": "nemotron-ultra:free",
               "gemini": "gemini-3.8-flash",
               "groq": "openai/gpt-oss-120b"},
    "code_models": [],
    "limits": {"openrouter_requests_per_day": 1_000,
               "gemini_requests_per_day": 1_000},
}


def _settings(tmp_path, *, free=None, daily="enabled", mode=None):
    cfg = {"enabled": True} if daily == "enabled" else dict(daily or {})
    st = SimpleNamespace(state_dir=tmp_path / "state",
                         free=FREE_FIXTURE if free is None else free,
                         budget={}, evals={"daily": cfg} if cfg else {})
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
    """A fake launcher seam: one evals.jsonl-shaped row per call, resolved
    for everything but known-fail-inverted (the sane control pair)."""
    def launch(cell, task, n):
        tid = task["id"] if isinstance(task, dict) else str(task)
        calls.append((cell.provider, tid, n))
        resolved = (tid != "known-fail-inverted" if resolved_of is None
                    else resolved_of(tid))
        return [{"task": tid, "trial": n, "config": cell.config,
                 "resolved": bool(resolved), "exit": 0, "minutes": 5.0}]
    return launch


def _seed(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")


def _matrix(calls):
    return lambda settings: calls.append(1) or True


# ---- due() ------------------------------------------------------------------------

def test_due_is_disabled_by_default(tmp_path):
    st = _settings(tmp_path, daily={})
    assert not eval_daily.due(NOW, None, st)
    st = _settings(tmp_path, daily={"enabled": False})
    assert not eval_daily.due(NOW, None, st)


def test_due_needs_start_hour_then_runs_once_a_day(tmp_path):
    st = _settings(tmp_path)
    assert eval_daily.due(NOW, None, st)
    assert not eval_daily.due(NOW.replace(hour=1), None, st)   # before 02:00
    assert eval_daily.due(NOW, NOW - timedelta(days=1), st)    # last ran yesterday
    assert not eval_daily.due(NOW, NOW - timedelta(hours=1), st)  # same day


def test_due_reads_the_configured_start_hour(tmp_path):
    st = _settings(tmp_path, daily={"enabled": True, "start_hour": 5})
    assert not eval_daily.due(NOW.replace(hour=4), None, st)
    assert eval_daily.due(NOW.replace(hour=5), None, st)


def test_due_accepts_a_naive_last_run(tmp_path):
    st = _settings(tmp_path)
    naive = NOW.replace(tzinfo=None) - timedelta(days=1)
    assert eval_daily.due(NOW, naive, st)


# ---- the config plumbing ([evals.daily] is a real permissive section) -----------

def test_evals_daily_table_loads_through_config(tmp_path):
    from agentflow_loop import config
    text = """
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
[evals.daily]
enabled = true
start_hour = 3
max_provider_fraction = 0.1
"""
    ws, sd = tmp_path / "ws", tmp_path / "state"
    ws.mkdir(exist_ok=True)
    path = tmp_path / "agentflow.toml"
    path.write_text(text.format(ws=ws.as_posix(), sd=sd.as_posix()),
                    encoding="utf-8")
    s = config.load(path)
    assert s.evals["daily"] == {"enabled": True, "start_hour": 3,
                                "max_provider_fraction": 0.1}
    assert eval_daily.due(NOW, None, s)
    assert s.config_warnings == ()


# ---- the rotation -----------------------------------------------------------------

def test_daily_plan_rotates_to_the_next_provider(tmp_path):
    st = _settings(tmp_path)
    provider, cells = eval_daily.daily_plan(
        eval_daily.providers_for(st), _suite(_task("a")), st, {},
        last="openrouter")
    assert provider == "gemini"
    assert any(c.status == "planned" for c in cells)


def test_daily_plan_wraps_the_rotation(tmp_path):
    st = _settings(tmp_path)
    provider, _ = eval_daily.daily_plan(
        ["openrouter", "gemini", "groq"], _suite(_task("a")), st, {},
        last="groq")
    assert provider == "openrouter"


def test_daily_plan_starts_at_the_head_without_a_last(tmp_path):
    st = _settings(tmp_path)
    provider, _ = eval_daily.daily_plan(
        ["gemini", "groq"], _suite(_task("a")), st, {})
    assert provider == "gemini"


def test_daily_plan_skips_a_spent_provider_for_the_next_in_rotation(tmp_path):
    st = _settings(tmp_path)
    # openrouter's whole day is spent by real work: 990 of the 990-cap
    provider, cells = eval_daily.daily_plan(
        ["openrouter", "gemini", "groq"], _suite(_task("a")), st,
        {"openrouter": {"requests": 990}})
    assert provider == "gemini"
    assert any(c.status == "planned" for c in cells)


def test_daily_plan_returns_an_all_skipped_plan_when_nothing_can_spend(tmp_path):
    st = _settings(tmp_path)
    usage = {"openrouter": {"requests": 990}, "gemini": {"requests": 1_000},
             "groq": {"tokens_in": 500_000}}
    provider, cells = eval_daily.daily_plan(
        ["openrouter", "gemini", "groq"], _suite(_task("a")), st, usage)
    assert provider == "openrouter"
    assert cells and all(c.status == "skipped" for c in cells)


def test_daily_plan_with_no_providers(tmp_path):
    st = _settings(tmp_path)
    assert eval_daily.daily_plan([], _suite(_task("a")), st, {}) == (None, [])


def test_max_provider_fraction_retunes_the_sweep_share(tmp_path):
    st = _settings(tmp_path)
    # gemini cap 1000: the spec's 20% share is 200 - control pair (50) and a
    # role cell (15) fit. A 1% fraction leaves 10: not even the role cell
    # fits, so every cell is skipped.
    provider, cells = eval_daily.daily_plan(["gemini"], _suite(_task("a")), st,
                                          {}, share=0.01)
    assert provider == "gemini"
    assert cells and all(c.status == "skipped" for c in cells)


def test_fraction_defaults_to_the_sweep_share_and_clamps(tmp_path):
    assert eval_daily._fraction({}) == eval_sweep.SWEEP_SHARE
    assert eval_daily._fraction({"max_provider_fraction": 0.05}) == 0.05
    assert eval_daily._fraction({"max_provider_fraction": 0}) \
        == eval_sweep.SWEEP_SHARE
    assert eval_daily._fraction({"max_provider_fraction": "junk"}) \
        == eval_sweep.SWEEP_SHARE


# ---- run_daily: one provider, one summary line -------------------------------------

def test_run_daily_runs_one_provider_and_appends_one_line(tmp_path):
    st = _settings(tmp_path)
    calls, matrix_calls = [], []
    rec = eval_daily.run_daily(st, _suite(_task("a"), _task("b")),
                               _launcher(calls), now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix(matrix_calls))
    assert rec["ran"] and rec["provider"] == "openrouter"
    assert {p for p, _, _ in calls} == {"openrouter"}        # one provider only
    assert rec["trials"] == len(calls) and rec["trials"] > 0
    lines = eval_daily.load_daily(eval_daily.daily_path(st))
    assert len(lines) == 1
    assert lines[0]["provider"] == "openrouter" and lines[0]["ran"]
    assert not lines[0]["transient"] and lines[0]["matrix"] is True
    assert matrix_calls == [1]                                # first run seeds the weekly


def test_run_daily_rotates_off_yesterdays_provider(tmp_path):
    st = _settings(tmp_path)
    _seed(eval_daily.daily_path(st),
          {"ts": (NOW - timedelta(days=1)).isoformat(),
           "provider": "openrouter", "ran": True})
    calls = []
    rec = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix([]))
    assert rec["provider"] == "gemini"
    assert {p for p, _, _ in calls} == {"gemini"}


def test_run_daily_not_due_when_today_already_consumed(tmp_path):
    st = _settings(tmp_path)
    _seed(eval_daily.daily_path(st),
          {"ts": NOW.replace(hour=2).isoformat(), "provider": "gemini",
           "ran": True})
    calls = []
    out = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix([]))
    assert out == {"ran": False, "due": False}
    assert not calls
    assert len(eval_daily.load_daily(eval_daily.daily_path(st))) == 1


def test_run_daily_disabled_writes_nothing(tmp_path):
    st = _settings(tmp_path, daily={})
    calls = []
    out = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix([]))
    assert out == {"ran": False, "due": False}
    assert not calls and not eval_daily.daily_path(st).exists()


def test_run_daily_ram_skip_is_recorded_but_stays_due(tmp_path):
    st = _settings(tmp_path)
    calls = []
    rec = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                               free_ram=lambda: 1.0, matrix=_matrix([]))
    assert rec["ran"] is False and rec["transient"] and "RAM" in rec["note"]
    assert not calls
    # an hour later the RAM guard lifted: still due, the sweep fires
    rec2 = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                                free_ram=lambda: 8.0, matrix=_matrix([]))
    assert rec2["ran"] and calls
    lines = eval_daily.load_daily(eval_daily.daily_path(st))
    assert [r["ran"] for r in lines] == [False, True]


def test_run_daily_gaming_skip_is_transient(tmp_path):
    st = _settings(tmp_path, mode="gaming")
    calls = []
    rec = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix([]))
    assert rec["ran"] is False and rec["transient"]
    assert "gaming" in rec["note"] and not calls


def test_run_daily_budget_skip_consumes_the_day(tmp_path):
    free = {**FREE_FIXTURE, "providers": ["gemini"],
            "limits": {"gemini_requests_per_day": 5}}
    st = _settings(tmp_path, free=free)
    for _ in range(5):                       # real work spent gemini's whole day
        free_usage.record(st.state_dir,
                          {"ts": NOW.isoformat(), "provider": "gemini",
                           "model": "m", "kind": "ask", "tokens_in": 0,
                           "tokens_out": 0, "ok": True})
    calls = []
    rec = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix([]))
    assert rec["ran"] is False and not rec["transient"]
    assert "budget" in rec["note"] and not calls
    # the share does not refill today: a second firing never re-plans
    out = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix([]))
    assert out == {"ran": False, "due": False}
    assert len(eval_daily.load_daily(eval_daily.daily_path(st))) == 1


def test_run_daily_no_providers_records_a_skip(tmp_path):
    free = {**FREE_FIXTURE, "providers": []}
    st = _settings(tmp_path, free=free)
    calls = []
    rec = eval_daily.run_daily(st, _suite(_task("a")), _launcher(calls), now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix([]))
    assert rec["ran"] is False and not calls
    assert "providers" in rec["note"]


def test_run_daily_stops_the_provider_on_a_429(tmp_path):
    st = _settings(tmp_path)
    calls = []

    def launch(cell, task, n):
        tid = task["id"] if isinstance(task, dict) else str(task)
        calls.append((cell.provider, tid, n))
        return [{"task": tid, "config": cell.config, "resolved": False,
                 "exit": 0, "minutes": 2.0, "note": "openrouter: HTTP 429"}]

    rec = eval_daily.run_daily(st, _suite(_task("a")), launch, now=NOW,
                               free_ram=lambda: 8.0, matrix=_matrix([]))
    assert rec["provider"] == "openrouter"
    assert rec["infra_lost"] == 1
    assert calls == [("openrouter", "control-always-pass", 1)]   # never retried


# ---- the weekly Eval_Matrix.md refresh ---------------------------------------------

def test_run_daily_refreshes_the_matrix_only_once_a_week(tmp_path):
    st = _settings(tmp_path)
    matrix_calls = []
    day = NOW
    for _ in range(8):
        eval_daily.run_daily(st, _suite(_task("a")), _launcher([]), now=day,
                             free_ram=lambda: 8.0, matrix=_matrix(matrix_calls))
        day += timedelta(days=1)
    # the first firing seeds the file; days 2-7 are inside the week; day 8
    # is a full week later and refreshes again
    assert len(matrix_calls) == 2


def test_matrix_due_needs_a_matrix_record_over_the_interval(tmp_path):
    rec = {"ts": NOW.isoformat(), "matrix": True}
    assert not eval_daily.matrix_due(NOW + timedelta(days=6), [rec])
    assert eval_daily.matrix_due(NOW + timedelta(days=7), [rec])
    assert eval_daily.matrix_due(NOW, [])
    assert eval_daily.matrix_due(NOW, [{"ts": NOW.isoformat()}])  # never refreshed


def test_a_matrix_refresh_failure_still_appends_the_day(tmp_path):
    st = _settings(tmp_path)

    def boom(settings):
        raise OSError("read-only mount")

    rec = eval_daily.run_daily(st, _suite(_task("a")), _launcher([]), now=NOW,
                               free_ram=lambda: 8.0, matrix=boom)
    assert rec["ran"] and rec["matrix"] is False
    assert "matrix refresh failed" in rec["note"]
    assert len(eval_daily.load_daily(eval_daily.daily_path(st))) == 1
