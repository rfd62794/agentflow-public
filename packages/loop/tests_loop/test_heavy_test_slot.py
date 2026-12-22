"""The machine-wide heavy-test slot (heavy_test_slot): two holders serialize, a
dead holder's slot is reclaimed, the wait is bounded, and a disabled config is
a straight bypass."""

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import heavy_test_slot, os_file_lock


def _settings(tmp_path: Path, **heavy):
    return SimpleNamespace(state_dir=tmp_path,
                           verify={"heavy_slot": dict(heavy)} if heavy else {})


def _locked(sd, index=0) -> bool:
    """True while some holder has slot `index` (probe, then let go)."""
    from agentflow_loop.verify_lane import _LaneLock
    probe = _LaneLock(sd, name=heavy_test_slot.slot_path(sd, index).name)
    got = probe.try_acquire()
    probe.release()
    return not got


_CHILD = (
    "import os, sys, time\n"
    "from pathlib import Path\n"
    "from types import SimpleNamespace\n"
    "from agentflow_loop import heavy_test_slot\n"
    "sd = Path(sys.argv[1])\n"
    "with heavy_test_slot.slot('child suite', settings=SimpleNamespace(state_dir=sd, verify={})):\n"
    "    print('HELD', os.getpid(), flush=True)\n"
    "    time.sleep(120)\n"
)


def _spawn_holder(sd):
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(sd)],
                            stdout=subprocess.PIPE, text=True)
    tag, pid = proc.stdout.readline().split()
    assert tag == "HELD"
    proc.child_pid = int(pid)        # the venv launcher's pid is not the holder's
    return proc


