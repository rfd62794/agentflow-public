"""The free lane's provider model inventory (Smart Inventory §3.1-3.2).

One snapshot at `<state_dir>/free/inventory.json`: every configured
provider's model list fetched over its own API, marked chat-capable and
free, plus a deterministic per-task pick and whatever limit the provider
itself reported (OpenRouter's `/key` answer today). Keys are used for the
fetch and are never written to the file, the log or any output.

    {"fetched_at": iso,
     "providers": {"openrouter": {"models": [{"id", "context", "free", "tools",
                                            "created", "notes"}, ...],
                                  "limits": {"requests_per_day": n,
                                             "source": str, ...},
                                  "picks": {"review": id, "summarize": id,
                                            "classify": id}}}}

`agentflow free inventory` prints the snapshot, `--refresh` re-fetches it;
the pulse refreshes it once a day. The router reads `picks` for fallback
when a configured slug is absent from the snapshot.
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_free import budget, client, limits, scorecard as scorecard_mod

INVENTORY_FILE = "inventory.json"

#: The task kinds the router can route for - a pick is chosen per kind.
KINDS = ("review", "summarize", "classify")

#: Vendor allow-list feeding pick scoring (§3.2): well-known labs score over
#: community uploads of equal size. `[free] picks_vendors` overrides.
DEFAULT_VENDORS = frozenset({
    "google", "openai", "meta-llama", "deepseek", "qwen", "mistralai",
    "nvidia", "moonshotai", "z-ai", "minimax", "microsoft", "arcee-ai",
    "openai-community", "stepfun-ai", "thudm", "tngtech", "inclusionai",
})

#: Slug substrings that name a non-chat model on any provider: audio, image,
#: embeddings, moderation/guard classifiers, robotics, rerankers (§3.1's
#: "audio, guard, embeddings and other non-chat" exclusion).
_NON_CHAT_SUBSTRINGS = (
    "whisper", "tts", "transcribe", "chirp", "lyria", "veo", "imagen",
    "image", "embed", "guard", "moderation", "safeguard", "rerank",
    "playai", "aqa", "robotics", "computer-use", "audio", "video",
    "music", "factcheck", "promptguard",
)

#: Per-kind weight on the context/tool terms - a review reads whole diffs,
#: a classify sees a log tail; the relative ordering is the directive's.
_WEIGHTS = {
    "review":    {"context": 1.5, "tools": 2.0},
    "summarize": {"context": 1.0, "tools": 0.5},
    "classify":  {"context": 0.6, "tools": 0.0},
    "default":   {"context": 1.0, "tools": 1.0},
}


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _zero(value) -> bool:
    """A price field that means free: "0", 0, "0.0", "$0", "$0.00"."""
    if value is None:
        return False
    try:
        return float(str(value).strip().lstrip("$")) == 0.0
    except ValueError:
        return False


def _price(value) -> float | None:
    """A price field as a float - "0", 0, "2.50", "$0.0001" - or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value).strip().lstrip("$"))
    except (TypeError, ValueError):
        return None


def _chat_name(model_id: str) -> bool:
    low = str(model_id or "").lower()
    return bool(low) and not any(tag in low for tag in _NON_CHAT_SUBSTRINGS)


# ---- per-provider list parsing --------------------------------------------------------

def _parse_openrouter(payload: dict) -> list[dict]:
    """`GET /api/v1/models` - `data[]` rows carry `pricing` (string dollars),
    `architecture` (modalities) and `context_length`. Free = both prices zero.
    Chat = text output; vision input is fine, image/audio/embedding output is
    not."""
    out = []
    for row in (payload or {}).get("data") or []:
        mid = row.get("id")
        if not mid or not _chat_name(mid):
            continue
        pricing = row.get("pricing") or {}
        if not (_zero(pricing.get("prompt")) and _zero(pricing.get("completion"))):
            free = False
        else:
            free = True
        arch = row.get("architecture") or {}
        out_mods = [str(m).lower() for m in (arch.get("output_modalities") or ["text"])]
        modality = str(arch.get("modality") or "")
        chat = "text" in out_mods
        if "->" in modality:
            chat = chat and modality.rsplit("->", 1)[1].strip() == "text"
        if not chat:
            continue
        supported = {str(p) for p in row.get("supported_parameters") or []}
        top = row.get("top_provider") or {}
        out.append({
            "id": mid,
            "context": _int(row.get("context_length") or top.get("context_length")),
            "free": free,
            "tools": bool(supported & {"tools", "tool_choice", "function_calling"}),
            "created": _int(row.get("created")),
            "notes": "+".join(arch.get("input_modalities") or ["text"]) + " input",
            "pricing": {"prompt": _price(pricing.get("prompt")),
                        "completion": _price(pricing.get("completion"))},
        })
    return out


