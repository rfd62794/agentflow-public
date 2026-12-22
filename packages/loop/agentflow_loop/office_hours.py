"""The local busy-hours window shared by verify admission decisions.

The window is deliberately small and permissive: `[verify] office_hours` uses
the harness's existing `HH:MM-HH:MM` local-time shape, a malformed value reads
as the default 09:00-17:00, and the explicit string `off` disables the window
for an unattended machine. Every clock is injectable so tests do not depend on
the wall time of the box running them.
"""

from __future__ import annotations

from datetime import datetime

DEFAULT_WINDOW = "09:00-17:00"
DEFAULT_WORKER_FRACTION = 0.5
DEFAULT_WORKER_FLOOR = 2


def _local_now() -> datetime:
    """The module's one clock seam (tests patch this, or pass `now`)."""
    return datetime.now()


def _window(raw: str):
    """`HH:MM-HH:MM` -> (start.time(), end.time()); equal/invalid ends -> None."""
    try:
        a, b = str(raw).strip().split("-")
        start, end = (datetime.strptime(x.strip(), "%H:%M").time()
                      for x in (a, b))
        return None if start == end else (start, end)
    except (ValueError, AttributeError):
        return None


def window_for(cfg=None):
    """The configured window, defaulting permissively; None means disabled."""
    raw = DEFAULT_WINDOW
    if isinstance(cfg, dict):
        raw = cfg.get("office_hours", DEFAULT_WINDOW)
    text = str(raw or "").strip()
    if text.lower() in ("off", "disabled", "none"):
        return None
    if not text:
        text = DEFAULT_WINDOW
    return _window(text) or _window(DEFAULT_WINDOW)


def active(cfg=None, *, now=None) -> bool:
    """True when `now` (or the local clock) is inside the team window."""
    win = window_for(cfg)
    if win is None:
        return False
    try:
        moment = (now or _local_now()).time()
    except AttributeError:
        return False
    start, end = win
    return start <= moment < end if start <= end \
        else moment >= start or moment < end


def worker_cap(workers, cfg=None, *, now=None) -> int | None:
    """The busy-hours ceiling over an already-computed worker count.

    Half the count the normal headroom arithmetic produced, floored at 2 so a
    small parallel fan-out still makes progress; never above the input count.
    None outside the window means "no extra cap". `[verify]
    office_worker_fraction` and `office_worker_floor` tune the arithmetic;
    malformed values read as the defaults.
    """
    if not active(cfg, now=now):
        return None
    try:
        count = max(1, int(workers))
    except (TypeError, ValueError):
        return None
    raw_fraction = cfg.get("office_worker_fraction", DEFAULT_WORKER_FRACTION) \
        if isinstance(cfg, dict) else DEFAULT_WORKER_FRACTION
    try:
        fraction = float(raw_fraction)
        if not 0.0 < fraction <= 1.0:
            raise ValueError
    except (TypeError, ValueError):
        fraction = DEFAULT_WORKER_FRACTION
    raw_floor = cfg.get("office_worker_floor", DEFAULT_WORKER_FLOOR) \
        if isinstance(cfg, dict) else DEFAULT_WORKER_FLOOR
    try:
        floor = max(1, int(raw_floor))
    except (TypeError, ValueError):
        floor = DEFAULT_WORKER_FLOOR
    return max(1, min(count, max(floor, int(count * fraction))))
