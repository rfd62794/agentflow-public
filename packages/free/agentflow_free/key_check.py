"""Read-only OpenRouter key and credit probes, plus their safe classification.

The secret key is only ever placed in the Authorization header. It is never
returned, logged or written by this module; the fetch seam keeps tests fake.
"""

from __future__ import annotations

import json
import math
import urllib.request
from dataclasses import dataclass

BASE_URL = "https://openrouter.ai/api/v1"
USER_AGENT = "agentflow-free/1"


@dataclass(frozen=True)
class KeyReport:
    is_free_tier: bool | None
    free_requests_used: int
    credits_purchased: float | None
    credits_remaining: float | None
    limit_remaining: float | None
    can_spend: bool
    spent_today: float | None


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _scrub_secret(value, secret: str):
    """Remove the key if a broken or hostile payload echoes it back."""
    if isinstance(value, str):
        return value.replace(secret, "") if secret else value
    if isinstance(value, dict):
        return {_scrub_secret(k, secret) if isinstance(k, str) else k:
                _scrub_secret(v, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_secret(item, secret) for item in value]
    return value


def _get_data(url: str, key: str, opener, timeout) -> dict | None:
    """One GET whose `data` object is returned; None on any failure."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    # Unredirected: urllib otherwise copies ordinary headers onto a redirect,
    # which could hand the account key to a host the redirect names.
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
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        return None
    return _scrub_secret(payload["data"], key)


def probe(key: str, *, opener=None, timeout=10) -> dict | None:
    """GET `/key` and `/credits`; return their data dicts, or None on failure."""
    opener = opener or urllib.request.urlopen
    base = BASE_URL.rstrip("/")
    key_data = _get_data(f"{base}/key", key, opener, timeout)
    if key_data is None:
        return None
    credits_data = _get_data(f"{base}/credits", key, opener, timeout)
    if credits_data is None:
        return None
    return {"key": key_data, "credits": credits_data}


def classify(doc, used_today) -> KeyReport:
    """Classify a probe document without trusting any missing or malformed field.

    `limit_remaining=None` is OpenRouter's no-spend-limit reading, not a zero.
    Unknown credit or limit fields are treated as able to spend so the doctor
    warning fails closed; a known zero balance or zero limit cannot spend.
    """
    key_doc = doc.get("key") if isinstance(doc, dict) else None
    credits_doc = doc.get("credits") if isinstance(doc, dict) else None
    if not isinstance(key_doc, dict):
        key_doc = {}
    if not isinstance(credits_doc, dict):
        credits_doc = {}

    raw_tier = key_doc.get("is_free_tier")
    is_free_tier = raw_tier if isinstance(raw_tier, bool) else None
    try:
        free_requests_used = int(used_today)
    except (TypeError, ValueError):
        free_requests_used = 0

    purchased = _number(credits_doc.get("total_credits"))
    total_usage = _number(credits_doc.get("total_usage"))
    remaining = purchased - total_usage if purchased is not None and total_usage is not None else None
    limit_remaining = _number(key_doc.get("limit_remaining"))

    if remaining is not None and remaining <= 0:
        can_spend = False
    elif remaining is not None and limit_remaining is not None and limit_remaining <= 0:
        can_spend = False
    else:
        can_spend = True

    return KeyReport(is_free_tier=is_free_tier,
                     free_requests_used=free_requests_used,
                     credits_purchased=purchased,
                     credits_remaining=remaining,
                     limit_remaining=limit_remaining,
                     can_spend=can_spend,
                     spent_today=None)
