"""verify's smart worker count keeps headroom for the person at the keyboard:
[verify] reserve_cores, the live CPU-load cap, and the `{workers}` placeholder a
recipe command can use so the recipe path gets the same arithmetic as the flat suite."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import verify, verify_recipe, verify_workers

_REAL_SAMPLE = verify_workers._sample_busy_pct        # conftest swaps the module attr per test


def _settings(**verify_kw):
    return SimpleNamespace(verify=verify_kw)


def _decide(settings=None, *, cpus=28, ram=64.0, busy=0.0, mode="normal", now=None):
    return verify.worker_decision(settings or _settings(), cpu_count=cpus,
                                  free_ram_gb=ram, mode=mode, cpu_busy_pct=busy,
                                  now=now)


# --- reserve_cores ---------------------------------------------------------------


def test_the_default_reserve_is_a_quarter_of_the_cores_and_caps_auto():
    d = _decide()                                   # 28 cores, plenty of RAM, idle box
    assert d["reserve"] == 7 and d["workers"] == 21 and d["core_cap"] == 21


def test_the_default_reserve_is_at_least_two_cores():
    assert _decide(cpus=4)["reserve"] == 2 and _decide(cpus=4)["workers"] == 2
    assert _decide(cpus=8)["reserve"] == 2 and _decide(cpus=8)["workers"] == 6


def test_an_explicit_reserve_cores_wins_over_the_default():
    d = _decide(_settings(reserve_cores=4))
    assert d["reserve"] == 4 and d["workers"] == 24
    assert _decide(_settings(reserve_cores=0))["workers"] == 28


def test_the_reserve_never_takes_the_last_core():
    assert _decide(_settings(reserve_cores=99), cpus=8)["reserve"] == 7
    assert _decide(_settings(reserve_cores=99), cpus=8)["workers"] == 1
    d = _decide(cpus=1)                             # one core: nothing to reserve
    assert d["reserve"] == 0 and d["workers"] == 1


def test_a_bad_reserve_value_falls_back_to_the_default():
    assert _decide(_settings(reserve_cores="lots"))["reserve"] == 7


def test_an_explicit_workers_is_capped_by_the_reserve_too():
    assert _decide(_settings(workers=28))["workers"] == 21
    assert _decide(_settings(workers=4))["workers"] == 4          # below the cap: stands


# --- the live-load cap -----------------------------------------------------------


def test_a_busy_machine_lowers_the_count():
    # floor(28 * (1 - 0.63)) = 10 cores idle, minus the 7 reserved = 3
    d = _decide(busy=63.0)
    assert d["workers"] == 3 and d["busy_pct"] == 63
    assert _decide(_settings(workers=28), busy=63.0)["workers"] == 3


def test_a_saturated_machine_still_gets_one_worker():
    assert _decide(busy=100.0)["workers"] == 1
    assert _decide(busy=250.0)["workers"] == 1                    # clamped to 100


def test_an_idle_machine_is_only_held_by_the_reserve():
    assert _decide(busy=0.0)["workers"] == 21


def test_unknown_load_adds_no_cap():
    for unknown in (lambda: None, lambda: 1 / 0, lambda: "n/a"):
        d = _decide(busy=unknown)
        assert d["workers"] == 21 and d["busy_pct"] is None


def test_the_sampler_fails_soft(monkeypatch):
    from agentflow_loop import resources

    def boom(*a, **k):
        raise OSError("no counters")
    monkeypatch.setattr(resources, "cpu_load_pct", boom)
    assert _REAL_SAMPLE() is None
    monkeypatch.setattr(resources, "cpu_load_pct", lambda: 41.5)
    assert _REAL_SAMPLE() == 41.5


def test_the_load_is_sampled_when_not_injected(monkeypatch):
    monkeypatch.setattr(verify_workers, "_sample_busy_pct", lambda: 63.0)
    d = verify.worker_decision(_settings(), cpu_count=28, free_ram_gb=64.0, mode="normal")
    assert d["workers"] == 3 and d["busy_pct"] == 63


def test_the_ram_caps_still_bind_below_the_core_caps():
    # 5 GB free, 2 GB reserve, 1 GB flat per worker -> 3 by RAM; cores allow 21
    assert _decide(_settings(), ram=5.0)["workers"] == 3


@pytest.mark.parametrize("mode", ["gaming", "low"])
def test_gaming_and_low_power_stay_serial(mode):
    d = _decide(mode=mode)
    assert d["workers"] == 1 and d["source"] == f"power:{mode}"


@pytest.mark.parametrize("mode", ["paused"])
def test_paused_power_stays_serial(mode):
    d = _decide(mode=mode)
    assert d["workers"] == 1 and d["source"] == f"power:{mode}"


def test_adaptive_low_power_stays_serial_when_the_mode_is_read_from_state(tmp_path):
    from agentflow_loop import power
    st = SimpleNamespace(state_dir=tmp_path, verify={},
                         power={"adaptive_enter_s": 0, "adaptive_exit_s": 0})
    power.set_mode(st, "adaptive")
    power.adaptive_step(st, {}, 3.0, 20.0)
    assert power.effective_mode(st) == "low"
    d = verify.worker_decision(st, cpu_count=28, free_ram_gb=64.0, cpu_busy_pct=0.0)
    assert d["workers"] == 1 and d["source"] == "power:low"


def test_no_settings_is_one_worker():
    assert verify.worker_decision(None)["workers"] == 1


def test_the_why_line_names_reserve_and_busy():
    why = verify._workers_why(_decide(busy=63.0))
    assert why.startswith("3 (cpu=28, ") and why.endswith("reserve=7, busy=63%)")


# --- the 9-5 local busy-hours cap -----------------------------------------------


def test_the_office_hours_cap_halves_the_normal_decision():
    ten = datetime(2026, 1, 5, 10, 0)
    d = _decide(now=ten)                            # 21 by cores/RAM otherwise
    assert d["workers"] == 10 and d["office_cap"] == 10
    assert d["office_hours"] is True
    assert verify.worker_count(_settings(), cpu_count=28, free_ram_gb=64.0,
                               mode="normal", cpu_busy_pct=0.0, now=ten) == 10


def test_the_office_cap_is_an_upper_bound_never_a_raise():
    ten = datetime(2026, 1, 5, 10, 0)
    assert _decide(_settings(workers=4), now=ten)["workers"] == 2
    assert _decide(_settings(workers=1), now=ten)["workers"] == 1
    # The cap's floor-2 construction must not resurrect a machine whose RAM or
    # live load already said serial.
    assert _decide(ram=2.5, now=ten)["workers"] == 1
    assert _decide(busy=100.0, now=ten)["workers"] == 1


def test_outside_the_window_the_normal_decision_stands():
    evening = datetime(2026, 1, 5, 18, 0)
    d = _decide(now=evening)
    assert d["workers"] == 21 and d["office_cap"] is None
    assert d["office_hours"] is False


def test_office_hours_off_disables_the_cap():
    ten = datetime(2026, 1, 5, 10, 0)
    d = _decide(_settings(office_hours="off"), now=ten)
    assert d["workers"] == 21 and d["office_cap"] is None


def test_the_office_window_and_fraction_are_configurable():
    nine_pm = datetime(2026, 1, 5, 21, 30)
    d = _decide(_settings(office_hours="21:00-23:00", office_worker_fraction=0.25,
                          office_worker_floor=3), now=nine_pm)
    assert d["workers"] == 5 and d["office_cap"] == 5


def test_the_default_window_is_9_inclusive_to_5_exclusive_and_can_cross_midnight():
    day = datetime(2026, 1, 5, 9, 0)
    assert _decide(now=day)["office_hours"] is True
    five = datetime(2026, 1, 5, 17, 0)
    assert _decide(now=five)["office_hours"] is False
    overnight = _settings(office_hours="22:00-06:00")
    assert _decide(overnight, now=datetime(2026, 1, 5, 23, 0))["office_hours"] is True
    assert _decide(overnight, now=datetime(2026, 1, 5, 12, 0))["office_hours"] is False


def test_a_malformed_office_window_uses_the_default_window():
    ten = datetime(2026, 1, 5, 10, 0)
    assert _decide(_settings(office_hours="whenever"), now=ten)["workers"] == 10


def test_malformed_office_cap_numbers_fall_back_to_the_defaults():
    ten = datetime(2026, 1, 5, 10, 0)
    settings = _settings(office_worker_fraction=float("nan"),
                         office_worker_floor="many")
    assert _decide(settings, now=ten)["workers"] == 10


def test_the_why_line_names_the_office_cap_when_it_applies():
    why = verify._workers_why(_decide(now=datetime(2026, 1, 5, 10, 0)))
    assert "office_cap=10" in why


# --- the `{workers}` recipe placeholder -------------------------------------------


def _run(recipe, monkeypatch, *, settings="ok", busy=0.0):
    """Run `recipe` through _run_recipe with the worker arithmetic pinned to a
    28-core, 64 GB box at `busy`% load; returns (ran commands, report)."""
    monkeypatch.setattr(
        verify, "_load_settings",
        (lambda: _settings()) if settings == "ok" else (lambda: None))
    monkeypatch.setattr(
        verify, "worker_decision",
        lambda s: verify_workers.worker_decision(
            s, cpu_count=28, free_ram_gb=64.0, mode="normal", cpu_busy_pct=busy))
    ran, rep = [], verify.Report(branch="b")
    code = verify_recipe._run_recipe(
        SimpleNamespace(run=lambda cmd, cwd, t: ran.append(cmd) or (0, "")),
        recipe, "tree", 60, rep)
    assert code == 0
    return ran, rep


def test_the_placeholder_is_filled_from_the_smart_decision(monkeypatch):
    recipe = verify_recipe.Recipe(setup=["uv sync"], build=[],
                                  test=["uv run pytest -q -n {workers}", "echo {workers}"])
    ran, rep = _run(recipe, monkeypatch)
    assert ran == ["uv sync", "uv run pytest -q -n 21", "echo 21"]
    assert rep.suite_workers == 21
    assert rep.workers_why.startswith("21 (cpu=28, ")
    assert "reserve=7, busy=0%" in rep.workers_why
    assert rep.steps[1]["command"] == "uv run pytest -q -n 21"   # the command as run


def test_a_busy_box_gets_fewer_recipe_workers(monkeypatch):
    recipe = verify_recipe.Recipe(setup=[], build=[], test=["pytest -n {workers}"])
    ran, rep = _run(recipe, monkeypatch, busy=63.0)
    assert ran == ["pytest -n 3"] and rep.suite_workers == 3
    assert "busy=63%" in rep.workers_why


def test_a_recipe_without_the_placeholder_runs_exactly_as_written(monkeypatch):
    def nope(s):
        raise AssertionError("worker_decision must not run without a placeholder")
    monkeypatch.setattr(verify, "worker_decision", nope)
    recipe = verify_recipe.Recipe(setup=[], build=[], test=["uv run pytest -q -n 28"])
    ran, rep = [], verify.Report(branch="b")
    code = verify_recipe._run_recipe(
        SimpleNamespace(run=lambda cmd, cwd, t: ran.append(cmd) or (0, "")),
        recipe, "tree", 60, rep)
    assert code == 0 and ran == ["uv run pytest -q -n 28"]
    assert rep.suite_workers == 1 and rep.workers_why == ""


def test_unloadable_settings_resolve_the_placeholder_to_one(monkeypatch):
    recipe = verify_recipe.Recipe(setup=[], build=[], test=["pytest -n {workers}"])
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    monkeypatch.setattr(verify, "worker_decision", verify_workers.worker_decision)
    ran, rep = [], verify.Report(branch="b")
    verify_recipe._run_recipe(
        SimpleNamespace(run=lambda cmd, cwd, t: ran.append(cmd) or (0, "")),
        recipe, "tree", 60, rep)
    assert ran == ["pytest -n 1"] and rep.suite_workers == 1
    assert rep.workers_why == "1 (no settings)"


def test_a_decision_that_raises_resolves_the_placeholder_to_one(monkeypatch):
    def boom(s):
        raise RuntimeError("config exploded")
    monkeypatch.setattr(verify, "worker_decision", boom)
    recipe = verify_recipe.Recipe(setup=[], build=[], test=["pytest -n {workers}"])
    ran, rep = [], verify.Report(branch="b")
    verify_recipe._run_recipe(
        SimpleNamespace(run=lambda cmd, cwd, t: ran.append(cmd) or (0, "")),
        recipe, "tree", 60, rep)
    assert ran == ["pytest -n 1"] and rep.workers_why == "1 (settings unavailable)"