def _parse_groq(payload: dict) -> list[dict]:
    """`GET /openai/v1/models` - `data[]` rows. Every model Groq lists rides
    the free tier; non-chat names (whisper, tts, prompt-guard) drop out."""
    out = []
    for row in (payload or {}).get("data") or []:
        mid = row.get("id")
        if not mid or not _chat_name(mid):
            continue
        out.append({
            "id": mid,
            "context": _int(row.get("context_window")),
            "free": True,
            "tools": True,
            "created": _int(row.get("created")),
            "notes": str(row.get("owned_by") or ""),
        })
    return out


def _parse_gemini(payload: dict) -> list[dict]:
    """`GET /v1beta/models` - `models[]` rows named `models/<slug>`. Chat =
    `generateContent` in supportedGenerationMethods. Gemini publishes no
    prices on this endpoint: every listed model has a documented free tier,
    marked free with a note."""
    out = []
    for row in (payload or {}).get("models") or []:
        name = str(row.get("name") or "")
        mid = name.split("/", 1)[-1]
        methods = {str(m) for m in row.get("supportedGenerationMethods") or []}
        if not mid or "generateContent" not in methods or not _chat_name(mid):
            continue
        out.append({
            "id": mid,
            "context": _int(row.get("inputTokenLimit")),
            "free": True,
            "tools": True,
            "created": None,
            "notes": "free tier per docs",
        })
    return out


def _parse_vercel(payload: dict) -> list[dict]:
    """`GET /v1/models` on the AI gateway - rows price like OpenRouter's
    (`pricing.input`/`output` or `prompt`/`completion`). Free = $0 both ways."""
    out = []
    rows = (payload or {}).get("data") or (payload or {}).get("models") or []
    for row in rows:
        mid = row.get("id")
        if not mid or not _chat_name(mid):
            continue
        pricing = row.get("pricing") or row.get("cost") or {}
        free = (row.get("free") is True
                or (_zero(pricing.get("prompt") or pricing.get("input"))
                    and _zero(pricing.get("completion") or pricing.get("output"))))
        out.append({
            "id": mid,
            "context": _int(row.get("context_window") or row.get("context_length")),
            "free": free,
            "tools": bool(row.get("tools", True)),
            "created": _int(row.get("created")),
            "notes": str(row.get("owned_by") or row.get("provider") or ""),
        })
    return out


_PARSERS = {"openrouter": _parse_openrouter, "groq": _parse_groq,
            "gemini": _parse_gemini, "vercel": _parse_vercel}


def list_url(provider: str, base: str) -> str:
    """The model-list endpoint for a provider chat base URL. Gemini's chat
    base ends `/v1beta/openai/` while its model list lives at `/v1beta`."""
    base = base.rstrip("/")
    if provider == "gemini" and base.endswith("/openai"):
        base = base[: -len("/openai")]
    return f"{base}/models"


def _auth_headers(provider: str, key: str) -> dict:
    if provider == "gemini":
        return {"x-goog-api-key": key}
    return {"Authorization": f"Bearer {key}"}


def fetch_json(url: str, provider: str, key: str, opener) -> dict:
    request = urllib.request.Request(url, headers=_auth_headers(provider, key))
    with opener(request, timeout=client.TIMEOUT_S) as response:
        return json.loads(response.read().decode("utf-8"))


def openrouter_limits(opener, key: str, base: str | None = None) -> dict | None:
    """`GET /api/v1/key` - the free-lane daily counter the account reports.
    Returns {"requests_per_day": n, "remaining": n|None} or None when the
    answer does not carry the free-model field."""
    base = (base or client.PROVIDERS.get("openrouter") or "").rstrip("/")
    if not base:
        return None
    try:
        payload = fetch_json(f"{base}/key", "openrouter", key, opener)
    except Exception:                                   # noqa: BLE001
        return None
    data = (payload or {}).get("data") or {}
    cap = _int(data.get("free_model_daily_requests"))
    if cap is None:
        cap = _int(data.get("limit"))
    if cap is None:
        return None
    return {"requests_per_day": cap, "remaining": _int(data.get("limit_remaining"))}


