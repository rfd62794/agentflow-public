"""The harness-wide self-work ratio: how much of the harness's own dispatched time, over a
trailing window, was spent on work the harness generated for itself (backlog/propel/
re-plan/subtask policy) rather than something traceable to Robert or an open Order.

Spec: docs/superpowers/specs/2026-09-27-work-prioritization.md §6. Self-work is classified
by the directive's `Policy` queue-block row (non-null == machine-authored) - the same signal
docs/superpowers/specs/2026-09-22-priority-bands-design.md's rule 4/5 already keys off.
Cached per-tick like spend.current(): this must never rescan costs.jsonl and every peer
document on every single dispatch attempt inside one tick.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

# Same staleness bound spend.current() applies to its cached budget picture
# (spend.STATUS_MAX_AGE): fresh enough for a tick, old enough that a burst of
# dispatch attempts inside one tick rescans the ledger once, not per attempt.
STATUS_MAX_AGE = timedelta(minutes=5)
PICTURE_FILE = "self-work-status.json"


@dataclass(frozen=True)
class Picture:
    self_minutes: float
    total_minutes: float

    @property
    def share(self) -> float | None:
        """None when there is nothing measured yet - "no data" reads as "allow",
        matching every other admission probe's fail-open convention."""
        return None if self.total_minutes <= 0 else self.self_minutes / self.total_minutes


def _naive(now: datetime) -> datetime:
    """Aware -> naive local, like collective.build: every stamp this compares
    against (costs.jsonl `ended`, a peer's `updated_at`, the cache's
    `generated_at`) is written naive local."""
    return now.astimezone().replace(tzinfo=None) if now.tzinfo is not None else now


def _picture_file(settings) -> Path:
    return settings.state_dir / PICTURE_FILE


def local_picture(settings, now: datetime) -> Picture:
    """This install's own self-work minutes/total minutes over
    [harness].self_work_window_days (default 7), from costs.jsonl."""
    from directive_queue_mcp import costs, store
    window_days = float((getattr(settings, "harness", None) or {}).get(
        "self_work_window_days", 7) or 7)
    since = now - timedelta(days=window_days)
    self_min = total_min = 0.0
    for rec in costs.read(getattr(settings, "log_dir", None)):
        ended = rec.get("ended")
        try:
            ended_dt = datetime.fromisoformat(str(ended))
        except (TypeError, ValueError):
            continue
        if ended_dt.replace(tzinfo=None) < since.replace(tzinfo=None):
            continue
        minutes = rec.get("wall_minutes")
        if minutes is None:
            continue
        total_min += float(minutes)
        repo, file = str(rec.get("repo") or ""), str(rec.get("file") or "")
        if not repo or not file:
            continue
        path = Path(settings.workspace) / repo / "docs" / "directives" / file
        try:
            policy = store.read_state(path).policy
        except Exception:                                              # noqa: BLE001
            policy = None                 # an unreadable directive counts toward total
                                          # minutes but not self-work — under-counting
                                          # self-work is the safe direction to fail in
        if policy:
            self_min += float(minutes)
    return Picture(self_min, total_min)


def harness_picture(settings, now: datetime, seams=None) -> Picture:
    """This install's own picture plus every fresh peer's published self_work block
    (peers.cached, same staleness gate admission._followed_focus already applies)."""
    from agentflow_loop import peers
    local = local_picture(settings, now)
    self_min, total_min = local.self_minutes, local.total_minutes
    try:
        # admission's seams is a SimpleNamespace; a dict seams (peers' own
        # convention) works too - either may carry a `peer_docs` probe.
        probe = (seams.get("peer_docs") if isinstance(seams, dict)
                 else getattr(seams, "peer_docs", None)) or peers.cached
        entries = probe(settings, now)
    except Exception:                                                  # noqa: BLE001
        entries = []
    try:
        stale_minutes = float((getattr(settings, "collective", None) or {}).get(
            "stale_minutes") or peers.DEFAULT_STALE_MINUTES)
    except (TypeError, ValueError):
        stale_minutes = peers.DEFAULT_STALE_MINUTES
    for entry in entries or []:
        doc = entry.get("doc") if isinstance(entry, dict) else None
        if not isinstance(doc, dict):
            continue
        age = peers._age_s(doc.get("updated_at"), now)
        if age is None or age > stale_minutes * 60:
            continue                     # a stale peer document never contributes
        sw = doc.get("self_work")
        if not isinstance(sw, dict):
            continue
        try:
            self_min += float(sw.get("self_minutes") or 0.0)
            total_min += float(sw.get("total_minutes") or 0.0)
        except (TypeError, ValueError):
            continue                     # a malformed block contributes nothing
    return Picture(self_min, total_min)


def refresh(settings, now: datetime, *, seams=None) -> Picture:
    """Compute the harness picture, write the cache file, return it - spend.refresh's
    half of the idiom (the write is best-effort; a missing state_dir costs nothing)."""
    now = _naive(now)
    picture = harness_picture(settings, now, seams)
    try:
        path = _picture_file(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"generated_at": now.isoformat(),
                                    "self_minutes": picture.self_minutes,
                                    "total_minutes": picture.total_minutes}),
                        encoding="utf-8")
    except OSError:
        pass
    return picture


def current(settings, now: datetime | None = None, *, seams=None) -> Picture:
    """The latest harness picture, refreshed when older than a few minutes -
    spend.current()'s idiom exactly: a state_dir file keyed by `generated_at`,
    served as-is while younger than STATUS_MAX_AGE. admission._self_work_hold calls
    this (never harness_picture directly) so a dispatch burst inside one tick
    rescans costs.jsonl and every peer document once, not per attempt."""
    now = _naive(now or datetime.now())
    try:
        data = json.loads(_picture_file(settings).read_text(encoding="utf-8"))
        made = datetime.fromisoformat(str(data["generated_at"]))
        if now - made < STATUS_MAX_AGE:
            return Picture(float(data["self_minutes"]), float(data["total_minutes"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return refresh(settings, now, seams=seams)
