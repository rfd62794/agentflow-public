"""The free lane's provider table and ordered-fallback client (F1, F2).

One OpenAI-compatible chat-completions POST per attempt, stdlib urllib only.
Every failure path folds into a (False, reason, meta) return - nothing here
ever raises into the flow beat.

Smart Inventory additions (§3.2-3.3): the model slug for a call comes from
inventory.resolve() - `[free.models]` per-kind entries win, the inventory's
per-kind pick is the fallback, and a configured slug that vanished from the
provider's list falls back to the pick (doctor names it). Groq's
`x-ratelimit-*` headers are recorded on every response; a 429 marks the
model exhausted in the limits store; every 50th OpenRouter call re-reads
`/key` for the measured free-tier cap. (inventory.py imports this module for
PROVIDERS/KEY_VARS, so the import below stays lazy inside ask() - module-level
would be a cycle.)
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_free import budget, call_meta, limits, model_limits, usage

PROVIDERS = {
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "groq": "https://api.groq.com/openai/v1",
    "vercel": "https://ai-gateway.vercel.sh/v1",
}

# Provider -> the env var / secrets-file name holding its key: doctor.KEY_VARS,
# one name per provider.
KEY_VARS = {"openrouter": "OPENROUTER_API_KEY",
            "gemini": "GEMINI_API_KEY",
            "groq": "GROQ_API_KEY",
            "vercel": "AI_GATEWAY_API_KEY"}

TIMEOUT_S = 60
# Cloudflare (Groq) rejects urllib's default User-Agent with HTTP 403 / 1010.
USER_AGENT = "agentflow-free/1"

#: The egress hook every ask() applies to its prompt before any provider sees
#: it. The free package cannot import the loop's scrubber - the architecture
#: ratchet refuses that edge - so it arrives by injection:
#: agentflow_loop.free_egress.register() is installed by egress_boot (agentflow_loop.egress_boot).
#: None fails closed: ask() refuses rather than send an unscrubbed prompt.
_EGRESS = None


def set_egress(fn) -> None:
    """Register the prompt egress hook: fn(prompt_text, settings=None) -> str.
    agentflow_loop.free_egress.register() installs the real scrubber (via egress_boot).
    set_egress(None) unregisters - used by tests; an unregistered hook fails
    closed, never raw."""
    global _EGRESS
    _EGRESS = fn


def _egress_prompt(prompt, settings=None):
    """The prompt after the registered hook, or None when the call must
    refuse: no hook registered, the hook raised, or it returned non-text.
    Fail closed - the raw prompt never falls through to a provider."""
    if _EGRESS is None:
        return None
    try:
        out = _EGRESS(str(prompt or ""), settings=settings)
    except Exception:                                   # noqa: BLE001
        return None
    return out if isinstance(out, str) else None


def _settings(lane_cfg: dict):
    """The fallback Settings when the caller passes none: a bare namespace over
    lane_cfg. The install's real Settings (secrets_file, state_dir) only ever
    arrive through ask's `settings=` seam - this package never imports
    agentflow_loop to get them (that edge is the cycle the ratchet refuses)."""
    return SimpleNamespace(free=lane_cfg, secrets_file=None, state_dir=None)


def _key(settings, provider: str, read_secret=None) -> str | None:
    """env first, then the install's secrets_file - doctor._free_key's exact
    precedence, with the reader injected so this package never reaches back
    into agentflow_loop. No reader means env-only. The value only ever reaches
    the Authorization header."""
    var = KEY_VARS[provider]
    if os.environ.get(var):
        return os.environ[var]
    path = getattr(settings, "secrets_file", None)
    if path and read_secret is not None:
        return read_secret(Path(path), {var})
    return None


def _record(settings, provider: str, slug: str, kind: str,
            tokens_in: int, tokens_out: int, ok: bool,
            ratelimit: dict | None = None, shadow: bool = False,
            who: dict | None = None, failure: str | None = None,
            status: int | None = None,
            cost_usd: float | None = None) -> None:
    """One usage event per attempted call - providers skipped before the call
    (no key, gate refusal, no model) never reach here. No state_dir means
    nowhere to write: skip, never raise. `ratelimit` carries the provider's
    own x-ratelimit-* headers (§3.3: Groq's numbers ARE the ledger). `shadow`
    marks a replay call so its spend is distinguishable in the ledger.
    `who` carries the call's attribution labels (caller, repo). `failure`
    and `status` are the failure detail a row may safely carry: a class word
    and an HTTP status, never provider message text (it names the account
    and can echo prompt content)."""
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return
    event = {"ts": datetime.now().isoformat(timespec="seconds"),
             "provider": provider, "model": slug, "kind": kind,
             "tokens_in": tokens_in, "tokens_out": tokens_out, "ok": ok}
    if ratelimit:
        event["ratelimit"] = ratelimit
    if shadow:
        event["shadow"] = True
    event.update({key: value for key, value in (who or {}).items() if value})
    if not ok and failure:
        event["error_class"] = failure
        if status is not None:
            event["http_status"] = status
    if cost_usd is not None:
        # The provider's own per-call charge (OpenRouter's usage.cost) - kept so the
        # shared usage ledger can count paid free-lane calls in dollars (USAGE_LEDGER.md).
        event["cost_usd"] = cost_usd
    usage.record(state_dir, event)


def _ratelimit(headers) -> dict:
    """The x-ratelimit-* subset of a response header set, lower-cased. Never
    raises on a fake or headerless response object."""
    try:
        return {str(k).lower(): str(v) for k, v in headers.items()
                if str(k).lower().startswith("x-ratelimit-")}
    except Exception:                                   # noqa: BLE001
        return {}


def _error_detail(exc: urllib.error.HTTPError) -> str:
    """The provider's error message when the body parses - the quota hint the
    429 classifier needs lives there, not in the numeric `code` - else the raw
    body's first slice, else ""."""
    try:
        body = exc.read().decode("utf-8")
    except Exception:                                   # noqa: BLE001
        return ""
    try:
        err = json.loads(body).get("error") or {}
    except (ValueError, AttributeError):
        return body[:200]
    return str(err.get("message") or err.get("status") or err.get("code") or "")


def _after_call(settings, provider: str, opener, key: str, base: str) -> None:
    """Post-attempt bookkeeping that is not the call's result: OpenRouter's
    /key re-read on the §3.3 cadence. Never raises - it is a probe, not the
    work."""
    if provider != "openrouter":
        return
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return
    try:
        if not limits.probe_due(state_dir, provider):
            return
        from agentflow_free import inventory
        measured = inventory.openrouter_limits(opener, key, base)
        limits.probe_done(state_dir, provider)
        if measured:
            limits.learn_cap(state_dir, provider, measured["requests_per_day"],
                             source="GET /api/v1/key",
                             remaining=measured.get("remaining"))
    except Exception:                                   # noqa: BLE001
        pass


def _headers_dict(headers) -> dict:
    try:
        return {str(k): str(v) for k, v in (headers or {}).items()}
    except Exception:                                   # noqa: BLE001
        try:
            return dict(headers or {})
        except Exception:                               # noqa: BLE001
            return {}


def _inventory_model_row(inventory, state_dir, provider: str, slug: str) -> dict:
    """The inventory row for `slug`, or {} - today's catalog carries neither an
    output cap nor reasoning-effort levels, so missing data is normal."""
    if inventory is None or not state_dir:
        return {}
    try:
        doc = inventory.load(state_dir) or {}
        rows = ((doc.get("providers") or {}).get(provider) or {}).get("models") or []
    except Exception:                                   # noqa: BLE001
        return {}
    for row in rows:
        if isinstance(row, dict) and row.get("id") == slug:
            return row
    return {}


def _catalog_caps(row: dict) -> dict:
    """The output cap fields the catalog actually carries. `context` is never
    an output cap; the hard ceiling applies when neither optional field exists."""
    caps = {}
    try:
        max_output = int((row or {}).get("max_output"))
        if max_output > 0:
            caps["max_output"] = max_output
    except (TypeError, ValueError):
        pass
    levels = (row or {}).get("reasoning_effort_levels")
    if isinstance(levels, list) and all(isinstance(level, str) for level in levels):
        caps["reasoning_effort_levels"] = list(levels)
    return caps


_FREE_TIER_PROVIDERS = ("groq", "gemini")


def _free_slug(provider: str, slug: str, row: dict) -> bool:
    """groq and gemini are whole free tiers; openrouter/vercel need a `:free`
    id or an inventory row marked free."""
    return (provider in _FREE_TIER_PROVIDERS or str(slug or "").endswith(":free")
            or bool((row or {}).get("free")))


def _limits_skip(entry: dict, now: datetime) -> str | None:
    """`backoff` or `min_interval` when learned per-model limits hold this
    call back. ask never sleeps: the caller folds the skip into fallback."""
    backoff = model_limits.parse_dt((entry or {}).get("backoff_until"))
    if backoff is not None and backoff > now:
        return "backoff"
    try:
        interval = float((entry or {}).get("min_interval_s") or 0)
    except (TypeError, ValueError):
        interval = 0
    last = model_limits.parse_dt((entry or {}).get("last_update"))
    if interval > 0 and last is not None and (now - last).total_seconds() < interval:
        return "min_interval"
    return None


def _choice(data: dict) -> dict:
    try:
        choice = (data or {}).get("choices")[0]
    except (AttributeError, IndexError, TypeError):
        return {}
    return choice if isinstance(choice, dict) else {}


def _finish_reason(data: dict):
    return _choice(data).get("finish_reason")


def _content(data: dict):
    message = _choice(data).get("message")
    return message.get("content") if isinstance(message, dict) else None


def _usage_numbers(data: dict) -> tuple[int, int, int | None, float | None]:
    use = (data or {}).get("usage") if isinstance(data, dict) else {}
    if not isinstance(use, dict):
        use = {}
    try:
        tokens_in = int(use.get("prompt_tokens") or 0)
    except (TypeError, ValueError):
        tokens_in = 0
    try:
        tokens_out = int(use.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        tokens_out = 0
    cached_raw = (use.get("prompt_tokens_details") or {}).get("cached_tokens") \
        if isinstance(use.get("prompt_tokens_details") or {}, dict) else None
    cached_in = int(cached_raw) if isinstance(cached_raw, (int, float)) else None
    cost = None
    if use.get("cost") is not None:
        try:
            cost = float(use.get("cost"))
        except (TypeError, ValueError):
            cost = None
    return tokens_in, tokens_out, cached_in, cost


def _attempt_meta(provider: str, slug: str, route: list, fell_back: bool,
                  entry: dict | None, outcome, data: dict | None,
                  attempts: int = 1) -> dict:
    meta = {"provider": provider, "model": slug, "route": list(route),
            "attempts": attempts}
    if fell_back:
        meta["pick_fallback"] = True
    if entry is not None:
        meta["max_tokens_used"] = entry.get("max_tokens")
    finish = _finish_reason(data or {})
    if finish is not None:
        meta["finish_reason"] = finish
    if provider == "openrouter":
        cost = _usage_numbers(data or {})[3]
        if cost is not None:
            meta["cost_usd"] = cost
    if outcome is not None and outcome.kind != "ok":
        meta["limits_event"] = outcome.kind
        if outcome.retry_after is not None:
            meta["retry_after"] = outcome.retry_after
    return meta


def ask(lane_cfg: dict, prompt: str, *, kind: str,
        settings=None, opener=None, read_secret=None,
        shadow: bool = False, repo=None, caller: str | None = None) -> tuple[bool, str, dict]:
    """Try lane_cfg["providers"] in order, routing each to the model
    inventory.resolve() picks for `kind` (a `[free.models]` per-kind entry or
    flat slug wins; the provider's inventory pick is the fallback).
    Returns (True, answer_text, meta) on the first success, or
    (False, reason, meta) once every provider is exhausted or unconfigured.
    Never raises — every failure path (network error, non-2xx, malformed JSON,
    budget refusal) is caught and folded into the (False, reason, meta) return.
    meta carries at least {"provider": <last tried or None>, "model": <slug or None>}.
    kind is one of "summarize", "verify", "research", or "ask" (the human CLI) —
    it selects the per-kind model pick and rides the usage event.

    `settings`, `opener` and `read_secret` are seams: settings defaults to a
    bare lane namespace, opener to urllib.request.urlopen, and read_secret to
    env-only key lookup - the real callers pass the install's Settings and
    doctor.read_secret. Tests pass all three. `shadow` marks the call's usage
    events as replay spend (free_shadow_replay); the call still rides the
    same budgets, keys and providers as a live one.

    `repo` and `caller` are usage-row labels, not a gate: `repo` names the
    repository the prompt's content came from (a name, a list of names, or
    None - defaulting to the innermost `call_meta.repo_scope`), and `caller`
    names the call site (defaulting to the caller's `module.function`). Every
    row carries them when given; a failing row also carries `error_class`
    and `http_status`, never provider message text - an error body names the
    account and can echo prompt content.

    The prompt crosses the registered egress hook (`set_egress`, installed by
    agentflow_loop.free_egress via egress_boot) exactly once, at the top, before
    routing.order, the request body and any usage/log text see it. With no
    hook the call refuses: (False, "egress scrub not registered", meta), and
    nothing reaches a provider.

    With a state_dir the call also rides the adaptive per-model limits store:
    the body carries that key's max_tokens, the timeout comes from the same
    entry, non-ok outcomes are classified and recorded, and only an `ok`
    answer is returned as an answer. With no state_dir this function keeps the
    pre-adaptive request body, fixed timeout and parsing behaviour exactly.
    """
    opener = opener or urllib.request.urlopen
    lane_cfg = lane_cfg if isinstance(lane_cfg, dict) else {}
    providers = lane_cfg.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    models = lane_cfg.get("models") or {}
    meta = {"provider": None, "model": None}
    settings = settings if settings is not None else _settings(lane_cfg)
    who = {"caller": caller or call_meta.caller_name(),
           "repo": call_meta.label(repo if repo is not None
                                   else call_meta.current_repo())}
    prompt = _egress_prompt(prompt, settings)
    if prompt is None:
        return False, "egress scrub not registered", meta
    if not providers:
        return False, "not configured: [free].providers is empty in agentflow.toml", meta
    state_dir = getattr(settings, "state_dir", None)
    adaptive = bool(state_dir)
    try:
        from agentflow_free import inventory      # lazy: inventory imports client
    except Exception:                             # noqa: BLE001
        inventory = None
    try:
        from agentflow_free import routing        # pure ordering (Free_Provider_Routing)
        providers = routing.order(lane_cfg, kind, prompt, settings) or providers
    except Exception:                             # noqa: BLE001
        pass                                      # an ordering failure keeps the configured order
    last = ""
    limits_fail = None          # (message, meta) of a truncation that ended a provider
    for provider in providers:
        base = PROVIDERS.get(provider)
        meta = {"provider": provider, "model": None}
        if not base:
            last = f"{provider}: no such provider (known: {', '.join(PROVIDERS)})"
            continue
        slug, fell_back = None, False
        if inventory is not None:
            try:
                slug, fell_back = inventory.resolve(lane_cfg, provider, kind, state_dir)
            except Exception:                     # noqa: BLE001
                slug, fell_back = None, False
        if slug is None:
            entry_cfg = models.get(provider)
            slug = (entry_cfg.get(kind) or entry_cfg.get("default")) \
                if isinstance(entry_cfg, dict) else entry_cfg
        meta = {"provider": provider, "model": slug}
        if not slug:
            last = f"{provider}: no model in [free.models]"
            continue
        try:
            allowed, why = budget.gate(settings, provider, model=slug,
                                       opener=opener, read_secret=read_secret,
                                       base_url=base)
        except Exception as exc:                        # noqa: BLE001
            allowed, why = False, f"budget gate raised: {exc}"
        if not allowed:
            last = why
            continue
        key = _key(settings, provider, read_secret)
        if key is None:
            # A provider with no key resolved is treated as if it returned 429.
            last = f"{provider}: no {KEY_VARS[provider]} in env or secrets_file"
            continue

        limit_key = model_limits.key_for(provider, slug, kind)
        pins = model_limits.pins_for(lane_cfg, slug) if adaptive else {}
        row = _inventory_model_row(inventory, state_dir, provider, slug) if adaptive else {}
        catalog_caps = _catalog_caps(row)
        free_slug = _free_slug(provider, slug, row)
        if adaptive:
            entry = model_limits.get_entry(state_dir, limit_key, pins)
            skip = _limits_skip(entry, datetime.now().astimezone())
            if skip:
                last = f"{provider}: adaptive {skip} for {slug}"
                meta = {"provider": provider, "model": slug,
                        "limits_event": skip, "route": list(providers)}
                continue

        retries = 0
        carried = None
        while True:
            if retries:
                # Every retry is a provider call: the request cap gates it too.
                try:
                    again, why = budget.gate(settings, provider, model=slug,
                                             opener=opener, read_secret=read_secret,
                                             base_url=base)
                except Exception as exc:                # noqa: BLE001
                    again, why = False, f"budget gate raised: {exc}"
                if not again:
                    last = why
                    limits_fail = ("truncated after retries", meta)
                    break
            entry = (model_limits.get_entry(state_dir, limit_key, pins, stored=carried)
                     if adaptive else None)
            body_obj = {"model": slug,
                        "messages": [{"role": "user", "content": prompt}]}
            timeout = TIMEOUT_S
            if adaptive:
                body_obj["max_tokens"] = int(entry.get("max_tokens") or model_limits.DEFAULT_MAX_TOKENS)
                timeout = float(entry.get("timeout_s") or TIMEOUT_S)
                if provider == "openrouter":
                    body_obj["usage"] = {"include": True}
                    if entry.get("reasoning_effort"):
                        body_obj["reasoning_effort"] = entry["reasoning_effort"]
            body = json.dumps(body_obj).encode("utf-8")
            request = urllib.request.Request(f"{base.rstrip('/')}/chat/completions", data=body,
                                             headers={"Content-Type": "application/json",
                                                      "User-Agent": USER_AGENT,
                                                      "Authorization": f"Bearer {key}"})
            started = time.monotonic()
            data, http_error, error = None, None, None
            rl = {}
            try:
                with opener(request, timeout=timeout) as response:
                    rl = _ratelimit(getattr(response, "headers", None))
                    data = json.loads(response.read().decode("utf-8"))
                seconds = time.monotonic() - started
            except urllib.error.HTTPError as exc:
                seconds = time.monotonic() - started
                http_error = exc
                rl = _ratelimit(getattr(exc, "headers", None))
            except Exception as exc:                        # noqa: BLE001 - network/timeout/bad JSON
                seconds = time.monotonic() - started
                error = exc

            outcome = None
            if adaptive:
                if http_error is not None:
                    outcome = model_limits.classify(
                        {"headers": _headers_dict(getattr(http_error, "headers", None))},
                        http_error.code, seconds, False)
                elif error is not None:
                    outcome = model_limits.classify(
                        None, None, seconds, model_limits.is_timeout_exc(error))
                else:
                    outcome = model_limits.classify(data, 200, seconds, False)
                before_entry = dict(entry or model_limits.default_entry())
                try:
                    updated_entry = model_limits.record(
                        state_dir, limit_key, before_entry, outcome, catalog_caps,
                        pins=pins, allow_raise=free_slug)
                except Exception:                       # noqa: BLE001
                    updated_entry = before_entry
                carried = updated_entry

            if http_error is not None or error is not None:
                if http_error is not None:
                    detail = _error_detail(http_error)
                    try:
                        if http_error.code == 429:
                            limits.on_429(state_dir, provider, slug,
                                          call_meta.redact_ids(detail))
                        if rl:
                            limits.note_rate_headers(state_dir, provider, rl)
                    except Exception:                   # noqa: BLE001
                        pass
                    last = f"{provider}: HTTP {http_error.code}" + \
                        (f" - {detail}" if detail else "")
                else:
                    last = f"{provider}: {error}"
                _record(settings, provider, slug, kind, 0, 0, False,
                        ratelimit=rl if http_error is not None else None,
                        shadow=shadow, who=who,
                        status=http_error.code if http_error is not None else None,
                        failure=call_meta.error_class(
                            http_error.code if http_error is not None else None,
                            error))
                _after_call(settings, provider, opener, key, base)
                if adaptive:
                    meta = _attempt_meta(provider, slug, providers, fell_back,
                                         entry, outcome, data, retries + 1)
                break

            tokens_in, tokens_out, cached_in, call_cost = _usage_numbers(data or {})
            if rl:
                try:
                    limits.note_rate_headers(state_dir, provider, rl)
                except Exception:                       # noqa: BLE001
                    pass

            if adaptive:
                ok_call = outcome.kind == "ok"
                failure = None if ok_call else outcome.kind
                if failure == "error" and not _choice(data):
                    failure = "malformed_response"
                _record(settings, provider, slug, kind, tokens_in, tokens_out,
                        ok_call, ratelimit=rl, shadow=shadow, who=who,
                        failure=failure, cost_usd=call_cost)
                _after_call(settings, provider, opener, key, base)
                meta = _attempt_meta(provider, slug, providers, fell_back,
                                     entry, outcome, data, retries + 1)
                if ok_call:
                    meta.update({"tokens_in": tokens_in, "tokens_out": tokens_out,
                                 "cached_in": cached_in})
                    return True, _content(data), meta
                last = f"{provider}: {outcome.kind}"
                if outcome.kind == "error" and not _choice(data):
                    last = f"{provider}: malformed response"
                if outcome.kind in ("truncated", "null_content"):
                    if free_slug:
                        raised = int(updated_entry.get("max_tokens") or 0) > \
                            int(before_entry.get("max_tokens") or 0)
                        if retries < 2 and raised:
                            retries += 1
                            continue
                        limits_fail = ("truncated after retries", meta)
                    else:
                        limits_fail = ("truncated; paid model not retried", meta)
                break

            try:
                text = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                last = f"{provider}: malformed response"
                _record(settings, provider, slug, kind, 0, 0, False, shadow=shadow,
                        who=who, failure="malformed_response")
                _after_call(settings, provider, opener, key, base)
                break
            _record(settings, provider, slug, kind, tokens_in, tokens_out, True,
                    ratelimit=rl, shadow=shadow, who=who, cost_usd=call_cost)
            _after_call(settings, provider, opener, key, base)
            meta = {"provider": provider, "model": slug,
                    "tokens_in": tokens_in, "tokens_out": tokens_out,
                    "cached_in": cached_in,
                    "route": list(providers)}
            if fell_back:
                meta["pick_fallback"] = True
            return True, text, meta

    if limits_fail is not None:
        # A truncation is a limits record: later providers were still tried,
        # and the caller sees the truncation (never a scoreable failure).
        message, meta = limits_fail
        meta = dict(meta, last_error=last, route=list(providers))
        return False, message, meta
    meta["last_error"] = last
    meta["route"] = list(providers)
    return False, "every free provider exhausted", meta
