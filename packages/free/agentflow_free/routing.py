"""Free-lane provider routing by task shape (Free_Provider_Routing).

order() returns the provider list client.ask should try: a permutation of
[free] providers - never empty while that list is non-empty, never naming a
provider the lane did not configure. Pure and deterministic: no network, no
agentflow_loop import, and every state read goes through an injectable seam
(load_inventory, counts, caps) or the limits store.

The rules apply in order, each reordering the list:

1. Task shape - [free.routes] <kind> wins, else the DEFAULT_ROUTES entry,
   else the configured order; route entries off the provider list drop and
   providers the route does not name stay as tail fallbacks.
2. Context fit - a provider whose resolved slug's inventory `context` is
   under tokens*1.3 (tokens ~= len(prompt)//4) moves last; a missing or
   unknown context counts as fits, so absent inventory never blocks.
3. Daily-quota fill - `balance` kinds sort by ascending used/cap fraction
   (a quiet provider takes the work; ties keep route order); every other
   kind keeps route order but demotes a provider at or above
   `soft_ceiling` behind the rest.
4. Measured quality - [free.routes] quality_weight > 0 sorts the providers
   whose (provider, kind) resolved-outcome count reaches
   quality_min_samples by measured precision, best first; demotion and
   promotion only, never removal. Below the floor, on ties and at weight 0
   the quota-fill order stands (today's behaviour is the floor).
5. Exhaustion - a provider with a live limits.exhausted_until marker moves
   last. budget.gate would refuse it anyway; ordering it last just avoids
   the wasted attempt. The 429 fall-through itself is client.ask's.
"""

from __future__ import annotations

from datetime import datetime

from agentflow_free import budget, inventory, limits, quality, usage

#: The built-in per-kind routes - the same values the commented
#: [free.routes] block in agentflow.example.toml documents. A config key
#: for the kind overrides its entry; a kind named by neither keeps the
#: configured [free] providers order.
DEFAULT_ROUTES = {
    "review": ["openrouter", "gemini", "groq"],    # long inputs, 1M context first
    "verify": ["openrouter", "gemini", "groq"],
    "draft": ["openrouter", "gemini", "groq"],
    "classify": ["groq", "gemini", "openrouter"],  # short input, speed first
    "summarize": ["gemini", "openrouter", "groq"],
}

#: [free.routes] balance's default: the advisory, low-risk kinds that spread
#: to the least-used provider instead of holding their route order.
DEFAULT_BALANCE = ("draft", "summarize")
DEFAULT_SOFT_CEILING = 0.9

#: [free.routes] quality term defaults. quality_weight <= 0 disables the
#: term entirely; the sample floor is the directive's conservative default
#: (the same count the ramp requires before it moves a stage) pending
#: Robert's number - it lives in code, not the live config.
DEFAULT_QUALITY_WEIGHT = 1.0
DEFAULT_QUALITY_MIN_SAMPLES = 10

_CHARS_PER_TOKEN = 4         # the rough prompt-size estimate
_CONTEXT_MARGIN = 1.3        # the answer needs room too, not just the prompt


def _providers(lane_cfg) -> list[str]:
    providers = (lane_cfg or {}).get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    return [str(p) for p in providers]


def _routes_cfg(lane_cfg) -> dict:
    routes = (lane_cfg or {}).get("routes") or {}
    return routes if isinstance(routes, dict) else {}


def _route_order(lane_cfg, kind: str, providers: list[str]) -> list[str]:
    """Rule 1: the kind's route (config key, else built-in default) reorders
    the configured providers; route entries off the provider list drop, and
    any configured provider the route does not name stays as a tail
    fallback. No route for the kind returns the configured order."""
    route = _routes_cfg(lane_cfg).get(kind)
    if route is None:
        route = DEFAULT_ROUTES.get(kind)
    if route is None:
        return list(providers)
    if isinstance(route, str):
        route = [route]
    try:
        listed = [str(p) for p in route if str(p) in providers]
    except TypeError:
        return list(providers)
    return listed + [p for p in providers if p not in listed]


