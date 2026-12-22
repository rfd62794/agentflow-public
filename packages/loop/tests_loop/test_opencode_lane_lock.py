"""WP2c: atomic stale-lock takeover and owner-checked release for lane.lock."""

from __future__ import annotations

import json
import multiprocessing
import os
import threading
import time

from agentflow_loop import opencode_lane_ctl as ctl


def DEAD(pid):  # only the planted stale holder (pid 999999) is dead
    return pid != 999999


def ALIVE(pid):
    return True


def _lock(tmp_path):
    return ctl.folder(tmp_path) / "lane.lock"


def _plant_stale(tmp_path, pid=999999):
    path = _lock(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "ts": time.time() - 10}), encoding="utf-8")
    return path


def test_acquire_writes_token_pid_and_release_by_owner_removes(tmp_path):
    assert ctl.acquire_lock(tmp_path, time.time(), os.getpid(), ALIVE)
    doc = json.loads(_lock(tmp_path).read_text(encoding="utf-8"))
    assert doc["pid"] == os.getpid() and len(doc["token"]) >= 16 and "ts" in doc
    ctl.release_lock(tmp_path)
    assert not _lock(tmp_path).exists()


def test_fresh_lock_is_never_stolen(tmp_path):
    assert ctl.acquire_lock(tmp_path, time.time(), 10, ALIVE)
    before = _lock(tmp_path).read_text(encoding="utf-8")
    for pid in (11, 12, 13):
        assert not ctl.acquire_lock(tmp_path, time.time(), pid, ALIVE)
    assert _lock(tmp_path).read_text(encoding="utf-8") == before
    assert not list(_lock(tmp_path).parent.glob("lane.lock.stale-*"))


def test_release_by_non_owner_is_a_noop(tmp_path):
    path = _lock(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"pid": 5, "ts": time.time(), "token": "someone-else"}),
                    encoding="utf-8")
    ctl.release_lock(tmp_path)                       # never acquired here
    ctl.release_lock(tmp_path, token="wrong")
    assert path.exists()
    ctl.release_lock(tmp_path, token="someone-else")
    assert not path.exists()


def test_old_holder_cannot_release_the_new_holders_lock(tmp_path):
    assert ctl.acquire_lock(tmp_path, time.time(), 20, ALIVE)
    path = _lock(tmp_path)
    path.write_text(json.dumps({"pid": 21, "ts": time.time(), "token": "new-owner"}),
                    encoding="utf-8")                # taken over by somebody else
    ctl.release_lock(tmp_path)
    assert path.exists() and json.loads(path.read_text("utf-8"))["token"] == "new-owner"


