"""The watchdog loop says who is watching, and only one watches at a time."""

import json
import os
import time
from types import SimpleNamespace

import pytest

from agentflow_loop import core_invariants_watchdog as wd


class Stop(BaseException):
    pass


def _process(alive):
    return SimpleNamespace(pid_alive=lambda pid, started=None: alive, process_started=lambda pid: 12.5)


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path, core={"watchdog_interval_s": 1}, notifier="none")


def test_serve_writes_a_heartbeat_before_each_pass(tmp_path, monkeypatch):
    seen = []

    def one_pass(settings, **_):
        seen.append(json.loads((tmp_path / wd.HEARTBEAT_FILE).read_text(encoding="utf-8")))
        raise Stop

    monkeypatch.setattr(wd, "run_once", one_pass)
    with pytest.raises(Stop):
        wd.serve(_settings(tmp_path), notify=lambda *a, **k: None, process=_process(False))

    assert seen[0]["pid"] == os.getpid() and seen[0]["proc_started"] == 12.5 and seen[0]["at"]


def test_serve_exits_when_another_watchdog_is_alive(tmp_path, monkeypatch):
    (tmp_path / wd.HEARTBEAT_FILE).write_text(json.dumps({"pid": os.getpid() + 1, "proc_started": 1.0}),
                                              encoding="utf-8")
    monkeypatch.setattr(wd, "run_once", lambda *a, **k: pytest.fail("a second watchdog ran a pass"))

    assert wd.serve(_settings(tmp_path), notify=lambda *a, **k: None, process=_process(True)) == 0


# --- one watchdog at a time: the exclusive lock ----------------------------------


def _lock(tmp_path):
    return tmp_path / "watchdog.lock"


def _serve(tmp_path, process, **kw):
    return wd.serve(_settings(tmp_path), notify=lambda *a, **k: None, process=process, **kw)


def test_serve_holds_an_exclusive_lock_and_releases_it_on_exit(tmp_path, monkeypatch):
    held = []

    def one_pass(settings, **_):
        held.append(json.loads(_lock(tmp_path).read_text(encoding="utf-8")))
        raise Stop

    monkeypatch.setattr(wd, "run_once", one_pass)
    with pytest.raises(Stop):
        _serve(tmp_path, _process(False))

    assert held == [{"pid": os.getpid(), "started": 12.5}]
    assert not _lock(tmp_path).exists()


def test_a_rival_that_locks_between_the_check_and_the_write_wins(tmp_path, monkeypatch):
    """Both starters pass the heartbeat check; only the lock's creator may run."""
    rival = {"pid": os.getpid() + 1, "started": 1.0}

    def started(pid):
        _lock(tmp_path).write_text(json.dumps(rival), encoding="utf-8")
        return 12.5

    monkeypatch.setattr(wd, "run_once", lambda *a, **k: pytest.fail("a second watchdog ran a pass"))
    process = SimpleNamespace(pid_alive=lambda pid, since=None: True, process_started=started)

    assert _serve(tmp_path, process) == 0
    assert json.loads(_lock(tmp_path).read_text(encoding="utf-8")) == rival
    assert not (tmp_path / wd.HEARTBEAT_FILE).exists()


def test_a_dead_owners_lock_is_reclaimed(tmp_path, monkeypatch):
    _lock(tmp_path).write_text(json.dumps({"pid": os.getpid() + 1, "started": 1.0}), encoding="utf-8")
    held = []

    def one_pass(settings, **_):
        held.append(json.loads(_lock(tmp_path).read_text(encoding="utf-8"))["pid"])
        raise Stop

    monkeypatch.setattr(wd, "run_once", one_pass)
    with pytest.raises(Stop):
        _serve(tmp_path, _process(False))
    assert held == [os.getpid()]


def test_a_lock_still_being_written_is_not_reclaimed(tmp_path, monkeypatch):
    _lock(tmp_path).write_text("", encoding="utf-8")          # a rival between create and write
    monkeypatch.setattr(wd, "run_once", lambda *a, **k: pytest.fail("a second watchdog ran a pass"))
    assert _serve(tmp_path, _process(False)) == 0
    assert _lock(tmp_path).exists()


def test_an_old_unreadable_lock_is_reclaimed(tmp_path, monkeypatch):
    _lock(tmp_path).write_text("", encoding="utf-8")
    past = time.time() - 3600
    os.utime(_lock(tmp_path), (past, past))

    def one_pass(settings, **_):
        raise Stop

    monkeypatch.setattr(wd, "run_once", one_pass)
    with pytest.raises(Stop):
        _serve(tmp_path, _process(False))


