"""The free lane's own budget gate, asked BEFORE each provider attempt (F3).

Groq is counted in tokens per day (tokens_in + tokens_out from
usage.daily_counts); every other provider is counted in requests per day -
the same counter shapes `agentflow budget` shows for Tobor's pools, but this
is this lane's OWN store: it never reads or writes OpenClaw's watchdog db.

What gate() checks, in order (all under state_dir/free/):

1. a live exhaustion marker - a real 429 marked this model or provider done
   until a stated time (Gemini's daily quota resets at Pacific midnight);
2. pacing - the provider's own `x-ratelimit-*` headers showed a zeroed
   remaining with a reset still ahead (Groq per-minute);
3. the cap - `[free.limits]` when configured (100% of it; an explicit 0 is
   the only uncapped opt-out), else the learned cap at 99% when it sits
   below the key's conservative default (Smart Inventory §3.3: measured
   ceilings are approached, never hit exactly; a real 429 lowers the
   marker, not the guess), else the DEFAULT_LIMITS entry - absent fails
   CLOSED now (Free_Lane_Limits_Fail_Closed): the lane shares these pools
   with Tobor, so silence caps, it never free-runs. A provider the table
   does not name stays untracked.

The exception is `vercel`, the Vercel AI Gateway: it spends real credit, so
its gate is dollars, not a daily count. Before a call the gate reads the
gateway's own `GET /credits` and refuses when the reported `total_used` has
reached `[free] vercel_max_spend_usd` (default 4.00 - $1 of the $5 stays
unused). The reading is cached in the lane's usage store and re-fetched at
most once per CREDITS_TTL_S; a credits call that fails refuses too - the
lane never spends blind.

OpenRouter's paid-then-free pick rides the same shape (mail #853181): when
`[free.paid_models]` names an openrouter slug, `paid_pick()` serves it while
the ACCOUNT balance (`GET /api/v1/credits` -> total_credits - total_usage -
the key is shared with Tower A, so only the account reading counts, never
a locally summed spend) is above `[free] openrouter_paid_floor_usd` (default
0.50). At/below the floor - or whenever the endpoint is unreachable or the
answer unreadable - the resolved `:free` slug serves instead: the gate fails
CLOSED to free, it never burns paid credit on a guess. A `[free.pool]` table
also holds: paid_budget_usd is the owner-approved paid ceiling, and an
explicit 0 declares the install free-only.
"""

from __future__ import annotations

import json
import math
import os
import tomllib
import urllib.request
from datetime import datetime
from pathlib import Path

from agentflow_free import limits, pool, usage

# Providers counted in tokens/day rather than requests/day.
_TOKEN_COUNTED = {"groq"}

# The credit-spending provider and its guard. The key var name mirrors
# client.KEY_VARS["vercel"] - budget cannot import client (client imports
# budget), so the name lives in both places.
_CREDIT_GATED = {"vercel"}
_VERCEL_KEY = "AI_GATEWAY_API_KEY"
_VERCEL_BASE = "https://ai-gateway.vercel.sh/v1"    # client.PROVIDERS is the table
_OPENROUTER_KEY = "OPENROUTER_API_KEY"              # client.KEY_VARS["openrouter"]
_OPENROUTER_BASE = "https://openrouter.ai/api/v1"   # client.PROVIDERS is the table
CREDITS_TTL_S = 600                                 # a credits read is reused this long
_CREDITS_TIMEOUT_S = 15
DEFAULT_MAX_SPEND_USD = 4.00
DEFAULT_PAID_FLOOR_USD = 0.50

#: The conservative caps an absent [free.limits] key yields (fail closed):
#: the lane shares these providers' daily pools with Tobor, so silence is a
#: ceiling, never a free run. An explicit 0 is the only uncapped value; a
#: provider the table does not name stays untracked (None).
DEFAULT_LIMITS = {"openrouter_requests_per_day": 50,
                  "gemini_requests_per_day": 100,
                  "groq_tokens_per_day": 100000}


