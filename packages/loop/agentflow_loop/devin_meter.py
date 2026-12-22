"""The Devin meter glue: poll the account quota + sessions.db credit ledger
into <state_dir>/devin-usage.jsonl.

Split out of spend.py (the 600-line architecture cap): spend.refresh() calls
snapshot() so the spend gates always see a fresh line, and `agentflow budget
devin` calls text() for the live four-signal read. The measuring itself lives
in agentflow_budget.devin_track.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path


def _path(value) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(value))))


def sessions_db(b: dict) -> Path | None:
    """[budget] devin_sessions_db, else the Devin CLI's sessions.db under APPDATA
    (absent when APPDATA is unset - there is no default to fall back to)."""
    if b.get("devin_sessions_db"):
        return _path(b["devin_sessions_db"])
    from agentflow_budget import devin_track
    return devin_track.default_sessions_db()


def quota(b: dict) -> dict:
    """The account's live quota read (network): the quota endpoint when an
    org id is known, GetUserStatus otherwise. A seam because refresh() is
    exercised by tests that must never leave the box."""
    from agentflow_budget import devin_track
    return devin_track.collect_quota(
        devin_track.load_credentials(),
        org_id=b.get("devin_org_id") or None)


def snapshot(settings, now: datetime, seams=None) -> None:
    """Re-collect Devin's quota + sessions.db credit meter when the newest
    devin-usage.jsonl line is older than devin_track.POLL_AFTER, so report's
    spend gates always see a line inside snapshots.FRESH_AFTER. The quota read
    comes from the devin_quota seam (no seam -> quota unavailable, the local
    db still gets recorded); never raises - a gap simply leaves the run/minute
    ceilings in charge."""
    try:
        from agentflow_budget import devin_track, snapshots
        path = settings.state_dir / "devin-usage.jsonl"
        _, age = snapshots.latest(path, now)
        if age is not None and age < devin_track.POLL_AFTER:
            return
        b = settings.budget or {}
        quota_fn = (seams.get("devin_quota") if isinstance(seams, dict)
                    else getattr(seams, "devin_quota", None))
        live = quota_fn(b) if quota_fn else \
            {"available": False, "error": "no quota seam"}
        devin_track.evaluate(sessions_db(b), live, snap_path=path, now=now,
                             reserve=float(b.get("devin_quota_reserve", 0.8)),
                             heartbeat=devin_track.POLL_AFTER)
    except Exception:                                        # noqa: BLE001
        pass


def free_patterns(budget: dict) -> tuple:
    """This install's ``[budget] devin_free_models`` set (default ``swe-2-*``;
    an explicit ``[]`` means no free models - the old model-blind pause).
    policy.py holds the one definition; spend.cfg, the admission gate and
    the metered read all ask here so they can never drift apart."""
    from agentflow_budget import policy
    return policy.free_patterns(budget or {})


def is_free_model(settings, slug: str) -> bool:
    """True when ``slug`` matches this install's ``[budget] devin_free_models``
    (default ``swe-2-*``) - the policy helper with settings in hand."""
    from agentflow_budget import policy
    return policy.is_free_model(
        slug, free_patterns(getattr(settings, "budget", None) or {}))


def paid_pause_message(settings, row: dict):
    """spend.announce's Message when the devin paid lane is paused but the
    free SWE-2 lane is still open (Free_Model_Quota_Gate) - kept here so
    spend.py stays under the 600-line architecture ratchet."""
    from agentflow_loop.messages import Message, sender_of
    return Message(sender=sender_of(settings), category="alert",
                   what=f"Devin paid lane paused: {row.get('reason', '')}",
                   affects="unattended paid-model devin work waits; "
                           "free SWE-2 dispatches continue",
                   reply="it resumes itself when the budget window resets")


def text(settings, now: datetime | None = None) -> str:
    """`agentflow budget devin`: live quota + sessions.db tokens/context, one verdict.

    Sources per docs/notes/2026-09-25-devin-usage-detection-research.md: the
    account's billing/quota/usage endpoint (org id from [budget] devin_org_id,
    else read from GetUserStatus), the sessions.db rollup, and the models
    catalog snapshot for context windows. A snapshot appends to
    devin-usage.jsonl each time the numbers change."""
    from agentflow_budget import devin_track
    now = now or datetime.now().astimezone()
    b = settings.budget or {}
    try:
        from agentflow_models import inventory
        catalog = inventory.load_snapshot(settings.state_dir / "models")
    except Exception:                                        # noqa: BLE001
        catalog = None
    reserve = float(b.get("devin_quota_reserve", 0.8))
    result = devin_track.evaluate(
        sessions_db(b), quota(b), catalog=catalog,
        snap_path=settings.state_dir / "devin-usage.jsonl", now=now,
        reserve=reserve)
    rendered = devin_track.render_text(result)
    # When a quota percent is at/over the reserve the paid lane is paused but
    # the free SWE-2 lane still launches - say so under the quota read.
    quota_warnings = [w for w in result.get("warnings") or [] if "quota at" in w]
    if quota_warnings:
        from agentflow_budget import policy
        patterns = ", ".join(policy.free_patterns(b))
        rendered += (f"\n  lanes: paid PAUSED at quota reserve ({'; '.join(quota_warnings)}); "
                     f"free SWE-2 lane open ({patterns}) - "
                     "credit/run/minute ceilings still apply")
    return rendered
