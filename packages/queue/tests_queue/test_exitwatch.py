"""exitwatch.py: the detached watcher that writes <log>.exit.json.

No real process control here: watch() takes its win32 calls and POSIX probe as
seams, spawn() takes popen - the same posture the runner tests take with
Popen. What is real is the record shape, the exclusive write and the
never-raises contract a dispatch depends on.
"""

import json
import os
import subprocess
import pytest
from types import SimpleNamespace

from directive_queue_mcp import exitwatch


def _win(handle=1, code=0xC0000017, at="2026-09-29T02:55:31", peak=6140, error=5):
    """A win32 seam namespace: the calls watch() makes, canned."""
    return SimpleNamespace(
        open=lambda pid: handle,
        wait=lambda h: 0,
        exit_code=lambda h: code,
        exit_at=lambda h: at,
        peak_mb=lambda h: peak,
        close=lambda h: True,
        last_error=lambda: error,
    )


def test_a_dead_process_yields_a_full_exit_record(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("work\n", encoding="utf-8")

    record = exitwatch.watch(4242, log, platform="nt", win32=_win(),
                             free_ram=lambda: 1.9)

    assert record["exit_code"] == 0xC0000017
    assert record["exited_at"] == "2026-09-29T02:55:31"
    assert record["peak_working_set_mb"] == 6140
    assert record["free_ram_gb_at_death"] == 1.9
    assert record["log_bytes_at_death"] == log.stat().st_size
    assert record["open_error"] is None
    assert record["pid"] == 4242 and record["watched_from"]


def test_an_unopenable_pid_records_open_error(tmp_path):
    """A pid the watcher could not open (dead before the spawn returned, or a
    permission gap) is distinguishable from no watcher at all."""
    record = exitwatch.watch(4242, tmp_path / "run.log", platform="nt",
                             win32=_win(handle=None), free_ram=lambda: 3.0)

    assert record["open_error"] and "OpenProcess" in record["open_error"]
    assert record["exit_code"] is None and record["exited_at"] is None


def test_a_posix_watch_records_the_degraded_shape(tmp_path):
    """POSIX has no exit-code read for a non-child: the record is exited_at +
    free RAM + a note saying so, never a guessed code."""
    calls = []

    def probe(pid):
        calls.append(pid)
        if len(calls) > 2:
            raise ProcessLookupError(pid)

    record = exitwatch.watch(4242, tmp_path / "run.log", platform="posix",
                             probe=probe, sleep=lambda s: None,
                             free_ram=lambda: 2.5)

    assert len(calls) == 3                      # two liveness polls, then the death
    assert record["exited_at"] and record["exit_code"] is None
    assert record["peak_working_set_mb"] is None
    assert "posix" in record["note"]
    assert record["free_ram_gb_at_death"] == 2.5


def test_the_watcher_never_raises_on_a_probe_failure(tmp_path):
    """A broken seam leaves its fields None - a missing value is distinguishable
    from a missing read, and the record still lands for the verdict to read."""
    broken = SimpleNamespace(
        open=lambda pid: (_ for _ in ()).throw(OSError("boom")))

    record = exitwatch.watch(4242, tmp_path / "run.log", platform="nt",
                             win32=broken, free_ram=lambda: 1.0)

    assert record["pid"] == 4242
    assert record["exit_code"] is None


def test_write_record_lands_beside_the_log_and_never_overwrites(tmp_path):
    """Two watchers racing one log write exactly once: exclusive-create, the
    loser quietly keeps the first record."""
    log = tmp_path / "run.log"
    first = dict.fromkeys(exitwatch.RECORD_FIELDS)
    first["pid"] = 1
    second = dict(first)
    second["pid"] = 2

    assert exitwatch.write_record(log, first) is True
    assert exitwatch.write_record(log, second) is False

    written = json.loads(exitwatch.exit_path(log).read_text(encoding="utf-8"))
    assert written["pid"] == 1


def test_load_exit_reads_the_record_and_tolerates_absence(tmp_path):
    log = tmp_path / "run.log"
    assert exitwatch.load_exit(log) is None                    # nothing written
    exitwatch.exit_path(log).write_text("not json{", encoding="utf-8")
    assert exitwatch.load_exit(log) is None                    # malformed is absent
    assert exitwatch.load_exit(None) is None
    other = tmp_path / "other.log"
    exitwatch.write_record(other, {"pid": 7, "exit_code": 5})
    assert exitwatch.load_exit(other)["exit_code"] == 5


def test_spawn_detaches_a_python_watcher_with_pid_and_log(tmp_path):
    calls = []
    ok = exitwatch.spawn(4242, tmp_path / "run.log",
                         popen=lambda argv, **kw: calls.append((argv, kw)))
    assert ok is True
    argv, kwargs = calls[0]
    assert argv[1:3] == ["-m", "directive_queue_mcp.exitwatch"]
    assert "4242" in argv and str(tmp_path / "run.log") in argv
    assert kwargs["stdin"] is not None                          # DEVNULL: never inherits
    if kwargs.get("creationflags"):
        assert kwargs["creationflags"]                          # detached on Windows
    else:
        assert kwargs["start_new_session"] is True


@pytest.mark.windows_only(reason="Windows creationflags")
def test_spawn_uses_create_no_window_without_detached_process(tmp_path):
    """uv's venv trampoline spawns the real python as a child; DETACHED_PROCESS leaves it no console, so that grandchild pops a visible one."""
    calls = []
    exitwatch.spawn(4242, tmp_path / "run.log",
                    popen=lambda argv, **kw: calls.append((argv, kw)))
    flags = calls[0][1]["creationflags"]
    assert flags & subprocess.CREATE_NO_WINDOW
    assert not flags & subprocess.DETACHED_PROCESS


def test_spawn_returns_false_when_the_record_already_exists(tmp_path):
    """A second dispatch leg reusing the log does not spawn a second watcher:
    the first record is the exit story."""
    log = tmp_path / "run.log"
    exitwatch.write_record(log, dict.fromkeys(exitwatch.RECORD_FIELDS))
    assert exitwatch.spawn(4242, log, popen=lambda *a, **kw: None) is False


def test_spawn_never_raises_on_a_popen_failure(tmp_path):
    def boom(argv, **kw):
        raise OSError("no spawn")
    assert exitwatch.spawn(4242, tmp_path / "run.log", popen=boom) is False


def test_main_writes_the_record_even_when_watch_itself_failed(tmp_path, monkeypatch):
    """The watcher process's job is one file; a crash before any probe still
    writes the open_error record, so 'no .exit.json' stays meaningful."""
    def boom(*a, **kw):
        raise RuntimeError("watcher died")
    monkeypatch.setattr(exitwatch, "watch", boom)
    log = tmp_path / "run.log"

    assert exitwatch.main(["--pid", "4242", "--log", str(log)]) == 0
    record = exitwatch.load_exit(log)
    assert record["open_error"] == "watcher crashed before any probe"


def test_a_windows_dispatch_watch_holds_the_priority_ceiling_for_the_run(tmp_path, monkeypatch):
    """The watcher lasts exactly as long as the dispatched tree it watches, so
    it is the recurring post-launch enforcement point for a run that relaunches
    through uv and fans xdist workers out later."""
    class FakeEnforcer:
        def __init__(self):
            self.started = []
            self.finished = 0
            self.scans = 2
            self.capped = 1

        def start(self, pid):
            self.started.append(pid)

        def finish(self):
            self.finished += 1

    fake = FakeEnforcer()
    monkeypatch.setattr(exitwatch, "_priority_enforcer", lambda: fake)
    record = exitwatch.watch(4242, tmp_path / "run.log", platform="nt",
                             win32=_win(), free_ram=lambda: 1.0,
                             enforce_priority=True)
    assert record["exit_code"] == 0xC0000017
    assert record["priority_scans"] == 2 and record["priority_capped"] == 1
    assert fake.started == [4242] and fake.finished == 1


def test_the_priority_enforcer_is_not_started_without_the_opt_in(tmp_path, monkeypatch):
    def forbidden():
        raise AssertionError("ordinary record-shape tests do not need enforcement")
    monkeypatch.setattr(exitwatch, "_priority_enforcer", forbidden)
    record = exitwatch.watch(4242, tmp_path / "run.log", platform="posix",
                             probe=lambda pid: (_ for _ in ()).throw(ProcessLookupError(pid)),
                             sleep=lambda s: None, free_ram=lambda: 1.0)
    assert record["pid"] == 4242


def test_main_opts_the_watcher_into_priority_enforcement(tmp_path, monkeypatch):
    seen = {}

    def fake_watch(pid, log, **kw):
        seen.update(kw)
        return dict.fromkeys(exitwatch.RECORD_FIELDS)

    monkeypatch.setattr(exitwatch, "watch", fake_watch)
    assert exitwatch.main(["--pid", "4242", "--log", str(tmp_path / "run.log")]) == 0
    assert seen["enforce_priority"] is True


def test_describe_renders_the_evidence_line():
    line = exitwatch.describe({"pid": 1, "exit_code": 0xC0000017,
                               "exited_at": "2026-09-29T02:55:31",
                               "peak_working_set_mb": 6140,
                               "free_ram_gb_at_death": 1.9})
    assert line == ("process exited 0xC0000017 at 02:55:31 "
                    "(peak 6140 MB RSS, 1.9 GB RAM free)")


def test_describe_reports_the_open_failure():
    line = exitwatch.describe({"pid": 9, "open_error": "OpenProcess failed (error 87)"})
    assert "could not open pid 9" in line


def test_describe_carries_the_priority_enforcement_counts():
    line = exitwatch.describe({"pid": 1, "exit_code": 0,
                               "priority_scans": 12, "priority_capped": 3})
    assert "priority cap 3 demoted/12 scans" in line


def test_describe_omits_what_the_record_does_not_hold():
    assert exitwatch.describe({"pid": 1, "exit_code": 0}) == "process exited 0x00000000"
    assert exitwatch.describe({"pid": 1}) == "process exited"


def test_evidence_line_is_none_without_a_record(tmp_path):
    assert exitwatch.evidence_line(tmp_path / "run.log") is None
    assert exitwatch.evidence_line(None) is None
