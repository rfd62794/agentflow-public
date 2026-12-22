"""kill._terminate re-verifies the recorded process before every terminate and force kill."""

from types import SimpleNamespace

from agentflow_loop import kill


def _seams(table, calls, flip_on_sleep=None):
    def sleep(_s):
        if flip_on_sleep:
            table.update(flip_on_sleep)

    return SimpleNamespace(
        pid_alive=lambda pid, started=None: pid in table and (started is None or abs(table[pid] - started) <= 5),
        terminate=lambda pid: calls.append(("term", pid)) or True,
        kill=lambda pid: calls.append(("kill", pid)) or True,
        sleep=sleep)


def test_a_pid_recycled_during_the_grace_wait_is_not_force_killed():
    table, calls = {7: 1.0}, []
    seams = _seams(table, calls, flip_on_sleep={7: 5000.0})
    assert kill._terminate(7, 3, seams, started=1.0) == "graceful"
    assert ("kill", 7) not in calls


def test_a_pid_that_is_not_the_recorded_process_is_not_even_asked_to_end():
    table, calls = {7: 5000.0}, []
    assert kill._terminate(7, 3, _seams(table, calls), started=1.0) == "already-dead"
    assert calls == []


def test_the_recorded_process_that_ignores_terminate_is_still_force_killed():
    table, calls = {7: 1.0}, []
    assert kill._terminate(7, 2, _seams(table, calls), started=1.0) == "forced"
    assert ("kill", 7) in calls


def test_a_legacy_record_without_a_start_time_keeps_the_pid_only_behaviour():
    table, calls = {7: 1.0}, []
    assert kill._terminate(7, 1, _seams(table, calls)) == "forced"
