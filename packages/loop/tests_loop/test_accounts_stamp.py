"""The accounts-ok stamp refreshes in every power mode, inside its own budget, from
before it lapses - and a stale one is a doctor row and one alert line.

2026-12-04: at power `normal` no full tick refreshed it, and at `max` the flow
level's 90 s budget was spent by `watch` before the dispatch gate, so
`_overrun(..., "account check")` skipped the one-second check; the stamp aged past
65 minutes and dispatch closed. Every seam is faked: no CLI, no sleep.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import accounts, accounts_stamp, config, doctor, levels, power, tick

NOW = datetime(2026, 12, 4, 5, 20, 0)


def s(tmp_path, pulse=None):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(workspace=tmp_path / "ws", state_dir=sd,
                           log_file=sd / "agentflow.log", lock_file=sd / "tick.lock",
                           protected=frozenset(), pulse=pulse or config.Pulse(),
                           board_file=None)


def stamp(st_, age_min):
    (st_.state_dir / "accounts-ok").write_text(
        (NOW - timedelta(minutes=age_min)).isoformat(), encoding="utf-8")


def seams():
    deps = SimpleNamespace(directives=lambda: [], last_runs=lambda: {},
                           pid_alive=lambda pid: False, diagnose_run=lambda *a: None,
                           set_status=lambda *a, **k: {}, redispatch=lambda *a: {})
    return SimpleNamespace(
        task_state=lambda name: "Running", start_task=lambda name: True,
        port_open=lambda port: True, spawn_tick=lambda: None, deps=lambda settings: deps,
        notifier=lambda settings: SimpleNamespace(notify=lambda *a, **k: "sent"),
        enough_ram=lambda settings: (True, ""), snapshot=lambda settings, now: None,
        watch=lambda settings, notifier: {"watched": True},
        devin=lambda exe, *a: (0, "You are already on the latest version."),
        ps=lambda command: (0, ""), last_runs=lambda: {}, pid_alive=lambda pid: False,
        canonical_remote=lambda repo: "origin")


def good(monkeypatch, calls=None):
    monkeypatch.setattr(accounts, "check_all", lambda st_: (calls.append(1) if calls is not None
                                                            else None) or [
        accounts.AccountCheck(True, "claude", "ok"), accounts.AccountCheck(True, "devin", "ok")])


def bad(monkeypatch):
    monkeypatch.setattr(accounts, "check_all", lambda st_: [
        accounts.AccountCheck(True, "claude", "ok"), accounts.AccountCheck(False, "devin", "expired")])


@pytest.fixture(autouse=True)
def no_abandoned_check():
    """refresh() remembers a worker abandoned at its budget; no test inherits one,
    and none leaves one behind (a restore-on-teardown would put a leaked one back)."""
    accounts_stamp.reset()
    yield
    accounts_stamp.reset()


@pytest.fixture
def dispatching(monkeypatch):
    seen = {}
    monkeypatch.setattr(tick, "budget_gates", lambda s_, now, fn: (True, True))
    monkeypatch.setattr(tick, "queue_maintenance",
                        lambda *a, **k: seen.update(maint=True) or
                        {"blocked": [], "dispatched": [], "errors": []})
    return seen


def log_text(st_):
    return st_.log_file.read_text(encoding="utf-8") if st_.log_file.exists() else ""


# ---- refresh() ----------------------------------------------------------------------------

def test_a_clean_check_writes_the_stamp(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    good(monkeypatch)
    assert accounts_stamp.refresh(st_, NOW) == (True, [])
    assert accounts_stamp.read(st_) == NOW.replace(microsecond=0)


def test_a_failed_check_names_what_failed_and_writes_nothing(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    bad(monkeypatch)
    assert accounts_stamp.refresh(st_, NOW) == (False, ["devin"])
    assert accounts_stamp.read(st_) is None


def test_a_check_that_raises_is_a_failure_not_a_crash(tmp_path, monkeypatch):
    st_ = s(tmp_path)

    def boom(settings):
        raise RuntimeError("cli exploded")
    monkeypatch.setattr(accounts, "check_all", boom)
    ok, failed = accounts_stamp.refresh(st_, NOW)
    assert not ok and failed == ["accounts"]


def test_a_hung_check_is_abandoned_at_its_own_budget(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    good(monkeypatch)
    waited = []

    class Hung:
        def wait(self, timeout):
            waited.append(timeout)
            return False                         # never finishes
    ok, failed = accounts_stamp.refresh(st_, NOW, spawn=lambda target: Hung())
    assert not ok and failed == ["timeout after 20s"]
    # its own budget, then the install's kill grace before its CLIs are killed
    assert waited == [accounts_stamp.CHECK_BUDGET_S, st_.pulse.step_kill_grace_s]
    assert accounts_stamp.read(st_) is None


class _Stuck:
    """A worker that stays running until released."""
    def __init__(self):
        self.done = False
        self.waits = []

    def wait(self, timeout):
        self.waits.append(timeout)
        return self.done


def test_a_still_running_abandoned_check_starts_no_second_one(tmp_path, monkeypatch):
    """A hung CLI costs its 20 s once per hang, not once per pass, and leaves at most
    one abandoned thread behind."""
    st_ = s(tmp_path)
    calls = []
    good(monkeypatch, calls)
    stuck = _Stuck()
    spawned = []

    def spawn(target):
        spawned.append(target)
        return stuck
    assert accounts_stamp.refresh(st_, NOW, spawn=spawn) == (False, ["timeout after 20s"])
    ok, failed = accounts_stamp.refresh(st_, NOW, spawn=spawn)
    assert not ok and failed == ["previous check still running"]
    assert len(spawned) == 1 and stuck.waits[-1] == 0     # polled, never waited on
    assert accounts_stamp.read(st_) is None


def test_a_finished_abandoned_check_lets_the_next_pass_check_again(tmp_path, monkeypatch):
    st_ = s(tmp_path)
    good(monkeypatch)
    stuck = _Stuck()
    accounts_stamp.refresh(st_, NOW, spawn=lambda target: stuck)
    stuck.done = True                                     # the hung CLI finally returned
    assert accounts_stamp.refresh(st_, NOW) == (True, [])
    assert accounts_stamp._abandoned is None
    assert accounts_stamp.read(st_) == NOW.replace(microsecond=0)


# ---- the flow gate ------------------------------------------------------------------------

def test_a_stale_stamp_refreshes_at_normal_power(tmp_path, monkeypatch, dispatching):
    st_ = s(tmp_path)
    stamp(st_, 70)
    assert power.current(st_, NOW) == "normal"
    calls = []
    good(monkeypatch, calls)
    out = levels.flow(st_, {}, NOW, seams())
    assert calls and dispatching.get("maint") and "skipped" not in out
    assert accounts_stamp.read(st_) == NOW.replace(microsecond=0)


def test_the_refresh_does_not_depend_on_the_levels_wall_clock_budget(tmp_path, monkeypatch,
                                                                     dispatching):
    """`watch` alone spends the flow budget: the check must still run."""
    st_ = s(tmp_path, pulse=config.Pulse(level_budget_s={"flow": 1e-9}))
    power.set_mode(st_, "full", now=NOW)
    stamp(st_, 70)
    calls = []
    good(monkeypatch, calls)
    out = levels.flow(st_, {}, NOW, seams())
    assert calls and "skipped" not in out and "overrun" not in out.get("flow", out)


def test_a_stamp_near_expiry_is_refreshed_before_it_lapses(tmp_path, monkeypatch, dispatching):
    st_ = s(tmp_path)
    stamp(st_, 55)                                   # valid (limit 65) but inside the 15-min window
    calls = []
    good(monkeypatch, calls)
    levels.flow(st_, {}, NOW, seams())
    assert calls and accounts_stamp.read(st_) == NOW.replace(microsecond=0)


def test_a_fresh_stamp_costs_no_check(tmp_path, monkeypatch, dispatching):
    st_ = s(tmp_path)
    stamp(st_, 10)
    calls = []
    good(monkeypatch, calls)
    levels.flow(st_, {}, NOW, seams())
    assert calls == [] and dispatching.get("maint")


def test_a_failed_near_expiry_refresh_does_not_close_dispatch(tmp_path, monkeypatch, dispatching):
    st_ = s(tmp_path)
    stamp(st_, 55)
    bad(monkeypatch)
    out = levels.flow(st_, {}, NOW, seams())
    assert dispatching.get("maint") and "skipped" not in out
    assert "expires soon and the account check failed: devin" in log_text(st_)


def test_a_stale_stamp_with_a_failing_check_skips_and_alerts_once(tmp_path, monkeypatch,
                                                                  dispatching):
    st_ = s(tmp_path)
    stamp(st_, 70)
    bad(monkeypatch)
    state = {}
    first = levels.flow(st_, state, NOW, seams())
    again = levels.flow(st_, state, NOW + timedelta(minutes=5), seams())
    assert first["skipped"] == again["skipped"] == \
        "accounts-ok is stale (account check failed: devin)"
    assert state["dispatch_skipped"]["streak"] == 2
    assert log_text(st_).count("ALERT accounts-ok stamp is 70 min old") == 1
    assert not dispatching.get("maint")


def test_a_recovered_stamp_rearms_the_alert(tmp_path, monkeypatch, dispatching):
    st_ = s(tmp_path)
    stamp(st_, 70)
    bad(monkeypatch)
    state = {}
    levels.flow(st_, state, NOW, seams())
    good(monkeypatch)
    levels.flow(st_, state, NOW + timedelta(minutes=5), seams())
    assert "accounts_stamp_alert" not in state


# ---- the doctor row -----------------------------------------------------------------------

def test_the_doctor_row_warns_only_when_the_stamp_is_past_its_limit(tmp_path):
    st_ = s(tmp_path)
    assert accounts_stamp.doctor_checks(st_, NOW) == []          # never stamped: not a finding
    stamp(st_, 30)
    assert accounts_stamp.doctor_checks(st_, NOW) == []
    stamp(st_, 80)
    [(ok, text)] = accounts_stamp.doctor_checks(st_, NOW)
    assert ok is False and text.startswith("accounts stamp: accounts-ok is 80 min old")


def test_the_doctor_row_has_a_registered_check_id():
    rule = next(r for r in doctor._RULES if r[0] == "accounts stamp:")
    assert rule[1] == "accounts.stamp" and rule[2] == "warn"
