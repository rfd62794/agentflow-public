"""test_wake.py - the Event_Wake watcher + skip gate (Event_Wake_Overseers).

Every external effect is an injected seam: a canned hub reader, a canned
/head reader, a fake clock whose sleep advances it, and tmp_path state dirs.
No socket, no thread, no real state dir.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import wake, wake_probe

T0 = datetime(2026, 5, 15, 12, 0, 0, tzinfo=timezone.utc)

# The probe verdicts the new should_run_model consumes (the digest dict it
# used to take still maps, for digest_gate's seam: {nothing_new} -> changed).
QUIET = wake_probe.ProbeResult(changed=False)
CHANGED = wake_probe.ProbeResult(changed=True)


class Clock:
    """The injected clock+sleep pair: sleep() advances the clock, so the whole
    backoff/fallback schedule runs in zero wall time."""

    def __init__(self, now=T0):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)


def _settings(tmp_path, wake_cfg=None, collective=None):
    return SimpleNamespace(state_dir=str(tmp_path), wake=wake_cfg or {},
                           collective=collective or {})


def _digest(tmp_path, nothing_new=True):
    (Path(tmp_path) / wake.DIGEST_FILE).write_text(
        json.dumps({"at": T0.isoformat(), "nothing_new": nothing_new}),
        encoding="utf-8")


def _health(tmp_path, *, mode="event", at=None, interval=5.0):
    wake._write_health(tmp_path, ok=True, mode=mode, last_error="",
                       interval_s=interval, now=at or T0)


def _run_watch(tmp_path, rounds, *, cfg=None, names=("devin-cleanroom",),
               mail=None, peers=None, clock=None, events=None, logs=None):
    clk = clock or Clock()
    seen = {"n": 0}

    def stop():
        seen["n"] += 1
        return seen["n"] > rounds

    seams = {"clock": clk, "sleep": clk.sleep, "stop": stop,
             "log": (logs.append if logs is not None else (lambda line: None)),
             "names": list(names),
             "mail_read": mail or (lambda name, since: []),
             "peer_read": peers or (lambda: ({}, [])),
             "events_sig": events or (lambda sd: (0, 0))}
    assert wake.watch(_settings(tmp_path, cfg), seams=seams) == 0
    return clk


def test_new_mail_writes_wake_without_reading(tmp_path):
    inbox = {0: [{"id": 7, "text": "hi"}], 1: [{"id": 7}, {"id": 9}]}
    calls = []

    def mail(name, since):
        calls.append(since)
        return [m for m in inbox.get(len(calls) - 1, []) if m["id"] > since]

    _run_watch(tmp_path, 3, mail=mail)

    data, err = wake.read_wake(tmp_path)
    assert err == "" and [r["id"] for r in data["reasons"]] == [7, 9]
    assert all(r["kind"] == "mail" and r["who"] == "devin-cleanroom"
               for r in data["reasons"])
    # ids only - the wake file never carries bodies
    assert all("text" not in r for r in data["reasons"])
    # its own cursor file, never the beat's shared one
    cursor = tmp_path / "wake-mail" / "devin-cleanroom.json"
    assert json.loads(cursor.read_text()) == {"since": 9}
    assert not (tmp_path / "mail-beat").exists()


def test_peer_change_writes_wake(tmp_path):
    heads = [{"install": "tower", "head": {"AgentFlow": "aaa"},
              "runs": [], "recent_events": []},
             {"install": "tower", "head": {"AgentFlow": "bbb"},
              "runs": [{"file": "x"}], "recent_events": [{"id": "e9"}]}]
    bodies = iter(heads + [heads[-1]] * 4)
    _run_watch(tmp_path, 3, cfg={"peer_interval_s": 1},
               peers=lambda: ({"tower": next(bodies)}, []))

    data, err = wake.read_wake(tmp_path)
    assert err == ""
    peers = [r for r in data["reasons"] if r["kind"] == "peer"]
    assert len(peers) == 1 and peers[0]["who"] == "tower" and peers[0]["id"] == "e9"


def test_backoff_and_timer_fallback(tmp_path):
    failures = {"n": 10}
    logs = []

    def mail(name, since):
        if failures["n"] > 0:
            failures["n"] -= 1
            raise OSError("hub unreachable")
        return [{"id": 1}]

    clk = _run_watch(tmp_path, 12, mail=mail, logs=logs)

    assert clk.slept[:8] == [5.0, 10.0, 20.0, 40.0, 80.0, 120.0, 120.0, 120.0]
    data, err = wake.read_wake(tmp_path)
    assert err == "" and any(r["kind"] == "timer" for r in data["reasons"])
    assert any(r["kind"] == "mail" for r in data["reasons"])     # recovery mail lands too
    health, herr = wake.read_health(tmp_path)
    assert herr == "" and health["mode"] == "event"              # recovered
    assert sum("timer mode" in line for line in logs) == 1       # logged once
    assert sum("event mode" in line for line in logs) == 1


def test_skip_only_when_all_quiet(tmp_path):
    (tmp_path / wake.CHECK_FILE).write_text(
        json.dumps({"last_run": T0.isoformat()}), encoding="utf-8")
    # everything quiet + a fresh force-floor stamp: the only SKIP; no watcher
    # or health file is needed in probe mode
    assert wake.should_run_model(tmp_path, QUIET, now=T0) is False

    assert wake.should_run_model(tmp_path, CHANGED, now=T0) is True  # probe saw change
    assert wake.should_run_model(tmp_path, None, now=T0) is True     # probe gone

    wake.write_wake(tmp_path, [{"kind": "mail", "who": "x", "id": 3}], now=T0)
    assert wake.should_run_model(tmp_path, QUIET, now=T0) is True    # pending reason
    (tmp_path / wake.WAKE_FILE).unlink()

    # digest_gate's legacy {nothing_new} dict still maps to the probe verdict
    assert wake.should_run_model(tmp_path, {"nothing_new": True}, now=T0) is False
    assert wake.should_run_model(tmp_path, {"nothing_new": False}, now=T0) is True


def test_errors_fail_toward_run(tmp_path):
    (tmp_path / wake.CHECK_FILE).write_text(
        json.dumps({"last_run": T0.isoformat()}), encoding="utf-8")

    (tmp_path / wake.WAKE_FILE).write_text("{nope", encoding="utf-8")
    assert wake.should_run_model(tmp_path, QUIET, now=T0) is True    # corrupt wake
    (tmp_path / wake.WAKE_FILE).unlink()
    # health/verdict unreadability is the probe's input now, not this gate's -
    # with a fully-read quiet probe a missing watcher is simply no signal
    assert wake.should_run_model(tmp_path, QUIET, now=T0) is False
    assert wake.should_run_model(tmp_path, None, now=T0) is True     # no verdict read
    assert wake.should_run_model(tmp_path, QUIET, enabled=False,
                                 now=T0) is True                     # explicit off


def test_force_floor_runs_anyway(tmp_path):
    fresh = {"last_run": (T0 - timedelta(minutes=29)).isoformat()}
    old = {"last_run": (T0 - timedelta(minutes=31)).isoformat()}
    check = tmp_path / wake.CHECK_FILE

    check.write_text(json.dumps(fresh), encoding="utf-8")
    assert wake.should_run_model(tmp_path, QUIET, now=T0) is False
    check.write_text(json.dumps(old), encoding="utf-8")
    assert wake.should_run_model(tmp_path, QUIET, now=T0) is True
    check.unlink()
    assert wake.should_run_model(tmp_path, QUIET, now=T0) is True   # never stamped


def test_ack_keeps_newer_reasons(tmp_path):
    wake.write_wake(tmp_path, [{"kind": "mail", "who": "a", "id": 1}], now=T0)
    assert wake.ack(tmp_path, 1) is False            # the beat saw seq 1: file gone

    wake.write_wake(tmp_path, [{"kind": "mail", "who": "a", "id": 1}], now=T0)
    wake.write_wake(tmp_path, [{"kind": "mail", "who": "a", "id": 2}], now=T0)
    assert wake.ack(tmp_path, 1) is True             # seq-2 reason survives
    data, _ = wake.read_wake(tmp_path)
    assert [r["id"] for r in data["reasons"]] == [2]
    assert wake.ack(tmp_path, 2) is False


def test_wake_file_atomic_and_merging(tmp_path):
    wake.write_wake(tmp_path, [{"kind": "mail", "who": "a", "id": 1}], now=T0)
    wake.write_wake(tmp_path, [{"kind": "peer", "who": "tower", "id": "e1"},
                               {"kind": "mail", "who": "a", "id": 1}], now=T0)
    data, err = wake.read_wake(tmp_path)
    assert err == "" and data["seq"] == 2
    assert [(r["kind"], r["id"]) for r in data["reasons"]] == [
        ("mail", 1), ("peer", "e1")]                 # merged, deduped, stamped

    (tmp_path / wake.WAKE_FILE).write_text("{corrupt", encoding="utf-8")
    wake.write_wake(tmp_path, [{"kind": "mail", "who": "a", "id": 5}], now=T0)
    data, err = wake.read_wake(tmp_path)             # replaced, not fatal
    assert err == "" and data["seq"] == 1
    assert [r["id"] for r in data["reasons"]] == [5]


def test_doctor_line_states(tmp_path):
    off = wake.doctor_check(tmp_path, _settings(tmp_path), now=T0)
    assert off == [(True, "wake: off ([wake] enabled is false)")]

    enabled = _settings(tmp_path, {"enabled": True})
    rows = wake.doctor_check(tmp_path, enabled, now=T0)
    assert rows[0][0] is False and "never ran" in rows[0][1]

    _health(tmp_path, mode="event", at=T0 - timedelta(seconds=4))
    rows = wake.doctor_check(tmp_path, enabled, now=T0)
    assert rows[0] == (True, "wake: event, last round 4s ago")

    _health(tmp_path, mode="timer", at=T0 - timedelta(seconds=10), interval=60.0)
    rows = wake.doctor_check(tmp_path, enabled, now=T0)
    assert rows[0] == (True, "wake: timer, last round 10s ago")

    _health(tmp_path, at=T0 - timedelta(minutes=2))   # 120s > 3*5s: stale
    rows = wake.doctor_check(tmp_path, enabled, now=T0)
    assert rows[0][0] is False and "stale" in rows[0][1]


def test_clock_backwards_means_run_not_skip(tmp_path):
    # review #1624: a future last_round stamp (a clock that moved backwards,
    # or a forged stamp) must never read as a healthy watcher
    _health(tmp_path, at=T0)                      # watcher stamped at T0
    past = T0 - timedelta(hours=5)
    health, _ = wake.read_health(tmp_path)
    assert wake.watcher_healthy(health, past) is False
    # and a last_run stamped AFTER `now` (the clock moved back) is a RUN +
    # restamp, not a skip that swallows the floor
    (tmp_path / wake.CHECK_FILE).write_text(
        json.dumps({"last_run": T0.isoformat()}), encoding="utf-8")
    assert wake.should_run_model(tmp_path, QUIET, now=past) is True
    assert wake.watcher_healthy(health, T0) is True       # sane now stays sane


def test_a_future_last_run_stamp_runs_and_restamps(tmp_path):
    # review #1624: a last_run 30 days ahead used to swallow the 30-min floor
    (tmp_path / wake.CHECK_FILE).write_text(
        json.dumps({"last_run": (T0 + timedelta(days=30)).isoformat()}))
    assert wake.should_run_model(tmp_path, QUIET, now=T0) is True
    stamp = json.loads((tmp_path / wake.CHECK_FILE).read_text())
    assert wake._parse(stamp["last_run"]) == T0             # run() re-stamped


def test_a_second_watcher_exits_immediately(tmp_path):
    # review #1624: the pid lock makes a second watcher a no-op; a dead lock
    # is taken over
    import os
    lock = tmp_path / wake.LOCK_FILE
    lock.write_text(json.dumps({"pid": 4242, "at": T0.isoformat()}))
    logs = []
    rc = wake.watch(_settings(tmp_path), seams={
        "log": logs.append, "stop": lambda: True,
        "pid_alive": lambda pid: True, "names": []})
    assert rc == 1 and any("already running" in line for line in logs)
    assert wake.watch(_settings(tmp_path), seams={
        "log": logs.append, "stop": lambda: True,
        "pid_alive": lambda pid: False, "names": []}) == 0
    assert json.loads(lock.read_text())["pid"] == os.getpid()


def test_backoff_exponent_is_capped(tmp_path):
    # review #1624: unbounded 2**streak overflows after ~1024 dead rounds;
    # the cap tops the growth at 64x the mail interval
    def mail(name, since):
        raise OSError("hub down")
    clk = _run_watch(tmp_path, 9, mail=mail,
                     cfg={"mail_interval_s": 2, "max_backoff_s": 10**9,
                          "fallback_interval_s": 10**9})
    assert clk.slept == [2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 128.0, 128.0, 128.0]


def test_stale_health_stamp_means_dead_lock_despite_alive_pid(tmp_path):
    # review #1631: a crashed watcher leaves wake-watch.lock; if its pid was
    # recycled the pid probe still says alive — the holder's own health stamp
    # going stale is the real death certificate, so the lock is taken
    import os
    stale = T0 - timedelta(seconds=60)
    lock = tmp_path / wake.LOCK_FILE
    lock.write_text(json.dumps(
        {"pid": 4242, "at": (stale - timedelta(seconds=1)).isoformat()}))
    _health(tmp_path, at=stale, interval=5.0)      # holder's stamp: 60s > 3*5s

    clk = Clock()
    logs = []
    rc = wake.watch(_settings(tmp_path), seams={
        "clock": clk, "log": logs.append, "stop": lambda: True,
        "pid_alive": lambda pid: True, "names": []})
    assert rc == 0                                   # took the dead lock over
    assert json.loads(lock.read_text())["pid"] == os.getpid()


def test_fresh_health_stamp_proves_live_holder(tmp_path):
    # a holder stamping on pace is alive on the stamp alone — the pid probe
    # need not even run
    lock = tmp_path / wake.LOCK_FILE
    lock.write_text(json.dumps(
        {"pid": 4242, "at": (T0 - timedelta(seconds=2)).isoformat()}))
    _health(tmp_path, at=T0, interval=5.0)
    calls, logs = [], []
    rc = wake.watch(_settings(tmp_path), seams={
        "clock": Clock(), "log": logs.append, "stop": lambda: True,
        "pid_alive": lambda pid: calls.append(pid) or True, "names": []})
    assert rc == 1 and any("already running" in line for line in logs)
    assert calls == []                               # the stamp governed alone


def test_health_older_than_lock_does_not_govern(tmp_path):
    # a stamp predating the lock's `at` is a PREVIOUS watcher's leftover —
    # the current holder just has not stamped yet; the pid probe decides
    _health(tmp_path, at=T0 - timedelta(seconds=60), interval=5.0)
    (tmp_path / wake.LOCK_FILE).write_text(
        json.dumps({"pid": 4242, "at": T0.isoformat()}))
    logs = []
    rc = wake.watch(_settings(tmp_path), seams={
        "clock": Clock(), "log": logs.append, "stop": lambda: True,
        "pid_alive": lambda pid: True, "names": []})
    assert rc == 1 and any("already running" in line for line in logs)
    assert wake.watch(_settings(tmp_path), seams={
        "clock": Clock(), "log": logs.append, "stop": lambda: True,
        "pid_alive": lambda pid: False, "names": []}) == 0


def test_pid_alive_platform_seam_posix(monkeypatch):
    # fake platform seam: the posix arm is a real kill(pid, 0) probe
    from agentflow_loop import wake_lock
    calls = []
    monkeypatch.setattr(wake_lock.os, "kill",
                        lambda pid, sig: calls.append((pid, sig)))
    assert wake_lock._pid_alive(1234, os_name="posix") is True
    assert calls == [(1234, 0)]

    def gone(pid, sig):
        raise ProcessLookupError
    monkeypatch.setattr(wake_lock.os, "kill", gone)
    assert wake_lock._pid_alive(1234, os_name="posix") is False


def test_pid_alive_never_calls_os_kill_on_windows(monkeypatch):
    # review #1631/#1635: os.kill on Windows TERMINATES — the nt arm must
    # dispatch to the OpenProcess probe and never reach kill; assert the
    # calls, not just a bool result
    from agentflow_loop import wake_lock
    killed, probed = [], []
    monkeypatch.setattr(wake_lock.os, "kill",
                        lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(wake_lock, "_pid_alive_nt",
                        lambda pid: probed.append(pid) or True)
    assert wake_lock._pid_alive(4242, os_name="nt") is True
    assert killed == [] and probed == [4242]


@pytest.mark.windows_only(reason="the real pid probe is the Win32 OpenProcess path")
def test_pid_alive_nt_real_probe(tmp_path):
    # the real probe on a Windows box: own pid alive, a far pid dead
    import os
    from agentflow_loop import wake_lock
    assert wake_lock._pid_alive_nt(os.getpid()) is True
    assert wake_lock._pid_alive_nt(99999999) is False
