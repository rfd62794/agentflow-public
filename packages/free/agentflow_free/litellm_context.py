"""LiteLLM's published context windows, as a report-only check on the free inventory.

OSS_Ledger_Cross_Checks_Directive, part 3. The free lane's fit rule
(routing._context_fit) counts a model whose `context` the inventory snapshot does not
give as fitting. LiteLLM publishes `max_input_tokens` for many models in
`model_prices_and_context_window.json` (MIT data). A trimmed extract of one pinned copy
is vendored beside this module:

- data/litellm_context_windows.json - model id, provider, max_input_tokens and
  max_output_tokens for the free lane's providers, with the upstream tag, commit and
  sha256 and the MIT notice inside it. Made by scripts/make_litellm_context_windows.py.
- data/litellm_context_windows.json.sha256 - the extract's digest, checked on every load.
- data/litellm_context_windows.LICENSE - the upstream LICENSE, verbatim.

Data only: the litellm package is on the avoid list and is never installed, imported or
run, and nothing here fetches. This module changes no routing and no inventory: it only
answers which free models have no context or one that disagrees with LiteLLM.

Matching is exact, no family guesses: an inventory id `X` of provider `P` matches the
LiteLLM key `<prefix(P)>/X`, or `<prefix(P)>/X` without a trailing `:free`, and only when
that entry's own provider is `prefix(P)`.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_FILE = DATA_DIR / "litellm_context_windows.json"
SHA_FILE = DATA_DIR / "litellm_context_windows.json.sha256"
#: AgentFlow free-lane provider name -> LiteLLM `litellm_provider` (and key prefix).
PROVIDER_PREFIX = {"openrouter": "openrouter", "groq": "groq", "gemini": "gemini",
                   "vercel": "vercel_ai_gateway"}
TOLERANCE_PCT = 10.0


class ContextDataError(ValueError):
    """The extract is missing, malformed or does not match its pinned sha256."""


def pinned_sha256(sha_file: Path = SHA_FILE) -> str:
    try:
        return sha_file.read_text(encoding="utf-8").split()[0].strip().lower()
    except (OSError, IndexError) as exc:
        raise ContextDataError(f"no pinned sha256 at {sha_file}: {exc}") from exc


def load(path: Path = DATA_FILE, sha_file: Path = SHA_FILE) -> dict:
    """The extract, after its bytes match the pinned sha256; ContextDataError otherwise."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ContextDataError(f"cannot read {path}: {exc}") from exc
    digest = hashlib.sha256(raw).hexdigest()
    pinned = pinned_sha256(Path(sha_file))
    if digest != pinned:
        raise ContextDataError(f"{Path(path).name}: sha256 {digest[:12]} does not match "
                               f"the pinned {pinned[:12]}")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise ContextDataError(f"{Path(path).name}: not JSON ({exc})") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("models"), dict) or not doc.get("tag"):
        raise ContextDataError(f"{Path(path).name}: no tag or models")
    return doc


def window_for(data: dict, provider: str, model_id: str) -> int | None:
    """LiteLLM's max_input_tokens for one inventory model, or None when unmatched."""
    prefix = PROVIDER_PREFIX.get(provider)
    if not prefix or not model_id:
        return None
    models = (data or {}).get("models") or {}
    ids = [str(model_id)]
    if ids[0].endswith(":free"):
        ids.append(ids[0][: -len(":free")])
    for mid in ids:
        entry = models.get(f"{prefix}/{mid}")
        if isinstance(entry, dict) and entry.get("provider") == prefix:
            try:
                return int(entry.get("max_input_tokens"))
            except (TypeError, ValueError):
                return None
    return None


def _context(model: dict) -> int | None:
    try:
        n = int(model.get("context"))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def compare(inventory_doc: dict | None, data: dict,
            tolerance_pct: float = TOLERANCE_PCT) -> dict:
    """Free models of the inventory snapshot against LiteLLM's windows.

    {"checked": n free models, "unknown": [(provider, id, litellm_or_None)],
     "disagree": [(provider, id, inventory, litellm, pct)], "matched": n with a LiteLLM
     entry, "agree": n within tolerance}. `pct` is relative to LiteLLM's figure.
    """
    out = {"checked": 0, "unknown": [], "disagree": [], "matched": 0, "agree": 0}
    providers = ((inventory_doc or {}).get("providers") or {})
    for provider in sorted(providers):
        for model in (providers.get(provider) or {}).get("models") or []:
            if not isinstance(model, dict) or not model.get("id") or model.get("free") is False:
                continue
            out["checked"] += 1
            mid = str(model["id"])
            ours, theirs = _context(model), window_for(data, provider, mid)
            if theirs is not None:
                out["matched"] += 1
            if ours is None:
                out["unknown"].append((provider, mid, theirs))
                continue
            if theirs is None:
                continue
            pct = abs(ours - theirs) / theirs * 100.0
            if pct > tolerance_pct:
                out["disagree"].append((provider, mid, ours, theirs, round(pct, 1)))
            else:
                out["agree"] += 1
    return out
