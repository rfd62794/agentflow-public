"""Bookkeeping for Flow_Tail_Guarantee's live row slices (moved out of queue.py):
the abandoned-row registries, the revocable deps wrapper and the row cost record.
"""

from __future__ import annotations

from agentflow_loop import flow_slices

#: file -> {"worker", "row_out", "row_rc", "key"} for every row abandoned at its
#: unit budget whose worker may still be running. An orphan holds an agent slot
#: until its thread ends, counts toward the orphan cap, and hands its late
#: result (e.g. a dispatch) to the next pass instead of losing it.
_ORPHANS: dict = {}   # keyed by the ring's row key, "Repo/File.md" (same file name, two repos)

#: row key -> passes left: an abandoned row's dispatch that COMPLETED late. The
#: queue may still read the row as Approved (the abandonment rolled its claim
#: back while the dispatch was in flight), so for a few passes the row is not
#: dispatched again and counts as a running agent: no double dispatch.
_LATE_DISPATCHED: dict = {}
_LATE_PASSES = 3

#: deps calls that only read: everything else is guarded once a row is revoked.
_READ_ONLY_DEPS = frozenset({"directives", "last_runs", "pid_alive",
                             "unmet", "branch_has_commits", "prefer"})
#: the ring's two head sweeps: they stay ahead of every row, starved or not.
_HEAD_SWEEPS = ("auto-approve sweep", "priority escalation sweep")


class _Revocable:
    """deps as an abandoned row's worker sees it: once the pass revokes the row
    (rc["revoked"]), any call that is not a pure read raises _Revoked - so a
    worker that hung BEFORE dispatch_txn.begin() (no marker to roll back) can
    never dispatch or write status after the pass stopped waiting for it."""

    def __init__(self, inner, rc: dict):
        self._inner, self._rc = inner, rc

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name == "service":
            return _Revocable(attr, self._rc)
        if callable(attr) and name not in _READ_ONLY_DEPS:
            def guarded(*a, **k):
                from agentflow_loop.pulse_steps.queue_row import _check_revoked
                _check_revoked(self._rc)
                return attr(*a, **k)
            return guarded
        return attr


def _record_row(state, key: str, cls: str, seconds: float, outcome: str,
                dispatched: bool) -> None:
    """A row's duration: ok runs feed the class cost (row:approved only when the
    row really dispatched, so held or gated instant rows do not dilute it); the
    row's own record keeps EVERY outcome, so a chronically hung row raises its
    own cost."""
    if outcome == flow_slices.OK:
        flow_slices.record_unit(state, "row:approved" if dispatched else "row:other",
                                seconds, outcome)
    flow_slices.record_unit(state, f"row@{key}", seconds, outcome, keep=flow_slices.ROW_KEEP)
    if outcome != flow_slices.OK:
        flow_slices.record_unit(state, cls, seconds, outcome)


def _merge_row_out(out: dict, row_out: dict) -> None:
    """Fold a finished row's private result dict into the pass's."""
    for k, v in row_out.items():
        if isinstance(v, list):
            out.setdefault(k, []).extend(v)
        elif isinstance(v, dict):
            out.setdefault(k, {}).update(v)
        else:
            out[k] = v
