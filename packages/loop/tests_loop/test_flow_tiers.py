"""The flow level's two scheduling tiers (Pulse_Tiered_Scheduler).

Tier 1 is essential work that always runs - inbox intake, the queue/autosave
publish path and the locked queue lane. Tier 2 is best-effort work, each step
bounded on its own: an overrun is recorded on the level result as
skipped_tier2, never a level hard-stop and never something that prevents a
tier-1 step. These tests force the overruns through the spawn_step seam; the
_Waiter fake is the same shape test_levels uses for the level-level spawn.
"""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import config, handoff, levels, tick, tick_watchdog

NOW = datetime(2026, 11, 16, 12, 0)


@pytest.fixture(autouse=True)
def _no_live_steps():
    """_LIVE_STEPS is module-global for the same reason _LIVE_WORKERS is: an
    abandoned step worker outlives its pass, so tests must not inherit one
    another's 'alive' fakes."""
    levels._LIVE_STEPS.clear()
    yield
    levels._LIVE_STEPS.clear()


def s(tmp_path, pulse=None, **kw):
    sd = tmp_path / "state"
    base = dict(workspace=tmp_path / "ws", state_dir=sd,
                log_file=sd / "agentflow.log", lock_file=sd / "tick.lock",
                state_file=sd / "state.json", inbox=sd / "inbox",
                processing=sd / "processing", done=sd / "done",
                reviews=sd / "reviews", alive_file=sd / "resident.alive",
                protected=frozenset(), pulse=pulse or config.Pulse(),
                board_file=None)
    base.update(kw)
    return SimpleNamespace(**base)


class Notes:
    def notify(self, text, *, urgent=False):
        return "sent"


def seams(**kw):
    base = dict(
        task_state=lambda name: "Running",
        notifier=lambda settings: Notes(),
        enough_ram=lambda settings: (True, ""),
        snapshot=lambda settings, now: None,
        watch=lambda settings, notifier: {"watched": True},
        deps=lambda settings: SimpleNamespace(
            directives=lambda: [], last_runs=lambda: {},
            pid_alive=lambda pid: False),
        pid_alive=lambda pid: False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def accounts_ok(st_, when=NOW):
    st_.state_dir.mkdir(parents=True, exist_ok=True)
    (st_.state_dir / "accounts-ok").write_text(when.isoformat(), encoding="utf-8")


class _Waiter:
    """run_level's spawn seam: runs the step body synchronously (so its
    note_step calls land), then answers wait() with `done` - 'the step never
    returned' with no thread, no sleep and no real hang."""

    def __init__(self, target, done):
        target()
        self._done = done

    def wait(self, timeout_s):
        return self._done(timeout_s) if callable(self._done) else self._done


def spawn_always(done):
    return lambda target: _Waiter(target, done)


def spawn_first_ok_then_hung():
    """The first tier-2 worker finishes; every later one 'hangs' - so the watch
    step completes while the cosmetic steps behind it all overrun."""
    calls = []

    def spawn(target):
        calls.append(target)
        return _Waiter(target, len(calls) == 1)

    return spawn


def test_tier1_steps_still_run_after_a_tier2_overrun(tmp_path, monkeypatch):
    """Every tier-2 step behind a healthy watch is abandoned at its bound:
    the overruns are named in skipped_tier2 and the tier-1 tail still reached
    queue maintenance - optional work can never starve the essentials."""
    st_ = s(tmp_path)
    accounts_ok(st_)
    seen = {}
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: seen.update(maint=True) or
                        {"blocked": [], "dispatched": ["R/X.md"], "errors": []})
    sm = seams(spawn_step=spawn_first_ok_then_hung(),
               watch=lambda s_, n: {"behind": {"origin": 0}})
    out = levels.flow(st_, {}, NOW, sm)
    assert seen["maint"] and out["dispatched"] == ["R/X.md"]
    skipped = {r["step"]: r["reason"] for r in out["skipped_tier2"]}
    assert "watch" not in skipped                    # the healthy step ran
    assert set(skipped) == {"mailbox hello", "mail peek", "power remote",
                            "alert triage", "specialists", "free lane",
                            "dirt watch"}
    assert all(r.startswith("over ") for r in skipped.values())


