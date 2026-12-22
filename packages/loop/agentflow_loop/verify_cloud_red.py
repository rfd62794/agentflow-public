"""A non-Linux red verdict for (repo, sha) beats any Linux cloud green.

Reads the shared ledger and this install's stored records; anything that cannot
be read refuses.
"""

from __future__ import annotations

import json
from pathlib import Path

from agentflow_loop import evidence, merge_report_order, verify_reports

# Outcomes where the suite never judged the head (counts can still show it did).
_NO_VERDICT = frozenset({"moved", "expired", "died", "cloud-lost", "queue-timeout",
                         "resource-kill", "verify-error", "inconclusive"})


def _failed_counts(counts) -> bool:
    if not isinstance(counts, dict):
        return False
    return any(str(counts.get(k) or 0) != "0" for k in ("failed", "error"))


def _is_red(res: dict) -> bool:
    if _failed_counts(res.get("counts")) or res.get("new_failures"):
        return True
    outcome = str(res.get("outcome") or "")
    if outcome in _NO_VERDICT:
        return False
    return not (outcome == "safe" and res.get("safe") is True)


def _ledger_red(records, repo: str, head: str) -> str | None:
    for res in records:
        if res.get("type") != "result" or res.get("repo") != repo:
            continue
        if str(res.get("platform") or "").startswith("linux"):
            continue
        if evidence.same_head(res.get("sha") or res.get("requested_sha"), head) \
                and _is_red(res):
            return f"non-linux red result on the ledger from {res.get('install') or '?'}"
    return None


def _local_red(state_dir, repo: str, head: str) -> str | None:
    path = evidence.path_for(state_dir, repo, head)
    if path.exists():
        ev = evidence.read(repo, head, state_dir)
        if ev is None:
            return f"unreadable local evidence record: {path.name}"
        if merge_report_order.local_kind(ev) == "failed":
            return "red local verify record for this head"
    # Lane reports are filed per branch; the same sha under any name counts.
    folder = Path(state_dir) / verify_reports.DIR_NAME / repo
    for path in folder.glob(f"*@{head}.json"):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            kind = merge_report_order.lane_kind(report)
        except (OSError, ValueError, AttributeError):
            return f"unreadable stored verify report: {path.name}"
        if kind == "failed":
            return "red stored verify report for this head"
    return None


def non_linux_red(settings, ledger, repo: str, head: str) -> str | None:
    """Why a cloud green must be refused, or None when no red is on record."""
    state_dir = getattr(settings, "state_dir", None)
    if ledger is None or not state_dir:
        return "cannot check for a red verdict: no ledger or state_dir"
    try:
        return _ledger_red(ledger.read(), repo, head) \
            or _local_red(state_dir, repo, head)
    except Exception as exc:                                             # noqa: BLE001
        return f"cannot check for a red verdict (ledger/state): {type(exc).__name__}"
