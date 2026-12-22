"""The busy rule on the heavy-test slot (Core_Verify_Admit_One_Heavy_Suite): while
headroom admission says the box is busy only `busy_slots` indices are offered, a
suite already on a higher index is left alone, a failing sampler never blocks a
suite, queue time is not part of a suite's own timeout, and the doctor row names
a second suite. Fake settings, lock files in tmp_path, injected seams: no real
sampler and no real suite."""

import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from agentflow_loop import (core_lane_steps, headroom_admission,
                            heavy_slot_queue, heavy_test_slot, os_file_lock,
                            verify)
from agentflow_loop.verify_lane import _LaneLock

NOW = 1_800_000_000.0


def _settings(tmp_path, *, profile=None, **heavy):
    return SimpleNamespace(state_dir=tmp_path, profile=profile or {},
                           verify={"heavy_slot": dict(heavy)} if heavy else {})


def _locked(sd, index=0) -> bool:
    probe = _LaneLock(sd, name=heavy_test_slot.slot_path(sd, index).name)
    got = probe.try_acquire()
    probe.release()
    return not got


def _write_holder(sd, index, *, pid, at, verb="verify X/y"):
    path = os_file_lock.info_path(heavy_test_slot.slot_path(sd, index))
    path.write_text(json.dumps({"pid": pid, "at": at, "verb": verb}),
                    encoding="utf-8")


# --- effective_slots ----------------------------------------------------------


def test_effective_slots_is_busy_slots_when_headroom_says_busy(tmp_path):
    st = _settings(tmp_path, slots=3)
    assert heavy_test_slot.effective_slots(st, busy=True) == 1       # default
    assert heavy_test_slot.effective_slots(
        _settings(tmp_path, slots=3, busy_slots=2),
        busy=lambda settings, now: True) == 2
    # never looser than the configured count, floor 1
    assert heavy_test_slot.effective_slots(
        _settings(tmp_path, slots=2, busy_slots=9), busy=True) == 2
    assert heavy_test_slot.effective_slots(
        _settings(tmp_path, slots=3, busy_slots=0), busy=True) == 1


def test_effective_slots_is_configured_slots_when_not_busy(tmp_path):
    st = _settings(tmp_path, slots=3, busy_slots=1)
    assert heavy_test_slot.effective_slots(st, busy=False) == 3
    assert heavy_test_slot.effective_slots(st, busy=lambda s, n: False) == 3
    assert heavy_test_slot.effective_slots(_settings(tmp_path), busy=False) == 1


# --- headroom_admission.busy ----------------------------------------------------


def _seams(*, basis="game running: p90 7.0 GB", confidence="high",
           running=("game",), ram_total=32.0, raises=None):
    def snapshot(settings, now):
        if raises:
            raise raises
        return {}, running, {"ram_total_gb": ram_total}

    def predict(profile, now, run, totals, horizon):
        return SimpleNamespace(basis=basis, confidence=confidence,
                               ram_free_gb=10.0, cpu_free_pct=50.0)
    return SimpleNamespace(snapshot=snapshot, predict=predict)


def test_busy_is_false_without_profile_admission_or_on_low_confidence(tmp_path):
    on = _settings(tmp_path, profile={"admission": True})
    off = _settings(tmp_path, profile={"admission": "yes"})
    assert headroom_admission.busy(on, None, seams=_seams()) is True
    assert headroom_admission.busy(off, None, seams=_seams()) is False
    assert headroom_admission.busy(_settings(tmp_path), None,
                                   seams=_seams()) is False
    assert headroom_admission.busy(on, None,
                                   seams=_seams(confidence="low")) is False
    # the hour-of-week fallback has no " running:" basis; nothing running either
    assert headroom_admission.busy(
        on, None, seams=_seams(basis="hour-of-week p90")) is False
    assert headroom_admission.busy(on, None, seams=_seams(running=())) is False


