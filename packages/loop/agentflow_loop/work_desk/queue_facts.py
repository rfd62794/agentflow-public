"""Per-repo queue facts from the workspace scan: counts by status, the Blocked rows and the
three oldest Review rows. Rows come from `seams.scan` (the queue's own scanner), grouped here
so one scan serves every repo."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path

from .model import QueueFacts


def entered_at(log, status: str, fallback_ts: float) -> float:
    """Epoch the row last entered `status` - the last `-> <status>` stamp in its status log,
    else the file's mtime. The same stamp grammar review-drain reads."""
    from agentflow_loop import scorecard
    for line in reversed(list(log or ())):
        m = scorecard._LINE_RE.match(str(line).strip().lstrip("- ").strip())
        if m and m.group("new").strip() == status:
            when = scorecard._when(m.group("at"))
            if when:
                return when.timestamp()
    return fallback_ts


def _name(row) -> str:
    return Path(str(getattr(row, "path", "") or getattr(row, "title", "?"))).stem


def group_rows(rows) -> dict[str, list]:
    """Rows keyed by repo name (case preserved as the scanner reports it)."""
    out: dict[str, list] = {}
    for row in rows:
        out.setdefault(str(getattr(row, "repo", "")), []).append(row)
    return out


def build(rows, *, now: datetime, review_days: int) -> QueueFacts:
    ts = now.timestamp()
    counts: Counter = Counter()
    blocked, review, bases = [], [], Counter()
    for row in rows:
        label = getattr(row, "queue_label", None) or "Unknown"
        counts[label] += 1
        mtime = float(getattr(row, "last_modified", ts) or ts)
        log = getattr(row, "queue_log", ()) or ()
        if label == "Blocked":
            days = (ts - entered_at(log, "Blocked", mtime)) / 86400
            blocked.append({"row": _name(row), "days": max(0, int(days))})
        elif label == "Review":
            days = (ts - entered_at(log, "Review", mtime)) / 86400
            review.append({"row": _name(row), "days": max(0, int(days))})
        if label in ("Draft", "Queued", "Approved", "In progress", "Review", "Blocked") \
                and getattr(row, "base_branch", None):
            bases[row.base_branch] += 1
    review.sort(key=lambda r: (-r["days"], r["row"]))
    blocked.sort(key=lambda r: (-r["days"], r["row"]))
    return QueueFacts(counts=dict(counts), blocked=blocked, oldest_review=review[:3],
                      old_review=sum(1 for r in review if r["days"] >= review_days),
                      base_branch=bases.most_common(1)[0][0] if bases else None)