# ---- picks ----------------------------------------------------------------------------

def _score(model: dict, kind: str, card: dict, vendors: frozenset) -> float:
    """context (scaled) + tools + vendor allow-list + recency + scorecard -
    the §3.2 terms, deterministic on a fixed snapshot."""
    w = _WEIGHTS.get(kind, _WEIGHTS["default"])
    ctx = min(_int(model.get("context")) or 0, 1_000_000) / 100_000.0
    tools = 1.0 if model.get("tools") else 0.0
    vendor = str(model.get("id") or "").split("/", 1)[0]
    vend = 3.0 if vendor in vendors else 0.0
    created = _int(model.get("created")) or 0
    recency = min(5.0, max(0.0, (created - 1_700_000_000) / 100_000_000.0))
    entry = (card or {}).get(model.get("id")) or {}
    trials = int(entry.get("pass") or 0) + int(entry.get("fail") or 0)
    evidence = 4.0 * int(entry.get("pass") or 0) / trials if trials else 0.0
    return w["context"] * ctx + w["tools"] * tools + vend + recency + evidence


def picks_for(models: list[dict], *, kinds=KINDS, card: dict | None = None,
              vendors: frozenset | None = None) -> dict:
    """`{kind: best free chat model id}` for this provider's parsed list.
    Deterministic: score then id, so a fixed fixture picks the same slug
    every time."""
    vendors = vendors or DEFAULT_VENDORS
    card = card or {}
    free_chat = [m for m in models if m.get("free")]
    out = {}
    for kind in kinds:
        best = max(free_chat, key=lambda m: (_score(m, kind, card, vendors), m["id"]),
                   default=None)
        out[kind] = best["id"] if best else None
    return out


# ---- the snapshot ---------------------------------------------------------------------

def _write(state_dir, doc: dict) -> Path:
    folder = Path(state_dir) / "free"
    folder.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(doc, indent=2, sort_keys=True, default=str) + "\n")
    path = folder / INVENTORY_FILE
    os.replace(tmp, path)
    return path


