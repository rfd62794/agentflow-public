"""The `fixes-main-red:` marker parse (item 2): present, absent, malformed.
A malformed marker is never a flag - the PR verifies like an unflagged one."""

from agentflow_loop import main_red_flag


def test_a_well_formed_marker_with_a_test_node():
    text = "# Fix\n\n## Scope\n\nfixes-main-red: tests/test_x.py::test_a\n\nrest\n"
    f = main_red_flag.flag(text)
    assert f.present and not f.malformed
    assert f.target == "tests/test_x.py::test_a"
    assert main_red_flag.flagged(text) is True


def test_a_well_formed_marker_with_all():
    f = main_red_flag.flag("fixes-main-red: all\n")
    assert f.present and not f.malformed and f.target == "all"


def test_absent_marker():
    f = main_red_flag.flag("# a directive\n\nnothing flagged here\n")
    assert f == main_red_flag.Flag() and not f.present
    assert main_red_flag.flagged("no flag\n") is False


def test_an_empty_target_is_malformed():
    f = main_red_flag.flag("fixes-main-red:\n")
    assert f.present and f.malformed and f.target == ""
    assert main_red_flag.flagged("fixes-main-red:\n") is False


def test_a_bare_marker_is_malformed():
    f = main_red_flag.flag("fixes-main-red\n")
    assert f.present and f.malformed
    assert main_red_flag.flagged("fixes-main-red\n") is False


def test_two_marker_lines_are_malformed():
    text = "fixes-main-red: a\nfixes-main-red: b\n"
    f = main_red_flag.flag(text)
    assert f.present and f.malformed
    assert main_red_flag.flagged(text) is False


def test_leading_whitespace_is_tolerated():
    f = main_red_flag.flag("    fixes-main-red: tests/test_x.py::test_a\n")
    assert f.present and not f.malformed


def test_a_marker_in_prose_is_not_a_flag():
    assert not main_red_flag.flagged("the word fixes-main-red appears here\n")
