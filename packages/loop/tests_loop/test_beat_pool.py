"""`beat_pool.pooled` (the beat digest's per-repo pool): rows fanned out under
one shared monotonic deadline. All-or-nothing: an unfinished row at the
deadline raises TimeoutError, a row whose fn raised re-raises that error.
Hangs are a `threading.Event` that is set in `finally` - never a real sleep.
"""

import threading
import time

import pytest

from agentflow_loop import beat_pool


def test_empty_rows_return_an_empty_dict_without_calling_fn():
    calls = []
    out = beat_pool.pooled([], lambda row: calls.append(row), "phase",
                           end=time.monotonic() + 5, workers=2, budget_s=5)
    assert out == {}
    assert calls == []


def test_a_deadline_already_spent_raises_timeout_before_any_row_runs():
    calls = []
    with pytest.raises(TimeoutError, match="0 of 2 repos finished"):
        beat_pool.pooled([{"name": "a"}, {"name": "b"}],
                         lambda row: calls.append(row), "phase",
                         end=time.monotonic() - 1, workers=2, budget_s=5)
    assert calls == []


def test_results_are_keyed_by_row_name_in_rows_order():
    rows = [{"name": "b"}, {"name": "a"}, {"name": "c"}]
    out = beat_pool.pooled(rows, lambda row: row["name"].upper(), "phase",
                           end=time.monotonic() + 5, workers=2, budget_s=5)
    assert out == {"b": "B", "a": "A", "c": "C"}
    assert list(out) == ["b", "a", "c"]


def test_a_row_that_raises_re_raises_its_error():
    def fn(row):
        if row["name"] == "bad":
            raise ValueError("boom")
        return row["name"]

    rows = [{"name": "ok"}, {"name": "bad"}]
    with pytest.raises(ValueError, match="boom"):
        beat_pool.pooled(rows, fn, "phase",
                         end=time.monotonic() + 5, workers=2, budget_s=5)


def test_a_hung_row_at_the_deadline_raises_timeout_naming_the_finished_count():
    never = threading.Event()

    def fn(row):
        if row["name"] == "stuck":
            never.wait()
        return row["name"]

    rows = [{"name": "ok"}, {"name": "stuck"}]
    try:
        with pytest.raises(TimeoutError,
                           match="phase: 1 of 2 repos finished"):
            beat_pool.pooled(rows, fn, "phase",
                             end=time.monotonic() + 0.3, workers=2,
                             budget_s=0.3)
    finally:
        never.set()