def test_serve_exits_once_the_lock_names_another_watchdog(tmp_path, monkeypatch):
    successor = {"pid": os.getpid() + 1, "started": 1.0}
    passes = []

    def one_pass(settings, **_):
        passes.append(1)
        if len(passes) > 1:
            raise Stop
        _lock(tmp_path).write_text(json.dumps(successor), encoding="utf-8")

    monkeypatch.setattr(wd, "run_once", one_pass)
    assert _serve(tmp_path, _process(False), sleep=lambda s: None) == 0
    assert passes == [1]
    assert json.loads(_lock(tmp_path).read_text(encoding="utf-8")) == successor


def test_serve_beats_at_least_every_minute_between_passes(tmp_path, monkeypatch):
    sleeps, beats, passes = [], [], []
    real_beat = wd._beat

    def beat(state_dir, started):
        beats.append(sum(sleeps))                    # how far into the rest it landed
        real_beat(state_dir, started)

    def one_pass(settings, **_):
        passes.append(1)
        if len(passes) > 1:
            raise Stop

    monkeypatch.setattr(wd, "_beat", beat)
    monkeypatch.setattr(wd, "run_once", one_pass)
    settings = SimpleNamespace(state_dir=tmp_path, core={"watchdog_interval_s": 300}, notifier="none")
    with pytest.raises(Stop):
        wd.serve(settings, notify=lambda *a, **k: None, process=_process(False), sleep=sleeps.append)

    assert sum(sleeps) == 300 and max(sleeps) <= 60
    gaps = [b - a for a, b in zip(beats, beats[1:])]
    assert beats[-1] == 300 and max(gaps) <= 60


# --- reclaim race, beat failures, beats through a long pass ------------------------


def test_a_lock_replaced_while_it_is_being_reclaimed_is_not_unlinked(tmp_path):
    """B read a dead owner; A reclaimed first. B must leave A's fresh lock alone."""
    _lock(tmp_path).write_text(json.dumps({"pid": 111, "started": 1.0}), encoding="utf-8")
    fresh = {"pid": 222, "started": 2.0}

    def alive(pid, since=None):
        if pid == 111:                                   # B is deciding; A wins the reclaim meanwhile
            _lock(tmp_path).write_text(json.dumps(fresh), encoding="utf-8")
            return False
        return True

    process = SimpleNamespace(pid_alive=alive, process_started=lambda pid: 12.5)
    holder = wd._claim_lock(tmp_path, 12.5, process)

    assert holder is not None
    assert json.loads(_lock(tmp_path).read_text(encoding="utf-8")) == fresh


def test_a_heartbeat_write_failure_is_logged_and_the_loop_goes_on(tmp_path, monkeypatch):
    from agentflow_loop import ledgers
    passes, beats = [], []
    real_beat = wd._beat

    def beat(state_dir, started):
        beats.append(1)
        if len(beats) == 2:                              # the beat while resting between passes
            raise OSError("antivirus holds the file")
        real_beat(state_dir, started)

    def one_pass(settings, **_):
        passes.append(1)
        if len(passes) > 1:
            raise Stop

    monkeypatch.setattr(wd, "_beat", beat)
    monkeypatch.setattr(wd, "run_once", one_pass)
    settings = SimpleNamespace(state_dir=tmp_path, core={"watchdog_interval_s": 300}, notifier="none")
    with pytest.raises(Stop):
        wd.serve(settings, notify=lambda *a, **k: None, process=_process(False), sleep=lambda s: None)

    assert len(passes) == 2
    records, _bad = ledgers.read(tmp_path, "watchdog-findings")
    assert any("heartbeat" in str(r.get("text")) and "antivirus" in str(r.get("text")) for r in records)


def test_a_long_pass_keeps_beating(tmp_path, monkeypatch):
    from agentflow_loop import shell_launcher
    monkeypatch.setattr(shell_launcher, "PASS_BEAT_S", 0.01)
    beats, seen = [], {}
    real_beat = wd._beat

    def beat(state_dir, started):
        beats.append(1)
        real_beat(state_dir, started)

    def one_pass(settings, **_):
        before = len(beats)
        deadline = time.monotonic() + 3.0
        while len(beats) < before + 3 and time.monotonic() < deadline:
            time.sleep(0.005)
        seen["beats_during_the_pass"] = len(beats) - before
        raise Stop

    monkeypatch.setattr(wd, "_beat", beat)
    monkeypatch.setattr(wd, "run_once", one_pass)
    with pytest.raises(Stop):
        _serve(tmp_path, _process(False))
    assert seen["beats_during_the_pass"] >= 3
