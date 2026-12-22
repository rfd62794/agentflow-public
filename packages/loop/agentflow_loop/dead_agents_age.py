"""The `sweep:` line - how old the last dead-agents sweep is (audit ledger:
<state_dir>/dead-agents.jsonl, one line per pass). Read-only for beat-report
and `overseer status`; nothing here runs a sweep."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

STALE_MIN = 30


def _records(state_dir) -> list[dict]:
    """Parseable audit lines (dicts with a readable ts), oldest first."""
    from agentflow_loop import dead_agents
    try:
        text = (Path(state_dir) / dead_agents.AUDIT_NAME).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and _ts(rec) is not None:
            out.append(rec)
    return out


def _ts(rec: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(rec.get("ts") or ""))
    except ValueError:
        return None


def _age_s(now: datetime, ts: datetime) -> float:
    if (ts.tzinfo is None) != (now.tzinfo is None):
        now, ts = now.replace(tzinfo=None), ts.replace(tzinfo=None)
    return max(0.0, (now - ts).total_seconds())


def _age_minutes(rec: dict, now: datetime | None = None) -> float:
    return _age_s(now or datetime.now(), _ts(rec)) / 60.0


def _fmt(age_s: float) -> str:
    mins = int(age_s // 60)
    return (f"{mins}m" if mins < 60 else
            f"{mins // 60}h" if mins < 2880 else f"{mins // 1440}d")


def last_sweep(state_dir) -> dict | None:
    """Newest valid audit line; None on a missing/malformed file or no rows."""
    return (_records(state_dir) or [None])[-1]


def sweep_line(state_dir, now: datetime, stale_min: int = STALE_MIN) -> str:
    """`sweep: last <N>m ago (applied <M> ago|never)`; STALE past stale_min."""
    recs = _records(state_dir)
    if not recs:
        return "sweep: none recorded"
    age_s = _age_s(now, _ts(recs[-1]))
    applied = next((r for r in reversed(recs) if r.get("applied")), None)
    atext = f"{_fmt(_age_s(now, _ts(applied)))} ago" if applied else "never"
    stale = " STALE" if age_s > stale_min * 60 else ""
    return f"sweep: last {_fmt(age_s)} ago{stale} (applied {atext})"
