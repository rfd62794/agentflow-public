"""Pure ranking for pipeline-v2 pool claims (§4.B point 3 of
docs/superpowers/specs/2026-09-27-pipeline-v2.md). Reuses agentflow_loop.balance.headroom's
existing formula (agents_max - agents_running); adds nothing new to measure, only a
deterministic order over installs that already publish that number.
"""
from __future__ import annotations


def claim_order(rows: list[dict]) -> list[str]:
    """rows: [{"install": str, "capacity": dict}, ...] - "capacity" is exactly the
    dict agentflow_loop.collective._capacity()/balance.local_capacity() produce
    (agents_max, agents_running, free_ram_mb, busy_until, ...), read locally for
    this install and via peers.cached()'s doc["capacity"] for every peer.

    Returns install names, best headroom first. An install whose headroom cannot
    be measured (balance.headroom returns None - a probe failed, or the field is
    simply absent) sorts after every measured install, never assumed to be zero
    or infinite. Ties (including every unmeasured install) break on install name,
    ascending - deterministic regardless of read order or a peer doc's field order.
    """
    from agentflow_loop import balance

    def key(row):
        h = balance.headroom(row.get("capacity") or {})
        return (h is None, -(h if h is not None else 0), str(row.get("install") or ""))

    return [str(r.get("install") or "") for r in sorted(rows, key=key)]


def lease_holder(row: dict) -> str | None:
    """The seam D2 (mcp-entities presence) and Overseer_Failover fill in: which
    install currently holds the cross-install lease for a claimed row, once that
    lease exists. Returns None always, today - see §3.D: the atomic push IS the
    lease until then, and nothing calls this function yet. Kept here, not in
    service.py, so the future D2 wiring touches one small file with no queue
    logic in it."""
    return None