def test_a_hung_watch_closes_the_lane_but_not_the_level(tmp_path, monkeypatch):
    """watch is the freshness evidence for the dispatch gate: its overrun is
    an honest skipped_tier2 row plus a closed queue lane - never a
    hard-stopped level and never a dispatch on a missing behind count."""
    st_ = s(tmp_path)
    accounts_ok(st_)
    maint = {"ran": False}
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: maint.update(ran=True))
    sm = seams(spawn_step=spawn_always(False),
               watch=lambda s_, n: {"behind": {}})
    out = levels.flow(st_, {}, NOW, sm)
    assert out["inbox"] == {"pending": 0}             # tier-1 intake ran
    assert "autosave" in out                          # tier-1 publish path ran
    skipped = {r["step"]: r["reason"] for r in out["skipped_tier2"]}
    assert "watch" in skipped and skipped["watch"].startswith("over ")
    assert "did not complete" in out["skipped"]       # the lane fails closed
    assert not maint["ran"]                           # honestly, not starved
    assert "error" not in out                          # not a level failure


def test_a_spent_level_budget_skips_tier2_but_never_tier1(tmp_path):
    """When the level budget is already gone every tier-2 step is skipped
    with the reason recorded, while the tier-1 steps still ran."""
    st_ = s(tmp_path)
    accounts_ok(st_)
    ticks = iter(range(100))
    budget = levels._Budget(0.5, clock=lambda: next(ticks, 100))
    out = levels.flow(st_, {}, NOW, seams(), budget=budget)
    assert out["inbox"] == {"pending": 0}
    assert "autosave" in out
    skipped = {r["step"]: r["reason"] for r in out["skipped_tier2"]}
    assert len(skipped) == 8
    assert all(r == "level budget spent" for r in skipped.values())


def test_a_step_whose_previous_worker_is_alive_is_skipped(tmp_path):
    """The anti-pileup rule at step granularity: a step whose abandoned worker
    never finished is skipped, not stacked - the same rule levels get."""
    st_ = s(tmp_path)

    class _Alive:
        def wait(self, timeout_s):
            return False

    levels._LIVE_STEPS["watch"] = _Alive()
    out = levels.flow(st_, {}, NOW, seams())
    skipped = {r["step"]: r["reason"] for r in out["skipped_tier2"]}
    assert skipped["watch"] == "previous worker still running"
    assert "watch" not in out


def test_a_clean_tier2_pass_records_no_skips(tmp_path):
    """Every step inside its bound: no skipped_tier2 key at all - an absent
    field is the honest 'nothing was skipped', not an empty list."""
    st_ = s(tmp_path)
    out = levels.flow(st_, {}, NOW, seams())
    assert "skipped_tier2" not in out
    assert out["watch"] == {"watched": True}


def test_a_tier2_crash_is_a_step_error_not_a_level_error(tmp_path):
    """A raising tier-2 step lands {step: {"error": ...}} on the result and
    the level keeps going: best-effort work never kills the flow."""
    st_ = s(tmp_path)

    def boom(settings, notifier):
        raise RuntimeError("watch exploded")

    out = levels.flow(st_, {}, NOW, seams(watch=boom))
    assert out["watch"] == {"error": "watch exploded"}
    assert "skipped_tier2" not in out                # a crash is not an overrun
    assert "did not complete" in out["skipped"]       # the lane closes on it


def test_tier2_skips_are_serialized_on_the_level_result(tmp_path):
    """run() writes each level result into levels.json-readable state: the
    skipped_tier2 rows must survive a JSON round-trip unchanged."""
    st_ = s(tmp_path)
    sm = seams(spawn_step=spawn_always(False))
    out = levels.flow(st_, {}, NOW, sm)
    rows = json.loads(json.dumps(out["skipped_tier2"]))
    assert rows and all(set(r) == {"step", "reason"} for r in rows)


