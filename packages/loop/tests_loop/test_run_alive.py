"""run_alive: the one seam a run record's liveness goes through.

Windows recycles pids, so a live pid number alone is not proof a recorded run
still owns it - only a matching proc_started is. Every rule below exists
because a check that cannot prove identity must read dead, never alive.
"""

from agentflow_loop.run_alive import run_alive


def test_record_without_proc_started_is_not_alive():
    # The ghost-5252 shape: the pid is live (something else owns it now) but
    # the record cannot say when its process started - not provably alive.
    alive = lambda pid, proc_started=None: True
    assert run_alive({"pid": 5252}, pid_check=alive) is False
    assert run_alive({"pid": 5252, "proc_started": None}, pid_check=alive) is False


def test_record_with_matching_start_time_is_alive():
    alive = lambda pid, proc_started=None: True
    assert run_alive({"pid": 5252, "proc_started": 1000.0}, pid_check=alive) is True


def test_record_with_recycled_pid_is_not_alive():
    # The recorded process is gone; the pid lives under a new owner whose start
    # time does not match - the checker itself says dead.
    alive = lambda pid, proc_started=None: False
    assert run_alive({"pid": 5252, "proc_started": 1000.0}, pid_check=alive) is False


def test_bad_pid_values_are_not_alive():
    alive = lambda pid, proc_started=None: True
    rec = {"pid": 1, "proc_started": 1.0}
    for bad_pid in (0, -7, None, "abc", True, 1.5, "42"):
        assert run_alive({**rec, "pid": bad_pid}, pid_check=alive) is False
    assert run_alive(None, pid_check=alive) is False
    assert run_alive({}, pid_check=alive) is False


def test_bad_start_times_are_not_alive():
    alive = lambda pid, proc_started=None: True
    for bad in (None, True, float("nan"), float("inf"), "junk", [], ""):
        assert run_alive({"pid": 1, "proc_started": bad}, pid_check=alive) is False


def test_a_numeric_string_start_time_is_usable():
    alive = lambda pid, proc_started=None: proc_started == 100.5
    assert run_alive({"pid": 1, "proc_started": "100.5"}, pid_check=alive) is True


def test_run_alive_hands_the_check_both_pid_and_start_time():
    seen = []
    run_alive({"pid": 7, "proc_started": 42.0},
              pid_check=lambda pid, started: seen.append((pid, started)) or True)
    assert seen == [(7, 42.0)]


def test_a_check_that_raises_reads_dead():
    def boom(pid, proc_started=None):
        raise OSError("no handle")
    assert run_alive({"pid": 7, "proc_started": 1.0}, pid_check=boom) is False
