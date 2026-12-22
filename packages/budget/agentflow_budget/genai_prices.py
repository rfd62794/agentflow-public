"""Fill missing cost from pydantic/genai-prices data (on unless `[usage] genai_prices = false`).

OSS_Genai_Prices_Ledger_Directive. genai-prices (MIT, Pydantic Services Inc.) publishes a
price database as JSON: historic prices with start dates, long-context tiers, Anthropic
cache write (5 minute and 1 hour) and cache read prices. This module reads one pinned copy
of that JSON, vendored next to it:

- data/genai_prices_v0.3.0.json - `prices/new_data/v2/data.json` at upstream git tag
  v0.3.0 (commit 2fb588e83937321bd3456c78ed99213d8b45178d), fetched 2026-12-12 from
  raw.githubusercontent.com; sha256 in the `.sha256` sidecar, checked on every load.
- data/genai_prices_v0.3.0.LICENSE - the upstream MIT license, verbatim.

It is data, not a dependency: stdlib only, nothing from the genai-prices package is
installed or run, and nothing here ever fetches a live price. A refresh is a reviewed PR
that replaces the file and its sidecar.

Rules (the directive's, unchanged by this module):

- Matching keeps `rollup.price_for`'s rule - no family guesses. An `equals` clause is
  honoured (against the id, its lower-case form, and the id with a trailing -YYYYMMDD
  stripped); a `starts_with` clause only when the rest of the id is empty or a date or
  version suffix. `regex`, `contains` and `ends_with` clauses are not honoured: every
  other id is unmatched.
- A row is priced at the rate in force on its `ts` date (the latest `start_date`
  constraint at or before it, else the unconstrained entry). Time-of-day entries
  (off-peak discounts) are never applied. A row with no readable ts is unpriced.
- Tiers apply only to a row that is one request. A bucket or a whole run is many
  requests: base tier, `quality: "estimated"`.
- A missing rate for a token kind the row actually used leaves the row unpriced - never a
  $0 guess. Batch and other `price_variants` are not applied.
- Callers fill only an empty cost and never reprice one that is set; filled rows carry
  `cost_source: SOURCE_TAG`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

VERSION = "0.3.0"
SOURCE_TAG = f"genai-prices@{VERSION}"
DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_FILE = DATA_DIR / f"genai_prices_v{VERSION}.json"
SHA_FILE = DATA_DIR / f"genai_prices_v{VERSION}.json.sha256"

_DATE_SUFFIX = re.compile(r"-\d{8}$")
# What may follow a starts_with prefix: nothing, or a date / explicit version suffix.
# A bare number is NOT a version suffix: "claude-opus-4" + "-1" is a different model.
_SUFFIX = re.compile(
    r"(?:[-@](?:\d{8}|\d{4}-\d{2}-\d{2}|v\d+(?:[.:]\d+)*|latest))*", re.IGNORECASE)
# AgentFlow provider name -> genai-prices provider id, where they differ. A provider
# alias, not a model guess: the model id still has to match inside that provider.
PROVIDER_ALIASES = {"gemini": "google"}
TOKEN_FIELDS = (("input", "input_mtok"), ("cache_write", "cache_write_mtok"),
                ("cache_write_1h", "cache_write_1h_mtok"), ("cache_read", "cache_read_mtok"),
                ("output", "output_mtok"))


class PricesError(ValueError):
    """The vendored file is missing, malformed or does not match its pinned sha256."""


@dataclass(frozen=True)
class Priced:
    usd: float
    quality: str            # "computed" (one request) | "estimated" (many requests)
    model_id: str           # the genai-prices model entry that priced it
    source: str = SOURCE_TAG


# ---- loading ----------------------------------------------------------------------------

def pinned_sha256(sha_file: Path = SHA_FILE) -> str:
    """The digest the sidecar pins (sha256sum format: `<hex>  <name>`)."""
    try:
        text = Path(sha_file).read_text(encoding="utf-8")
    except OSError as exc:
        raise PricesError(f"no sha256 sidecar at {sha_file}") from exc
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line.split()[0].lower()
    raise PricesError(f"empty sha256 sidecar at {sha_file}")


class PriceTable:
    """The genai-prices providers list, indexed by lower-case provider id."""

    def __init__(self, data: list):
        if not isinstance(data, list):
            raise PricesError("genai-prices data must be a list of providers")
        self.providers: dict[str, list[dict]] = {}
        for prov in data:
            if isinstance(prov, dict) and prov.get("id"):
                models = [m for m in prov.get("models") or [] if isinstance(m, dict)]
                self.providers[str(prov["id"]).lower()] = models

    @classmethod
    def load(cls, path: Path = DATA_FILE, sha_file: Path = SHA_FILE) -> PriceTable:
        try:
            raw = Path(path).read_bytes()
        except OSError as exc:
            raise PricesError(f"no genai-prices data at {path}") from exc
        digest = hashlib.sha256(raw).hexdigest()
        if digest != pinned_sha256(sha_file):
            raise PricesError(f"{Path(path).name}: sha256 {digest} does not match the pin")
        try:
            return cls(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PricesError(f"{Path(path).name}: not JSON") from exc

    def match(self, provider: str, model: str) -> dict | None:
        """The model entry for (provider, model) under the no-guess rule, or None."""
        if not provider or not model:
            return None
        prov = str(provider).lower()
        models = self.providers.get(PROVIDER_ALIASES.get(prov, prov))
        if not models:
            return None
        cands = _candidates(str(model))
        for entry in models:                 # equals beats starts_with, in any entry
            if _clause_hit(entry.get("match"), cands, prefix=False):
                return entry
        for entry in models:
            if _clause_hit(entry.get("match"), cands, prefix=True):
                return entry
        return None

    def rates(self, provider: str, model: str, ts) -> tuple[str, dict] | None:
        """(model entry id, {price field: number or tier dict}) in force at `ts`."""
        entry = self.match(provider, model)
        if entry is None:
            return None
        day = _row_date(ts)
        if day is None:
            return None
        prices = _prices_on(entry.get("prices"), day)
        if prices is None:
            return None
        return str(entry.get("id") or model), prices


def _candidates(model: str) -> list[str]:
    lower = model.lower()
    out = [model, lower, _DATE_SUFFIX.sub("", lower)]
    return list(dict.fromkeys(out))


def _clause_hit(clause, cands: list[str], *, prefix: bool) -> bool:
    """Walk a match clause: `or` of anything, `and` of all; only `equals` (pass 1) and a
    suffix-checked `starts_with` (pass 2) can hit. Other leaves never match."""
    if not isinstance(clause, dict):
        return False
    if "or" in clause:
        return any(_clause_hit(c, cands, prefix=prefix) for c in clause.get("or") or [])
    if "and" in clause:
        parts = clause.get("and") or []
        return bool(parts) and all(_clause_hit(c, cands, prefix=prefix) for c in parts)
    if not prefix and isinstance(clause.get("equals"), str):
        want = clause["equals"]
        return any(c == want or c == want.lower() for c in cands)
    if prefix and isinstance(clause.get("starts_with"), str):
        want = clause["starts_with"].lower()
        return any(c.lower().startswith(want)
                   and _SUFFIX.fullmatch(c.lower()[len(want):]) is not None
                   for c in cands)
    return False


def _row_date(ts) -> str | None:
    """YYYY-MM-DD of a row's ts (UTC when the ts carries an offset), or None."""
    if isinstance(ts, datetime):
        dt = ts
    else:
        try:
            dt = datetime.fromisoformat(str(ts))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC)
    return dt.date().isoformat()


