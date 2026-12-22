"""Shared-pid attribution (Capacity_Shared_Pid_Attribution_Directive).

Every in-process Claude subagent lease watches the session root's whole tree,
so N leases published N copies of one RSS and each ledger record carried the
whole-session peak. split_shared equal-splits the live rows, lease_extra gives
the ledger the session-delta, typical_view prices deltas and drops tagged
legacy rows, and publish_block's agents block sums to one real process.

Fakes only - synthetic dict rows and tmp_path live files, no psutil, no real
pids.
"""

import copy
import json

import pytest

from agentflow_loop import resource_sampler as rs
from agentflow_loop import resource_shared_pid as sp


def _row(pid, **over):
    row = {"key": "lease-x", "agent_kind": "claude-subagent", "repo": "R",
           "file": "d.md", "pid": pid, "rss_mb": 3458.0, "cpu_pct": 40.0,
           "peak_mb": 3867.0, "mean_mb": 3600.0, "peak_cpu": 55.0,
           "mean_cpu": 40.0, "samples": 4, "seconds": 61.0,
           "started": "2026-10-10T08:00:00", "updated": "2026-10-10T08:01:00"}
    row.update(over)
    return row


def _live(tmp_path, name, pid, **over):
    doc = _row(pid, **over)
    doc["key"] = name
    path = tmp_path / rs.LIVE_DIRNAME / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


# --- split_shared ----------------------------------------------------------------

def test_split_shared_divides_five_leases_on_one_pid_to_the_group_max():
    agents = {f"lease-{i}": _row(5108, rss_mb=3458.0 + 100 * i)
              for i in range(5)}                       # rss 3458..3858, peak 3867
    out = sp.split_shared(agents)
    for metric in ("rss_mb", "peak_mb", "mean_mb", "cpu_pct", "peak_cpu",
                   "mean_cpu"):
        group_max = max(agents[k][metric] for k in agents)
        total = sum(out[k][metric] for k in out)
        assert total == pytest.approx(group_max)
        assert total <= group_max + 1e-9               # never exceeds it (1 ulp)
    for k, row in out.items():
        assert row["shared_pid"] == 5108 and row["shared_with"] == 5
        assert row["rss_mb"] == pytest.approx(3858.0 / 5)


def test_split_shared_leaves_a_lone_row_and_the_input_untouched():
    row = _row(5108)
    agents = {"lease-1": row, "devin-9": _row(4242)}
    snapshot = copy.deepcopy(agents)
    out = sp.split_shared(agents)
    assert agents == snapshot                          # input never mutated
    for key in agents:
        assert out[key] == snapshot[key]               # groups of 1: no new keys
        assert "shared_pid" not in out[key]
        assert "shared_with" not in out[key]


def test_split_shared_passes_rows_without_an_int_pid_through():
    agents = {"a": _row("not-a-pid"), "b": {"no_pid": True}}
    out = sp.split_shared(agents)
    assert out["a"] == agents["a"] and out["b"] == agents["b"]


# --- lease_extra -------------------------------------------------------------------

def test_lease_extra_is_none_for_other_kinds_and_non_lease_keys(tmp_path):
    assert sp.lease_extra(tmp_path, "lease-a", 5108, "devin",
                          [100.0, 200.0]) is None
    assert sp.lease_extra(tmp_path, "9", 5108, "claude-subagent",
                          [100.0, 200.0]) is None


def test_lease_extra_delta_is_the_growth_over_the_first_sample(tmp_path):
    extra = sp.lease_extra(tmp_path, "lease-a", 5108, "claude-subagent",
                           [100.0, 250.0, 200.0])
    assert extra == {"basis": "session-delta", "delta_mb": 150.0}
    flat = sp.lease_extra(tmp_path, "lease-a", 5108, "claude-subagent",
                          [100.0, 100.0])
    assert flat["delta_mb"] == 0.0                     # no growth
    shrinking = sp.lease_extra(tmp_path, "lease-a", 5108, "claude-subagent",
                               [250.0, 100.0])
    assert shrinking["delta_mb"] == 0.0                # clamps at 0
    empty = sp.lease_extra(tmp_path, "lease-a", 5108, "claude-subagent", [])
    assert empty["delta_mb"] == 0.0


def test_lease_extra_marks_shared_pid_when_another_live_row_has_it(tmp_path):
    # Only the lease's OWN live file on the pid: not shared (the caller's row
    # is still on disk when watch asks).
    _live(tmp_path, "lease-a", 5108)
    solo = sp.lease_extra(tmp_path, "lease-a", 5108, "claude-subagent", [1.0])
    assert "shared_pid" not in solo
    # A second live row on the same pid makes it shared.
    _live(tmp_path, "lease-b", 5108)
    extra = sp.lease_extra(tmp_path, "lease-a", 5108, "claude-subagent",
                           [100.0, 200.0])
    assert extra["shared_pid"] is True


# --- typical_view --------------------------------------------------------------------

def test_typical_view_drops_tagged_legacy_rows_and_prices_deltas():
    legacy = {"agent_kind": "claude-subagent", "shared_pid": True,
              "peak_mb": 3047.0}
    delta = {"agent_kind": "claude-subagent", "basis": "session-delta",
             "delta_mb": 150.0, "peak_mb": 3047.0, "peak_cpu": 30.0}
    devin = {"agent_kind": "devin", "peak_mb": 800.0}
    out = sp.typical_view([legacy, delta, devin])
    assert len(out) == 2                               # tagged legacy dropped
    view = out[0]
    assert view["peak_mb"] == 150.0 and view["peak_cpu"] is None
    assert view is not delta and delta["peak_mb"] == 3047.0  # a copy, no mutation
    assert out[1] is devin                             # other kinds pass through


def test_typical_cost_prices_deltas_not_the_session_peak():
    records = []
    for i in range(14):                                # repaired legacy rows
        records.append({"agent_kind": "claude-subagent", "shared_pid": True,
                        "peak_mb": 3047.0 + i, "peak_cpu": 30.0, "exit": 0})
    deltas = [40.0, 55.0, 60.0, 70.0, 80.0, 90.0]
    for d in deltas:                                   # the new delta records
        records.append({"agent_kind": "claude-subagent",
                        "basis": "session-delta", "delta_mb": d,
                        "peak_mb": 3047.0, "peak_cpu": 30.0, "exit": 0})
    cost = rs.typical_cost(records, "claude-subagent")
    assert cost["n"] == 6
    assert cost["peak_mb"] == 90.0                     # p90 of the deltas
    assert cost["peak_mb"] != 3047.0                   # the whole-session peak is gone
    assert cost["peak_cpu"] is None                    # whole-process CPU is not the lease's


# --- publish_block -------------------------------------------------------------------

def test_publish_block_shared_rows_sum_to_the_process_reading(tmp_path):
    for name in ("lease-a", "lease-b", "lease-c"):
        _live(tmp_path, name, 5108, rss_mb=3000.0)
    _live(tmp_path, "devin-9", 4242, rss_mb=800.0)
    block = rs.publish_block(tmp_path)
    shared = [block["agents"][k] for k in ("lease-a", "lease-b", "lease-c")]
    assert sum(r["rss_mb"] for r in shared) <= 3000.0
    for r in shared:
        assert r["shared_pid"] == 5108 and r["shared_with"] == 3
        assert r["rss_mb"] == pytest.approx(1000.0)
    assert "shared_pid" not in block["agents"]["devin-9"]