def _effective_cap(settings, provider: str, model: str | None = None) -> tuple[int | None, str | None]:
    """The pre-pool cap calculation, kept unchanged for installs with no
    `[free.pool]` table: configured, then learned, then default."""
    lane = (getattr(settings, "free", None) or {}).get("limits", {}) or {}
    key = (f"{provider}_tokens_per_day" if provider in _TOKEN_COUNTED
           else f"{provider}_requests_per_day")
    if key in lane:
        try:
            configured = int(lane[key])
        except (TypeError, ValueError):
            configured = None
        if configured is not None:
            if configured <= 0:
                return None, "uncapped"
            return configured, "configured"
    state_dir = getattr(settings, "state_dir", None)
    learned = limits.learned_cap(state_dir, provider, model)
    default = DEFAULT_LIMITS.get(key)
    if learned is not None:
        effective = max(1, learned * 99 // 100)
        if default is None or effective < default:
            return effective, limits.cap_source(state_dir, provider, model) \
                or "learned"
    if default is not None:
        return default, "default"
    return None, None


def effective_cap(settings, provider: str, model: str | None = None) -> tuple[int | None, str | None]:
    """(cap, source): the configured [free.limits] value when present - an
    explicit 0 is the only uncapped opt-out and reports (None, "uncapped");
    otherwise the learned cap at the directive's 99% of measured when it is
    lower than the key's DEFAULT_LIMITS entry, else the default itself
    (source "default"), else (None, None) for a provider the table does not
    name. An unreadable configured value falls through to learned/default -
    the cap never opens because the config was mistyped.

    For OpenRouter an opted-in `[free.pool]` clamps that result to this
    install's share and reports source "pool"; even an explicit 0 cannot lift
    the account-level pool cap. With no pool table the path above is exactly
    the old behaviour."""
    cap, source = _effective_cap(settings, provider, model)
    if provider != "openrouter":
        return cap, source
    pool_cap = pool.cap_for(settings)
    if pool_cap is None:
        return cap, source
    if cap is None or pool_cap < cap:
        return pool_cap, "pool"
    return cap, "pool"


def _vercel_cap(free_cfg: dict) -> float:
    """[free] vercel_max_spend_usd (also accepted under [free.limits]), else
    the 4.00 default. An unreadable value falls back to the default - the cap
    never opens because the config was mistyped."""
    for source in (free_cfg, free_cfg.get("limits") or {}):
        if "vercel_max_spend_usd" in source:
            try:
                return float(source["vercel_max_spend_usd"])
            except (TypeError, ValueError):
                break
    return DEFAULT_MAX_SPEND_USD


def _vercel_key(settings, read_secret) -> str | None:
    """client._key's precedence for the credits call: env first, then the
    install's secrets_file through the injected reader. The value only ever
    reaches the Authorization header."""
    if os.environ.get(_VERCEL_KEY):
        return os.environ[_VERCEL_KEY]
    path = getattr(settings, "secrets_file", None)
    if path and read_secret is not None:
        return read_secret(Path(path), {_VERCEL_KEY})
    return None


def _fresh(row: dict | None, now: datetime | None = None) -> bool:
    """True when the cached credits row is younger than CREDITS_TTL_S."""
    if not row:
        return False
    try:
        ts = datetime.fromisoformat(str(row.get("ts")))
    except (TypeError, ValueError):
        return False
    return ((now or datetime.now()) - ts).total_seconds() < CREDITS_TTL_S


def _refresh_credits(settings, *, opener=None, read_secret=None,
                     base_url=None) -> tuple[dict | None, str]:
    """GET {base}/credits with the install's key and append the reading to the
    lane's usage store. (row, "") on success, (None, reason) on any failure -
    callers fail closed on the None."""
    key = _vercel_key(settings, read_secret)
    if not key:
        return None, f"no {_VERCEL_KEY} in env or secrets_file"
    base = (base_url or _VERCEL_BASE).rstrip("/")
    req = urllib.request.Request(f"{base}/credits",
                                 headers={"Authorization": f"Bearer {key}"})
    try:
        with (opener or urllib.request.urlopen)(req, timeout=_CREDITS_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:                            # noqa: BLE001
        return None, str(exc)
    if not isinstance(data, dict):
        return None, "malformed credits response"
    usage.record_credits(getattr(settings, "state_dir", None), "vercel", data)
    return data, ""


def _vercel_gate(settings, *, opener=None, read_secret=None,
                 base_url=None) -> tuple[bool, str]:
    """The dollar guard: refuse at/above the spend cap, and refuse whenever the
    balance cannot be read - spending blind is never allowed."""
    free_cfg = getattr(settings, "free", None) or {}
    cap = _vercel_cap(free_cfg)
    row = usage.latest_credits(getattr(settings, "state_dir", None), "vercel")
    if not _fresh(row):
        row, err = _refresh_credits(settings, opener=opener,
                                    read_secret=read_secret, base_url=base_url)
        if row is None:
            return False, f"vercel: credit check failed ({err}) - refusing to spend blind"
    try:
        used = float(row.get("total_used"))
    except (TypeError, ValueError):
        return False, "vercel: unreadable credit balance - refusing to spend blind"
    if used >= cap:
        return False, f"vercel: ${used:.2f} used of ${cap:.2f} cap - refusing"
    return True, ""


# ---- openrouter: the paid-then-free pick over the account's /credits --------

def _dollars(value) -> float | None:
    """A finite dollar figure, or None on anything unreadable - a bool is
    never a price."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _secret_reader(read_secret):
    """The injected reader (doctor.read_secret) or the same contract read
    here: the first KEY=value line in the file whose key is in `names`,
    quotes stripped, else None. The local copy exists for seam-less callers -
    client.ask reaches inventory.resolve positionally, so resolve's lane-only
    namespace arrives with read_secret=None."""
    if read_secret is not None:
        return read_secret

    def _read(path: Path, names) -> str | None:
        try:
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                name, _, value = line.partition("=")
                if name.strip() in names and value.strip():
                    return value.strip().strip('"').strip("'")
        except OSError:
            pass
        return None
    return _read


def _secrets_file(settings) -> Path | None:
    """The install's `[install] secrets_file`: the settings attribute, else
    the install's agentflow.toml through AGENTFLOW_CONFIG - the channel
    dispatched runs export (devin_call sets it to settings.source) - so a
    seam-less caller still locates the key file. config._path's expansion
    (env vars, ~) is mirrored; a relative value resolves against the cwd, as
    it does there. None on any unreadable toml - the key lookup then just
    reports nothing found."""
    path = getattr(settings, "secrets_file", None)
    if path:
        return Path(os.path.expandvars(str(path))).expanduser()
    cfg = os.environ.get("AGENTFLOW_CONFIG")
    if not cfg:
        return None
    try:
        doc = tomllib.loads(Path(cfg).read_text(encoding="utf-8"))
        found = (doc.get("install") or {}).get("secrets_file")
        if found:
            return Path(os.path.expandvars(str(found))).expanduser()
    except (OSError, ValueError):
        pass
    return None


def _openrouter_key(settings, read_secret) -> str | None:
    """_vercel_key's precedence on the OpenRouter name: env first, then the
    install's secrets_file. The value only ever reaches the Authorization
    header."""
    if os.environ.get(_OPENROUTER_KEY):
        return os.environ[_OPENROUTER_KEY]
    path = _secrets_file(settings)
    if path:
        return _secret_reader(read_secret)(path, {_OPENROUTER_KEY})
    return None


def _paid_floor(free_cfg: dict) -> float:
    """[free] openrouter_paid_floor_usd (also accepted under [free.limits]),
    else the 0.50 default. An unreadable value falls back to the default -
    the floor never drops because the config was mistyped."""
    for source in (free_cfg, free_cfg.get("limits") or {}):
        if "openrouter_paid_floor_usd" in source:
            floor = _dollars(source["openrouter_paid_floor_usd"])
            if floor is not None and floor >= 0:
                return floor
            break
    return DEFAULT_PAID_FLOOR_USD


def paid_model(free_cfg: dict, kind: str = "default") -> str | None:
    """The `[free.paid_models]` openrouter entry: a flat slug or a per-kind
    table - inventory.configured_model's shape, duplicated here so the pick
    and the status surfaces read the same config without an inventory import
    (inventory -> client -> budget is the cycle that forbids it)."""
    entry = ((free_cfg or {}).get("paid_models") or {}).get("openrouter")
    if isinstance(entry, dict):
        return (entry.get(kind) or entry.get("default")
                or next((v for v in entry.values() if v), None))
    return entry


def _openrouter_remaining(row: dict | None) -> float | None:
    """Account balance left: total_credits - total_usage, or None when the
    reading does not carry both as numbers (fail-closed input)."""
    purchased = _dollars((row or {}).get("total_credits"))
    used = _dollars((row or {}).get("total_usage"))
    if purchased is None or used is None:
        return None
    return purchased - used


def _refresh_openrouter_credits(settings, *, opener=None, read_secret=None,
                                base_url=None) -> tuple[dict | None, str]:
    """GET {base}/credits with the install's key and append the reading to the
    lane's usage store - _refresh_credits' shape, on the account endpoint the
    Tower A shares. (row, "") on success, (None, reason) on any failure -
    callers fail closed on the None."""
    key = _openrouter_key(settings, read_secret)
    if not key:
        return None, f"no {_OPENROUTER_KEY} in env or secrets_file"
    base = (base_url or _OPENROUTER_BASE).rstrip("/")
    req = urllib.request.Request(f"{base}/credits")
    # Unredirected, as key_check and bench_credits do: urllib copies ordinary
    # headers onto a redirected request, which would hand the account key to
    # whatever host a 3xx names.
    req.add_unredirected_header("Authorization", f"Bearer {key}")
    try:
        with (opener or urllib.request.urlopen)(req, timeout=_CREDITS_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:                            # noqa: BLE001
        return None, str(exc)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None, "malformed credits response"
    usage.record_credits(getattr(settings, "state_dir", None), "openrouter", data)
    return data, ""


def openrouter_balance(settings, *, opener=None, read_secret=None,
                       base_url=None, refresh=True) -> tuple[float | None, str]:
    """(remaining_usd, "") from the account's newest credits reading -
    re-fetched at most once per CREDITS_TTL_S - or (None, reason) when no
    reading could be produced. refresh=False reads the cache only (the doctor
    row never blocks on the endpoint); the pick gate always refreshes."""
    state_dir = getattr(settings, "state_dir", None)
    row = usage.latest_credits(state_dir, "openrouter")
    if refresh and not _fresh(row):
        row, err = _refresh_openrouter_credits(settings, opener=opener,
                                               read_secret=read_secret,
                                               base_url=base_url)
        if row is None:
            return None, f"credit check failed ({err})"
    remaining = _openrouter_remaining(row)
    if remaining is None:
        return None, "unreadable credit balance"
    return remaining, ""


def _spent_today_usd(state_dir, latest: dict | None) -> float | None:
    """Account spend since the first OpenRouter credits reading stamped
    today - the same delta free_pool_doctor's spent-today row reports, kept
    here so the gate and the doctor agree on the figure. The delta covers
    every consumer of the shared key (Tower A included) by construction.
    None when the day has no first reading to diff against."""
    current = _dollars((latest or {}).get("total_usage"))
    if current is None:
        return None
    today = datetime.now().date().isoformat()
    for row in usage.rows(state_dir):
        if (row.get("provider") != "openrouter"
                or row.get("kind") != usage.CREDITS_KIND
                or not str(row.get("ts", "")).startswith(today)):
            continue
        first = _dollars(row.get("total_usage"))
        if first is not None:
            return current - first
    return None


def paid_pick(settings, paid_slug, free_slug, *, opener=None,
              read_secret=None, base_url=None) -> tuple:
    """The paid-then-free pick for one OpenRouter call: (paid_slug, "")
    while the ACCOUNT balance is above the floor, (free_slug, reason)
    at/below it - and on any unreachable or unreadable balance the same
    free_slug: the gate never picks paid blind. free_slug may be None (the
    lane resolved no free model); the hold then yields (None, reason) so the
    caller skips the provider rather than burn credit.

    An explicit `[free.pool]` table holds too (pool.py's contract): its
    paid_budget_usd is the owner-approved paid ceiling - 0 declares the
    install free-only, and a positive budget is spent once today's
    credit-ledger delta reaches it. Never raises into a caller."""
    if not paid_slug:
        return free_slug, ""
    cfg = pool.pool_config(settings)
    if cfg is not None and cfg["paid_budget_usd"] <= 0:
        return free_slug, ("openrouter: paid model held - "
                           "[free.pool] paid_budget_usd is 0 (free only)")
    remaining, err = openrouter_balance(settings, opener=opener,
                                        read_secret=read_secret,
                                        base_url=base_url)
    if remaining is None:
        return free_slug, f"openrouter: {err} - holding :free"
    floor = _paid_floor(getattr(settings, "free", None) or {})
    state_dir = getattr(settings, "state_dir", None)
    if cfg is not None and cfg["paid_budget_usd"] > 0:
        spent = _spent_today_usd(
            state_dir, usage.latest_credits(state_dir, "openrouter"))
        if spent is not None and spent >= cfg["paid_budget_usd"]:
            return free_slug, (f"openrouter: paid budget "
                               f"${spent:.2f}/${cfg['paid_budget_usd']:.2f} "
                               "spent today - holding :free")
    if remaining > floor:
        return paid_slug, ""
    return free_slug, (f"openrouter: ${remaining:.2f} left at/below the "
                       f"${floor:.2f} floor - holding :free")


def _openrouter_status(settings, *, opener=None, read_secret=None,
                       base_url=None, refresh=False) -> str | None:
    """`openrouter: $X.XX left - paid <slug> above the $0.50 floor` for the
    status line, or the held `:free` / unreadable variant. None when no
    [free.paid_models] openrouter entry is configured."""
    free_cfg = getattr(settings, "free", None) or {}
    paid_slug = paid_model(free_cfg)
    if not paid_slug:
        return None
    floor = _paid_floor(free_cfg)
    remaining, err = openrouter_balance(settings, opener=opener,
                                        read_secret=read_secret,
                                        base_url=base_url, refresh=refresh)
    if remaining is None:
        return f"openrouter: balance unreadable ({err}) - holding :free"
    state_dir = getattr(settings, "state_dir", None)
    spent = _spent_today_usd(
        state_dir, usage.latest_credits(state_dir, "openrouter"))
    spent_s = f", ${spent:.2f} spent today" if spent else ""
    if remaining > floor:
        return (f"openrouter: ${remaining:.2f} left{spent_s} - paid "
                f"{paid_slug} above the ${floor:.2f} floor")
    return (f"openrouter: ${remaining:.2f} left{spent_s} - :free "
            f"at/below the ${floor:.2f} floor")


def _vercel_status(settings, *, opener=None, read_secret=None, base_url=None,
                   refresh=False) -> str | None:
    """`vercel: $X used of $Y cap` for the models/free-run status lines.

    None when vercel is not in [free] providers. The figures come from the
    newest cached credits row; refresh=True re-reads the gateway first when
    the cache is stale (still at most once per CREDITS_TTL_S).
    """
    free_cfg = getattr(settings, "free", None) or {}
    providers = free_cfg.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    if "vercel" not in providers:
        return None
    row = usage.latest_credits(getattr(settings, "state_dir", None), "vercel")
    if refresh and not _fresh(row):
        fresh_row, _err = _refresh_credits(settings, opener=opener,
                                           read_secret=read_secret, base_url=base_url)
        if fresh_row is not None:
            row = fresh_row
    if row is None:
        return "vercel: no credit reading yet"
    try:
        used = float(row.get("total_used"))
    except (TypeError, ValueError):
        return "vercel: credit reading malformed"
    return f"vercel: ${used:.2f} used of ${_vercel_cap(free_cfg):.2f} cap"


def status_line(settings, *, opener=None, read_secret=None, base_url=None,
                refresh=False) -> str | None:
    """The credit-providers' spend/left lines - `vercel: $X used of $Y cap`
    and, when a [free.paid_models] openrouter entry exists,
    `openrouter: $X.XX left - paid <slug> above the $0.50 floor` (or the held
    `:free` variant). The figures come from the newest cached credits rows;
    refresh=True re-reads the endpoints first when a cache is stale (still at
    most once per CREDITS_TTL_S). None when nothing applies."""
    lines = [_vercel_status(settings, opener=opener, read_secret=read_secret,
                            base_url=base_url, refresh=refresh),
             _openrouter_status(settings, opener=opener,
                                read_secret=read_secret, base_url=base_url,
                                refresh=refresh)]
    text = "\n".join(line for line in lines if line)
    return text or None


def gate(settings, provider: str, model: str | None = None, now=None, *,
         opener=None, read_secret=None, base_url=None) -> tuple[bool, str]:
    """(True, "") when nothing holds the provider back today; (False, reason)
    when a marker, a pace reset or a cap does. Never raises into a caller.

    `vercel` is the exception: its cap is dollars ([free]
    vercel_max_spend_usd, default 4.00) read from the gateway's /credits,
    and it fails CLOSED - an unreadable balance refuses. opener/read_secret/
    base_url are the seams for that credit call; model and now serve the
    per-model exhaustion and pacing checks."""
    if provider in _CREDIT_GATED:
        return _vercel_gate(settings, opener=opener, read_secret=read_secret,
                            base_url=base_url)
    state_dir = getattr(settings, "state_dir", None)
    try:
        until = limits.exhausted_until(state_dir, provider, model, now)
    except Exception:                                   # noqa: BLE001
        until = None
    if until is not None:
        return False, f"{provider} exhausted until {until:%H:%M} ({provider} 429)"
    try:
        wait = limits.pace_seconds(state_dir, provider, now)
    except Exception:                                   # noqa: BLE001
        wait = 0.0
    if wait > 0:
        return False, f"{provider} paced by provider headers (reset in {wait:.0f}s)"
    cap, _source = effective_cap(settings, provider, model)
    if cap is None:
        return True, ""
    counts = usage.daily_counts(state_dir, provider, now)
    if provider in _TOKEN_COUNTED:
        used, unit = counts["tokens_in"] + counts["tokens_out"], "tokens"
    else:
        used, unit = counts["requests"], "requests"
    if used >= cap:
        return False, f"{provider} at its daily limit ({used}/{cap} {unit})"
    return True, ""