def _prices_on(prices, day: str) -> dict | None:
    """A flat prices dict, or the historic entry in force on `day`."""
    if isinstance(prices, dict):
        return prices
    if not isinstance(prices, list):
        return None
    base, best, best_start = None, None, ""
    for e in prices:
        if not isinstance(e, dict) or not isinstance(e.get("prices"), dict):
            continue
        c = e.get("constraint") or {}
        if not c:
            base = base or e["prices"]
        elif set(c) == {"start_date"} and isinstance(c["start_date"], str):
            start = c["start_date"][:10]
            if start <= day and start > best_start:
                best, best_start = e["prices"], start
        # any other constraint (time of day, ...) is never applied
    return best if best is not None else base


# ---- pricing ----------------------------------------------------------------------------

def rate(spec, input_total: int = 0, single_request: bool = False) -> float | None:
    """$/Mtok from a flat number or {"base", "tiers": [{"start", "price"}]}. A tier
    applies when the request's input total exceeds its start (the whole count is billed
    at that rate, as Anthropic bills long context) and only for one request."""
    if isinstance(spec, bool):
        return None
    if isinstance(spec, (int, float)):
        return float(spec)
    if not isinstance(spec, dict) or not isinstance(spec.get("base"), (int, float)):
        return None
    out = float(spec["base"])
    if single_request:
        for tier in sorted(spec.get("tiers") or [], key=lambda t: t.get("start") or 0):
            if isinstance(tier, dict) and input_total > int(tier.get("start") or 0):
                out = float(tier.get("price") or out)
    return out


