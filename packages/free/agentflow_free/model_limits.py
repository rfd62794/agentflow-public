"""Adaptive per-model output, timeout and pacing limits for the free lane.

`<state_dir>/free/model_limits.json` is keyed
`"<provider>|<model>|<workload class>"`. The store carries numbers and
timestamps only - never a provider key, prompt or answer. `classify` and
`next_limits` are pure; `record` is the small composition that persists the
pure update and appends the audit ledger.
"""

from __future__ import annotations

import json
import math
import os
import random
import socket
import tempfile
import time
import urllib.error
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

STORE_FILE = "model_limits.json"
LEDGER_FILE = "model_limits.jsonl"
LOCK_FILE = "model_limits.lock"
LOCK_WAIT_S = 5.0
LOCK_STALE_S = 30.0

HARD_CEILING = 16000
FLOOR = 600
SAMPLE_WINDOW = 50

LEDGER_REASONS = frozenset({
    "truncated", "null_content", "timeout", "rate_limited", "unavailable",
    "underused", "cooled", "pinned",
})

DEFAULT_MAX_TOKENS = 2000
DEFAULT_TIMEOUT_S = 60
DEFAULT_MIN_INTERVAL_S = 0


@dataclass(frozen=True)
class Outcome:
    """The provider-call shape the adaptation consumes."""

    kind: str
    completion_tokens: int = 0
    seconds: float = 0.0
    reasoning_present: bool = False
    retry_after: float | None = None


def key_for(provider: str, model: str, workload_class: str) -> str:
    return f"{provider}|{model}|{workload_class}"


def default_entry() -> dict:
    """Safe starting limits for an unseen provider/model/workload key."""
    return {
        "max_tokens": DEFAULT_MAX_TOKENS,
        "timeout_s": DEFAULT_TIMEOUT_S,
        "min_interval_s": DEFAULT_MIN_INTERVAL_S,
        "backoff_until": None,
        "reasoning_model": False,
        "calls": 0,
        "truncations": 0,
        "null_content": 0,
        "empties": 0,
        "errors": 0,
        "p50_tokens": 0,
        "p95_tokens": 0,
        "p50_s": 0,
        "p95_s": 0,
        "last_update": None,
        "_token_samples": [],
        "_second_samples": [],
        "_ok_streak": 0,
        "_underused_streak": 0,
        "_rate_limited_streak": 0,
        "_backoff_step": 0,
    }


def _now(value=None) -> datetime:
    if value is None:
        return datetime.now().astimezone()
    if isinstance(value, datetime):
        return value.astimezone() if value.tzinfo is not None else value.astimezone()
    return datetime.now().astimezone()


