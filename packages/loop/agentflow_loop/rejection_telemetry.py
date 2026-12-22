"""Which refused commands kill dispatched runs, counted for the doctor report.

Run records already carry refused_command; this ranks them so "what is the
sandbox rejecting most this week" is one doctor line instead of a manual dig.
Pure functions plus one thin reader over devin_cli_mcp.runs - the devin package
is optional on an install, so the import is lazy and every failure reads as
"nothing known".
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Callable
from datetime import datetime, timedelta


def normalise(command: str) -> str:
    """One counting key per command: whitespace collapsed, 80 chars max."""
    return " ".join(command.split())[:80]


def top_refused(records: Iterable[dict], *, n: int = 3, since_days: int = 7,
                now: datetime) -> list[tuple[str, int]]:
    """The n most common refused_command values started within since_days of now,
    as (command, count); ties broken alphabetically. Bad dates skip the record."""
    cutoff = now - timedelta(days=since_days)
    counts: Counter = Counter()
    for record in records:
        refused = (record.get("refused_command") or "").strip()
        if not refused:
            continue
        try:
            started = datetime.fromisoformat(record.get("started") or "")
        except (TypeError, ValueError):
            continue
        if started >= cutoff:
            counts[normalise(refused)] += 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def load_records() -> list[dict]:
    """devin_cli_mcp's run records as dicts; any failure is "no records"."""
    try:
        from devin_cli_mcp import runs
        return [r.to_dict() for r in runs.all_records()]
    except Exception:                                                   # noqa: BLE001
        return []


def doctor_rows(now: datetime | None = None,
                loader: Callable[[], list[dict]] = load_records,
                ) -> list[tuple[bool, str]]:
    """One info-only doctor row naming the week's top refused commands."""
    try:
        records = loader()
    except Exception:                                                   # noqa: BLE001
        records = []
    top = top_refused(records, now=now or datetime.now())
    if not top:
        return [(True, "rejection deaths (7d): none")]
    rendered = "; ".join(f"{command} x{count}" for command, count in top)
    return [(True, f"rejection deaths (7d): top refused: {rendered}")]