def price(table: PriceTable, provider: str, model: str, ts, *, input_tokens: int = 0,
          cache_write_tokens: int = 0, cache_write_1h_tokens: int = 0,
          cache_read_tokens: int = 0, output_tokens: int = 0,
          single_request: bool = False) -> Priced | None:
    """Dollars for one row, or None (unmatched model, no rate in force, or a rate the row
    needs is missing). `input_tokens` excludes cache tokens."""
    found = table.rates(provider, model, ts)
    if found is None:
        return None
    model_id, prices = found
    counts = {"input": input_tokens, "cache_write": cache_write_tokens,
              "cache_write_1h": cache_write_1h_tokens, "cache_read": cache_read_tokens,
              "output": output_tokens}
    total_in = input_tokens + cache_write_tokens + cache_write_1h_tokens + cache_read_tokens
    usd = 0.0
    for kind, field in TOKEN_FIELDS:
        n = int(counts[kind] or 0)
        if n <= 0:
            continue
        r = rate(prices.get(field), total_in, single_request)
        if r is None:
            return None
        usd += n * r / 1e6
    return Priced(usd, "computed" if single_request else "estimated", model_id)


def cache_write_rate(table: PriceTable | None, model: str, ts, *,
                     one_hour: bool = False) -> float | None:
    """Base-tier Anthropic cache-write $/Mtok in force at `ts` (5 minute by default),
    or None when unmatched / not published. What `rollup.claude_est_usd` asks for."""
    if table is None:
        return None
    found = table.rates("anthropic", model, ts)
    if found is None:
        return None
    return rate(found[1].get("cache_write_1h_mtok" if one_hour else "cache_write_mtok"))


# ---- opt-in -----------------------------------------------------------------------------

_cached: dict[str, PriceTable] = {}


def enabled(usage_cfg) -> bool:
    """On by default (owner, 2026-12-13: "We want the usage pricing piece turned on
    entirely"). Only `[usage] genai_prices = false` turns it off."""
    if not isinstance(usage_cfg, dict):
        return True
    return usage_cfg.get("genai_prices") is not False


def table_if_enabled(usage_cfg) -> PriceTable | None:
    """The vendored table when the key is on; None when off or the file fails its pin
    (a broken pin degrades to today's behaviour, never to a wrong price)."""
    if not enabled(usage_cfg):
        return None
    if "table" not in _cached:
        try:
            _cached["table"] = PriceTable.load()
        except PricesError:
            return None
    return _cached["table"]


# ---- fill (free-lane rows) and the read-only measure ------------------------------------

def _has_cost(row: dict) -> bool:
    v = row.get("cost_usd")
    return v is not None and v != "" and not isinstance(v, bool)


def fill_free_row(table: PriceTable, row: dict) -> dict:
    """A free-lane usage.jsonl row with an empty cost filled from genai-prices - a new
    dict; a row that already has a cost (provider-reported or catalog) comes back as is.
    One row is one request, so tiers apply."""
    if _has_cost(row) or row.get("kind") == "credits":
        return row
    try:
        tin, tout = int(row.get("tokens_in") or 0), int(row.get("tokens_out") or 0)
    except (TypeError, ValueError):
        return row
    p = price(table, str(row.get("provider") or ""), str(row.get("model") or ""),
              row.get("ts"), input_tokens=tin, output_tokens=tout, single_request=True)
    if p is None:
        return row
    return {**row, "cost_usd": p.usd, "cost_source": p.source, "quality": p.quality}


def _recent(rows, now: datetime, days: int) -> list[dict]:
    cutoff = now - timedelta(days=days)
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        try:
            ts = datetime.fromisoformat(str(r.get("ts")))
        except (TypeError, ValueError):
            continue
        if ts.tzinfo is None and cutoff.tzinfo is not None:
            ts = ts.replace(tzinfo=cutoff.tzinfo)
        elif ts.tzinfo is not None and cutoff.tzinfo is None:
            ts = ts.astimezone().replace(tzinfo=None)
        if ts >= cutoff:
            out.append(r)
    return out


