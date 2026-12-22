"""Provider-kind front-door entries, resolved through the capability catalog.

A front-door entry is an ordinary agent manifest whose optional launch fields
are populated: the provider CLI argv template, credential env-var names, model
selection policy, persona/skill references, lanes and sandbox profile. The
fields are data on AgentSpec; this module is only the lookup seam the loop uses.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agentflow_agents import catalog as catalog_mod
from agentflow_agents import specs


@dataclass(frozen=True)
class FrontDoorEntry:
    name: str
    spec: specs.AgentSpec
    path: Path
    scope: str


def entries(cat: catalog_mod.Catalog) -> dict[str, FrontDoorEntry]:
    """Every canonical agent carrying the front-door launch fields, keyed by name."""
    out: dict[str, FrontDoorEntry] = {}
    for e in cat.entries:
        if e.is_shim or e.spec.kind != "agent" or not isinstance(e.spec, specs.AgentSpec):
            continue
        if not e.spec.cli:
            continue
        out[e.spec.name] = FrontDoorEntry(e.spec.name, e.spec, e.path, e.scope)
    return dict(sorted(out.items()))


def known_names(cat: catalog_mod.Catalog) -> list[str]:
    return sorted(entries(cat))


def resolve(cat: catalog_mod.Catalog, name: str) -> FrontDoorEntry | None:
    """A provider kind by exact or case-insensitive catalog name; None when unknown."""
    wanted = (name or "").strip().lower()
    for key, entry in entries(cat).items():
        if key.lower() == wanted:
            return entry
    return None
