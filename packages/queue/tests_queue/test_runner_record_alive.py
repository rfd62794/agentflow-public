"""runner.record_alive: a run record without a start time is trusted by pid only while it is
young - Windows reuses pids, and days-old records read as live (laptop relay #61)."""

from datetime import datetime

from directive_queue_mcp import runner

NOW = datetime(2026, 9, 24, 21, 0)


def live(pid, proc_started=None):
    return pid == 7


def test_a_verified_record_is_alive_whatever_its_age():
    rec = {"pid": 7, "started": "2026-09-20T10:00:00", "proc_started": 123.0}
    assert runner.record_alive(rec, live, NOW)


def test_an_unverified_record_is_alive_only_while_young():
    young = {"pid": 7, "started": "2026-09-24T18:00:00"}
    old = {"pid": 7, "started": "2026-09-23T10:00:00"}
    assert runner.record_alive(young, live, NOW)
    assert not runner.record_alive(old, live, NOW)            # a reused pid, not a run


def test_a_dead_or_broken_record_is_not_alive():
    assert not runner.record_alive({"pid": 8, "started": "2026-09-24T20:00:00"}, live, NOW)
    assert not runner.record_alive({"pid": "x"}, live, NOW)
    assert not runner.record_alive({"pid": 7, "started": "not a date"}, live, NOW)
