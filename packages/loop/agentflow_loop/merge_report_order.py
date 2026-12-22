"""Which verify evidence decides one head: the lane's stored report or this
install's own `agentflow verify` record (merge_defer.gather_facts).

The gate used to read the lane report first and use the local record only when
no lane report existed - so an OLDER lane report that timed out blocked a NEWER
green local verify of the same head (2026-12-03, #1145: local scoped verify
261/0 green, gate still deferred on an old lane timeout).

The rule is deliberately narrow, because both records are plain unsigned JSON
under state_dir (TODO(signed ingest), review_step.py): a hand-written local
record must never be able to LIFT a real failure. For one head sha:
- an inconclusive lane report (timeout, queue-timeout, resource kill, runner
  error) yields to a conclusive local record, in either time order - the #1145
  case this exists for;
- a FAILED lane report (not_safe / conflict) is never lifted by a local record;
  only a newer lane report (which replaces the stored one) can change it;
- a green lane report yields only to a NEWER conclusive local failure - a record
  that can only add a block;
- an integrity finding on EITHER record holds the merge whatever the age, until
  a reviewer waiver (review_step.waiver): a lane report with findings stays the
  decider; a local record with findings becomes the decider (a not-safe report
  carrying them) over any lane report, green or not;
- a record stamped later than now + a small skew is rejected outright.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agentflow_loop import evidence

#: Lane outcomes that never judged the diff (verify_reports.outcome_of).
INCONCLUSIVE = frozenset({"inconclusive", "queue-timeout", "resource-kill",
                          "verify-error"})
#: Outcomes that judged the diff and failed it; read BEFORE the timeout flags.
_FAILED_OUTCOMES = frozenset({"conflict", "not_safe"})
_SUITE_INCONCLUSIVE = ("timed_out", "verify_error", "resource_kill")
#: Clock skew tolerated before a record's stamp reads as forged-from-the-future.
FUTURE_SKEW = timedelta(minutes=5)


def _when(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def in_future(stamp, now: datetime | None = None) -> bool:
    """The stamp is later than now + FUTURE_SKEW. An unreadable or missing stamp
    is not "future" here (it is never "newer" either - see _newer)."""
    at = _when(stamp)
    return at is not None and at > (now or datetime.now(timezone.utc)) + FUTURE_SKEW


def lane_integrity(report: dict) -> list[str]:
    return [str(f) for f in (report.get("integrity") or [])]


def local_integrity(ev) -> list[str]:
    return [str(f) for f in ((ev.suite or {}).get("integrity") or [])]


def lane_kind(report: dict) -> str:
    """"safe" | "failed" | "inconclusive" for a stored lane report. A report
    with no outcome reads by its safe flag; unknown outcomes fail closed; any
    integrity finding is never "safe"."""
    outcome = str(report.get("outcome") or "")
    if outcome in _FAILED_OUTCOMES:
        return "failed"          # outcome_of gives a conflict / not_safe priority: trust it
    if outcome in INCONCLUSIVE or report.get("queue_timeout") \
            or report.get("resource_kill") or report.get("verify_error"):
        return "inconclusive"
    if lane_integrity(report):
        return "failed"
    if outcome == "safe" or (not outcome and report.get("safe") is True):
        return "safe" if report.get("safe") is True else "failed"
    return "failed"


def local_kind(ev) -> str:
    """The same three kinds for an Evidence record; an integrity finding is a
    failure (evidence.suite_is_clean reads it too)."""
    suite = dict(ev.suite or {})
    if any(suite.get(k) for k in _SUITE_INCONCLUSIVE):
        return "inconclusive"
    if local_integrity(ev):
        return "failed"
    return "safe" if evidence.suite_is_clean(suite, ev.merged_tree) else "failed"


def _newer(local_at, lane_at) -> bool:
    """The local record is strictly newer; an unreadable stamp is never newer."""
    a, b = _when(local_at), _when(lane_at)
    return a is not None and b is not None and a > b


def local_wins(report: dict, ev) -> bool:
    """True when this head's local Evidence record should decide instead of
    the stored lane report (both already for the same head, neither stamped in
    the future - the caller drops those first)."""
    if lane_integrity(report):
        return False                      # the lane's findings stand until waived
    if local_integrity(ev):
        return True                       # held whatever the age: surface the findings
    lane, local = lane_kind(report), local_kind(ev)
    if local == "inconclusive":
        return False
    if lane == "inconclusive":
        return True                       # a conclusive verdict beats no verdict
    if lane == "safe":
        return local == "failed" and _newer(ev.at, report.get("checked_at"))
    return False                          # a FAILED lane report: only a newer lane report lifts it
