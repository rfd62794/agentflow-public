"""Parse `devin models list` output into a structured catalog.

Pure text parsing, deterministic: the CLI's human-readable listing becomes the
data the router, the lane map and the spend reports consume. A line that does
not match a known shape is skipped, never fatal - the listing drifts every time
Devin ships a model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Variant:
    """One selectable model. `free` is first-class: the deterministic-first
    tier ladder keys off it. Prices are dollars per million tokens; context is
    the displayed figure read decimally (`262K` -> 262000, `1M` -> 1000000) -
    the CLI itself mixes `1M` and `1048576` for the same size."""

    id: str
    label: str
    context_tokens: int | None = None
    input_per_mtok: float | None = None
    cached_per_mtok: float | None = None
    output_per_mtok: float | None = None
    free: bool = False
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class Family:
    name: str
    id: str
    aliases: tuple[str, ...] = ()
    variants: tuple[Variant, ...] = ()


@dataclass(frozen=True)
class Catalog:
    families: tuple[Family, ...] = ()
    fetched_at: str | None = None

    def family(self, name: str) -> Family | None:
        """A family by id or alias, case-insensitive."""
        wanted = name.lower()
        for fam in self.families:
            if fam.id.lower() == wanted or wanted in (a.lower() for a in fam.aliases):
                return fam
        return None

    def variant(self, uid: str) -> Variant | None:
        """A variant by exact model UID, then case-insensitive."""
        for fam in self.families:
            for var in fam.variants:
                if var.id == uid:
                    return var
        wanted = uid.lower()
        for fam in self.families:
            for var in fam.variants:
                if var.id.lower() == wanted:
                    return var
        return None

    def variants(self) -> list[Variant]:
        return [var for fam in self.families for var in fam.variants]

    def to_dict(self) -> dict:
        return {
            "fetched_at": self.fetched_at,
            "families": [
                {
                    "name": fam.name,
                    "id": fam.id,
                    "aliases": list(fam.aliases),
                    "variants": [
                        {
                            "id": var.id,
                            "label": var.label,
                            "context_tokens": var.context_tokens,
                            "input_per_mtok": var.input_per_mtok,
                            "cached_per_mtok": var.cached_per_mtok,
                            "output_per_mtok": var.output_per_mtok,
                            "free": var.free,
                            "flags": list(var.flags),
                        }
                        for var in fam.variants
                    ],
                }
                for fam in self.families
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Catalog":
        families = []
        for fam in data.get("families") or []:
            if not isinstance(fam, dict):
                continue
            variants = [
                Variant(
                    id=str(v.get("id") or ""),
                    label=str(v.get("label") or ""),
                    context_tokens=v.get("context_tokens"),
                    input_per_mtok=v.get("input_per_mtok"),
                    cached_per_mtok=v.get("cached_per_mtok"),
                    output_per_mtok=v.get("output_per_mtok"),
                    free=bool(v.get("free")),
                    flags=tuple(str(f) for f in v.get("flags") or ()),
                )
                for v in fam.get("variants") or []
                if isinstance(v, dict) and v.get("id")
            ]
            families.append(
                Family(
                    name=str(fam.get("name") or ""),
                    id=str(fam.get("id") or ""),
                    aliases=tuple(str(a) for a in fam.get("aliases") or ()),
                    variants=tuple(variants),
                )
            )
        return cls(families=tuple(families), fetched_at=data.get("fetched_at"))


# A family header is a flush-left `Name (slug)`. The slug charset excludes the
# header line's `(52 families)` and the footer's `(e.g. `--model opus`)`.
_FAMILY_RE = re.compile(r"^([^\s(][^()]*?)\s*\(([a-z0-9][a-z0-9._-]*)\)\s*$")
_ALIASES_RE = re.compile(r"^\s+aliases:\s*(.*?)\s*$")
# A variant row is indented: `model-id  Display Name  [meta]`. The meta is the
# last bracketed chunk on the line.
_VARIANT_RE = re.compile(r"^\s+(\S+)\s+(.+?)\s*\[([^\]]*)\]\s*$")
_CONTEXT_RE = re.compile(r"^([\d,]+(?:\.\d+)?)\s*([kKmMgG]?)\s*context$")
_PRICE_RE = re.compile(r"^\$(\d+(?:\.\d+)?)\s*/\s*1M\s+(.+)$")
_FLAG_RE = re.compile(r"^[a-z][a-z0-9-]*$")

_MULTIPLIERS = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}


def _context(segment: str) -> int | None:
    match = _CONTEXT_RE.match(segment)
    if not match:
        return None
    number = float(match.group(1).replace(",", ""))
    return int(number * _MULTIPLIERS[match.group(2).lower()])


def _parse_meta(meta: str, variant_id: str):
    """One variant's bracketed meta -> (context, prices, free, flags).

    Chunks split on `,`, then `·`: `1M context, $4 / 1M Input · $0.2 / 1M
    Cached input · $20 / 1M Output, new`. Sidekick legs (`$x / 1M Sidekick
    input` on fusion rows) are recognised and dropped - the primary trio is
    what callers price by. Leftover words (`new`, `beta`) are flags, as are the
    id's own `-fast`/`-priority` suffixes.
    """
    context = None
    input_p = cached_p = output_p = None
    free = False
    flags: list[str] = []
    for chunk in meta.split(","):
        for segment in chunk.split("·"):
            segment = segment.strip()
            if not segment:
                continue
            ctx = _context(segment)
            if ctx is not None:
                context = ctx
                continue
            if segment.lower() == "free":
                free = True
                continue
            price = _PRICE_RE.match(segment)
            if price:
                amount = float(price.group(1))
                label = price.group(2).strip().lower()
                if label == "input":
                    input_p = amount
                elif label == "cached input":
                    cached_p = amount
                elif label == "output":
                    output_p = amount
                continue
            if _FLAG_RE.match(segment):
                flags.append(segment.lower())
    for suffix in ("fast", "priority"):
        if variant_id.endswith(f"-{suffix}") and suffix not in flags:
            flags.append(suffix)
    return context, input_p, cached_p, output_p, free, flags


def _variant(line: str) -> Variant | None:
    match = _VARIANT_RE.match(line)
    if not match:
        return None
    context, input_p, cached_p, output_p, free, flags = _parse_meta(
        match.group(3), match.group(1)
    )
    if context is None and input_p is None and output_p is None and not free:
        # A bracketed line carrying no inventory data at all is not a model row.
        return None
    return Variant(
        id=match.group(1),
        label=match.group(2).strip(),
        context_tokens=context,
        input_per_mtok=input_p,
        cached_per_mtok=cached_p,
        output_per_mtok=output_p,
        free=free,
        flags=tuple(flags),
    )


def parse_models(text: str) -> Catalog:
    """`devin models list` stdout -> Catalog. Unrecognised lines are skipped."""
    families: list[Family] = []
    name = fam_id = None
    aliases: list[str] = []
    variants: list[Variant] = []

    def flush():
        nonlocal name, fam_id, aliases, variants
        if fam_id is not None:
            families.append(
                Family(name=name or fam_id, id=fam_id,
                       aliases=tuple(aliases), variants=tuple(variants))
            )
        name = fam_id = None
        aliases = []
        variants = []

    for line in text.splitlines():
        family = _FAMILY_RE.match(line)
        if family:
            flush()
            name, fam_id = family.group(1).strip(), family.group(2)
            continue
        alias_line = _ALIASES_RE.match(line)
        if alias_line:
            aliases.extend(
                a.strip() for a in alias_line.group(1).split(",") if a.strip()
            )
            continue
        if fam_id is None:
            continue
        variant = _variant(line)
        if variant is not None:
            variants.append(variant)
    flush()
    return Catalog(families=tuple(families))
