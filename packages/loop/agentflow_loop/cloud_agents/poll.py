"""One poll step - pure, no loop, no sleep (spec 1.5).

The caller owns the cadence and acts on the outcome: `post_reply` is an
outcome, not a call made here - the Devin API documents no send-message
endpoint, and none is invented. One canned reply ("proceed on best judgment;
if impossible finish with result=blocked and the reason"); a second `blocked`
Blocks the row with the session URL in the note.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from agentflow_loop.cloud_agents import dead
from agentflow_loop.cloud_agents.adapter import AdapterError, CloudHandle, SessionStatus

CANNED_REPLY = ("proceed on best judgment; if impossible finish with "
                "result=blocked and the reason")


@dataclass(frozen=True)
class PollOutcome:
    kind: str                          # keep_polling | post_reply | block_row | dead | ingest
    cause: str | None = None           # a dead.CAUSES name, on kind="dead"
    status: SessionStatus | None = None  # what the provider said, for the caller


def _timed_out(handle: CloudHandle, now: datetime, timeout_min: int) -> bool:
    try:
        created = datetime.fromisoformat(str(handle.created_at)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return False
    return now.replace(tzinfo=None) - created > timedelta(minutes=timeout_min)


def poll_once(handle: CloudHandle, adapter, *, now: datetime, timeout_min: int,
              canned_reply_sent: bool) -> PollOutcome:
    """One status poll, mapped to the next action. A quota answer is
    cloud_quota; any other provider error keeps polling - the timeout bounds
    the wait the same way it bounds a slow session."""
    try:
        status = adapter.status(handle)
    except AdapterError as exc:
        if dead.quota_error(exc):
            return PollOutcome("dead", cause="cloud_quota")
        return PollOutcome("keep_polling")
    if status.state == "finished":
        return PollOutcome("ingest", status=status)
    if status.state == "expired":
        return PollOutcome("dead", cause="cloud_expired", status=status)
    if _timed_out(handle, now, timeout_min):
        return PollOutcome("dead", cause="cloud_timeout", status=status)
    if status.state == "blocked":
        return PollOutcome("block_row" if canned_reply_sent else "post_reply",
                           status=status)
    return PollOutcome("keep_polling", status=status)
