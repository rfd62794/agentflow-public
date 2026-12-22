"""The rebalancer's write half (Queue_Row_Rebalancer_Directive §2.2).

Each Move from row_rebalancer.moves lands through the queue's own status path
- deps.set_status / service.set_status's Approved -> Approved reassignment
carrying the `rebalanced:` note - never by editing the directive's text. A
refused write is logged and skipped, never retried in the same pass.
"""

from __future__ import annotations


def apply_moves(found, set_status, log=None) -> tuple[list, list]:
    """(moved "repo/file", refused lines) for the moves the write accepted."""
    moved, errors = [], []
    for m in found or ():
        try:
            result = set_status(m.repo, m.file, "Approved", "Approved",
                                assigned_to=m.pool, note=m.note)
        except Exception as exc:                        # noqa: BLE001
            result = {"error": str(exc)}
        if isinstance(result, dict) and "error" in result:
            errors.append(f"{m.repo}/{m.file}: rebalance refused: {result['error']}")
            if log:
                log(errors[-1])
            continue
        moved.append(f"{m.repo}/{m.file}")
        if log:
            log(f"rebalanced {m.repo}/{m.file}: {m.note}")
    return moved, errors