def load(state_dir) -> dict | None:
    """The stored snapshot, or None when missing/unreadable."""
    try:
        doc = json.loads((Path(state_dir) / "free" / INVENTORY_FILE).read_text(
            encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return doc if isinstance(doc, dict) else None


def refresh(lane_cfg: dict, state_dir, *, settings=None, opener=None,
            read_secret=None, now: datetime | None = None) -> dict:
    """Fetch every configured provider's model list, mark, pick and store.
    Provider errors land in `errors` - one provider's failure never blanks
    another's data. Keys are fetched for auth only; nothing is persisted."""
    now = now or datetime.now()
    opener = opener or urllib.request.urlopen
    lane = lane_cfg if isinstance(lane_cfg, dict) else {}
    providers = lane.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    settings = settings or client._settings(lane)
    vendors = frozenset(str(v) for v in lane.get("picks_vendors") or DEFAULT_VENDORS)
    card = scorecard_mod.load(state_dir)
    doc: dict = {"fetched_at": now.isoformat(timespec="seconds"), "providers": {}}
    errors = []
    for provider in providers:
        base = client.PROVIDERS.get(provider)          # the gate Vercel waits behind
        if not base:
            errors.append(f"{provider}: no such provider")
            continue
        key = client._key(settings, provider, read_secret)
        if not key:
            errors.append(f"{provider}: no {client.KEY_VARS.get(provider, 'key')}")
            continue
        try:
            payload = fetch_json(list_url(provider, base), provider, key, opener)
        except urllib.error.HTTPError as exc:
            errors.append(f"{provider}: HTTP {exc.code}")
            continue
        except Exception as exc:                        # noqa: BLE001
            errors.append(f"{provider}: {exc}")
            continue
        models = _PARSERS[provider](payload)
        provider_limits: dict = {}
        if provider == "openrouter":
            measured = openrouter_limits(opener, key, base)
            if measured:
                provider_limits = {**measured, "source": "GET /api/v1/key",
                                   "learned_at": now.isoformat(timespec="seconds")}
                try:
                    limits.learn_cap(state_dir, "openrouter",
                                     measured["requests_per_day"],
                                     source="GET /api/v1/key",
                                     remaining=measured.get("remaining"), now=now)
                except Exception:                       # noqa: BLE001
                    pass
        doc["providers"][provider] = {
            "models": models,
            "limits": provider_limits,
            "picks": picks_for(models, card=card, vendors=vendors),
        }
    if errors:
        doc["errors"] = errors
    _write(state_dir, doc)
    return doc


# ---- routing helpers ------------------------------------------------------------------

def configured_model(models_cfg: dict, provider: str, kind: str) -> str | None:
    """The configured slug for this provider: a flat `[free.models] provider = "slug"`
    or a per-kind table `[free.models.openrouter] review = "a" default = "b"`."""
    entry = (models_cfg or {}).get(provider)
    if isinstance(entry, dict):
        return (entry.get(kind) or entry.get("default")
                or next((v for v in entry.values() if v), None))
    return entry


def resolve(lane_cfg: dict, provider: str, kind: str, state_dir, *,
            settings=None, opener=None, read_secret=None) -> tuple:
    """(slug, fell_back) - the configured slug when it still exists in the
    snapshot, else the provider's pick for this kind. A vanished slug falls
    back instead of silently calling a model the provider no longer serves;
    no inventory at all leaves the configured slug alone.

    OpenRouter addition (mail #853181, budget.paid_pick): when
    `[free.paid_models]` names an openrouter slug, the ACCOUNT's /credits
    balance picks - the paid slug while it is above `[free]
    openrouter_paid_floor_usd` (default 0.50), the resolved free slug below
    it or whenever the balance cannot be read (fail closed, never paid
    blind). settings/opener/read_secret are the same seams client.ask uses;
    with settings=None - how client.ask calls this, positionally - the pick
    sees a lane-only namespace whose key sources are env first, then the
    install's secrets_file via AGENTFLOW_CONFIG. A picker error keeps the
    resolved slug - it degrades to today's behaviour, it never raises."""
    models_cfg = (lane_cfg or {}).get("models") or {}
    configured = configured_model(models_cfg, provider, kind)
    doc = load(state_dir)
    prov = ((doc or {}).get("providers") or {}).get(provider) or {}
    ids = {m.get("id") for m in prov.get("models") or []}
    picks = prov.get("picks") or {}
    pick = (picks.get(kind) or picks.get("default")
            or next((v for v in picks.values() if v), None))
    if configured and configured in ids:
        slug, fell_back = configured, False
    elif configured and doc and prov and configured not in ids:
        slug, fell_back = pick or configured, bool(pick)
    elif not configured and pick:
        slug, fell_back = pick, bool(pick)
    else:
        slug, fell_back = configured, False
    paid_slug = configured_model((lane_cfg or {}).get("paid_models") or {},
                                 provider, kind)
    if provider == "openrouter" and paid_slug and paid_slug != slug:
        try:
            st = settings if settings is not None else SimpleNamespace(
                free=lane_cfg if isinstance(lane_cfg, dict) else {},
                secrets_file=None, state_dir=state_dir)
            slug, _held = budget.paid_pick(st, paid_slug, slug,
                                           opener=opener,
                                           read_secret=read_secret)
        except Exception:                               # noqa: BLE001
            pass
    return slug, fell_back


def vanished(lane_cfg: dict, state_dir) -> list[tuple]:
    """[(provider, configured_slug, pick_slug)] for every configured slug that
    the snapshot no longer lists - doctor's warning input and the proof the
    router is not reading config blindly."""
    out = []
    doc = load(state_dir)
    if not doc:
        return out
    lane = lane_cfg if isinstance(lane_cfg, dict) else {}
    providers = lane.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    models_cfg = lane.get("models") or {}
    for provider in providers:
        prov = (doc.get("providers") or {}).get(provider)
        if not prov:
            continue
        ids = {m.get("id") for m in prov.get("models") or []}
        picks = prov.get("picks") or {}
        entry = models_cfg.get(provider)
        slugs = set(entry.values()) if isinstance(entry, dict) else {entry}
        for slug in sorted(s for s in slugs if s):
            if slug not in ids:
                out.append((provider, slug,
                            picks.get("review") or next((v for v in picks.values() if v), None)))
    return out
