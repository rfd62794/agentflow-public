"""Tobor's free pools: OpenClaw's watchdog database, read-only."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


def status(db_path: Path, now_utc: datetime) -> list[dict]:
    """One dict per budget_limits row with window == 'day':
    {"provider", "pool", "used", "limit", "remaining", "resets_at"} where used =
    usage_events rows for that provider+pool with ts_utc >= today's 00:00 UTC,
    remaining = max(0, limit-used), resets_at = next 00:00 UTC as a local-zone
    datetime. Missing file or any sqlite error -> []."""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT provider, pool, max_requests FROM budget_limits"
                " WHERE window = 'day'"
            ).fetchall()
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            else:
                now_utc = now_utc.astimezone(timezone.utc)
            day_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
            cutoff = day_start.strftime("%Y-%m-%dT%H:%M:%S")
            resets = (day_start + timedelta(days=1)).astimezone()
            out = []
            for provider, pool, limit in rows:
                used = con.execute(
                    "SELECT COUNT(*) FROM usage_events"
                    " WHERE provider = ? AND pool = ? AND ts_utc >= ?",
                    (provider, pool, cutoff),
                ).fetchone()[0]
                out.append({"provider": provider, "pool": pool, "used": used,
                            "limit": limit, "remaining": max(0, limit - used),
                            "resets_at": resets})
            return out
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return []
