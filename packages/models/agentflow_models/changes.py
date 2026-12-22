"""What changed between two model catalog snapshots, and which free offers are ending.

Deterministic: two catalogs and a clock in, plain records out - no model, no network. A model that stops being
free, a new price or a vanished model must reach a person or a gate before the next dispatch spends on it.

Only the last previous snapshot is kept (see inventory.refresh), so a change must be read before a second
differing refresh replaces it.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .catalog import Catalog, Variant

OFFERS_FILE = Path(__file__).resolve().parent / "defs" / "free_offers.toml"
WARN_BEFORE = timedelta(days=3)
_PRICES = ("input_per_mtok", "cached_per_mtok", "output_per_mtok")


@dataclass(frozen=True)
class Change:
    kind: str       # became-paid | became-free | repriced | added | removed
    model: str
    detail: str = ""


@dataclass(frozen=True)
class Offer:
    name: str
    ends_at: datetime
    models: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class Notice:
    state: str      # ending-soon | ended-but-listed-free
    offer: Offer
    models: tuple[str, ...]


def _price(var: Variant) -> str:
    if var.free:
        return "free"
    shown = [f"${getattr(var, key):g} {key.split('_')[0]}" for key in _PRICES if getattr(var, key) is not None]
    return ", ".join(shown) or "no price shown"


def diff(old: Catalog, new: Catalog) -> list[Change]:
    """Changes from `old` to `new`, the ones that cost money first."""
    before = {var.id: var for var in old.variants()}
    after = {var.id: var for var in new.variants()}
    found: list[Change] = []
    for model in sorted(before.keys() & after.keys()):
        was, now = before[model], after[model]
        if was.free != now.free:
            found.append(Change("became-paid" if was.free else "became-free", model, f"{_price(was)} -> {_price(now)}"))
        elif any(getattr(was, key) != getattr(now, key) for key in _PRICES):
            found.append(Change("repriced", model, f"{_price(was)} -> {_price(now)}"))
    found += [Change("added", model, _price(after[model])) for model in sorted(after.keys() - before.keys())]
    found += [Change("removed", model, _price(before[model])) for model in sorted(before.keys() - after.keys())]
    order = ("became-paid", "repriced", "removed", "became-free", "added")
    return sorted(found, key=lambda change: (order.index(change.kind), change.model))


def load_offers(path: Path = OFFERS_FILE) -> list[Offer]:
    """The announced free offers. A malformed row raises: a silently dropped end date is the failure to avoid."""
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    unknown = sorted(set(data) - {"offer"})
    if unknown:
        raise ValueError(f"free offers: unknown top-level key(s) {', '.join(unknown)} (rows are [[offer]])")
    rows = data.get("offer")
    if not isinstance(rows, list) or not rows:
        raise ValueError("free offers: no offers listed - an empty file reads as all clear, so keep a row")
    offers = []
    for row in rows:
        label = f"free offer {row.get('name')!r}"
        extra = sorted(set(row) - {"name", "ends_at", "models", "source"})
        if extra:
            raise ValueError(f"{label}: unknown key(s) {', '.join(extra)}")
        for key in ("name", "ends_at", "source"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f"{label}: {key} must be a non-empty string")
        models = row.get("models")
        if not isinstance(models, list) or not models or not all(isinstance(m, str) and m for m in models):
            raise ValueError(f"{label}: models must be a non-empty list of model ids")
        ends_at = datetime.fromisoformat(row["ends_at"])
        if ends_at.tzinfo is None:
            raise ValueError(f"{label}: ends_at needs a UTC offset")
        offers.append(Offer(row["name"], ends_at, tuple(models), row["source"]))
    return offers


def notices(catalog: Catalog, offers: list[Offer], now: datetime, warn_before: timedelta = WARN_BEFORE) -> list[Notice]:
    """Offers ending within `warn_before`, and offers over whose models the catalog still lists as free."""
    free = {var.id for var in catalog.variants() if var.free}
    found = []
    for offer in sorted(offers, key=lambda o: o.ends_at):
        listed = tuple(model for model in offer.models if model in free)
        if not listed:
            continue
        if now >= offer.ends_at:
            found.append(Notice("ended-but-listed-free", offer, listed))
        elif offer.ends_at - now <= warn_before:
            found.append(Notice("ending-soon", offer, listed))
    return found


def render(changes: list[Change], found: list[Notice], limit: int = 25) -> str:
    """One line per notice, then per change; additions and removals past `limit` are counted, never hidden."""
    lines = [f"{n.state}: {n.offer.name} at {n.offer.ends_at.isoformat()} ({', '.join(n.models)}) - {n.offer.source}"
             for n in found]
    money = [c for c in changes if c.kind in ("became-paid", "repriced", "became-free")]
    other = [c for c in changes if c not in money]
    lines += [f"{c.kind}: {c.model} ({c.detail})" for c in money]
    lines += [f"{c.kind}: {c.model} ({c.detail})" for c in other[:limit]]
    if len(other) > limit:
        lines.append(f"... and {len(other) - limit} more added or removed")
    return "\n".join(lines) or "no model changes and no free offer ending soon"
