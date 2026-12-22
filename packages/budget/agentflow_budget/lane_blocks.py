"""Per-lane provider-limit blocks (LIM-2), <state_dir>/limits/lane_blocks.json.

docs/directives/Lane_Limit_Detection_And_Backoff_Directive.md. A sibling of
state.json, never inside it: the tick holds state.json under its lock and the
dispatcher writes this from the queue MCP process. Written atomically with
free/limits.py's temp-file + os.replace pattern. A lane is provider + model
class: "devin:free", "devin:paid", "claude".

    {"devin:free": {"blocked_until": iso, "reason": kind, "reset_source": str,
                    "consecutive": 0, "probe": null, "notified": null,
                    "history": [{"at", "run", "time_to_limit_s",
                                 "runs_today_on_lane"}, ...]}}

Nothing here reads the clock or deletes history. A corrupt file is moved aside,
never overwritten in place; an unreadable one is left alone.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .lane_limit import DEFAULT_CAP_MIN, LimitEvent

STORE_DIR = "limits"
STORE_FILE = "lane_blocks.json"
HISTORY_KEEP = 20
#: [limits] lane_default_backoff_min's default: the block for an unparsed reset.
DEFAULT_BACKOFF_MIN = 30
#: An unparsed reset never blocks longer than this, whatever the config says.
MAX_DEFAULT_BACKOFF_MIN = 360
#: Nothing is written or honoured further out than this: never 24 h.
MAX_BLOCK_MIN = 23 * 60
#: A free-model limit states its own reset and has been seen past the 6 h cap
#: (8 h 25 m, 2026-12-01): clamping it reopened a lane the provider still held.
FREE_MODEL_KIND = "free_model_rate_limit"
FREE_MODEL_CAP_MIN = 12 * 60


def store_path(state_dir) -> Path:
    return Path(state_dir) / STORE_DIR / STORE_FILE


def lane_name(provider: str, free: bool) -> str:
    if provider == "devin":
        return "devin:free" if free else "devin:paid"
    return provider


def _minutes(value, default: float, ceiling: float) -> float:
    """A configured minute count: a positive number capped at `ceiling`, else
    the default - a bad value never lengthens a block."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        value = default
    return min(float(value), float(ceiling))


def _when(value) -> datetime | None:
    """An aware datetime from a stored ISO string; None for anything else."""
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def block_until(event: LimitEvent, at: datetime, default_min=DEFAULT_BACKOFF_MIN,
                cap_min=DEFAULT_CAP_MIN) -> tuple[datetime, str]:
    """(blocked_until, reset_source) for one death at `at`: the provider's reset
    clamped to the cap, or the bounded default when none was parsed."""
    cap = _minutes(cap_min, DEFAULT_CAP_MIN, MAX_BLOCK_MIN)
    if event.reset_at is None:
        wait = _minutes(default_min, DEFAULT_BACKOFF_MIN,
                        min(cap, MAX_DEFAULT_BACKOFF_MIN))
        return at + timedelta(minutes=wait), "default"
    # a cap configured below the default is a deliberate tightening: it stands
    if event.kind == FREE_MODEL_KIND and cap == DEFAULT_CAP_MIN:
        cap = max(cap, FREE_MODEL_CAP_MIN)
    return min(event.reset_at, at + timedelta(minutes=cap)), event.reset_source


def load(state_dir) -> tuple[dict, str | None]:
    """(store, problem). A missing file is an empty store with no problem;
    "unreadable: ..." or "corrupt: ..." come with an empty store."""
    try:
        data = json.loads(store_path(state_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return {}, f"unreadable: {exc}"
    except (ValueError, RecursionError) as exc:
        return {}, f"corrupt: {exc}"
    if not isinstance(data, dict):
        return {}, "corrupt: not an object"
    return data, None


def _save(state_dir, data: dict) -> None:
    path = store_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def record(state_dir, lane: str, event: LimitEvent, now: datetime,
           time_to_limit_s: float | None, *, run: str = "", runs_today: int = 0,
           default_min=DEFAULT_BACKOFF_MIN, cap_min=DEFAULT_CAP_MIN) -> dict | None:
    """Write one death to its lane. `now` is the death time; `run` names the
    dead run (its log file), so both death paths recording it make one block and
    one history row. A block is only ever extended, never shortened.

    Returns {"lane", "until", "reset_source", "new"}; None when the store could
    not be read or written - the caller must then not act as if it is blocked."""
    data, problem = load(state_dir)
    try:
        if problem:
            if not problem.startswith("corrupt"):
                return None
            path = store_path(state_dir)
            os.replace(path, path.with_name(f"lane_blocks.corrupt-{now:%Y%m%d_%H%M%S}.json"))
        entry = data.get(lane)
        entry = dict(entry) if isinstance(entry, dict) else {}
        history = entry.get("history")
        history = [h for h in history if isinstance(h, dict)] if isinstance(history, list) else []
        key = run or now.isoformat(timespec="seconds")
        held = _when(entry.get("blocked_until"))
        if held and held - now > timedelta(minutes=MAX_BLOCK_MIN):
            held = None                              # not a block this module wrote
        if any(h.get("run") == key for h in history):
            return {"lane": lane, "until": held, "reset_source": entry.get("reset_source"),
                    "new": False}
        until, source = block_until(event, now, default_min, cap_min)
        if held and held >= until:
            until, source = held, entry.get("reset_source") or source
        else:
            entry["reason"] = event.kind
        entry.update(blocked_until=until.isoformat(), reset_source=source)
        entry.setdefault("reason", event.kind)
        entry.setdefault("consecutive", 0)
        entry.setdefault("probe", None)
        entry.setdefault("notified", None)
        history.append({"at": now.isoformat(timespec="seconds"), "run": key,
                        "time_to_limit_s": time_to_limit_s,
                        "runs_today_on_lane": runs_today})
        entry["history"] = history[-HISTORY_KEEP:]
        data[lane] = entry
        _save(state_dir, data)
    except OSError:
        return None
    return {"lane": lane, "until": until, "reset_source": source, "new": True}


def active(state_dir, lane: str, now: datetime) -> tuple[dict | None, str | None]:
    """(block, problem) for one lane at `now`. A block lifts by itself once
    now >= blocked_until; nothing has to clear it. A store or entry that cannot
    be trusted is (None, problem): the caller admits."""
    data, problem = load(state_dir)
    if problem:
        return None, problem
    if lane not in data:
        return None, None
    entry = data[lane]
    until = _when(entry.get("blocked_until")) if isinstance(entry, dict) else None
    if until is None:
        return None, f"corrupt: no usable blocked_until for {lane}"
    if until <= now:
        return None, None
    if until - now > timedelta(minutes=MAX_BLOCK_MIN):
        return None, f"corrupt: {lane} blocked_until is more than {MAX_BLOCK_MIN} min away"
    return {"until": until, "reset_source": entry.get("reset_source"),
            "reason": entry.get("reason")}, None


def describe(lane: str, until: datetime, source: str | None, now: datetime) -> str:
    """`devin:free blocked until 10:01 (reset parsed from the provider)`."""
    local, today = until.astimezone(), now.astimezone()
    stamp = f"{local:%H:%M}" if local.date() == today.date() else f"{local:%Y-%m-%d %H:%M}"
    how = ("reset not parsed: default backoff" if source == "default"
           else "reset parsed from the provider")
    return f"{lane} blocked until {stamp} ({how})"
