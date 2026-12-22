"""OpenCode Go subscription usage: parse, fetch and cache the three quota windows.

The endpoint answers one JSON object with `rolling`, `weekly` and `monthly`
windows. Anything unfamiliar is failed closed to `unknown`: the router must
never treat an unrecognised subscription reading as headroom. The API key only
ever reaches the Authorization header; the cache carries the parsed reading,
never the response body or the key.
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from numbers import Real
from pathlib import Path

URL = "https://opencode.ai/inference/go/v1/usage"
USER_AGENT = "agentflow-opencode/1"
KEY_VAR = "OPENCODE_API_KEY"
CACHE_TTL_S = 60
WINDOW_NAMES = ("rolling", "weekly", "monthly")


@dataclass(frozen=True)
class Window:
    status: str
    percent: float | None
    resets_at: datetime | None


@dataclass(frozen=True)
class UsageReading:
    windows: dict[str, Window]

    def worst_percent(self) -> float | None:
        """The highest known percent, or None when any window is unknown."""
        if any(name not in self.windows or self.windows[name].status != "ok"
               or self.windows[name].percent is None for name in WINDOW_NAMES):
            return None
        return max(float(self.windows[name].percent) for name in WINDOW_NAMES)

    def has_headroom(self, limit_percent) -> bool:
        """True only when every window is known and strictly below the limit."""
        worst = self.worst_percent()
        return worst is not None and worst < limit_percent


def _unknown_window() -> Window:
    return Window("unknown", None, None)


def _unknown_reading() -> UsageReading:
    return UsageReading({name: _unknown_window() for name in WINDOW_NAMES})


def _reset_at(value) -> datetime | None:
    """An ISO-8601 UTC timestamp ending in exactly `Z`, as an aware datetime."""
    if not isinstance(value, str) or not value.endswith("Z"):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _window(raw) -> Window:
    if not isinstance(raw, dict) or raw.get("status") != "ok":
        return _unknown_window()
    percent = raw.get("percent")
    if isinstance(percent, bool) or not isinstance(percent, Real):
        return _unknown_window()
    percent = float(percent)
    if not 0.0 <= percent <= 100.0:
        return _unknown_window()
    resets_at = _reset_at(raw.get("resetsAt"))
    if resets_at is None:
        return _unknown_window()
    return Window("ok", percent, resets_at)


def parse_usage(payload: dict) -> UsageReading:
    """Parse the usage payload, never raising and failing closed per window."""
    try:
        if not isinstance(payload, dict) or not isinstance(payload.get("usage"), dict):
            return _unknown_reading()
        usage = payload["usage"]
        return UsageReading({name: _window(usage.get(name)) for name in WINDOW_NAMES})
    except Exception:                                                   # noqa: BLE001
        return _unknown_reading()


def fetch_usage(key: str, *, opener=None, timeout=10) -> dict | None:
    """One GET of the usage endpoint. Any failure returns None, never raises."""
    opener = opener or urllib.request.urlopen
    request = urllib.request.Request(URL, headers={"User-Agent": USER_AGENT})
    # Unredirected: urllib copies ordinary headers onto a redirected request,
    # which would hand the key to whatever host a 3xx names.
    request.add_unredirected_header("Authorization", f"Bearer {key}")
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = getattr(response, "code", 200)
            if status != 200:
                return None
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:                                                   # noqa: BLE001
        return None
    return payload if isinstance(payload, dict) else None


def _key(settings, read_secret=None) -> str | None:
    """OPENCODE_API_KEY from env first, then the install secrets file via injection."""
    env_key = (os.environ.get(KEY_VAR) or "").strip()
    if env_key:
        return env_key
    path = getattr(settings, "secrets_file", None)
    if not path or read_secret is None:
        return None
    try:
        value = read_secret(Path(path), {KEY_VAR})
    except Exception:                                                   # noqa: BLE001
        return None
    return value or None


def _now(now) -> datetime:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _cache_path(settings) -> Path | None:
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return None
    try:
        return Path(state_dir) / "opencode" / "usage.json"
    except (TypeError, ValueError):
        return None


def _cache_json(reading: UsageReading, fetched_at: datetime) -> dict:
    windows = {}
    for name in WINDOW_NAMES:
        window = reading.windows.get(name, _unknown_window())
        windows[name] = {
            "status": window.status,
            "percent": window.percent,
            "resets_at": window.resets_at.isoformat() if window.resets_at else None,
        }
    return {"fetched_at": fetched_at.isoformat(), "windows": windows}


def _aware_datetime(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _cache_window(raw) -> Window | None:
    if not isinstance(raw, dict):
        return None
    status = raw.get("status")
    if status == "unknown":
        if raw.get("percent") is not None or raw.get("resets_at") is not None:
            return None
        return _unknown_window()
    if status != "ok":
        return None
    percent = raw.get("percent")
    if isinstance(percent, bool) or not isinstance(percent, Real):
        return None
    percent = float(percent)
    if not 0.0 <= percent <= 100.0:
        return None
    resets_at = _aware_datetime(raw.get("resets_at"))
    if resets_at is None:
        return None
    return Window("ok", percent, resets_at)


def _read_cache(path: Path | None) -> tuple[UsageReading, datetime] | None:
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("windows"), dict):
        return None
    fetched_at = _aware_datetime(data.get("fetched_at"))
    if fetched_at is None:
        return None
    windows = {}
    for name in WINDOW_NAMES:
        window = _cache_window(data["windows"].get(name))
        if window is None:
            return None
        windows[name] = window
    return UsageReading(windows), fetched_at


def _write_cache(path: Path | None, reading: UsageReading, fetched_at: datetime) -> None:
    if path is None:
        return
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(_cache_json(reading, fetched_at),
                                    indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except Exception:                                                   # noqa: BLE001
        if tmp is not None:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass


def read_usage(settings, *, fetch=fetch_usage, now=None, read_secret=None) -> UsageReading:
    """The current reading, cached for 60 seconds under `<state_dir>/opencode`.

    No key means no fetch and an all-unknown reading. A failed fetch also fails
    closed and leaves any existing cache untouched. A malformed-but-returned
    payload is still a returned reading, so its parsed all-unknown result is the
    thing cached.
    """
    key = _key(settings, read_secret)
    if not key:
        return _unknown_reading()
    moment = _now(now)
    path = _cache_path(settings)
    cached = _read_cache(path)
    if cached is not None:
        reading, fetched_at = cached
        age = (moment - fetched_at).total_seconds()
        if 0 <= age < CACHE_TTL_S:
            return reading
    try:
        payload = fetch(key)
    except Exception:                                                   # noqa: BLE001
        payload = None
    if not isinstance(payload, dict):
        return _unknown_reading()
    reading = parse_usage(payload)
    _write_cache(path, reading, moment)
    return reading
