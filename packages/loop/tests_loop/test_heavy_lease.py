"""heavy_lease: the one-heavy-start lease file is atomic, refuses a second
holder while live, and treats a dead pid, a past settle window or an expired
ttl as stale."""

import json

from agentflow_loop import heavy_lease

NOW = 1000.0
ALIVE = lambda pid: True
DEAD = lambda pid: False


def test_acquire_writes_and_release_drops(tmp_path):
    assert heavy_lease.acquire(tmp_path, "lane-x", "verify", 42, NOW, ALIVE, 100)
    lease = heavy_lease.read(tmp_path)
    assert lease["holder"] == "lane-x" and lease["kind"] == "verify"
    heavy_lease.release(tmp_path, "other")           # not the holder: stays
    assert heavy_lease.read(tmp_path) is not None
    heavy_lease.release(tmp_path, "lane-x")
    assert heavy_lease.read(tmp_path) is None


def test_a_second_holder_is_refused_while_live(tmp_path):
    heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    assert not heavy_lease.acquire(tmp_path, "two", "devin", 43, NOW, ALIVE, 100)
    assert heavy_lease.read(tmp_path)["holder"] == "one"


def test_the_same_holder_reacquires(tmp_path):
    heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    assert heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW + 5, ALIVE, 100)


def test_a_dead_pid_is_stale_and_reacquirable(tmp_path):
    heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    assert not heavy_lease.live(heavy_lease.read(tmp_path), NOW + 10, DEAD, 100)
    assert heavy_lease.acquire(tmp_path, "two", "devin", 43, NOW + 10, DEAD, 100)


def test_a_live_settle_window_survives_a_dead_pid(tmp_path):
    heavy_lease.acquire(tmp_path, "one", "devin", 42, NOW, ALIVE, 100, settle_s=90)
    assert heavy_lease.live(heavy_lease.read_devin(tmp_path), NOW + 30, DEAD, 100)
    assert not heavy_lease.live(heavy_lease.read_devin(tmp_path), NOW + 120, DEAD, 100)
    assert heavy_lease.acquire(tmp_path, "two", "verify", 43, NOW + 120, DEAD, 100)


def test_the_ttl_makes_it_stale(tmp_path):
    heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    assert not heavy_lease.live(heavy_lease.read(tmp_path), NOW + 101, ALIVE, 100)


def test_missing_and_corrupt_files_read_as_none(tmp_path):
    assert heavy_lease.read(tmp_path) is None
    (tmp_path / heavy_lease.FILE_NAME).write_text("not json {", encoding="utf-8")
    assert heavy_lease.read(tmp_path) is None
    (tmp_path / heavy_lease.FILE_NAME).write_text(json.dumps([1, 2]),
                                                 encoding="utf-8")
    assert heavy_lease.read(tmp_path) is None
    assert heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)


def test_a_devin_lease_ignores_the_callers_pid_after_the_settle(tmp_path):
    heavy_lease.acquire(tmp_path, "d", "devin", 42, NOW, ALIVE, 7200, settle_s=90)
    lease = heavy_lease.read_devin(tmp_path)
    assert heavy_lease.live(lease, NOW + 30, ALIVE, 7200)          # settling
    assert not heavy_lease.live(lease, NOW + 91, ALIVE, 7200)      # pid alive, still stale
    assert heavy_lease.acquire(tmp_path, "v", "verify", 43, NOW + 91, ALIVE, 7200)


def test_a_verify_lease_still_lives_through_its_pid(tmp_path):
    heavy_lease.acquire(tmp_path, "v", "verify", 42, NOW, ALIVE, 7200)
    assert heavy_lease.live(heavy_lease.read(tmp_path), NOW + 3000, ALIVE, 7200)


def test_release_of_an_empty_holder_is_a_no_op(tmp_path):
    heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    heavy_lease.release(tmp_path, "")
    assert heavy_lease.read(tmp_path)["holder"] == "one"


