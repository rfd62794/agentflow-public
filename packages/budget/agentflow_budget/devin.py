"""Devin usage reader: runs.jsonl and the run logs it points to.

`pid_alive`, `log_mtime` and `read_tail` are passed in, so tests never touch
processes or files outside `tmp_path`.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from .claude import Limit, reset_from_text

# Billing/quota-error phrasing only. Bare "rate limit"/"quota" are excluded on
# purpose: run logs end in the agent's own report prose, where third-party API
# limits get mentioned ("hit Slack's Tier-3 rate limit") — a false match pauses
# unattended dispatch for 24 h with reset unknown, which already happened once
# (2026-09-21). A real limit missed here just fails the next run instead.
LIMIT_PATTERNS = ("rate limit exceeded", "rate limit reached", "usage limit",
                  "quota exceeded", "quota exhausted", "out of credits",
                  "insufficient credits", "credit balance")

# A "still running" run whose log has not been touched this long is a recycled
# pid, not a live run — Windows reuses pids freely, and pid_alive cannot tell a
# Realtek service from a dispatch. Cap its minutes at the last write instead of
# letting them accrue forever.
RUNNING_STALE_AFTER = timedelta(minutes=60)


def _records(runs_file: Path) -> list[dict]:
    try:
        text = Path(runs_file).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _started(rec: dict) -> datetime | None:
    """`started` is naive local time: attach the local zone with .astimezone()."""
    try:
        return datetime.fromisoformat(rec["started"]).astimezone()
    except (KeyError, TypeError, ValueError):
        return None


def usage(runs_file: Path, now: datetime, pid_alive, log_mtime) -> dict:
    """Only records whose agent is a devin ("devin", "devin-tower", ...). A run's
    minutes: from started to now while pid_alive(pid) and its log is still fresh
    (or unreadable); otherwise to log_mtime(log) (None or unreadable -> 0
    minutes). today = since local midnight, week = since Monday 00:00 local.
    Missing file -> zeros."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = midnight - timedelta(days=now.weekday())
    out = {"runs_today": 0, "minutes_today": 0.0, "runs_week": 0,
           "minutes_week": 0.0, "running": 0}
    for rec in _records(runs_file):
        if not str(rec.get("agent") or "").startswith("devin"):
            continue
        start = _started(rec)
        if start is None:
            continue
        try:
            end = log_mtime(rec.get("log"))
        except Exception:
            end = None
        # A live pid only counts as running while its log is still being
        # written (or cannot be read at all); a stale log means the pid was
        # recycled and the run actually ended at that last write.
        if pid_alive(rec.get("pid")) and (
                end is None or now - end <= RUNNING_STALE_AFTER):
            minutes = max(0.0, (now - start).total_seconds() / 60)
            out["running"] += 1
        else:
            minutes = (0.0 if end is None
                       else max(0.0, (end - start).total_seconds() / 60))
        if start >= midnight:
            out["runs_today"] += 1
            out["minutes_today"] += minutes
        if start >= monday:
            out["runs_week"] += 1
            out["minutes_week"] += minutes
    return out


def limits(runs_file: Path, since: datetime, read_tail) -> list[Limit]:
    """For devin runs started at or after since: read_tail(log) (the last 2000
    characters, '' if unreadable); if it contains any LIMIT_PATTERNS
    (case-insensitive), a Limit with kind "devin", ts = the run's start,
    reset_at from "resets <when>" as in parse_limit when present, else None."""
    out: list[Limit] = []
    for rec in _records(runs_file):
        if rec.get("agent") != "devin":
            continue
        start = _started(rec)
        if start is None or start < since:
            continue
        try:
            tail = read_tail(rec.get("log")) or ""
        except Exception:
            tail = ""
        if any(p in tail.lower() for p in LIMIT_PATTERNS):
            out.append(Limit(ts=start, kind="devin",
                             reset_at=reset_from_text(tail, start), text=tail))
    return out
