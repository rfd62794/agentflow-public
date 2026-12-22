"""The employee guard for the orphan_processes kind.

Split out of janitor.py (the 600-line ratchet). Employees are owned
factory-floor processes, never orphan residue: the janitor enumerates the same
lease registry dead-agents uses before it judges a process row, so a healthy
employee can never be swept by a future orphan rule broadening beyond
pytest/vitest.
"""

from __future__ import annotations


def live_employee_pids(settings, seams, now) -> set[int]:
    """The pids of live front-door employees, or an empty set when the
    registry cannot be read (fail open to the existing orphan rules)."""
    try:
        from agentflow_loop import employees
        return {int(row["pid"]) for row in
                employees.status_rows(settings.state_dir, seams.pid_alive, now=now)
                if row.get("live")}
    except Exception:                                                # noqa: BLE001
        return set()