def test_busy_sampler_error_fails_closed_to_busy_and_never_raises(tmp_path, capsys):
    """A sampler that cannot be read cannot prove the box idle: admission on +
    probe failure answers busy (one log line); admission off stays False."""
    on = _settings(tmp_path, profile={"admission": True})
    got = headroom_admission.busy(
        on, None, seams=_seams(raises=OSError("sampler file missing")))
    assert got is True
    assert len(capsys.readouterr().out.strip().splitlines()) == 1    # one line
    assert headroom_admission.busy(
        _settings(tmp_path), None,
        seams=_seams(raises=OSError("x"))) is False                  # admission off

    def broken(settings, now):
        raise RuntimeError("probe died")
    # an unreadable busy signal serves busy_slots, not the full slot count
    assert heavy_test_slot.effective_slots(
        _settings(tmp_path, slots=3), busy=broken) == 1
    assert heavy_test_slot.effective_slots(
        _settings(tmp_path, slots=3, busy_slots=2), busy=broken) == 2


# --- slot ------------------------------------------------------------------------


def _peer(fn):
    """Run fn on another thread (a nested slot() on the SAME thread is
    re-entrant by design) and return its result or the exception it raised."""
    box = []

    def go():
        try:
            box.append(fn())
        except BaseException as exc:                              # noqa: BLE001
            box.append(exc)
    t = threading.Thread(target=go)
    t.start()
    t.join(timeout=30)
    return box[0]


def test_slot_offers_only_indices_below_effective_and_waits(tmp_path):
    st = _settings(tmp_path, slots=3, timeout_s=30)
    lines = []

    def second(busy):
        def go():
            with heavy_test_slot.slot("second", settings=st, busy=busy,
                                      timeout_s=0.3 if busy else 5,
                                      poll_s=0.02, log=lines.append):
                return _locked(tmp_path, 1)
        return go

    with heavy_test_slot.slot("first", settings=st, busy=True,
                              log=lines.append):
        assert _locked(tmp_path, 0)
        # indices 1 and 2 are free but not offered: the second suite waits
        got = _peer(second(True))
        assert isinstance(got, heavy_test_slot.HeavySlotTimeout), got
        assert not _locked(tmp_path, 1) and not _locked(tmp_path, 2)
        assert any("waiting for pid" in line and "since" in line
                   for line in lines)
        # not busy: the configured slots apply, the second runs beside it
        assert _peer(second(False)) is True
    assert not _locked(tmp_path, 0)


