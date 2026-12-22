"""gate_log: one line per keyed state change, never an exception."""

from agentflow_loop import gate_log


def test_logs_on_first_state_and_on_change_only(tmp_path):
    logged = []
    assert gate_log.note(tmp_path, "k", "waiting", logged.append) is True
    assert gate_log.note(tmp_path, "k", "waiting", logged.append) is False
    assert gate_log.note(tmp_path, "k", "admitted", logged.append) is True
    assert logged == ["k: waiting", "k: admitted"]


def test_clear_lets_the_state_log_again(tmp_path):
    logged = []
    gate_log.note(tmp_path, "k", "waiting", logged.append)
    gate_log.clear(tmp_path, "k")
    gate_log.note(tmp_path, "k", "waiting", logged.append)
    assert logged == ["k: waiting", "k: waiting"]


def test_keys_are_independent(tmp_path):
    logged = []
    gate_log.note(tmp_path, "a", "x", logged.append)
    gate_log.note(tmp_path, "b", "x", logged.append)
    assert logged == ["a: x", "b: x"]


def test_an_unwritable_state_dir_still_logs_and_never_raises(tmp_path):
    logged = []
    missing = tmp_path / "no" / "such" / "dir" / "file"
    assert gate_log.note(missing, "k", "s", logged.append) is True
    assert logged == ["k: s"]
    gate_log.clear(missing, "k")                    # never raises


def test_a_corrupt_state_file_logs_again(tmp_path):
    (tmp_path / gate_log.FILE_NAME).write_text("{broken", encoding="utf-8")
    logged = []
    gate_log.note(tmp_path, "k", "s", logged.append)
    gate_log.note(tmp_path, "k", "s", logged.append)
    assert logged == ["k: s"]
