"""Limits learned from the providers themselves (Smart Inventory §3.3).

`[free.limits]` in agentflow.toml is the manual ceiling; this store is the
measured one: OpenRouter's `/key` answer, Groq's `x-ratelimit-*` headers and
the real 429s the lane has already hit. Everything lands in
`<state_dir>/free/limits.json`:

    {"caps":     {"openrouter": {"requests_per_day": 1000, "remaining": 950,
                                 "source": "GET /api/v1/key", "learned_at": iso},
                  "gemini":     {"models": {"gemini-2.5-flash":
                                            {"requests_per_day": 20, ...}}}},
     "exhausted": {"<provider>/<model>" or "<provider>": {"until": iso, "why": str}},
     "paced":     {"groq": {"headers": {"x-ratelimit-remaining-requests": "0", ...},
                            "at": iso}},
     "probes":    {"openrouter": {"calls": 12}}}

Three of those read paths feed budget.gate(): an `exhausted` entry whose
`until` is still ahead refuses the model; a paced provider whose recorded
headers show a zeroed remaining refuses until the reset; a learned cap fills
in for a missing manual one (at 99% - the directive's measured-cap discount).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

STORE_FILE = "limits.json"

#: OpenRouter re-reads its `/key` free-model counter on this cadence (§3.3).
PROBE_EVERY = 50

#: A 429 whose detail does not name a per-day quota backs off this long.
MINUTE_BACKOFF_S = 60


def _load(state_dir) -> dict:
    try:
        data = json.loads((Path(state_dir) / "free" / STORE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    for key in ("caps", "exhausted", "paced", "probes"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def _save(state_dir, data: dict) -> None:
    folder = Path(state_dir) / "free"
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(tmp, Path(state_dir) / "free" / STORE_FILE)


def _now(now) -> datetime:
    return now or datetime.now().astimezone()


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


# ---- learned caps -------------------------------------------------------------------

def learn_cap(state_dir, provider: str, requests_per_day: int, *, source: str,
              remaining: int | None = None, model: str | None = None,
              now: datetime | None = None) -> None:
    """Record a provider-reported ceiling. `model` scopes it (Gemini's daily
    quota is per model); otherwise it is provider-wide (OpenRouter's
    free_model_daily_requests is account-wide for free-tagged models)."""
    if state_dir is None:
        return
    try:
        requests_per_day = int(requests_per_day)
    except (TypeError, ValueError):
        return
    data = _load(state_dir)
    entry = {"requests_per_day": requests_per_day, "source": source,
             "learned_at": _now(now).isoformat(timespec="seconds")}
    if remaining is not None:
        try:
            entry["remaining"] = int(remaining)
        except (TypeError, ValueError):
            pass
    caps = data["caps"].setdefault(provider, {})
    if model:
        caps.setdefault("models", {})[model] = entry
    else:
        caps.update(entry)
    _save(state_dir, data)


def learned_cap(state_dir, provider: str, model: str | None = None) -> int | None:
    """The provider-reported requests-per-day for this provider (or model), if any."""
    if state_dir is None:
        return None
    caps = _load(state_dir)["caps"].get(provider) or {}
    if model:
        per_model = caps.get("models") or {}
        entry = per_model.get(model)
        if isinstance(entry, dict):
            try:
                return int(entry["requests_per_day"])
            except (KeyError, TypeError, ValueError):
                pass
    try:
        return int(caps["requests_per_day"])
    except (KeyError, TypeError, ValueError):
        return None


def cap_source(state_dir, provider: str, model: str | None = None) -> str | None:
    """Where learned_cap's number came from (shown by `free status`)."""
    if state_dir is None:
        return None
    caps = _load(state_dir)["caps"].get(provider) or {}
    if model:
        entry = (caps.get("models") or {}).get(model) or {}
        if isinstance(entry, dict) and entry.get("source"):
            return str(entry["source"])
    return str(caps["source"]) if caps.get("source") else None


def learned_minute_caps(state_dir, provider: str) -> dict:
    """Provider-reported per-minute limits (Groq's header pair), for display."""
    if state_dir is None:
        return {}
    paced = _load(state_dir)["paced"].get(provider) or {}
    return dict(paced.get("limits") or {})


