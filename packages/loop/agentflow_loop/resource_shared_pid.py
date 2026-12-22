"""Shared-pid attribution (Capacity_Shared_Pid_Attribution_Directive).

Every in-process Claude subagent lease watches the SAME process tree (the
Claude session root), so N leases published N full copies of one multi-GB RSS
and the ledger charged each lease the whole-session peak. `typical.
claude-subagent` inflated to ~3 GB on data the sampler itself wrote.

The fix lives here, at attribution time, not in who is watched:

- `split_shared` equal-splits publish_block's live rows per pid group, so the
  summed attribution over a pid never exceeds the group max - a reading of the
  one real process.
- `lease_extra` gives a lease's ledger record `basis: session-delta` and
  `delta_mb` (its growth over the session baseline it started from), plus
  `shared_pid` when another live row carries the same pid.
- `typical_view` is the record list `typical_cost` prices: delta rows count at
  their delta, tagged legacy whole-process rows drop out, every other kind is
  byte-for-byte as before.
- `note` is the hold-message suffix naming the shared group.

Telemetry posture, same as the parent module: a failed live-dir read costs
the note or the tag, never the record.
"""

from __future__ import annotations

import math

from agentflow_loop.resource_sampler_io import _live_dir, _read_live

#: The live-row metrics a shared group equal-splits.
_SPLIT_METRICS = ("rss_mb", "peak_mb", "mean_mb", "cpu_pct", "peak_cpu",
                  "mean_cpu")


def _int_pid(row) -> int | None:
    """The row's pid when it is a real int; None for missing/non-int/bool."""
    pid = row.get("pid") if isinstance(row, dict) else None
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    return pid


def split_shared(agents: dict) -> dict:
    """agents = publish_block's {key: live row}. Group rows by `pid`. For a
    group of n >= 2 rows, take each metric as the GROUP MAX (the best reading
    of the one real process) divided by n, for rss_mb, peak_mb, mean_mb,
    cpu_pct, peak_cpu, mean_cpu. Add to each shared row "shared_pid": <pid>,
    "shared_with": n. A group of 1 is returned untouched (no new keys). Rows
    without an int pid pass through. Returns a NEW dict; never mutates the
    input."""
    groups: dict[int, list] = {}
    for key, row in (agents or {}).items():
        pid = _int_pid(row)
        if pid is not None:
            groups.setdefault(pid, []).append(key)
    out = dict(agents or {})
    for pid, keys in groups.items():
        n = len(keys)
        if n < 2:
            continue
        shares = {}
        for metric in _SPLIT_METRICS:
            vals = [float(out[k][metric]) for k in keys
                    if isinstance(out[k].get(metric), (int, float))
                    and not isinstance(out[k].get(metric), bool)]
            if vals:
                # Floor, never round up: the summed shares must stay a lower
                # bound of the one real process reading, not drift above it.
                shares[metric] = math.floor(max(vals) / n * 10) / 10
        for k in keys:
            row = dict(out[k])
            row.update(shares)
            row["shared_pid"] = pid
            row["shared_with"] = n
            out[k] = row
    return out


def _another_live_row_shares(state_dir, key, pid) -> bool:
    """True when a live row OTHER than `key`'s own file carries `pid`."""
    try:
        target = int(pid)
    except (TypeError, ValueError):
        return False
    for path in _live_dir(state_dir).glob("*.json"):
        if path.stem == str(key):
            continue
        if _int_pid(_read_live(path)) == target:
            return True
    return False


def lease_extra(state_dir, key, pid, agent_kind, rss_series) -> dict | None:
    """None unless agent_kind == "claude-subagent" and str(key).startswith(
    "lease-"). Else {"basis": "session-delta", "delta_mb": round(max(0.0,
    max(rss) - rss[0]), 1)} (0.0 for an empty series) plus "shared_pid": True
    when at least one OTHER live file in the live dir carries the same pid.
    Reads the live dir through resource_sampler_io._live_dir/_read_live; any
    failure returns just the basis/delta (never raises)."""
    if agent_kind != "claude-subagent" or not str(key).startswith("lease-"):
        return None
    try:
        series = [float(v) for v in rss_series or []]
        delta = max(0.0, (max(series) - series[0]) if series else 0.0)
    except Exception:                                                    # noqa: BLE001
        delta = 0.0
    extra = {"basis": "session-delta", "delta_mb": round(delta, 1)}
    try:
        if _another_live_row_shares(state_dir, key, pid):
            extra["shared_pid"] = True
    except Exception:                                                    # noqa: BLE001
        pass
    return extra


def typical_view(records: list[dict]) -> list[dict]:
    """The records `typical_cost` should see. A record with "delta_mb" is
    returned as a COPY with peak_mb = delta_mb and peak_cpu = None (whole-
    process CPU is not the lease's). A record with "shared_pid": true and NO
    delta_mb is dropped. Everything else passes through unchanged, so every
    other kind (devin, claude, free, verify-suite) is byte-for-byte as
    before."""
    out = []
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        if rec.get("delta_mb") is not None:
            view = dict(rec)
            view["peak_mb"] = view["delta_mb"]
            view["peak_cpu"] = None
            out.append(view)
        elif not rec.get("shared_pid"):
            out.append(rec)
    return out


def note(state_dir) -> str:
    """Reads the live dir, groups rows by pid, and for the largest group with
    n >= 2 returns f" ({n} leases share pid {pid}, counted once)"; "" when
    there is no such group, no `state_dir`, or any error."""
    try:
        if not state_dir:
            return ""
        groups: dict[int, int] = {}
        for path in _live_dir(state_dir).glob("*.json"):
            pid = _int_pid(_read_live(path))
            if pid is not None:
                groups[pid] = groups.get(pid, 0) + 1
        shared = sorted(((n, pid) for pid, n in groups.items() if n >= 2),
                        reverse=True)
        if not shared:
            return ""
        n, pid = shared[0]
        return f" ({n} leases share pid {pid}, counted once)"
    except Exception:                                                    # noqa: BLE001
        return ""