def test_two_threads_race_a_stale_lock_exactly_one_wins(tmp_path):
    for round_ in range(20):
        _plant_stale(tmp_path)
        gate, results = threading.Barrier(2), []

        def worker(pid):
            gate.wait()
            results.append(ctl.acquire_lock(tmp_path, time.time(), pid, DEAD))

        threads = [threading.Thread(target=worker, args=(100 + i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count(True) == 1, (round_, results)
        assert _lock(tmp_path).exists()
        _lock(tmp_path).unlink()


def _proc_worker(state_dir, pid, barrier, out):
    barrier.wait()
    out.put(ctl.acquire_lock(state_dir, time.time(), pid, DEAD))


def test_two_processes_race_a_stale_lock_exactly_one_wins(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    for _ in range(2):
        _plant_stale(tmp_path)
        barrier, out = ctx.Barrier(2), ctx.Queue()
        procs = [ctx.Process(target=_proc_worker, args=(tmp_path, 200 + i, barrier, out))
                 for i in range(2)]
        for p in procs:
            p.start()
        got = [out.get(timeout=240) for _ in procs]
        for p in procs:
            p.join(120)
        assert got.count(True) == 1, got
        _lock(tmp_path).unlink()


def test_crash_after_rename_recovers(tmp_path):
    path = _plant_stale(tmp_path)
    leftover = path.with_name("lane.lock.stale-1-dead")
    os.rename(path, leftover)                        # the renamer died before create
    assert not path.exists()
    old = time.time() - 2 * ctl.STALE_SWEEP_S
    os.utime(leftover, (old, old))
    assert ctl.acquire_lock(tmp_path, time.time(), 30, ALIVE)
    assert not leftover.exists()                     # swept
    ctl.release_lock(tmp_path)
    assert not path.exists()


def test_takeover_of_a_file_that_changed_is_rolled_back(tmp_path, monkeypatch):
    """Between the read and the rename a FRESH lock replaced the stale one: put it back."""
    path = _plant_stale(tmp_path)
    fresh = json.dumps({"pid": 77, "ts": time.time(), "token": "fresh"})
    real_rename = os.rename

    def swap_then_rename(src, dst):
        if str(src) == str(path):
            path.write_text(fresh, encoding="utf-8")
        return real_rename(src, dst)

    monkeypatch.setattr(ctl.os, "rename", swap_then_rename)
    assert not ctl.acquire_lock(tmp_path, time.time(), 40, DEAD)
    assert path.read_text(encoding="utf-8") == fresh


def test_windows_errors_mean_lost_the_race_and_never_raise(tmp_path, monkeypatch):
    path = _plant_stale(tmp_path)
    for exc in (PermissionError(13, "denied"), FileExistsError(17, "exists"),
                OSError(32, "sharing violation")):
        def boom(src, dst, exc=exc):
            raise exc
        monkeypatch.setattr(ctl.os, "rename", boom)
        assert ctl.acquire_lock(tmp_path, time.time(), 50, DEAD) is False
        assert path.exists()
    monkeypatch.undo()
    path.unlink()
    denied = OSError(13, "denied")
    denied.winerror = 5

    def link_denied(src, dst):
        raise denied

    monkeypatch.setattr(ctl.os, "link", link_denied)
    assert ctl.acquire_lock(tmp_path, time.time(), 51, DEAD) is False


# ---- WP2d: takeover mutex, three-acquirer race, orphan sweep, half-written lock ------------
def _token(tmp_path):
    return json.loads(_lock(tmp_path).read_text(encoding="utf-8"))["token"]


def test_three_acquirer_interleaving_never_leaves_two_holders(tmp_path, monkeypatch):
    """B reads the stale lock S; A completes the takeover and creates a FRESH lock; B then
    renames (old code: moves A's fresh lock aside); C finds the path empty and creates its own.
    Exactly one holder (A) must remain, no orphan, no leftover mutex."""
    path = _plant_stale(tmp_path)
    real_read, real_rename = ctl._read_doc, os.rename
    state = {"armed": True, "A": None, "C": None}

    def read_then_let_a_win(p):
        out = real_read(p)
        if state["armed"] and str(p) == str(path):
            state["armed"] = False                   # B has now read the stale document
            state["A"] = ctl.acquire_lock(tmp_path, time.time(), 301, DEAD)
            state["token"] = _token(tmp_path)
        return out

    def rename_then_let_c_in(src, dst):
        real_rename(src, dst)
        if str(src) == str(path) and state["A"] is not None and state["C"] is None:
            state["C"] = ctl.acquire_lock(tmp_path, time.time(), 303, DEAD)

    monkeypatch.setattr(ctl, "_read_doc", read_then_let_a_win)
    monkeypatch.setattr(ctl.os, "rename", rename_then_let_c_in)
    assert ctl.acquire_lock(tmp_path, time.time(), 302, DEAD) is False       # B
    monkeypatch.undo()
    assert state["A"] is True
    assert state["C"] in (None, False)
    assert _token(tmp_path) == state["token"]                   # A's lock is still the lock
    assert not list(path.parent.glob("lane.lock.stale-*"))
    assert not list(path.parent.glob("lane.lock.takeover*"))
    assert ctl.acquire_lock(tmp_path, time.time(), 304, DEAD) is False       # C afterwards


def test_eight_threads_race_a_stale_lock_exactly_one_wins(tmp_path):
    for round_ in range(6):
        _plant_stale(tmp_path)
        gate, results = threading.Barrier(8), []

        def worker(pid):
            gate.wait()
            results.append(ctl.acquire_lock(tmp_path, time.time(), pid, DEAD))

        threads = [threading.Thread(target=worker, args=(400 + i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count(True) == 1, (round_, results)
        assert not list(_lock(tmp_path).parent.glob("lane.lock.stale-*"))
        _lock(tmp_path).unlink()


def test_four_processes_race_a_stale_lock_exactly_one_wins(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    _plant_stale(tmp_path)
    barrier, out = ctx.Barrier(4), ctx.Queue()
    procs = [ctx.Process(target=_proc_worker, args=(tmp_path, 500 + i, barrier, out))
             for i in range(4)]
    for p in procs:
        p.start()
    got = [out.get(timeout=240) for _ in procs]
    for p in procs:
        p.join(120)
    assert got.count(True) == 1, got
    assert not list(_lock(tmp_path).parent.glob("lane.lock.stale-*"))


def test_crashed_takeover_mutex_is_recovered_after_its_ttl(tmp_path):
    path = _plant_stale(tmp_path)
    mutex = path.with_name("lane.lock.takeover")
    mutex.write_text(json.dumps({"pid": 1, "token": "crashed"}), encoding="utf-8")
    assert ctl.acquire_lock(tmp_path, time.time(), 60, DEAD) is False        # live taker: back off
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == 999999    # stale lock untouched
    old = time.time() - 2 * ctl.TAKEOVER_TTL_S
    os.utime(mutex, (old, old))                                              # the taker crashed
    assert ctl.acquire_lock(tmp_path, time.time(), 61, DEAD) is True
    assert not mutex.exists() and not list(path.parent.glob("lane.lock.takeover*"))
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == 61


def test_orphan_new_and_stale_files_are_swept_only_when_old(tmp_path):
    path = _lock(tmp_path)
    path.parent.mkdir(parents=True)
    old_t = time.time() - 2 * ctl.STALE_SWEEP_S
    old = [path.with_name("lane.lock.new-1-aa"), path.with_name("lane.lock.stale-1-bb")]
    young = [path.with_name("lane.lock.new-2-cc"), path.with_name("lane.lock.stale-2-dd")]
    for f in (*old, *young):
        f.write_text("{}", encoding="utf-8")
    for f in old:
        os.utime(f, (old_t, old_t))
    assert ctl.acquire_lock(tmp_path, time.time(), 70, ALIVE)
    assert not any(f.exists() for f in old)
    assert all(f.exists() for f in young)


def test_half_written_lock_is_held_not_stolen(tmp_path):
    path = _lock(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('{"pid": 12, "ts": ', encoding="utf-8")                  # mid-write
    assert ctl.lock_state(tmp_path, time.time(), DEAD) == "held"
    assert ctl.acquire_lock(tmp_path, time.time(), 80, DEAD) is False
    assert path.read_text(encoding="utf-8") == '{"pid": 12, "ts": '
    old = time.time() - 2 * ctl.LOCK_GRACE_S
    os.utime(path, (old, old))                                               # never finished
    assert ctl.lock_state(tmp_path, time.time(), DEAD) == "stale"
    assert ctl.acquire_lock(tmp_path, time.time(), 81, DEAD) is True


def test_no_hard_links_still_publishes_a_complete_lock(tmp_path, monkeypatch):
    def no_links(src, dst):
        raise OSError(38, "function not implemented")

    monkeypatch.setattr(ctl.os, "link", no_links)
    assert ctl.acquire_lock(tmp_path, time.time(), 90, ALIVE) is True
    assert json.loads(_lock(tmp_path).read_text(encoding="utf-8"))["pid"] == 90
    assert ctl.acquire_lock(tmp_path, time.time(), 91, ALIVE) is False
    assert not list(_lock(tmp_path).parent.glob("lane.lock.new-*"))