# ---- exhaustion (real 429s) ---------------------------------------------------------

def _nth_weekday(year: int, month: int, weekday: int, n: int) -> int:
    """Day-of-month of the nth `weekday` (Monday=0 .. Sunday=6)."""
    first = datetime(year, month, 1)
    return 1 + (weekday - first.weekday()) % 7 + 7 * (n - 1)


def _pacific_offset(utc) -> timedelta:
    """America/Los_Angeles's offset for a UTC instant, without tzdata (the
    suite runs on Windows Pythons that lack it): UTC-7 during PDT - the second
    Sunday of March 10:00 UTC through the first Sunday of November 09:00 UTC -
    UTC-8 otherwise."""
    t = utc.replace(tzinfo=None)
    y = t.year
    dst_start = datetime(y, 3, _nth_weekday(y, 3, 6, 2), 10)
    dst_end = datetime(y, 11, _nth_weekday(y, 11, 6, 1), 9)
    return timedelta(hours=-7) if dst_start <= t < dst_end else timedelta(hours=-8)


def pacific_midnight(now: datetime) -> datetime:
    """The next America/Los_Angeles midnight after `now` - Gemini's free-tier
    daily quotas reset on the Pacific day boundary, not this install's.
    Returned in `now`'s own zone so the value stays aware and comparable."""
    utc = now.astimezone(timezone.utc)
    pacific_today = (utc + _pacific_offset(utc)).replace(tzinfo=None)
    boundary = (pacific_today + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    guess = boundary - _pacific_offset(utc)
    refined = boundary - _pacific_offset(guess)     # the offset AT the boundary
    return refined.replace(tzinfo=timezone.utc).astimezone(now.tzinfo)


def local_midnight(now: datetime) -> datetime:
    local = now.astimezone()
    return (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def mark_exhausted(state_dir, key: str, until: datetime, why: str) -> None:
    """Mark `<provider>` or `<provider>/<model>` unusable until `until`."""
    if state_dir is None:
        return
    data = _load(state_dir)
    data["exhausted"][key] = {"until": until.isoformat(timespec="seconds"), "why": why}
    _save(state_dir, data)


def exhausted_until(state_dir, provider: str, model: str | None = None,
                    now: datetime | None = None) -> datetime | None:
    """The earliest live exhaustion marker covering this call: a provider-wide
    entry or the per-model one. None when nothing is holding it back."""
    if state_dir is None:
        return None
    now = _now(now)
    exhausted = _load(state_dir)["exhausted"]
    for key in (provider, f"{provider}/{model}" if model else None):
        if not key:
            continue
        until = _parse_dt((exhausted.get(key) or {}).get("until"))
        if until is not None and until > now:
            return until
    return None


def live_exhaustion(state_dir, provider: str,
                    now: datetime | None = None) -> tuple[datetime, str] | None:
    """The soonest live marker covering ANY of this provider's models - the
    provider-wide key or a `provider/<model>` one - as (until, key). `free
    status` shows this so a model-level 429 is visible without naming every
    model it might sit on. The per-call gate still uses the exact
    provider+model lookup in exhausted_until."""
    if state_dir is None:
        return None
    now = _now(now)
    best = None
    for key, mark in _load(state_dir)["exhausted"].items():
        if key != provider and not str(key).startswith(f"{provider}/"):
            continue
        until = _parse_dt((mark or {}).get("until"))
        if until is not None and until > now and (best is None or until < best[0]):
            best = (until, key)
    return best


_DAILY_HINT = re.compile(r"perday|per_day|\bday\b|daily|per-day|quota.*day", re.I)
_MINUTE_HINT = re.compile(r"perminute|per_minute|\bminute\b|per-minute|retry", re.I)


def classify_429(detail: str) -> str:
    """"daily" when the provider's error names a per-day quota, "minute" when a
    per-minute one or an explicit retry hint, "other" when it does not say."""
    text = detail or ""
    if _DAILY_HINT.search(text):
        return "daily"
    if _MINUTE_HINT.search(text):
        return "minute"
    return "other"


def on_429(state_dir, provider: str, model: str, detail: str,
           now: datetime | None = None) -> datetime | None:
    """Record a real 429 and return its `until`. A daily-quota answer marks the
    model done until the provider's day boundary (Pacific midnight for Gemini,
    local midnight elsewhere); anything else is a short minute-scale backoff.
    A daily 429 also learns the provider a per-model cap at today's count, so
    `free status` and next-day pacing know the real ceiling."""
    if state_dir is None:
        return None
    now = _now(now)
    kind = classify_429(detail)
    if kind == "daily":
        until = pacific_midnight(now) if provider == "gemini" else local_midnight(now)
        mark_exhausted(state_dir, f"{provider}/{model}", until, f"429 daily: {detail[:120]}")
        return until
    until = now + timedelta(seconds=MINUTE_BACKOFF_S)
    mark_exhausted(state_dir, f"{provider}/{model}", until,
                   f"429 {'minute' if kind == 'minute' else 'unspecified'}: {detail[:120]}")
    return until


# ---- pacing (provider rate-limit headers) -------------------------------------------

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")


def _duration_seconds(text: str) -> float:
    """Groq's reset headers are duration strings: "1s", "100ms", "2m30.5s"."""
    total = 0.0
    for amount, unit in _DURATION_PART.findall(text or ""):
        scale = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit]
        total += float(amount) * scale
    return total


def note_rate_headers(state_dir, provider: str, headers: dict,
                      now: datetime | None = None) -> None:
    """Keep the newest `x-ratelimit-*` set a provider sent - the pacing check
    reads `remaining`/`reset` pairs, `free status` reads the `limit` ones."""
    if state_dir is None or not headers:
        return
    kept = {str(k).lower(): str(v) for k, v in headers.items()
            if str(k).lower().startswith("x-ratelimit-")}
    if not kept:
        return
    data = _load(state_dir)
    paced = data["paced"].setdefault(provider, {})
    paced["headers"] = kept
    paced["at"] = _now(now).isoformat(timespec="seconds")
    limits = {}
    for name, key in (("requests_per_minute", "x-ratelimit-limit-requests"),
                      ("tokens_per_minute", "x-ratelimit-limit-tokens")):
        try:
            limits[name] = int(kept[key])
        except (KeyError, TypeError, ValueError):
            pass
    if limits:
        paced["limits"] = limits
    _save(state_dir, data)


def pace_seconds(state_dir, provider: str, now: datetime | None = None) -> float:
    """Seconds this provider is still paced for: a zeroed `remaining` with a
    `reset` duration ahead of the recorded time. 0 when free to call."""
    if state_dir is None:
        return 0.0
    paced = _load(state_dir)["paced"].get(provider) or {}
    headers, at = paced.get("headers") or {}, _parse_dt(paced.get("at"))
    if not headers or at is None:
        return 0.0
    elapsed = (_now(now) - at).total_seconds()
    wait = 0.0
    for remaining_key, reset_key in (("x-ratelimit-remaining-requests",
                                      "x-ratelimit-reset-requests"),
                                     ("x-ratelimit-remaining-tokens",
                                      "x-ratelimit-reset-tokens")):
        try:
            remaining = int(headers[remaining_key])
        except (KeyError, TypeError, ValueError):
            continue
        if remaining > 0:
            continue
        left = _duration_seconds(headers.get(reset_key, "")) - elapsed
        wait = max(wait, left)
    return max(0.0, wait)


# ---- probe cadence (OpenRouter /key) --------------------------------------------------

def probe_due(state_dir, provider: str, every: int = PROBE_EVERY) -> bool:
    """True when `provider` has taken `every` calls since its last limit probe.
    The caller does the fetch and then calls probe_done."""
    if state_dir is None:
        return False
    data = _load(state_dir)
    calls = int((data["probes"].get(provider) or {}).get("calls") or 0) + 1
    data["probes"][provider] = {"calls": calls}
    _save(state_dir, data)
    return calls >= every


def probe_done(state_dir, provider: str) -> None:
    """Reset the counter after a probe attempt (success or HTTP-level failure -
    a persistent failure must not turn every call into a probe)."""
    if state_dir is None:
        return
    data = _load(state_dir)
    data["probes"][provider] = {"calls": 0}
    _save(state_dir, data)
