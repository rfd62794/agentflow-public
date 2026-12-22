import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path


from agentflow_loop import state as st


def test_load_missing_or_corrupt_returns_empty(tmp_path):
    assert st.load(tmp_path / "none.json") == st.State()
    bad = tmp_path / "bad.json"
    bad.write_text("{nope", encoding="utf-8")
    assert st.load(bad) == st.State()


def test_save_load_round_trip(tmp_path):
    s = st.State(handled={"a", "b"}, day="2026-09-19", wakes=3, cap_notified=True)
    st.save(s, tmp_path / "s.json")
    assert st.load(tmp_path / "s.json") == s


def test_the_claude_pool_observation_round_trips(tmp_path):
    s = st.State(observed_capacity_claude={"at": "2026-09-21T10:00:00",
                                           "minutes": 12.0, "source": "wake-ledger"})
    st.save(s, tmp_path / "s.json")
    assert st.load(tmp_path / "s.json").observed_capacity_claude == s.observed_capacity_claude


def test_a_state_file_carrying_the_dropped_requeued_key_still_loads(tmp_path):
    # Files written while `requeued` existed must not break the tick after its removal.
    old = tmp_path / "old.json"
    old.write_text('{"handled": ["a"], "day": "2026-09-21", "wakes": 2, "requeued": ["x"]}',
                   encoding="utf-8")
    assert st.load(old) == st.State(handled={"a"}, day="2026-09-21", wakes=2)


def test_roll_day_resets_counters():
    s = st.State(day="2026-09-18", wakes=24, cap_notified=True, handled={"keep"})
    st.roll_day(s, datetime(2026, 9, 19, 0, 5))
    assert (s.day, s.wakes, s.cap_notified, s.handled) == ("2026-09-19", 0, False, {"keep"})
    st.roll_day(s, datetime(2026, 9, 19, 9, 0))
    assert s.day == "2026-09-19"


def test_quiet_hours():
    assert not st.notify_ok(datetime(2026, 9, 19, 6, 59))
    assert st.notify_ok(datetime(2026, 9, 19, 7, 0))
    assert st.notify_ok(datetime(2026, 9, 19, 21, 59))
    assert not st.notify_ok(datetime(2026, 9, 19, 22, 0))


def test_lock_exclusive_and_stale(tmp_path):
    lock = tmp_path / "t.lock"
    assert st.acquire_lock(lock)
    assert not st.acquire_lock(lock)
    old = time.time() - 3600
    os.utime(lock, (old, old))
    assert st.acquire_lock(lock, stale_after_s=60)
    st.release_lock(lock)
    assert not lock.exists()


def test_load_wrong_shape_returns_empty(tmp_path):
    # Wrong types in fields
    bad_types = tmp_path / "bad_types.json"
    bad_types.write_text('{"handled": 5, "wakes": "x", "requeued": null}', encoding="utf-8")
    assert st.load(bad_types) == st.State()

    # JSON list instead of dict
    bad_list = tmp_path / "bad_list.json"
    bad_list.write_text("[]", encoding="utf-8")
    assert st.load(bad_list) == st.State()


def test_a_live_holder_is_asked_about_never_signalled(tmp_path, monkeypatch):
    import os, subprocess, sys
    from agentflow_loop import state as st
    # A real, live child process holds the lock. Checking it must neither take the lock
    # nor touch the process (os.kill(pid, 0) on Windows signals/terminates it).
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        lock = tmp_path / "tick.lock"
        lock.write_text(str(child.pid), encoding="utf-8")
        # On POSIX, signal 0 is the standard read-only existence probe (pid_alive's
        # non-Windows branch); any real signal, or any os.kill on Windows, fails.
        real_kill = os.kill

        def guarded_kill(pid, sig):
            if os.name == "nt" or sig != 0:
                raise AssertionError("os.kill used")
            return real_kill(pid, sig)

        # Scoped: the finally's child.kill() is itself an os.kill on POSIX.
        with monkeypatch.context() as m:
            m.setattr(os, "kill", guarded_kill)
            assert st.acquire_lock(lock) is False
        assert child.poll() is None, "the lock holder was killed"
    finally:
        child.kill()
        child.wait()


def test_a_dead_holders_lock_is_taken(tmp_path):
    import subprocess, sys
    from agentflow_loop import state as st
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    lock = tmp_path / "tick.lock"
    lock.write_text(str(child.pid), encoding="utf-8")
    assert st.acquire_lock(lock) is True


# --- stale-lock takeover (the 2026-09-25 freeze: a hung pulse held tick.lock ---
#     for 15+ minutes and nothing recovered it)


def test_the_lock_records_pid_and_holder_start(tmp_path):
    lock = tmp_path / "t.lock"
    assert st.acquire_lock(lock)
    data = json.loads(lock.read_text(encoding="utf-8"))
    assert data["pid"] == os.getpid() and "started" in data


def test_take_stale_lock_leaves_a_live_fresh_holder(tmp_path):
    lock = tmp_path / "t.lock"
    lock.write_text(json.dumps({"pid": 4242, "started": 100.0}), encoding="utf-8")
    assert st.take_stale_lock(lock, 900, pid_alive=lambda pid, s=None: True) is None
    assert lock.exists()                                # a live holder keeps its lock


def test_take_stale_lock_drops_a_dead_holder(tmp_path):
    lock = tmp_path / "t.lock"
    lock.write_text(json.dumps({"pid": 4242, "started": 100.0}), encoding="utf-8")
    reason = st.take_stale_lock(lock, 900, pid_alive=lambda pid, s=None: False)
    assert "4242" in reason and not lock.exists()


def test_take_stale_lock_drops_a_recycled_pid(tmp_path):
    """Alive under a different start time is a different process - the recorded
    holder is gone, so the lock is stale even though the pid answers."""
    lock = tmp_path / "t.lock"
    lock.write_text(json.dumps({"pid": 4242, "started": 100.0}), encoding="utf-8")
    reason = st.take_stale_lock(lock, 900, pid_alive=lambda pid, s=None: s != 100.0)
    assert "gone or was recycled" in reason and not lock.exists()


def test_take_stale_lock_evicts_a_live_holder_past_the_age_cap(tmp_path):
    """A lock held past stale_lock_s is the hung tick the pulse must not wait
    on - taken over even though the holder's pid is still alive."""
    lock = tmp_path / "t.lock"
    lock.write_text(json.dumps({"pid": 4242, "started": 100.0}), encoding="utf-8")
    old = time.time() - 2000
    os.utime(lock, (old, old))
    reason = st.take_stale_lock(lock, 900, pid_alive=lambda pid, s=None: True)
    assert "held the lock" in reason and not lock.exists()


def test_take_stale_lock_on_an_unreadable_lock_only_when_old(tmp_path):
    lock = tmp_path / "t.lock"
    lock.write_text("garbage", encoding="utf-8")
    assert st.take_stale_lock(lock, 900) is None        # fresh + unreadable: wait
    old = time.time() - 2000
    os.utime(lock, (old, old))
    reason = st.take_stale_lock(lock, 900)
    assert "unreadable" in reason and not lock.exists()


def test_take_stale_lock_returns_none_when_there_is_no_lock(tmp_path):
    assert st.take_stale_lock(tmp_path / "t.lock", 900) is None