def _kill_tree(proc):
    """Hard-kill the holder and any launcher shim above it (no cleanup runs)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True)
    else:
        proc.kill()
    proc.wait(timeout=30)


def test_another_process_cannot_acquire_while_the_holder_lives(tmp_path):
    proc = _spawn_holder(tmp_path)
    try:
        assert _locked(tmp_path)
        with pytest.raises(heavy_test_slot.HeavySlotTimeout) as exc:
            with heavy_test_slot.slot("mine", settings=_settings(tmp_path),
                                      timeout_s=0.3, poll_s=0.05,
                                      log=lambda *_: None):
                pytest.fail("acquired a slot another process holds")
        assert f"pid {proc.child_pid}" in str(exc.value)       # the advisory info names it
    finally:
        _kill_tree(proc)


def test_the_slot_is_free_once_the_holder_process_is_killed(tmp_path):
    proc = _spawn_holder(tmp_path)
    assert _locked(tmp_path)
    _kill_tree(proc)                  # no cleanup runs: the OS frees the lock
    with heavy_test_slot.slot("after the kill", settings=_settings(tmp_path),
                              timeout_s=10, poll_s=0.05, log=lambda *_: None):
        assert _locked(tmp_path)
    assert not _locked(tmp_path)


def test_two_threads_serialize(tmp_path):
    """Two concurrent holders never overlap - the second waits for the first."""
    settings, order, live, peak = _settings(tmp_path), [], [], [0]
    gate = threading.Lock()

    def hold(name):
        with heavy_test_slot.slot(name, settings=settings, poll_s=0.01,
                                  log=lambda *_: None):
            with gate:
                live.append(name)
                peak[0] = max(peak[0], len(live))
                order.append(name)
            time.sleep(0.2)
            with gate:
                live.remove(name)

    threads = [threading.Thread(target=hold, args=(f"suite {i}",))
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert peak[0] == 1, f"both held the slot at once: {order}"
    assert sorted(order) == ["suite 0", "suite 1"]
    assert not _locked(tmp_path)                              # released


def test_waiting_logs_the_holder_pid_and_verb(tmp_path):
    """The one wait line names who holds it and what they are running."""
    settings, lines = _settings(tmp_path), []
    with heavy_test_slot.slot("verify AgentFlow/main", settings=settings):
        held = [None]

        def peer():
            with heavy_test_slot.slot("verify Other/branch", settings=settings,
                                      poll_s=0.01, log=lines.append):
                held[0] = True

        t = threading.Thread(target=peer)
        t.start()
        for _ in range(500):                      # let it log its wait line
            if lines:
                break
            time.sleep(0.01)
        assert lines, "the waiting caller logged nothing"
        assert "waiting for" in lines[0]
        assert f"pid {os.getpid()}" in lines[0]
        assert "verify AgentFlow/main" in lines[0]
    t.join(timeout=30)
    assert held[0] is True                        # it got in once the slot freed


def test_timeout_raises_a_clear_error(tmp_path):
    """A live holder that never frees it fails the waiter with a named error."""
    settings = _settings(tmp_path, enabled=True, slots=1, timeout_s=0)
    holding, release = threading.Event(), threading.Event()

    def holder():                      # another thread: not the re-entrant case
        with heavy_test_slot.slot("verify AgentFlow/main", settings=settings):
            holding.set()
            release.wait(30)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert holding.wait(30)
        with pytest.raises(heavy_test_slot.HeavySlotTimeout) as exc:
            with heavy_test_slot.slot("verify Other/branch", settings=settings,
                                      poll_s=0.01, log=lambda *_: None):
                pass
    finally:
        release.set()
        t.join(timeout=30)
    message = str(exc.value)
    assert "no slot free" in message
    assert "verify AgentFlow/main" in message     # who holds it
    assert "verify Other/branch" in message       # what did not start


def test_disabled_config_bypasses(tmp_path):
    """enabled = false takes no file at all - old behavior, exactly."""
    settings = _settings(tmp_path, enabled=False)
    with heavy_test_slot.slot("one", settings=settings):
        with heavy_test_slot.slot("two", settings=settings, timeout_s=0):
            assert not _locked(tmp_path)          # no hold taken at all


def test_reentrant_for_the_same_thread(tmp_path):
    """A nested take is a no-op, so a second wrap can never deadlock itself."""
    settings = _settings(tmp_path)
    with heavy_test_slot.slot("outer", settings=settings):
        with heavy_test_slot.slot("inner", settings=settings, timeout_s=0,
                                  poll_s=0.01):
            data = json.loads(os_file_lock.info_path(
                heavy_test_slot.slot_path(tmp_path)).read_text(encoding="utf-8"))
            assert data["verb"] == "outer"        # still the outer hold
        assert _locked(tmp_path)                  # inner freed nothing
    assert not _locked(tmp_path)


def test_two_slots_allow_two_holders(tmp_path):
    """slots = 2 is the configured ceiling, not a second exclusion file bug."""
    settings = _settings(tmp_path, slots=2)
    done = []

    def peer():
        with heavy_test_slot.slot("second", settings=settings, timeout_s=5,
                                  poll_s=0.01, log=lambda *_: None):
            done.append(True)

    with heavy_test_slot.slot("first", settings=settings):
        t = threading.Thread(target=peer)
        t.start()
        t.join(timeout=30)
    assert done == [True]
    assert not _locked(tmp_path, 1)


def test_office_hours_pin_a_wide_slot_config_back_to_one(tmp_path):
    """`slots = 2` is off-hours width only: inside 9-5 local there is one
    heavy suite on the machine, however wide the config says it may be."""
    ten = datetime(2026, 1, 5, 10, 0)
    settings = _settings(tmp_path, slots=2)
    assert heavy_test_slot.config_of(settings, now=ten)[1] == 1
    with heavy_test_slot.slot("first", settings=settings, now=ten):
        timed_out = []

        def peer():
            try:
                with heavy_test_slot.slot("second", settings=settings, now=ten,
                                          timeout_s=0.1, poll_s=0.01,
                                          log=lambda *_: None):
                    pass
            except heavy_test_slot.HeavySlotTimeout:
                timed_out.append(True)

        t = threading.Thread(target=peer)
        t.start()
        t.join(timeout=30)
    assert timed_out == [True]


def test_office_hours_off_preserves_the_configured_width(tmp_path):
    """The escape hatch is one config pair: an unattended box keeps slots = 2
    even at ten in the morning when its team window is explicitly off."""
    ten = datetime(2026, 1, 5, 10, 0)
    settings = SimpleNamespace(state_dir=tmp_path,
                               verify={"office_hours": "off",
                                       "heavy_slot": {"slots": 2}})
    assert heavy_test_slot.config_of(settings, now=ten)[1] == 2


def test_outside_office_hours_a_wide_slot_config_still_stands(tmp_path):
    evening = datetime(2026, 1, 5, 18, 0)
    settings = _settings(tmp_path, slots=2)
    assert heavy_test_slot.config_of(settings, now=evening)[1] == 2


def test_no_state_dir_fails_open(tmp_path):
    """No install identity to serialize on: the suite runs, as it did before."""
    settings = SimpleNamespace(state_dir=None, verify={})
    with heavy_test_slot.slot("one", settings=settings):
        with heavy_test_slot.slot("two", settings=settings, timeout_s=0):
            pass


def test_guarded_wraps_only_the_run_call(tmp_path):
    """guarded() holds the slot for the call and frees it after."""
    settings, seen = _settings(tmp_path), []

    def run(command, cwd, timeout):
        seen.append((command, _locked(tmp_path)))
        return 0, "1 passed"

    wrapped = heavy_test_slot.guarded(run, verb="verify X/main",
                                      settings=settings)
    assert wrapped("uv run pytest -q", tmp_path, 60) == (0, "1 passed")
    assert seen == [("uv run pytest -q", True)]
    assert not _locked(tmp_path)