def test_a_hung_tier1_step_is_still_a_level_hard_stop(tmp_path, monkeypatch):
    """Only tier-1 work may hard-stop the level: a pass that dies inside a
    tier-1 step lands {"error": "hard-stopped", "step": <name>} with the
    journal naming that step - the naming contract unchanged (no regression)."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 300}))
    clock = {"t": 0.0}

    def hung(settings, state, now, sm, budget):
        tick_watchdog.note_step("queue maintenance")
        clock["t"] = 400.0
        return {}

    monkeypatch.setitem(levels._LEVELS, "flow", hung)
    out = levels.run(st_, NOW, seams=seams(
        monotonic=lambda: clock["t"],
        spawn_level=lambda target: _Waiter(target, lambda t: t is None)))
    assert out["flow"] == {"error": "hard-stopped", "step": "queue maintenance"}
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state["hard_stops"]["flow"]["step"] == "queue maintenance"


def test_a_tier2_overrun_never_counts_as_a_level_hard_stop(tmp_path):
    """The starvation fix's core guarantee: a tier-2 step overrun leaves a
    returned level result, so levels.json's hard_stops streak is untouched."""
    st_ = s(tmp_path, pulse=config.Pulse(levels=("flow",),
                                         level_hard_stop_s={"flow": 300}))
    levels.run(st_, NOW, seams=seams(spawn_step=spawn_always(False)))
    state = json.loads((st_.state_dir / "levels.json").read_text(encoding="utf-8"))
    assert state.get("hard_stops") in (None, {})


def test_intake_and_publish_path_run_before_the_watch(tmp_path, monkeypatch):
    """Order: tier-1 steps run first even ahead of the watch step - the
    queue-push and autosave starvation was them sitting behind the scans."""
    st_ = s(tmp_path)
    calls = []

    def intake(settings, now, sm_, notify):
        calls.append("intake")
        return {"pending": 0}

    monkeypatch.setattr(levels, "_inbox_intake", intake)
    sm = seams(watch=lambda s_, n: calls.append("watch") or {"watched": True})
    levels.flow(st_, {}, NOW, sm)
    assert calls.index("intake") < calls.index("watch")


def test_the_registry_marks_essential_steps_and_defaults_the_rest():
    """STEP_META: the mandatory path declares itself essential; every
    unregistered name reads tier 2 / unbounded, so nothing inherits a tier-1
    placement by accident."""
    from agentflow_loop import pulse_steps

    assert pulse_steps.TIER_ESSENTIAL == 1 and pulse_steps.TIER_BEST_EFFORT == 2
    for name in ("wake_gate", "admit_wakes", "dispatch_lane", "drain_inbox",
                 "queue_maintenance", "dispatch_context", "report_maintenance",
                 "detect_triggers", "budget_gates", "preflight", "review_pr",
                 "account_gate"):
        assert pulse_steps.step_meta(name)["tier"] == pulse_steps.TIER_ESSENTIAL, name
    assert pulse_steps.step_meta("a step nobody registered") == \
        {"tier": pulse_steps.TIER_BEST_EFFORT, "budget_s": 0.0}


def test_autosave_runs_even_when_the_watch_gate_closes_the_lane(tmp_path, monkeypatch):
    """Autosave is on the tier-1 publish path: a dead watch skips the queue
    lane but a dispatch's commits still get pushed off the machine."""
    st_ = s(tmp_path)
    seen = {}
    monkeypatch.setattr(handoff, "autosave",
                        lambda *a, **k: seen.update(ran=True) or {"saved": 1})
    sm = seams(watch=lambda s_, n: {"error": "dead"})
    out = levels.flow(st_, {}, NOW, sm)
    assert seen["ran"] and out["autosave"] == {"saved": 1}
    assert "did not complete" in out["skipped"]
