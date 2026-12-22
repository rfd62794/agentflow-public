"""Tests for the pure shorthand-path resolver."""

from __future__ import annotations

from agentflow_loop.directive_lint_path_resolve import (
    cited_as_absent,
    resolve_cited_path,
)

TRACKED = ["packages/loop/agentflow_loop/pulse_steps/queue.py", "a/b/x.py", "ab/x.py", "c/y.py", "d/y.py"]


def test_exact_match_wins():
    assert resolve_cited_path("ab/x.py", TRACKED) == "ab/x.py"


def test_unique_suffix_resolves():
    assert resolve_cited_path("pulse_steps/queue.py", TRACKED) == \
        "packages/loop/agentflow_loop/pulse_steps/queue.py"


def test_ambiguous_suffix_is_none():
    assert resolve_cited_path("y.py", TRACKED) is None


def test_non_boundary_suffix_is_none():
    assert resolve_cited_path("b/x.py", ["ab/x.py"]) is None


def test_zero_matches_is_none():
    assert resolve_cited_path("nope.py", TRACKED) is None


def test_absent_phrases_case_insensitive():
    assert cited_as_absent("Docs (documents DELETED paths: `x.py`)")
    assert not cited_as_absent("This edits `x.py`.")
