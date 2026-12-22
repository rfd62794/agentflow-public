"""OpenRouter's account-level free pool, split safely across installs.

The table is opt-in: without `[free.pool]` every helper here stays out of the
old per-install `[free.limits]` behaviour. With the table present, malformed
values fail toward a smaller per-install share rather than toward the whole
account pool.
"""

from __future__ import annotations

import math

DEFAULT_REQUESTS_PER_DAY = 1000
DEFAULT_INSTALLS = 1
DEFAULT_HEADROOM_PERCENT = 1.0
DEFAULT_PAID_BUDGET_USD = 0.0


def _int_value(value) -> int | None:
    """An integer-valued config value, or None when unreadable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _number_value(value) -> float | None:
    """A finite numeric config value, or None when unreadable."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def pool_config(settings) -> dict | None:
    """The normalized `[free.pool]` table, or None when the table is absent.

    Unreadable scalar values fall back to their defaults, except `installs`:
    an explicit unreadable or below-one value is treated as two installs. The
    one-install default would otherwise hand the whole account pool to a
    mistyped configuration.
    """
    free = getattr(settings, "free", None)
    if not isinstance(free, dict) or "pool" not in free:
        return None
    raw = free.get("pool")
    table = raw if isinstance(raw, dict) else {}

    requests = _int_value(table.get("requests_per_day", DEFAULT_REQUESTS_PER_DAY))
    if requests is None:
        requests = DEFAULT_REQUESTS_PER_DAY

    installs = _int_value(table.get("installs", DEFAULT_INSTALLS))
    if installs is None or installs < 1:
        installs = 2

    headroom = _number_value(table.get("headroom_percent", DEFAULT_HEADROOM_PERCENT))
    if headroom is None or not 0 <= headroom <= 50:
        headroom = DEFAULT_HEADROOM_PERCENT

    paid_budget = _number_value(table.get("paid_budget_usd", DEFAULT_PAID_BUDGET_USD))
    if paid_budget is None or paid_budget < 0:
        paid_budget = DEFAULT_PAID_BUDGET_USD

    raw_shares = table.get("shares")
    shares: dict[str, int] = {}
    share_count = 0
    shares_malformed = False
    if raw_shares is not None:
        if isinstance(raw_shares, dict):
            share_count = len(raw_shares)
            for name, raw_weight in raw_shares.items():
                weight = _int_value(raw_weight)
                if weight is None or weight <= 0:
                    shares_malformed = True
                    continue
                shares[str(name)] = weight
        else:
            shares_malformed = True

    install = table.get("install", "")
    if not isinstance(install, str):
        install = ""

    return {"requests_per_day": requests,
            "installs": installs,
            "headroom_percent": headroom,
            "paid_budget_usd": paid_budget,
            "install": install,
            "shares": shares,
            "share_count": share_count,
            "shares_malformed": shares_malformed}


def cap_for(settings) -> int | None:
    """This install's share of the account pool, or None without `[free.pool]`.

    A named positive weight uses that weight over the sum of all weights.
    Otherwise the install receives the equal split. A share table that does
    not name this install (the typo case) never produces a larger value than
    that equal split.
    """
    cfg = pool_config(settings)
    if cfg is None:
        return None
    adjusted = cfg["requests_per_day"] * (1 - cfg["headroom_percent"] / 100)
    shares = cfg["shares"]
    install = cfg["install"]
    if shares and not cfg["shares_malformed"] and install in shares:
        return math.floor(adjusted * shares[install] / sum(shares.values()))
    denominator = max(cfg["installs"], cfg["share_count"], 1)
    return math.floor(adjusted / denominator)


def paid_budget_usd(settings) -> float:
    """The owner-approved paid-credit ceiling; zero means free models only."""
    cfg = pool_config(settings)
    return cfg["paid_budget_usd"] if cfg is not None else DEFAULT_PAID_BUDGET_USD