def measure(table: PriceTable, *, usages=(), free_rows=(), ledger_rows=(),
            catalog_prices: dict | None = None, now: datetime | None = None,
            days: int = 7) -> dict:
    """Read-only: what the fill adds (key on, the default) over the last `days` of an
    install's own stores, against `genai_prices = false`. Free-lane fills are list value,
    not spend: `free.usd_added` and `list_value_added` are the same figure. Writes nothing."""
    from . import rollup
    now = now or datetime.now()
    out: dict = {"days": days, "source": SOURCE_TAG}

    free = [r for r in _recent(free_rows, now, days) if r.get("kind") != "credits"]
    filled = [fill_free_row(table, r) for r in free]
    unmatched: dict[str, int] = {}
    for before, after in zip(free, filled):
        if not _has_cost(after):
            key = f"{before.get('provider') or '?'}/{before.get('model') or '?'}"
            unmatched[key] = unmatched.get(key, 0) + 1
    out["free"] = {"rows": len(free),
                   "unpriced_before": sum(not _has_cost(r) for r in free),
                   "unpriced_after": sum(not _has_cost(r) for r in filled),
                   "usd_added": sum(a["cost_usd"] for b, a in zip(free, filled)
                                    if not _has_cost(b) and _has_cost(a)),
                   "unmatched": dict(sorted(unmatched.items(), key=lambda kv: -kv[1]))}

    claude = _recent(usages, now, days)
    gap, gap_own, cw_tokens, cl_unmatched, cl_unpriced_cat, cl_fillable = 0.0, 0.0, 0, {}, 0, 0
    for u in claude:
        model = str(u.get("model") or "")
        cw = int(u.get("cache_creation_input_tokens") or 0)
        cat = rollup.price_for(model, catalog_prices)
        new = cache_write_rate(table, model, u.get("ts"))
        if cat is None:
            cl_unpriced_cat += 1
            if table.rates("anthropic", model, u.get("ts")) is not None:
                cl_fillable += 1
        if new is None:
            cl_unmatched[model or "?"] = cl_unmatched.get(model or "?", 0) + 1
            continue
        cw_tokens += cw
        if cat is not None:
            gap += cw * (new - cat["input"]) / 1e6
        base_in = rate(table.rates("anthropic", model, u.get("ts"))[1].get("input_mtok"))
        if base_in is not None:
            gap_own += cw * (new - base_in) / 1e6
    out["claude"] = {"rows": len(claude), "cache_write_tokens": cw_tokens,
                     "cache_write_gap_usd": gap,
                     "cache_write_gap_vs_genai_input_usd": gap_own,
                     "unpriced_by_catalog": cl_unpriced_cat,
                     "genai_could_price": cl_fillable,
                     "unmatched": dict(sorted(cl_unmatched.items(), key=lambda kv: -kv[1]))}

    runs = _recent(ledger_rows, now, days)
    zero = [r for r in runs if int(r.get("tokens_in") or 0) + int(r.get("tokens_out") or 0) > 0
            and r.get("cost_usd") == 0.0 and str(r.get("provider")) == "anthropic"]
    out["ledger"] = {"rows": len(runs), "tokens_but_zero_cost": len(zero)}
    out["usage_ledger"] = _adapter_effect(table, claude, runs, free, catalog_prices)
    return out


def _adapter_effect(table: PriceTable, usages, runs, free, prices) -> dict:
    """The usage ledger's own view: each adapter's rows with the key off and on. Rows
    unpriced (cost None) before / after, rows tagged with SOURCE_TAG, actual dollars
    added and (free tier) list value added."""
    from . import usage_adapters as ua
    adapters = {
        "claude": lambda g: ua.from_claude_usages(usages, "measure", prices, genai=g),
        "headless": lambda g: ua.from_headless_ledger(runs, "measure",
                                                      prices if g else None, genai=g),
        "free": lambda g: ua.from_free_usage(free, "measure", genai=g)}
    out = {}
    for name, rows_for in adapters.items():
        off, on = rows_for(None), rows_for(table)
        out[name] = {"rows": len(on),
                     "unpriced_before": sum(r["cost_usd"] is None for r in off),
                     "unpriced_after": sum(r["cost_usd"] is None for r in on),
                     "filled_rows": sum(r.get("cost_source") == SOURCE_TAG for r in on),
                     "usd_added": round(sum(r["cost_usd"] or 0.0 for r in on)
                                        - sum(r["cost_usd"] or 0.0 for r in off), 6),
                     # free-tier fills: list price, never actual spend
                     "list_value_added": round(sum(r.get("list_value_usd") or 0.0
                                                   for r in on), 6)}
    return out


def _jsonl(path: Path) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def main(argv: list[str] | None = None) -> int:
    """`uv run python -m agentflow_budget.genai_prices measure --state-dir DIR` - the
    directive's read-only measure over an install's own stores, printed as JSON."""
    ap = argparse.ArgumentParser(prog="agentflow_budget.genai_prices")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("measure")
    m.add_argument("--state-dir", required=True, type=Path)
    m.add_argument("--ledger", type=Path, help="default: <state-dir>/ledger.jsonl")
    m.add_argument("--days", type=int, default=7)
    args = ap.parse_args(argv)
    state = args.state_dir
    try:
        usages = json.loads((state / "budget.json").read_text(encoding="utf-8")).get("usages")
    except (OSError, ValueError, AttributeError):
        usages = []
    try:
        catalog = json.loads((state / "models" / "models_catalog.json")
                             .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        catalog = None
    from . import rollup
    result = measure(PriceTable.load(), usages=usages or [],
                     free_rows=_jsonl(state / "free" / "usage.jsonl"),
                     ledger_rows=_jsonl(args.ledger or state / "ledger.jsonl"),
                     catalog_prices=rollup.prices_from_catalog(
                         catalog if isinstance(catalog, dict) else None),
                     days=args.days)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