def test_release_skips_the_unlink_when_the_guard_is_not_held(tmp_path, monkeypatch):
    """A release that cannot take the guard must not fall back to a
    non-atomic read->unlink: an acquirer landing its _write between the
    releaser's read() and unlink() would lose its fresh lease. The stale
    lease self-heals via ttl/pid instead."""
    import json
    monkeypatch.setattr(heavy_lease, "GUARD_WAIT_S", 0.05)
    (tmp_path / heavy_lease.FILE_NAME).write_text(json.dumps(
        {"holder": "h", "kind": "verify", "pid": 42, "since": NOW}),
        encoding="utf-8")
    (tmp_path / heavy_lease.GUARD_NAME).write_text("", encoding="utf-8")  # live guard
    heavy_lease.release(tmp_path, "h")
    assert heavy_lease.read(tmp_path)["holder"] == "h"      # untouched


def test_the_take_is_atomic_across_threads(tmp_path):
    import threading
    results = []

    def take(i):
        results.append(heavy_lease.acquire(
            tmp_path, f"h{i}", "verify", 40 + i, NOW, ALIVE, 100))

    threads = [threading.Thread(target=take, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1
    assert not (tmp_path / heavy_lease.GUARD_NAME).exists()        # guard released


def test_a_crashed_takers_stale_guard_never_wedges_the_gate(tmp_path):
    import os
    import time
    guard = tmp_path / heavy_lease.GUARD_NAME
    guard.write_text("", encoding="utf-8")
    old = time.time() - heavy_lease.GUARD_STALE_S - 5
    os.utime(guard, (old, old))
    assert heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    assert heavy_lease.read(tmp_path)["holder"] == "one"


def test_a_live_guard_makes_the_take_refuse_rather_than_race(tmp_path, monkeypatch):
    monkeypatch.setattr(heavy_lease, "GUARD_WAIT_S", 0.1)
    (tmp_path / heavy_lease.GUARD_NAME).write_text("", encoding="utf-8")   # fresh
    assert not heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    assert heavy_lease.read(tmp_path) is None


def test_a_corrupt_lease_is_taken_over_under_the_guard(tmp_path):
    (tmp_path / heavy_lease.FILE_NAME).write_text("{bad", encoding="utf-8")
    assert heavy_lease.acquire(tmp_path, "one", "devin", 42, NOW, ALIVE, 100,
                               settle_s=90)


def _stale_guard(tmp_path):
    import os
    import time
    guard = tmp_path / heavy_lease.GUARD_NAME
    guard.write_text("", encoding="utf-8")
    old = time.time() - heavy_lease.GUARD_STALE_S - 5
    os.utime(guard, (old, old))
    return guard


def test_a_stale_guard_that_cannot_be_unlinked_times_out_instead_of_spinning(
        tmp_path, monkeypatch):
    import time
    from pathlib import Path
    _stale_guard(tmp_path)
    monkeypatch.setattr(heavy_lease, "GUARD_WAIT_S", 0.3)

    def deny(self, *a, **k):
        raise PermissionError("sharing violation")
    monkeypatch.setattr(Path, "unlink", deny)
    start = time.monotonic()
    assert not heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    assert time.monotonic() - start < 3.0


def test_a_guard_whose_stat_keeps_failing_times_out_instead_of_spinning(
        tmp_path, monkeypatch):
    import time
    from pathlib import Path
    (tmp_path / heavy_lease.GUARD_NAME).write_text("", encoding="utf-8")
    monkeypatch.setattr(heavy_lease, "GUARD_WAIT_S", 0.3)

    real_stat = Path.stat

    def boom(self, *a, **k):
        if self.name == heavy_lease.GUARD_NAME:
            raise OSError("stat failed")
        return real_stat(self, *a, **k)
    monkeypatch.setattr(Path, "stat", boom)
    start = time.monotonic()
    assert not heavy_lease.acquire(tmp_path, "one", "verify", 42, NOW, ALIVE, 100)
    assert time.monotonic() - start < 3.0


# --- the scoped hold: a Devin lease beside a verify suite --------------------
# A verify lease blocks a Devin launch only while the suite is still starting
# (cold); past `warm_s` the free-RAM floor in heavy_gate is the protection, so
# the launch lands in its own file and the verify record is never overwritten.


def test_a_devin_acquire_beside_a_cold_verify_lease_is_refused(tmp_path):
    heavy_lease.acquire(tmp_path, "v", "verify", 42, NOW, ALIVE, 7200)
    assert not heavy_lease.acquire(tmp_path, "d", "devin", 43, NOW + 30,
                                   ALIVE, 7200, warm_s=120)
    assert heavy_lease.read_devin(tmp_path) is None       # refused: nothing written


def test_a_devin_acquire_beside_a_warm_verify_lease_is_admitted(tmp_path):
    heavy_lease.acquire(tmp_path, "v", "verify", 42, NOW, ALIVE, 7200)
    before = (tmp_path / heavy_lease.FILE_NAME).read_text(encoding="utf-8")
    assert heavy_lease.acquire(tmp_path, "d", "devin", 43, NOW + 200,
                               ALIVE, 7200, warm_s=120)
    assert heavy_lease.read_devin(tmp_path)["holder"] == "d"
    # the running verify's record is byte-for-byte untouched
    assert (tmp_path / heavy_lease.FILE_NAME).read_text(encoding="utf-8") == before


def test_warm_s_none_refuses_a_devin_acquire_beside_any_live_verify(tmp_path):
    """No warm window = the old whole-run block (and a non-positive value, the
    heavy_verify_warm_s <= 0 config escape, behaves the same)."""
    heavy_lease.acquire(tmp_path, "v", "verify", 42, NOW, ALIVE, 7200)
    assert not heavy_lease.acquire(tmp_path, "d", "devin", 43, NOW + 3000,
                                   ALIVE, 7200)
    assert not heavy_lease.acquire(tmp_path, "d", "devin", 43, NOW + 3000,
                                   ALIVE, 7200, warm_s=0)


def test_a_verify_acquire_is_refused_during_a_devin_settle(tmp_path):
    heavy_lease.acquire(tmp_path, "d", "devin", 42, NOW, ALIVE, 7200,
                        settle_s=90)
    assert not heavy_lease.acquire(tmp_path, "v", "verify", 43, NOW + 30,
                                   ALIVE, 7200)
    assert heavy_lease.acquire(tmp_path, "v", "verify", 43, NOW + 100,
                               ALIVE, 7200)


def test_two_devin_acquires_inside_the_settle_the_second_is_refused(tmp_path):
    assert heavy_lease.acquire(tmp_path, "d1", "devin", 42, NOW, ALIVE, 7200,
                               settle_s=90)
    assert not heavy_lease.acquire(tmp_path, "d2", "devin", 43, NOW + 30,
                                   ALIVE, 7200, settle_s=90)


def test_release_of_one_kind_never_removes_the_other_kinds_file(tmp_path):
    heavy_lease.acquire(tmp_path, "d", "devin", 42, NOW, ALIVE, 7200,
                        settle_s=90)
    heavy_lease.acquire(tmp_path, "v", "verify", 43, NOW + 100, ALIVE, 7200)
    heavy_lease.release(tmp_path, "v")
    assert heavy_lease.read(tmp_path) is None
    assert heavy_lease.read_devin(tmp_path)["holder"] == "d"   # still settling
    heavy_lease.release(tmp_path, "d")
    assert heavy_lease.read_devin(tmp_path) is None


def test_describe_names_the_start_window_then_the_minutes():
    lease = {"holder": "h", "kind": "verify", "pid": 42, "since": NOW}
    assert heavy_lease.describe(lease, NOW + 30, 120) == "verify start in progress"
    assert heavy_lease.describe(lease, NOW + 4260, 120) == "verify running 71 min"
    assert heavy_lease.describe(lease, NOW + 4260) == "verify start in progress"
    bad = {"holder": "h", "kind": "verify", "pid": 42, "since": "never"}
    assert heavy_lease.describe(bad, NOW + 30, 120) == "verify start in progress"
