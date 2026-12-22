"""Read + summarize the beat ledger (Deterministic_Overseer_P0_Measure). Pure
functions over an injected record list and an injected `now` - no file writes,
no CLI concerns: `beat_ledger.py` writes, `cli_commands/beat_ledger.py` prints.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop.beat_ledger import LEDGER_FILE


def read(state_dir) -> list[dict]:
    """Every well-formed line of the ledger. A corrupt line is skipped; a
    missing file reads as []."""
    try:
        text = (Path(state_dir) / LEDGER_FILE).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue                                     # corrupt: skipped
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _ts(rec) -> datetime | None:
    """The record's ts, naive read as local. None when it cannot parse - such a
    record belongs to no window (the counts would silently lie)."""
    try:
        t = datetime.fromisoformat(str(rec.get("ts") or ""))
    except ValueError:
        return None
    return t.astimezone() if t.tzinfo is None else t


def summarize(records, *, days: int, now: datetime) -> dict:
    """The windowed measurement: beats, empty ratio, model turns, the mean
    context size a turn re-reads, and what triggered the non-empty beats."""
    if now.tzinfo is None:
        now = now.astimezone()
    cutoff = now - timedelta(days=days)
    window = [r for r in records
              if (t := _ts(r)) is not None and t >= cutoff]
    beats = len(window)
    empty = sum(1 for r in window if r.get("kind") == "digest-empty")
    model = [r for r in window if r.get("model_turn")]
    tok = [r["tokens"] for r in model
           if isinstance(r.get("tokens"), int) and r["tokens"] > 0]
    return {
        "beats": beats,
        "empty": empty,
        "empty_ratio": (empty / beats) if beats else 0.0,
        "model_turns": len(model),
        "avg_tokens_per_turn": round(sum(tok) / len(tok)) if tok else None,
        "top_triggers": Counter(r["trigger"] for r in window
                                if r.get("trigger")).most_common(5),
        "by_kind": dict(Counter(str(r.get("kind") or "other") for r in window)),
        "window_days": days,
        "tokens_available": sum(1 for r in window
                                if isinstance(r.get("tokens"), int)),
    }
