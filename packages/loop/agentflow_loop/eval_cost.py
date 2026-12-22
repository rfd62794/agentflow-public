"""Eval-trial cost capture: where each evals.jsonl economics field comes from
(docs/superpowers/specs/2026-09-25-model-economics.md §3).

- `usd_marginal` is the trial's token cost at the model's listed price - what one
  more trial costs, not the subscription. Aider reports its own session cost in
  the run's log; Devin's session token rollup is priced from the models catalog;
  a Claude subscription trial is exactly 0.0.
- `quota_pct` is the share of the account's plan window the trial consumed -
  the Devin quota read before/after the run, or the Claude plan-window move
  recorded by the statusline snapshots.
- `install`/`account_label` pin which account paid.

Every reader is a seam default that returns None on any failure - unknown is a
value, never an exception inside a trial. A free variant is 0.0, which is a
different answer than None."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path


#: install.name -> the account pool the spec's §2 names ("laptop = ...(personal);
#: Tower = ...(team)"). Deliberately small and hardcoded - anything else reads
#: "unknown", never a guess. An [economics] section is Economics_Report's, not this.
ACCOUNT_LABELS = {"personal-laptop": "personal", "tower-b": "team"}


def devin_quota() -> dict | None:
    """The Devin account's quota windows right now (daily/weekly pct used), via
    the same collect_quota call `agentflow budget devin` makes. None when
    credentials or the endpoint are unreadable."""
    try:
        from agentflow_loop import eval_run
        from agentflow_budget import devin_track
        settings = eval_run._settings()
        org = (getattr(settings, "budget", None) or {}).get("devin_org_id")
        out = devin_track.collect_quota(devin_track.load_credentials(),
                                        org_id=org or None)
        return out if out.get("available") else None
    except Exception:                                                    # noqa: BLE001
        return None


def plan_window(start: datetime, end: datetime) -> float | None:
    """The Claude plan-window share the [start, end] span cost, from the
    statusline's plan-usage.jsonl: each line's five_hour/seven_day used-% read
    nearest the trial's start and end, the largest window's move is the trial's
    share. Reads only - never a fresh API poll inside a trial."""
    try:
        from agentflow_loop import eval_run
        from agentflow_budget import snapshots, statusline
        base = statusline._state_dir() or eval_run._state_dir()
        points = [(t, e) for e in snapshots.read(base / statusline.LOG_NAME)
                  if (t := snapshots._ts(e)) is not None]
    except Exception:                                                    # noqa: BLE001
        return None
    if len(points) < 2:
        return None
    before = max((p for p in points if p[0] <= start), key=lambda p: p[0],
                 default=points[0])
    after = min((p for p in points if p[0] >= end), key=lambda p: p[0],
                default=points[-1])
    if before[0] >= after[0]:
        return None
    deltas = []
    for key in ("five_hour", "seven_day"):
        a = (before[1].get(key) or {}).get("pct")
        b = (after[1].get(key) or {}).get("pct")
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            deltas.append(max(0.0, b - a))       # a reset mid-trial reads as 0
    return round(max(deltas), 4) if deltas else None


def catalog():
    """The last `agentflow models refresh` snapshot; None when missing or
    unreadable - a Devin trial then reports no marginal price."""
    try:
        from agentflow_loop import eval_run
        from agentflow_models import inventory
        return inventory.load_snapshot(eval_run._state_dir() / "models")
    except Exception:                                                    # noqa: BLE001
        return None


def install() -> str | None:
    try:
        from directive_queue_mcp import config as qconfig
        return qconfig.INSTALL_NAME or None
    except Exception:                                                    # noqa: BLE001
        return None


def now() -> datetime:
    return datetime.now().astimezone()


def quota_delta(before: dict | None, after: dict | None) -> float | None:
    """The share of a Devin plan window the span between the two reads cost:
    daily_pct/weekly_pct are 'percent used', so the trial's share is the move
    between them. A window that reset mid-trial counts 0 of that window, never
    a negative share; an unreadable endpoint leaves the whole field unknown."""
    if not before or not after:
        return None
    deltas = []
    for key in ("daily_pct", "weekly_pct"):
        if key == "daily_pct" and after.get("hide_daily_quota"):
            continue
        a, b = before.get(key), after.get(key)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            deltas.append(max(0.0, b - a))
    return round(max(deltas), 4) if deltas else None


def devin_marginal(session, model: str | None, catalog) -> float | None:
    """A Devin trial's marginal token cost: the session's token rollup (the
    response_dimensions fields beside credits/acu in sessions.metadata) priced
    at the catalog's $/1Mtok for the model it ran - the session's own model id
    wins, the config's --model is the fallback. A free variant is exactly 0.0,
    never null; an unknown model or unpriced variant is None."""
    variant = catalog.variant(getattr(session, "model", None) or model or "") \
        if catalog is not None else None
    if variant is None:
        return None
    if variant.free:
        return 0.0
    if variant.input_per_mtok is None and variant.output_per_mtok is None:
        return None
    cost = (float(getattr(session, "input_tokens", 0) or 0) * (variant.input_per_mtok or 0)
            + float(getattr(session, "output_tokens", 0) or 0) * (variant.output_per_mtok or 0)
            + float(getattr(session, "cached_input_tokens", 0) or 0)
            * (variant.cached_per_mtok or 0))
    return round(cost / 1e6, 6)


# Aider's own per-run report line, e.g.
# "Tokens: 9.9k sent, 1.1k received. Cost: $0.03 message, $0.07 session."
# The session figure is cumulative, so the last occurrence is the run's total;
# the figure can carry comma separators ("$1,234.56").
_AIDER_COST = re.compile(
    r"Cost:\s*\$([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)\s*message,\s*"
    r"\$([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)\s*session")


def aider_marginal(log_path: Path) -> float | None:
    """usd_marginal for an aider trial from aider's own report: the last
    'session' cost figure in the run's log. None when aider printed no cost
    line (a model it cannot price) - unknown is not the same as free."""
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = _AIDER_COST.findall(text)
    return float(found[-1][1].replace(",", "")) if found else None


def claude_usage(log_text: str) -> tuple[int | None, int | None, int | None]:
    """(tokens_in, tokens_out, cached_in) from a `--output-format json` envelope in a claude
    eval trial's log, or (None, None, None) when no envelope, or no `usage` object, was found -
    never 0 for a value that was simply not there."""
    try:
        from agentflow_loop import headless
        envelope = headless._envelope(log_text)
    except Exception:                                                    # noqa: BLE001
        envelope = None
    if not isinstance(envelope, dict):
        return None, None, None
    usage = envelope.get("usage")
    if not isinstance(usage, dict):
        return None, None, None

    def _int_or_none(key):
        v = usage.get(key)
        return int(v) if isinstance(v, (int, float)) else None
    return (_int_or_none("input_tokens"), _int_or_none("output_tokens"),
            _int_or_none("cache_read_input_tokens"))