def test_second_heavy_request_waits_then_runs(tmp_path):
    st = _settings(tmp_path, slots=3)
    order, gate = [], threading.Lock()

    def hold(name):
        with heavy_test_slot.slot(name, settings=st, busy=True, poll_s=0.01,
                                  log=lambda *_: None):
            with gate:
                order.append(f"start {name}")
            time.sleep(0.15)
            with gate:
                order.append(f"end {name}")

    threads = [threading.Thread(target=hold, args=(f"s{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(order) == 4
    assert order[1].startswith("end") and order[2].startswith("start")


def test_running_holder_on_a_higher_index_is_left_alone(tmp_path):
    st = _settings(tmp_path, slots=3)
    high = _LaneLock(tmp_path, name=heavy_test_slot.slot_path(tmp_path, 2).name,
                     info={"verb": "already running"})
    assert high.try_acquire()
    try:
        # busy flipped on after that suite started: a new one takes index 0
        with heavy_test_slot.slot("new", settings=st, busy=True,
                                  timeout_s=2, poll_s=0.02, log=lambda *_: None):
            assert _locked(tmp_path, 0)
            assert _locked(tmp_path, 2)              # never killed or released
            assert os_file_lock.info_path(
                heavy_test_slot.slot_path(tmp_path, 2)).exists()
    finally:
        high.release()


def test_a_dead_holders_slot_is_reclaimed(tmp_path):
    """A leftover sidecar naming a dead pid, with no OS lock behind it, never
    blocks: the lock is the OS file lock, so there is nothing stale to steal."""
    st = _settings(tmp_path, slots=1)
    _write_holder(tmp_path, 0, pid=2_000_000_000, at=NOW)
    assert heavy_test_slot.live_holders(
        tmp_path, 1, pid_alive=lambda pid: False) == []
    with heavy_test_slot.slot("after crash", settings=st, busy=True,
                              timeout_s=2, poll_s=0.02, log=lambda *_: None):
        assert _locked(tmp_path, 0)


def test_queue_wait_is_not_charged_to_the_suites_own_timeout(tmp_path):
    """guarded() waits for the slot BEFORE the run starts and then hands the run
    its full, untouched timeout - however long the wait was."""
    st = _settings(tmp_path, slots=1)
    seen = []

    def run(command, cwd, timeout):
        seen.append(timeout)
        return 0, "ok"

    holder_in, release = threading.Event(), threading.Event()

    def holder():
        with heavy_test_slot.slot("heavy", settings=st, busy=True,
                                  log=lambda *_: None):
            holder_in.set()
            release.wait(30)

    t = threading.Thread(target=holder)
    t.start()
    assert holder_in.wait(10)
    started = time.monotonic()        # before the timer: its 0.4 s cannot shrink
    threading.Timer(0.4, release.set).start()
    got = heavy_test_slot.guarded(run, verb="waiter", settings=st, busy=True,
                                  poll_s=0.02, log=lambda *_: None)(
        "pytest", tmp_path, 7200)
    t.join(timeout=30)
    assert got == (0, "ok") and seen == [7200]
    assert time.monotonic() - started >= 0.3          # it did wait


def test_a_second_slot_admits_a_run_beside_a_heavy_one_when_not_busy(tmp_path):
    """Not busy: the configured slots apply, so a run starts beside a running
    suite (the busy rule only narrows admission)."""
    st = _settings(tmp_path, slots=2)

    def light():
        with heavy_test_slot.slot("light", settings=st, busy=False,
                                  timeout_s=2, poll_s=0.02, log=lambda *_: None):
            return _locked(tmp_path, 0) and _locked(tmp_path, 1)

    with heavy_test_slot.slot("heavy", settings=st, busy=False,
                              log=lambda *_: None):
        assert _peer(light) is True


# --- doctor ------------------------------------------------------------------------


def test_doctor_row_red_when_holders_exceed_effective(tmp_path):
    st = SimpleNamespace(state_dir=tmp_path, core={}, verify={
        "heavy_slot": {"slots": 3}}, profile={})
    me = os.getpid()
    _write_holder(tmp_path, 0, pid=me, at=NOW - 600, verb="verify A/a")
    _write_holder(tmp_path, 1, pid=me + 1, at=NOW - 300, verb="verify B/b")
    rows = core_lane_steps.heavy_suites_rows(
        st, now=NOW, busy=True, pid_alive=lambda pid: True)
    assert len(rows) == 1 and rows[0][0] is False
    assert rows[0][1].startswith("heavy suites: 2/1 (busy=True)")
    assert f"pid {me} (verify A/a)" in rows[0][1] and "verify B/b" in rows[0][1]
    # the same two suites are fine while the box is not busy (3 slots)
    ok = core_lane_steps.doctor_checks(st, now=NOW, busy=False,
                                       pid_alive=lambda pid: True)
    assert ok == [(True, "heavy suites: 2/3 (busy=False)")]
    # a count that only just grew is not yet "longer than one verify interval"
    _write_holder(tmp_path, 1, pid=me + 1, at=NOW - 5, verb="verify B/b")
    fresh = core_lane_steps.heavy_suites_rows(
        st, now=NOW, busy=True, pid_alive=lambda pid: True)
    assert fresh[0][0] is True
    # a dead holder is not counted; an idle box is silent
    assert core_lane_steps.heavy_suites_rows(
        st, now=NOW, busy=False, pid_alive=lambda pid: False) == []


# --- review fixes ----------------------------------------------------------------


def test_waiter_outlasts_its_timeout_while_a_holder_is_inside_its_declared_limit(
        tmp_path, monkeypatch):
    """timeout_s (0.3 here) is not the bound while a live holder declared a
    longer suite limit; a holder past its declared limit lets the wait fail."""
    st = _settings(tmp_path, slots=1)
    in_slot, release = threading.Event(), threading.Event()

    def holder(limit):
        def go():
            with heavy_test_slot.slot("big suite", settings=st, busy=True,
                                      hold_limit_s=limit, log=lambda *_: None):
                in_slot.set()
                release.wait(30)
        return go

    def waiter():
        with heavy_test_slot.slot("next", settings=st, busy=True, timeout_s=0.3,
                                  poll_s=0.02, log=lambda *_: None):
            return "ran"

    t = threading.Thread(target=holder(7200))
    t.start()
    assert in_slot.wait(10)
    threading.Timer(0.8, release.set).start()          # well past timeout_s
    assert _peer(waiter) == "ran"
    t.join(timeout=30)

    # a wedged holder: declared limit long gone (margin 0) -> the wait times out
    monkeypatch.setattr(heavy_test_slot, "HOLD_MARGIN_S", 0.0)
    in_slot.clear()
    release.clear()
    t = threading.Thread(target=holder(0.05))
    t.start()
    assert in_slot.wait(10)
    time.sleep(0.1)
    got = _peer(waiter)
    release.set()
    t.join(timeout=30)
    assert isinstance(got, heavy_test_slot.HeavySlotTimeout), got


@pytest.mark.parametrize("sidecar", [None, '{"pid": '])
def test_a_waiter_past_its_timeout_does_not_give_up_while_a_holder_is_mid_release(
        tmp_path, sidecar):
    """The flake behind the test above: `_LaneLock.release` unlinks the sidecar
    BEFORE it unlocks (and an acquire writes it AFTER it locks, not atomically),
    so a waiter past timeout_s could poll a held lock with no readable sidecar,
    read "no holder inside a declared limit" and raise just as the 7200 s suite
    freed the slot. That moment is "unsettled", not "beyond": the waiter keeps
    polling. Fake clock and sleep, so the window is held open deterministically."""
    st = _settings(tmp_path, slots=1)
    big = _LaneLock(tmp_path, name=heavy_test_slot.slot_path(tmp_path, 0).name,
                    info={"verb": "big suite", "limit_s": 7200})
    assert big.try_acquire()
    info = os_file_lock.info_path(heavy_test_slot.slot_path(tmp_path, 0))
    if sidecar is None:
        info.unlink()                                 # between unlink and unlock
    else:
        info.write_text(sidecar, encoding="utf-8")    # mid-write
    assert heavy_test_slot._bound_verdict(tmp_path, 1) == "unsettled"
    t, sleeps = [0.0], []

    def sleep(s):
        t[0] += s
        sleeps.append(s)
        if len(sleeps) == 6:                          # well past timeout_s (0.3)
            big.release()
    try:
        with heavy_test_slot.slot("next", settings=st, busy=True, timeout_s=0.3,
                                  poll_s=0.1, log=lambda *_: None,
                                  clock=lambda: t[0], sleep=sleep):
            assert _locked(tmp_path, 0)
            ran = True
    finally:
        big.release()
    assert ran and len(sleeps) == 6


def test_an_unsettled_holder_still_lets_the_wait_end_after_the_settle_grace(
        tmp_path):
    """A held slot whose sidecar never appears (its write failed) cannot hold a
    waiter forever: past timeout_s the unsettled read is given SIDECAR_SETTLE_S,
    then the wait raises."""
    st = _settings(tmp_path, slots=1)
    big = _LaneLock(tmp_path, name=heavy_test_slot.slot_path(tmp_path, 0).name)
    assert big.try_acquire()
    os_file_lock.info_path(heavy_test_slot.slot_path(tmp_path, 0)).unlink()
    t = [0.0]

    def sleep(s):
        t[0] += s
        assert t[0] < 1000, "the wait never ended"
    try:
        with pytest.raises(heavy_test_slot.HeavySlotTimeout):
            with heavy_test_slot.slot("next", settings=st, busy=True,
                                      timeout_s=0.3, poll_s=0.1,
                                      log=lambda *_: None,
                                      clock=lambda: t[0], sleep=sleep):
                pass
    finally:
        big.release()
    assert t[0] >= 0.3 + heavy_test_slot.SIDECAR_SETTLE_S
    assert t[0] < 0.3 + heavy_test_slot.SIDECAR_SETTLE_S + 1.0


def test_waiters_are_served_first_come_first_served(tmp_path):
    st = _settings(tmp_path, slots=1)
    order, release, in_slot = [], threading.Event(), threading.Event()

    def holder():
        with heavy_test_slot.slot("holder", settings=st, busy=True,
                                  log=lambda *_: None):
            in_slot.set()
            release.wait(30)

    def waiter(name):
        with heavy_test_slot.slot(name, settings=st, busy=True, poll_s=0.01,
                                  timeout_s=30, log=lambda *_: None):
            order.append(name)
            time.sleep(0.05)

    h = threading.Thread(target=holder)
    h.start()
    assert in_slot.wait(10)
    threads = []
    for n, name in enumerate(("first", "second", "third"), start=1):
        t = threading.Thread(target=waiter, args=(name,))
        t.start()
        threads.append(t)
        # the tickets are enqueued in this order: wait for this waiter's ticket
        # before starting the next (a fixed sleep loses the race under load)
        deadline = time.monotonic() + 10
        while len(heavy_slot_queue.live_tickets(tmp_path)) < n:
            assert time.monotonic() < deadline, f"{name} never queued"
            time.sleep(0.01)
    release.set()
    for t in [h] + threads:
        t.join(timeout=30)
    assert order == ["first", "second", "third"]
    assert not list(tmp_path.glob("agentflow-heavy-test.wait.*"))   # tickets gone


def test_a_dead_waiters_ticket_never_holds_the_line(tmp_path):
    ticket = tmp_path / (heavy_slot_queue.PREFIX + "00000000000000000001.9.dead.json")
    ticket.write_text(json.dumps({"pid": 2_000_000_000, "verb": "ghost",
                                  "proc_started": 1.0}), encoding="utf-8")
    assert heavy_slot_queue.my_turn(tmp_path, None) is True      # dropped, not waited on
    assert not ticket.exists()
    st = _settings(tmp_path, slots=1)
    ghost = tmp_path / (heavy_slot_queue.PREFIX + "00000000000000000002.9.dead.json")
    ghost.write_text(json.dumps({"pid": 2_000_000_000, "verb": "ghost",
                                 "proc_started": 1.0}), encoding="utf-8")
    with heavy_test_slot.slot("real", settings=st, busy=True, timeout_s=2,
                              poll_s=0.02, log=lambda *_: None):
        assert _locked(tmp_path, 0)


def test_a_reused_pid_is_not_shown_as_a_holder(tmp_path):
    """The live process's start time comes from an injected reader, so this does
    not depend on the host being able to read it."""
    me = os.getpid()
    info = os_file_lock.info_path(heavy_test_slot.slot_path(tmp_path, 0))

    def holder(proc_started):
        info.write_text(json.dumps({"pid": me, "at": NOW, "verb": "h",
                                   "proc_started": proc_started}), encoding="utf-8")
        return lambda pid: 5000.0 if pid == me else None

    reader = holder(1.0)                          # recorded 1.0, live 5000.0: reused
    assert heavy_test_slot.live_holders(tmp_path, 1, started_reader=reader) == []
    reader = holder(5002.0)                       # within the 5 s tolerance: same process
    assert [h["verb"] for h in heavy_test_slot.live_holders(
        tmp_path, 1, started_reader=reader)] == ["h"]


def test_an_unreadable_start_time_is_not_a_provable_holder(tmp_path):
    """A recorded start time that cannot be compared (reader returns None) reads
    as not the same process; an old sidecar with no start time still counts."""
    me = os.getpid()
    info = os_file_lock.info_path(heavy_test_slot.slot_path(tmp_path, 0))
    info.write_text(json.dumps({"pid": me, "at": NOW, "verb": "h",
                                "proc_started": 5000.0}), encoding="utf-8")
    assert heavy_test_slot.live_holders(
        tmp_path, 1, started_reader=lambda pid: None) == []
    info.write_text(json.dumps({"pid": me, "at": NOW, "verb": "old"}),
                    encoding="utf-8")                      # no recorded start time
    assert len(heavy_test_slot.live_holders(
        tmp_path, 1, started_reader=lambda pid: None)) == 1


def test_a_follow_up_run_that_cannot_get_the_slot_is_a_queue_wait(tmp_path):
    """The env-suspect rerun and the base re-run raise HeavySlotTimeout from
    the slot: verify reports a queue wait, not a crash."""
    rep = SimpleNamespace(queue_timeout=False, reasons=[])
    with verify._queue_wait_guard(rep):
        raise heavy_test_slot.HeavySlotTimeout("no slot free after 2700s")
    assert rep.queue_timeout is True
    assert rep.reasons and rep.reasons[0].startswith("timeout (queue wait)")
    with pytest.raises(ValueError):                      # nothing else is swallowed
        with verify._queue_wait_guard(rep):
            raise ValueError("boom")


def test_a_request_waiting_for_the_slot_writes_no_marker_and_is_not_starved(
        tmp_path, monkeypatch):
    """The request path takes the slot BEFORE the started marker, so a wait
    longer than the marker's limit_s + grace cannot get the lane cut by the
    overdue sweep; a wait that never ends is a queue-timeout, not a starved run."""
    from agentflow_loop import verify_lane_slotted, verify_lane_started
    from agentflow_loop import verify_lane, verify_reports
    st = _settings(tmp_path, slots=1)
    events = []
    monkeypatch.setattr(verify_lane_started, "run_limit_s",
                        lambda *a, **k: 0.05)             # limit_s + grace is tiny
    monkeypatch.setattr(verify_lane_started, "begin",
                        lambda *a, **k: events.append("marker") or "m")
    monkeypatch.setattr(verify_lane, "_lane_log", lambda *a, **k: None)
    rep0 = verify.Report(branch="b", head="abc1234", safe=True)
    monkeypatch.setattr(verify_lane, "_run_verify",
                        lambda *a, **k: events.append("suite") or rep0)
    in_slot, release = threading.Event(), threading.Event()

    def holder():
        with heavy_test_slot.slot("other suite", settings=st, busy=True,
                                  log=lambda *_: None):
            in_slot.set()
            release.wait(30)

    t = threading.Thread(target=holder)
    t.start()
    assert in_slot.wait(10)
    stop = threading.Event()
    samples = [10.0]
    args = dict(branch="b", sha="abc1234", base="main", cmd="c", tier="full",
                free=lambda: 10.0, stop=stop, samples=samples,
                watch=lambda *a: None)
    req = {"repo": "R", "id": "vr-1"}
    # waiting longer than limit_s + grace: no marker while waiting
    threading.Timer(0.5, release.set).start()
    got = _peer(lambda: verify_lane_slotted.run_slotted(
        SimpleNamespace(), st, tmp_path, tmp_path, req, **args))
    t.join(timeout=30)
    rep, marker, _t0, _w = got
    assert events == ["marker", "suite"] and marker == "m" and rep is rep0
    # a wait that never ends: queue-timeout, no marker, never "starved"
    events.clear()
    in_slot.clear()
    release.clear()
    t = threading.Thread(target=holder)
    t.start()
    assert in_slot.wait(10)
    st2 = _settings(tmp_path, slots=1, timeout_s=0.2)
    rep, marker, _t0, _w = verify_lane_slotted.run_slotted(
        SimpleNamespace(), st2, tmp_path, tmp_path, req, **args)
    release.set()
    t.join(timeout=30)
    assert events == [] and marker is None
    assert rep.queue_timeout is True and verify_reports.outcome_of(rep) \
        == "queue-timeout"


# --- second review: ceilings and atomic tickets -----------------------------------


def test_a_declared_limit_is_clamped_and_nan_inf_negative_are_rejected(tmp_path):
    assert heavy_test_slot.clamp_limit(7200) == 7200.0
    assert heavy_test_slot.clamp_limit(10 ** 9) == heavy_test_slot.DEFAULT_MAX_HOLD_S
    for bad in (float("nan"), float("inf"), -5, 0, True, "7200", None):
        assert heavy_test_slot.clamp_limit(bad) is None
    st = _settings(tmp_path, max_hold_s=100)
    assert heavy_test_slot.max_hold_s_of(st) == 100.0
    assert heavy_test_slot.max_hold_s_of(_settings(tmp_path)) \
        == heavy_test_slot.DEFAULT_MAX_HOLD_S
    # a live holder declaring a huge limit holds waiters only up to the ceiling
    me = os.getpid()
    _write_holder(tmp_path, 0, pid=me, at=time.time() - 5000)
    info = os_file_lock.info_path(heavy_test_slot.slot_path(tmp_path, 0))
    info.write_text(json.dumps({"pid": me, "at": time.time() - 5000,
                                "verb": "wedged", "limit_s": 10 ** 12}),
                    encoding="utf-8")
    assert heavy_test_slot._within_declared_bound(tmp_path, 1, 10800) is True
    assert heavy_test_slot._within_declared_bound(tmp_path, 1, 100) is False
    info.write_text(json.dumps({"pid": me, "at": time.time() - 5000,
                                "verb": "inf", "limit_s": float("inf")}),
                    encoding="utf-8")
    assert heavy_test_slot._within_declared_bound(tmp_path, 1, 10800) is False
    info.write_text(json.dumps({"pid": me, "at": time.time() + 10 ** 9,
                                "verb": "future", "limit_s": 7200}),
                    encoding="utf-8")                       # dated in the future
    assert heavy_test_slot._within_declared_bound(tmp_path, 1, 10800) is False


def test_a_ticket_is_written_atomically_and_a_half_written_one_is_not_deleted(tmp_path):
    t = heavy_slot_queue.enqueue(tmp_path, "suite")
    assert t is not None and json.loads(t.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not list(tmp_path.glob("*.tmp"))                     # replaced, not left
    half = tmp_path / (heavy_slot_queue.PREFIX + "99999999999999999999.7.half.json")
    half.write_text('{"pid": ', encoding="utf-8")                # mid-write / garbled
    line = heavy_slot_queue.live_tickets(tmp_path)
    assert line == [t] and half.exists()                        # skipped, kept
    old = time.time() - heavy_slot_queue.UNREADABLE_GRACE_S - 5
    os.utime(half, (old, old))
    heavy_slot_queue.live_tickets(tmp_path)
    assert not half.exists()                                    # unreadable for long enough
    heavy_slot_queue.leave(t)


def test_an_old_ticket_is_dropped_even_when_its_pid_is_alive(tmp_path):
    me = os.getpid()
    ancient = tmp_path / (heavy_slot_queue.PREFIX
                          + f"{int((time.time() - 4 * 3600) * 1e9):020d}.{me}.old.json")
    ancient.write_text(json.dumps({"pid": me, "verb": "wedged",
                                   "proc_started": None}), encoding="utf-8")
    fresh = heavy_slot_queue.enqueue(tmp_path, "fresh")
    line = heavy_slot_queue.live_tickets(tmp_path)               # default 3 h ceiling
    assert line == [fresh] and not ancient.exists()
    # the ceiling is configurable and a proc_started-less ticket only gets pid + age
    young = tmp_path / (heavy_slot_queue.PREFIX
                        + f"{int((time.time() - 600) * 1e9):020d}.{me}.y.json")
    young.write_text(json.dumps({"pid": me, "verb": "v"}), encoding="utf-8")
    assert young in heavy_slot_queue.live_tickets(tmp_path)
    assert young not in heavy_slot_queue.live_tickets(tmp_path, max_age_s=60)
    heavy_slot_queue.leave(fresh)
