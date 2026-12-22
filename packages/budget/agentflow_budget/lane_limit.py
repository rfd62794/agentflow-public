"""Classify a run's death text as a provider limit, and read its reset (LIM-1).

docs/directives/Lane_Limit_Detection_And_Backoff_Directive.md. Pure: no I/O and
no clock reads - `now` (the death time) is an argument.

Only a structured death counts, and only as the END of the text. A run log ends
in the agent's own report prose, where limits get quoted; a prose match paused
dispatch for 24 h on 2026-09-21 (devin.LIMIT_PATTERNS' comment).

- Devin: an `Agent error: <message>: {...}` block carrying
  `cognition.ai/errorKind` or `retryable`, with nothing but blank lines or
  transport noise after it, whose message is in the limit family.
- Claude: the last line is a `You've hit your <kind> limit` line, or a session
  JSON line with `"error": "rate_limit"` (claude.parse_limit reads both).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import claude

#: How much of the end of a log the Devin shape is looked for in.
TAIL_CHARS = 2000
#: [limits] lane_backoff_cap_min's default: no parsed reset blocks longer.
DEFAULT_CAP_MIN = 360
#: Absolute and relative resets further apart than this: the relative one wins.
DISAGREE = timedelta(minutes=5)

_NOISE = "sse stream error"
_LIMIT_KINDS = ("unavailable", "rate_limited", "resource_exhausted")
_FREE_PHRASE = "reached free model rate limit"
_AGENT_ERROR = re.compile(r"^(?:Error: )?Agent error:", re.M)
_BLOCK = re.compile(
    r"(?:Error: )?Agent error:(?P<message>[^\n]*?):\s*\{(?P<body>[^{}]*)\}")
_ERROR_KIND = re.compile(r'"(?:cognition\.ai/)?errorKind"\s*:\s*"([^"]*)"')
_RETRYABLE = re.compile(r'"(?:cognition\.ai/)?retryable"\s*:')
_ABSOLUTE = re.compile(r"\(at (\d{1,2}):(\d{2}) UTC\)")
_RELATIVE = re.compile(
    r"\breset(?:s)? in ((?:\d{1,6} (?:day|hour|minute|second)s?\b[ ,]*(?:and )?)+)")
_PART = re.compile(r"(\d+) (day|hour|minute|second)")


@dataclass(frozen=True)
class LimitEvent:
    provider: str                 # "devin" | "claude"
    kind: str                     # "free_model_rate_limit" | "rate_limit" | "quota" | claude's
    reset_at: datetime | None     # in `now`'s zone; None = the caller's bounded default
    reset_source: str             # "absolute" | "relative" | "provider" | "default"
    matched: str                  # the provider's own line


def _capped(reset_at: datetime | None, now: datetime, cap_min: float) -> datetime | None:
    if reset_at is None:
        return None
    return min(reset_at, now + timedelta(minutes=cap_min))


def _relative(message: str, now: datetime) -> datetime | None:
    found = _RELATIVE.search(message)
    if not found:
        return None
    seconds = {"day": 86400, "hour": 3600, "minute": 60, "second": 1}
    total = sum(int(n) * seconds[unit] for n, unit in _PART.findall(found.group(1)))
    try:
        return now + timedelta(seconds=total)
    except OverflowError:
        return None


def _absolute(message: str, now: datetime) -> datetime | None:
    """`(at HH:MM UTC)` as its next occurrence, in now's zone. The provider
    prints no seconds, so the current minute is not rolled to tomorrow."""
    found = _ABSOLUTE.search(message)
    if not found:
        return None
    hour, minute = int(found.group(1)), int(found.group(2))
    if hour > 23 or minute > 59:
        return None
    utc_now = now.astimezone(timezone.utc)
    candidate = utc_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate < utc_now.replace(second=0, microsecond=0):
        candidate += timedelta(days=1)
    return candidate.astimezone(now.tzinfo)


def parse_reset(message: str, now: datetime) -> tuple[datetime | None, str]:
    """(reset_at, source) from a Devin limit message; (None, "default") when
    neither form parses. The absolute time wins unless the two disagree by more
    than DISAGREE - then the zone was likely misread."""
    absolute, relative = _absolute(message, now), _relative(message, now)
    if absolute and relative:
        if abs(absolute - relative) > DISAGREE:
            return relative, "relative"
        return absolute, "absolute"
    if absolute:
        return absolute, "absolute"
    if relative:
        return relative, "relative"
    return None, "default"


def _devin(text: str, now: datetime, cap_min: float) -> LimitEvent | None:
    tail = text[-TAIL_CHARS:]
    starts = [m.start() for m in _AGENT_ERROR.finditer(tail)]
    if not starts:
        return None
    block = _BLOCK.match(tail, starts[-1])
    if not block:
        return None
    after = tail[block.end():].split("\n")
    if any(line.strip() and _NOISE not in line for line in after):
        return None
    body, message = block.group("body"), block.group("message").strip()
    kind_found = _ERROR_KIND.search(body)
    if not kind_found and not _RETRYABLE.search(body):
        return None
    error_kind = kind_found.group(1) if kind_found else ""
    low = message.lower()
    if _FREE_PHRASE in low:
        kind = "free_model_rate_limit"
    elif "rate limit" in low and error_kind in _LIMIT_KINDS:
        kind = "rate_limit"
    elif "quota" in low and error_kind in _LIMIT_KINDS:
        kind = "quota"
    else:
        return None
    reset_at, source = parse_reset(message, now)
    return LimitEvent("devin", kind, _capped(reset_at, now, cap_min), source, message)


def _session_limit_text(line: str) -> str | None:
    """The message of a `"error": "rate_limit"` session line ("" when it holds
    none); None when the line is not that shape."""
    if not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or obj.get("error") != "rate_limit":
        return None
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for item in content if isinstance(content, list) else []:
        if isinstance(item, dict) and item.get("type") == "text":
            return str(item.get("text") or "")
    return ""


def _claude(text: str, now: datetime, cap_min: float) -> LimitEvent | None:
    lines = [line for line in text.split("\n") if line.strip() and _NOISE not in line]
    if not lines:
        return None
    last = lines[-1].rstrip()
    message = _session_limit_text(last)
    from_session = message is not None
    if not from_session:
        if " limit" not in last:
            return None
        message = last
    # to the minute, as the reset is printed: a death in the reset's own minute
    # must not roll the reset to tomorrow
    limit = claude.parse_limit(message, now.replace(second=0, microsecond=0))
    if limit is None and not from_session:
        return None
    reset_at = _capped(limit.reset_at if limit else None, now, cap_min)
    return LimitEvent("claude", limit.kind if limit else "rate_limit", reset_at,
                      "provider" if reset_at else "default", message or last[:200])


def classify_spawn_death(text: str, now: datetime,
                         cap_min: float = DEFAULT_CAP_MIN) -> LimitEvent | None:
    """The limit a dead run's log tail ends on, or None. `now` is the death
    time (a naive value is read as local). A reset past `cap_min` is clamped."""
    if now.tzinfo is None:
        now = now.astimezone()
    text = (text or "").replace("\r\n", "\n").rstrip()
    return _devin(text, now, cap_min) or _claude(text, now, cap_min)