def _slug_for(lane_cfg, doc: dict, provider: str, kind: str) -> str | None:
    """inventory.resolve()'s pick logic run against an already-loaded doc:
    the configured slug wins, a configured slug the snapshot no longer lists
    falls back to the kind's pick, no configured slug uses the pick."""
    configured = inventory.configured_model((lane_cfg or {}).get("models") or {},
                                            provider, kind)
    prov = ((doc or {}).get("providers") or {}).get(provider) or {}
    ids = {m.get("id") for m in prov.get("models") or []}
    picks = prov.get("picks") or {}
    pick = (picks.get(kind) or picks.get("default")
            or next((v for v in picks.values() if v), None))
    if configured and configured in ids:
        return configured
    if configured and doc and prov:
        return pick or configured
    if not configured and pick:
        return pick
    return configured


def _context_of(doc: dict, provider: str, slug) -> int | None:
    """The resolved slug's context window from the inventory doc - None when
    the snapshot does not say (which counts as fits, never a block)."""
    if not slug:
        return None
    prov = ((doc or {}).get("providers") or {}).get(provider) or {}
    for model in prov.get("models") or []:
        if model.get("id") == slug:
            try:
                return int(model["context"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def _context_fit(lane_cfg, doc: dict, providers: list[str], kind: str,
                 prompt) -> list[str]:
    """Rule 2: providers whose model's context is too small for the prompt
    estimate move to the end (not removed); unknown context counts as fits."""
    need = (len(prompt or "") // _CHARS_PER_TOKEN) * _CONTEXT_MARGIN
    fits, tight = [], []
    for provider in providers:
        context = _context_of(doc, provider, _slug_for(lane_cfg, doc, provider, kind))
        (fits if context is None or context >= need else tight).append(provider)
    return fits + tight


def _used_today(settings, providers: list[str], now) -> dict:
    """counts()'s default: today's usage in the provider's own unit -
    requests, or tokens_in + tokens_out for the token-counted ones (Groq)."""
    state_dir = getattr(settings, "state_dir", None)
    out = {}
    for provider in providers:
        counts = usage.daily_counts(state_dir, provider, now)
        out[provider] = (counts["tokens_in"] + counts["tokens_out"]
                         if provider in budget._TOKEN_COUNTED
                         else counts["requests"])
    return out


def _caps(settings, providers: list[str]) -> dict:
    """caps()'s default: budget.effective_cap's configured-or-learned number
    per provider (None = no cap known, fraction 0.0)."""
    out = {}
    for provider in providers:
        try:
            cap, _source = budget.effective_cap(settings, provider)
        except Exception:                                   # noqa: BLE001
            cap = None
        out[provider] = cap
    return out


def _fractions(used: dict, caps: dict, providers: list[str]) -> dict:
    """{provider: used/cap}; no cap known (or an unreadable one) is 0.0."""
    out = {}
    for provider in providers:
        try:
            cap = caps.get(provider)
            out[provider] = float(used.get(provider) or 0) / float(cap) if cap else 0.0
        except (TypeError, ValueError, ZeroDivisionError):
            out[provider] = 0.0
    return out


def _quota_order(routes: dict, kind: str, ordered: list[str],
                 frac: dict) -> list[str]:
    """Rule 3: balance kinds spread to the least-used provider; other kinds
    keep their order but demote a provider at or above soft_ceiling."""
    balance = routes.get("balance")
    if balance is None:
        balance = DEFAULT_BALANCE
    if isinstance(balance, str):
        balance = [balance]
    try:
        ceiling = float(routes.get("soft_ceiling", DEFAULT_SOFT_CEILING))
    except (TypeError, ValueError):
        ceiling = DEFAULT_SOFT_CEILING
    if kind in [str(b) for b in balance]:
        return sorted(ordered, key=lambda p: frac[p])   # stable: ties keep order
    return ([p for p in ordered if frac[p] < ceiling]
            + [p for p in ordered if frac[p] >= ceiling])


def _measured_precision(settings, lane_cfg) -> dict:
    """quality()'s default: the joined {provider: {kind: {"samples",
    "precision"}}} map over both ledgers, scored on the lane's configured
    [free.ramp] window (the module default when unset)."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return {}
    try:
        window = int(((lane_cfg or {}).get("ramp") or {}).get("window"))
    except (TypeError, ValueError):
        window = None
    return quality.provider_kind_precision(state_dir, window=window)


def _quality_order(routes: dict, kind: str, ordered: list[str],
                   load_quality) -> list[str]:
    """Rule 4: among providers whose (provider, kind) bucket has reached the
    sample floor, order by measured precision, best first. The reorder is a
    permutation of the slots measured providers already held - a below-floor
    provider keeps its exact slot, ties keep the incoming order, and no
    provider is ever removed. weight <= 0 or <2 measured providers leaves
    the list untouched. `load_quality` is the () -> quality-map seam - read
    lazily so a disabled term never touches the ledgers."""
    try:
        weight = float(routes.get("quality_weight", DEFAULT_QUALITY_WEIGHT))
    except (TypeError, ValueError):
        weight = DEFAULT_QUALITY_WEIGHT
    if weight <= 0:
        return ordered
    qmap = load_quality()
    if not isinstance(qmap, dict):
        return ordered
    try:
        floor = int(routes.get("quality_min_samples",
                              DEFAULT_QUALITY_MIN_SAMPLES))
    except (TypeError, ValueError):
        floor = DEFAULT_QUALITY_MIN_SAMPLES
    scores = {}
    for provider in ordered:
        entry = (qmap.get(provider) or {}).get(kind) or {}
        try:
            if int(entry.get("samples") or 0) >= floor:
                scores[provider] = float(entry.get("precision"))
        except (TypeError, ValueError):
            continue
    ranked = sorted((p for p in ordered if p in scores),
                    key=lambda p: scores[p], reverse=True)   # stable on ties
    if len(ranked) < 2:
        return ordered
    eligible, rest = set(ranked), iter(ranked)
    return [next(rest) if p in eligible else p for p in ordered]


def order(lane_cfg: dict, kind: str, prompt: str, settings,
          now: datetime | None = None, load_inventory=None,
          counts=None, caps=None, quality=None) -> list[str]:
    """The provider order client.ask should try for this call. See the module
    docstring for the five rules; the seams default to the real state reads
    (inventory.load, usage.daily_counts, budget.effective_cap,
    quality.provider_kind_precision)."""
    providers = _providers(lane_cfg)
    if not providers:
        return []
    kind = str(kind)
    now = now or datetime.now().astimezone()
    ordered = _route_order(lane_cfg, kind, providers)
    doc = (load_inventory
           or (lambda: inventory.load(getattr(settings, "state_dir", None)) or {}))()
    ordered = _context_fit(lane_cfg, doc or {}, ordered, kind, prompt)
    routes = _routes_cfg(lane_cfg)
    used = (counts or (lambda: _used_today(settings, providers, now)))()
    cap_map = (caps or (lambda: _caps(settings, providers)))()
    frac = _fractions(used or {}, cap_map or {}, providers)
    ordered = _quota_order(routes, kind, ordered, frac)
    ordered = _quality_order(routes, kind, ordered,
                             quality or
                             (lambda: _measured_precision(settings, lane_cfg)))
    state_dir = getattr(settings, "state_dir", None)
    live, spent = [], []
    for provider in ordered:
        slug = _slug_for(lane_cfg, doc or {}, provider, kind)
        try:
            until = limits.exhausted_until(state_dir, provider, slug, now)
        except Exception:                                   # noqa: BLE001
            until = None
        (spent if until is not None else live).append(provider)
    return live + spent
