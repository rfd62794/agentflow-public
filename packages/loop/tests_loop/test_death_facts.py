"""death_facts.from_exit: the exit-record facts the silent-exit signatures read.

Hermetic like the classifier's own tests: the record is a dict literal and the
tail a string literal - no `.exit.json` file, no filesystem. Each fact gets a
tripping and a non-tripping case, plus the partial-record tolerance the
directive asks for (a missing key is a falsy fact, never an exception).
"""

from agentflow_loop.death_facts import from_exit


def test_exit_code_zero_only_on_a_real_zero():
    assert from_exit({"exit_code": 0}, "tail")["exit_code_zero"] is True
    assert from_exit({"exit_code": 1}, "tail")["exit_code_zero"] is False
    assert from_exit({}, "tail")["exit_code_zero"] is False
    assert from_exit(None, "tail")["exit_code_zero"] is False


def test_exit_record_missing_only_when_there_is_none():
    assert from_exit(None, "tail")["exit_record_missing"] is True
    assert from_exit({}, "tail")["exit_record_missing"] is False
    assert from_exit({"exit_code": 0}, "tail")["exit_record_missing"] is False


def test_log_ended_midline_on_a_cut_last_line():
    # case 1's verbatim log end: mid-sentence, no terminal punctuation
    assert from_exit({}, "Let me read the remainder of `r")["log_ended_midline"] is True
    # trailing blank lines are skipped before the last line is read
    assert from_exit({}, "mid-sentence frag\n\n\n")["log_ended_midline"] is True


def test_terminal_punctuation_is_not_midline():
    for tail in ("it finished.", "it finished)", "it closed `", "| row |", "note:"):
        assert from_exit({}, tail)["log_ended_midline"] is False, tail


def test_report_words_are_not_midline():
    for tail in ("1742 passed\n", "1 failed\n", "Status row set to Review",
                 "## Report\n", "moved to Blocked", "marked Review"):
        assert from_exit({}, tail)["log_ended_midline"] is False, tail


def test_an_empty_tail_is_not_midline():
    assert from_exit({}, "")["log_ended_midline"] is False
    assert from_exit({}, "\n\n")["log_ended_midline"] is False
    assert from_exit(None, "")["log_ended_midline"] is False


def test_log_small_by_record_size_or_tail_length():
    assert from_exit({"log_bytes_at_death": 575}, "x" * 5000)["log_small"] is True
    assert from_exit({"log_bytes_at_death": 5000}, "x" * 10)["log_small"] is True
    assert from_exit({"log_bytes_at_death": 5000}, "x" * 3000)["log_small"] is False
    # a missing field is falsy, never an exception
    assert from_exit({}, "x" * 3000)["log_small"] is False
    assert from_exit(None, "x" * 3000)["log_small"] is False


def test_a_partial_record_never_raises_and_answers_all_four():
    assert from_exit(None, "") == {"exit_code_zero": False,
                                   "exit_code_sigterm": False,
                                   "exit_record_missing": True,
                                   "log_ended_midline": False,
                                   "log_small": True}
    odd = from_exit({"exit_code": "0", "log_bytes_at_death": "big"}, "tail")
    assert odd["exit_code_zero"] is False and odd["log_small"] is True
