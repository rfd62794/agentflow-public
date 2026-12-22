"""Newest-record-wins for the dead-agents sweep.

runs.jsonl is append-only: one line per dispatch, never pruned, so a
re-dispatched row has one record per attempt. Only the newest record per
(repo, file) row says anything about the row's liveness - older lines are
"superseded": counted in the report, never judged dead, never ghosts, and
never offered to the orphan evaluation.
"""

from __future__ import annotations


def _started(rec: dict) -> str:
    return str(rec.get("started") or "")


def split_newest(records) -> tuple[list[dict], int]:
    """Group records by (repo.lower(), file.lower()) and keep the newest per
    group; returns (newest_per_row, superseded_count) in file order.
    `started` is an ISO string so a plain compare ranks it; a tie goes to
    the later line. A record with no repo or file is its own group - kept,
    never dropped."""
    recs = list(records)
    best: dict[tuple, int] = {}
    order: list[tuple] = []
    for i, rec in enumerate(recs):
        repo = str(rec.get("repo") or "").lower()
        file = str(rec.get("file") or "").lower()
        key = ("row", repo, file) if repo and file else ("solo", i)
        if key not in best:
            best[key] = i
            order.append(key)
        elif _started(rec) >= _started(recs[best[key]]):
            best[key] = i
    newest = [recs[best[k]] for k in order]
    return newest, len(recs) - len(newest)