def parse_dt(value) -> datetime | None:
    """An ISO timestamp as an aware datetime, or None when absent/unreadable."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone()


def load_store(state_dir) -> dict:
    """The raw entry mapping; a missing, unreadable or non-dict file is empty."""
    if state_dir is None:
        return {}
    try:
        data = json.loads((Path(state_dir) / "free" / STORE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): dict(value) for key, value in data.items() if isinstance(value, dict)}


def save_store(state_dir, data: dict) -> None:
    """Atomically replace the store, creating `<state_dir>/free` as needed.

    A failed replace (Windows holds the target briefly) is retried; the tmp
    file is always removed when the write does not land."""
    folder = Path(state_dir) / "free"
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2, sort_keys=True, default=str) + "\n")
        for attempt in range(3):
            try:
                os.replace(tmp, folder / STORE_FILE)
                return
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextmanager
def _store_lock(state_dir):
    """A per-state_dir lock file around load-modify-save. Advisory: a lock that
    cannot be taken in LOCK_WAIT_S (or a stale one) never blocks the lane."""
    path = Path(state_dir) / "free" / LOCK_FILE
    held = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                held = True
                break
            except (FileExistsError, PermissionError):  # Windows: PermissionError while another process's unlink is pending
                try:
                    if time.time() - path.stat().st_mtime > LOCK_STALE_S:
                        path.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
    except OSError:
        pass
    try:
        yield
    finally:
        if held:
            try:
                path.unlink()
            except OSError:
                pass


def append_ledger(state_dir, row: dict) -> bool:
    """Append one audit row. Advisory: False rather than raising on a bad store."""
    try:
        path = Path(state_dir) / "free" / LEDGER_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True, default=str) + "\n")
        return True
    except (OSError, TypeError, ValueError):
        return False


def pins_for(lane_cfg: dict, model: str) -> dict:
    """The owner pin for one model id from `[free.limits.models.<id>]`.

    `[free.limits]` is also the flat request-cap table, so every level is read
    defensively; a missing or non-dict value means no pin.
    """
    lane = lane_cfg if isinstance(lane_cfg, dict) else {}
    limits = lane.get("limits")
    if not isinstance(limits, dict):
        return {}
    models = limits.get("models")
    if not isinstance(models, dict):
        return {}
    raw = models.get(model)
    if not isinstance(raw, dict):
        return {}
    pins = {}
    try:
        max_tokens = int(raw["max_tokens"])
        if max_tokens > 0:
            pins["max_tokens"] = max_tokens
    except (KeyError, TypeError, ValueError):
        pass
    try:
        timeout_s = float(raw["timeout_s"])
        if timeout_s > 0:
            pins["timeout_s"] = timeout_s
    except (KeyError, TypeError, ValueError):
        pass
    return pins


def apply_pins(entry: dict, pins: dict | None) -> dict:
    out = dict(entry or {})
    for field in ("max_tokens", "timeout_s"):
        if field in (pins or {}):
            out[field] = pins[field]
    return out


def _normalise(current: dict | None) -> dict:
    out = default_entry()
    if isinstance(current, dict):
        out.update(current)
    for field in ("max_tokens", "calls", "truncations", "null_content", "empties", "errors"):
        try:
            out[field] = int(out.get(field) or 0)
        except (TypeError, ValueError):
            out[field] = int(default_entry()[field])
    for field in ("timeout_s", "min_interval_s"):
        try:
            out[field] = float(out.get(field) or 0)
        except (TypeError, ValueError):
            out[field] = float(default_entry()[field])
    for field in ("_token_samples", "_second_samples"):
        values = out.get(field)
        out[field] = list(values) if isinstance(values, list) else []
    for field in ("_ok_streak", "_underused_streak", "_rate_limited_streak", "_backoff_step"):
        try:
            out[field] = max(0, int(out.get(field) or 0))
        except (TypeError, ValueError):
            out[field] = 0
    for field in ("_token_samples", "_second_samples"):
        out[field] = [v for v in out[field]
                      if isinstance(v, (int, float)) and not isinstance(v, bool)
                      and math.isfinite(v)][-SAMPLE_WINDOW:]
    out["max_tokens"] = int(_clamp(out["max_tokens"], FLOOR, HARD_CEILING))
    out["timeout_s"] = _clamp(out["timeout_s"], 20, 300)
    out["min_interval_s"] = _clamp(out["min_interval_s"], 0, 120)
    out["reasoning_model"] = bool(out.get("reasoning_model"))
    return out


def _percentile(values, q: float):
    """Linear-interpolation quantile; None on an empty series."""
    series = sorted(float(v) for v in values)
    if not series:
        return None
    if len(series) == 1:
        return series[0]
    height = q * (len(series) - 1)
    low = int(math.floor(height))
    high = min(len(series) - 1, low + 1)
    return series[low] + (series[high] - series[low]) * (height - low)


def _number(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _refresh_percentiles(entry: dict) -> None:
    tokens = entry.get("_token_samples") or []
    seconds = entry.get("_second_samples") or []
    entry["p50_tokens"] = _percentile(tokens, 0.50) or 0
    entry["p95_tokens"] = _percentile(tokens, 0.95) or 0
    entry["p50_s"] = _percentile(seconds, 0.50) or 0
    entry["p95_s"] = _percentile(seconds, 0.95) or 0


def _retry_after(response: dict | None) -> float | None:
    if not isinstance(response, dict):
        return None
    candidates = [response.get("retry_after"), response.get("Retry-After")]
    headers = response.get("headers")
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                candidates.append(value)
    for value in candidates:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if seconds >= 0:
            return seconds
    return None


def classify(response: dict | None, http_status: int | None,
             seconds: float, timed_out: bool) -> Outcome:
    """Classify one provider outcome without ever treating reasoning as content."""
    elapsed = _number(seconds, 0.0)
    if timed_out:
        return Outcome("timeout", 0, elapsed, False)
    try:
        status = int(http_status) if http_status is not None else None
    except (TypeError, ValueError):
        status = None
    if status == 429:
        return Outcome("rate_limited", 0, elapsed, False, _retry_after(response))
    if status == 503:
        return Outcome("unavailable", 0, elapsed, False)
    if status is not None and not 200 <= status < 300:
        return Outcome("error", 0, elapsed, False)
    if not isinstance(response, dict):
        return Outcome("error", 0, elapsed, False)
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return Outcome("error", 0, elapsed, False)
    choice = choices[0]
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    try:
        completion_tokens = int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        completion_tokens = 0
    reasoning = message.get("reasoning")
    reasoning_present = bool(reasoning.strip()) if isinstance(reasoning, str) else bool(reasoning)
    finish = str(choice.get("finish_reason") or "")
    if finish == "length":
        return Outcome("truncated", completion_tokens, elapsed, reasoning_present)
    content = message.get("content")
    real_content = isinstance(content, str) and bool(content.strip())
    if not real_content:
        kind = "null_content" if reasoning_present else "empty"
        return Outcome(kind, completion_tokens, elapsed, reasoning_present)
    if finish == "stop":
        return Outcome("ok", completion_tokens, elapsed, reasoning_present)
    return Outcome("error", completion_tokens, elapsed, reasoning_present)


def is_timeout_exc(exc: BaseException) -> bool:
    """The timeout shapes urllib surfaces: direct or wrapped in URLError."""
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(
        getattr(exc, "reason", None), (TimeoutError, socket.timeout))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _clean_pins(pins: dict | None) -> dict:
    out = {}
    if not isinstance(pins, dict):
        return out
    try:
        max_tokens = int(pins["max_tokens"])
        if max_tokens > 0:
            out["max_tokens"] = max_tokens
    except (KeyError, TypeError, ValueError):
        pass
    try:
        timeout_s = float(pins["timeout_s"])
        if timeout_s > 0:
            out["timeout_s"] = timeout_s
    except (KeyError, TypeError, ValueError):
        pass
    return out


def _jitter_factor(rng) -> float:
    try:
        source = rng if rng is not None else random.Random()
        value = float(source.uniform(0.75, 1.25))
    except (AttributeError, TypeError, ValueError):
        value = 1.0
    return _clamp(value, 0.75, 1.25)


def _effort_step(current, levels) -> str | None:
    """One step lower in an ascending effort list; absent means default-high."""
    values = [str(level) for level in levels or [] if str(level)]
    if not values:
        return None
    if current in values:
        return values[max(0, values.index(current) - 1)]
    return values[max(0, len(values) - 2)]


def _next_limits_events(current: dict, outcome: Outcome, catalog_caps: dict, *,
                        rng=None, now=None, pins=None,
                        allow_raise: bool = True) -> tuple[dict, list[dict]]:
    """The pure update plus the audit events that persistence must append."""
    moment = _now(now)
    entry = _normalise(current)
    pin_map = _clean_pins(pins if pins is not None else entry.get("_pins"))
    entry = apply_pins(entry, pin_map)
    caps = catalog_caps if isinstance(catalog_caps, dict) else {}
    events: list[dict] = []

    def set_field(field: str, desired, reason: str) -> None:
        old = entry.get(field)
        if field in pin_map:
            entry[field] = pin_map[field]
            if desired != pin_map[field]:
                events.append({"field": field, "from": old, "to": desired, "reason": "pinned"})
            return
        if desired != old:
            entry[field] = desired
            events.append({"field": field, "from": old, "to": desired, "reason": reason})

    kind = str(getattr(outcome, "kind", "") or "error")
    completion_tokens = max(0, int(_number(getattr(outcome, "completion_tokens", 0), 0)))
    seconds = max(0.0, _number(getattr(outcome, "seconds", 0), 0.0))

    entry["calls"] += 1
    if kind == "truncated":
        entry["truncations"] += 1
    elif kind == "null_content":
        entry["null_content"] += 1
    elif kind == "empty":
        entry["empties"] += 1
    elif kind == "error":
        entry["errors"] += 1
    entry["_token_samples"] = (entry["_token_samples"] + [completion_tokens])[-SAMPLE_WINDOW:]
    if kind == "ok":
        entry["_second_samples"] = (entry["_second_samples"] + [seconds])[-SAMPLE_WINDOW:]
    _refresh_percentiles(entry)

    if kind == "ok":
        entry["_ok_streak"] += 1
        entry["_rate_limited_streak"] = 0
        entry["_backoff_step"] = 0
        threshold = 0.4 * float(entry.get("max_tokens") or DEFAULT_MAX_TOKENS)
        if completion_tokens < threshold:
            entry["_underused_streak"] += 1
        else:
            entry["_underused_streak"] = 0
    elif kind == "rate_limited":
        entry["_ok_streak"] = 0
        entry["_underused_streak"] = 0
        entry["_rate_limited_streak"] += 1
    else:
        entry["_ok_streak"] = 0
        entry["_underused_streak"] = 0

    if kind in ("truncated", "null_content") and allow_raise and (
            kind == "truncated" or getattr(outcome, "reasoning_present", False)):
        try:
            cap = int(caps.get("max_output") or HARD_CEILING)
        except (TypeError, ValueError):
            cap = HARD_CEILING
        if cap <= 0:
            cap = HARD_CEILING
        desired = min(math.ceil(float(entry["max_tokens"]) * 1.5), cap)
        entry["reasoning_model"] = True
        set_field("max_tokens", desired, kind)
        effort = _effort_step(entry.get("reasoning_effort"), caps.get("reasoning_effort_levels"))
        if effort is not None:
            set_field("reasoning_effort", effort, kind)

    if kind == "ok" and entry["_underused_streak"] and entry["_underused_streak"] % 20 == 0:
        desired = max(math.ceil(float(entry["max_tokens"]) * 0.8), FLOOR)
        set_field("max_tokens", desired, "underused")

    if kind == "ok" and len(entry["_second_samples"]) >= 5:
        desired_timeout = _clamp(float(entry.get("p95_s") or 0) * 2, 20, 300)
        set_field("timeout_s", desired_timeout, "timeout")
    elif kind == "timeout":
        desired_timeout = _clamp(float(entry["timeout_s"]) * 1.5, 20, 300)
        set_field("timeout_s", desired_timeout, "timeout")

    if kind in ("rate_limited", "unavailable"):
        step = entry["_backoff_step"]
        duration = min(900.0, 5.0 * (2 ** step) * _jitter_factor(rng))
        retry_after = getattr(outcome, "retry_after", None)
        if retry_after is not None:
            duration = min(900.0, max(duration, _number(retry_after, 0.0)))
        entry["backoff_until"] = (moment + timedelta(seconds=duration)).isoformat(timespec="milliseconds")
        entry["_backoff_step"] = step + 1

    if kind == "rate_limited" and entry["_rate_limited_streak"] % 3 == 0:
        previous = float(entry.get("min_interval_s") or 0)
        desired_interval = min(120.0, max(5.0, previous * 1.5))
        set_field("min_interval_s", desired_interval, "rate_limited")

    if kind == "ok" and entry["_ok_streak"] and entry["_ok_streak"] % 20 == 0:
        desired_interval = max(0.0, float(entry.get("min_interval_s") or 0) * 0.8)
        set_field("min_interval_s", desired_interval, "cooled")

    entry["last_update"] = moment.isoformat(timespec="seconds")
    return entry, events


def next_limits(current: dict, outcome: Outcome, catalog_caps: dict, *,
                rng=None, now=None, pins=None) -> dict:
    """The updated entry for one outcome. Pure: no file, clock or randomness
    except the injected `rng`/`now` (production passes neither)."""
    updated, _events = _next_limits_events(current, outcome, catalog_caps,
                                           rng=rng, now=now, pins=pins)
    return updated


def get_entry(state_dir, key: str, pins: dict | None = None, stored: dict | None = None) -> dict:
    """The normalized stored entry for `key`, or the safe default, with pins applied.
    `stored` carries an entry the caller already holds (an unwritable store)."""
    if stored is None:
        stored = load_store(state_dir).get(str(key))
    return apply_pins(_normalise(stored), _clean_pins(pins))


def record(state_dir, key: str, current: dict, outcome: Outcome,
           catalog_caps: dict | None = None, *, pins=None, rng=None, now=None,
           allow_raise: bool = True) -> dict:
    """Persist one pure outcome update and append one ledger row per field event.

    The load-modify-save runs under a per-state_dir lock and starts from the
    entry on disk (falling back to `current` for an unseen key), so concurrent
    writers do not lose each other's counts. A store write failure never
    escapes into the caller: adaptive limits are measurements, not a reason to
    kill the lane.
    """
    if state_dir is None:
        updated, events = _next_limits_events(current, outcome, catalog_caps or {},
                                              rng=rng, now=now, pins=pins,
                                              allow_raise=allow_raise)
        updated = dict(updated)
        updated.pop("_pins", None)
        return updated
    with _store_lock(state_dir):
        data = load_store(state_dir)
        base = data.get(str(key)) or current
        updated, events = _next_limits_events(base, outcome, catalog_caps or {},
                                              rng=rng, now=now, pins=pins,
                                              allow_raise=allow_raise)
        updated = dict(updated)
        updated.pop("_pins", None)
        try:
            data[str(key)] = updated
            save_store(state_dir, data)
        except (OSError, TypeError, ValueError):
            pass
    moment = parse_dt(updated.get("last_update")) or _now(now)
    for event in events:
        if event.get("reason") not in LEDGER_REASONS:
            continue
        append_ledger(state_dir, {
            "at": moment.isoformat(timespec="seconds"),
            "key": str(key),
            "field": event.get("field"),
            "from": event.get("from"),
            "to": event.get("to"),
            "reason": event.get("reason"),
        })
    return updated
