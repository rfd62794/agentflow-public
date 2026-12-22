"""Dead-session causes for a cloud run (spec 1.5).

Three causes, each a death_classifier signature on the log tail: cloud_expired
(the provider says expired), cloud_timeout (no `finished` within timeout_min
of created_at), cloud_quota (the create or a status call answers 402/429, or
its error text names a quota). mark_dead leaves the same evidence a local
pid's exitwatch leaves: one log line and `<log>.exit.json`.
"""

from __future__ import annotations

import re
from datetime import datetime

from agentflow_loop.cloud_agents.adapter import CloudHandle

CAUSES = ("cloud_expired", "cloud_timeout", "cloud_quota")

#: 402/429 as a status or in the message, or the word quota - the plan's
#: ceiling talking, never a transient retry.
_QUOTA_RE = re.compile(r"\b(?:402|429)\b|quota", re.I)


def quota_error(exc: BaseException) -> bool:
    """Is this failure the provider's quota refusing more spend?"""
    if getattr(exc, "status", 0) in (402, 429):
        return True
    return bool(_QUOTA_RE.search(str(exc)))


def mark_dead(handle: CloudHandle, cause: str, *, log_path, now: datetime,
              final_status: str | None = None) -> None:
    """(a) Append the run's last line - the `[cause]` bracket is what the
    cloud_* signatures match on the log tail. (b) Write `<log>.exit.json`
    through exitwatch.write_record (exclusive-create: the record a live pid's
    watcher may have already landed is never overwritten) with the cloud
    fields where/session_id/final_status/exited_at/cause and pid 0 - no local
    process ever existed."""
    try:
        with open(log_path, "a", encoding="utf-8") as handle_out:
            handle_out.write(
                f"cloud-devin: session {handle.session_id} ended [{cause}] "
                f"final_status={final_status or ''}\n")
    except OSError:
        pass
    from directive_queue_mcp import exitwatch
    exitwatch.write_record(log_path, {
        "pid": 0,
        "where": handle.where,
        "session_id": handle.session_id,
        "final_status": final_status,
        "exited_at": now.isoformat(timespec="seconds"),
        "cause": cause,
    })
