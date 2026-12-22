"""The model registry: which models may carry which lanes, shipped as data.

defs/models.toml is the catalog — one [[model]] row per spec string an
[agents] lane might resolve to: provider, the lanes it can carry, quarantine.
Validation happens at LOAD, the way agentflow_agents.registry validates defs:
an unknown lane, a duplicate name or a malformed row is a RegistryError when
load() is called, so a broken registry can never reach lane resolution.

Lane resolution consults refusal() (agentflow_agents.runner.call_model_for is
the thin caller): a quarantined model, a registered model asked to carry a
lane it is not listed for, or a spec the compat probe (compat.py) recorded
failing is refused like an unconfigured lane - fail closed, reason in the
error. A spec with no row gets no shipped opinion - the registry cannot
quarantine a spec it never catalogued, and refusing unknowns would silently
disable every install whose [agents] specs were never shipped here - but a
probe file under state_dir still speaks for any spec it names.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFS_DIR = Path(__file__).resolve().parent / "defs"
REGISTRY_FILE = DEFS_DIR / "models.toml"

# The lanes a model can carry — agentflow_agents.registry.LANES minus
# "deterministic" (that lane runs a shell command; there is no model to
# register). Kept as a local copy: agents consults this module for quarantine,
# so importing its lane vocabulary here would be a dependency cycle.
LANES = ("free", "cheap", "strong")


class RegistryError(ValueError):
    """A registry row that cannot be trusted: unknown lane, duplicate name,
    missing field, quarantine detail on a clear row, or malformed toml."""


@dataclass(frozen=True)
class Model:
    name: str                    # the spec string a lane resolves to
    provider: str
    lanes: tuple[str, ...]       # LANES members this model may carry
    quarantined: bool = False
    quarantine_reason: str = ""


@dataclass(frozen=True)
class Registry:
    models: tuple[Model, ...]

    def find(self, spec: str) -> Model | None:
        """A model by its spec string, exact first then case-insensitive."""
        for model in self.models:
            if model.name == spec:
                return model
        wanted = spec.lower()
        for model in self.models:
            if model.name.lower() == wanted:
                return model
        return None

    def names(self) -> list[str]:
        return [m.name for m in self.models]


def _row(raw: dict, index: int) -> Model:
    """One [[model]] row -> Model; anything unusable is a RegistryError."""
    label = raw.get("name") or f"row {index}"

    def need(key):
        value = raw.get(key)
        if value in (None, "", []):
            raise RegistryError(f"models.toml {label!r}: {key} is required")
        return value

    name = str(need("name"))
    provider = str(need("provider"))
    lanes = need("lanes")
    if not isinstance(lanes, list):
        raise RegistryError(f"models.toml {name!r}: lanes must be a list")
    lanes = tuple(str(lane) for lane in lanes)
    bad = [lane for lane in lanes if lane not in LANES]
    if bad:
        raise RegistryError(f"models.toml {name!r}: unknown lanes {bad}; "
                            f"use one or more of {list(LANES)}")
    quarantined = bool(raw.get("quarantined", False))
    reason = str(raw.get("quarantine_reason") or "").strip()
    if reason and not quarantined:
        raise RegistryError(f"models.toml {name!r}: quarantine_reason on a row "
                            "that is not quarantined - set quarantined = true")
    if quarantined and not reason:
        raise RegistryError(f"models.toml {name!r}: quarantined rows need a "
                            "quarantine_reason")
    return Model(name=name, provider=provider, lanes=lanes,
                 quarantined=quarantined, quarantine_reason=reason)


def load(path: Path | None = None) -> Registry:
    """Load and validate the shipped catalog. RegistryError on anything bad."""
    path = Path(path) if path is not None else REGISTRY_FILE
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RegistryError(f"cannot read {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise RegistryError(f"{path.name}: {exc}") from exc
    rows = raw.get("model")
    if not isinstance(rows, list) or not rows:
        raise RegistryError(f"{path.name}: no [[model]] rows")
    models = [_row(row, i) for i, row in enumerate(rows) if isinstance(row, dict)]
    if len(models) != len(rows):
        raise RegistryError(f"{path.name}: every [[model]] row must be a table")
    seen: set[str] = set()
    for model in models:
        key = model.name.lower()
        if key in seen:
            raise RegistryError(f"models.toml: duplicate model {model.name!r}")
        seen.add(key)
    return Registry(models=tuple(models))


def refusal(spec: str, lane: str, state_dir: Path | None = None, *,
            registry: Registry | None = None) -> str | None:
    """Why `spec` may not carry `lane` — a reason clause, or None when allowed.

    Refuses: a shipped-quarantined model (any lane), a registered model asked
    to carry a lane it is not listed for, and any spec this install's latest
    compat probe recorded failing — probe evidence stands on its own, so a
    lane pointed at an unregistered spec is still gated by it. On the cheap
    lane one more rule applies once a probe file exists: a spec the results
    do not cover is "unprobed-bad" and refused — the lane that exists to run
    weak models only carries measured ones. No probe file at all is no
    evidence: probing is opt-in per install and its absence cannot quarantine
    anything.
    """
    reg = registry if registry is not None else load()
    model = reg.find(spec)
    if model is not None and model.quarantined:
        return f"is quarantined ({model.quarantine_reason})"
    if model is not None and lane not in model.lanes:
        return (f"is not registered for lane {lane!r} "
                f"(it carries: {', '.join(model.lanes)})")
    if state_dir is None:
        return None
    from agentflow_models import compat
    doc = compat.load_results(compat.results_file(state_dir))
    if doc is None:
        return None
    wanted = spec.lower()
    rows = [r for r in doc.get("results") or ()
            if str(r.get("model") or "").lower() == wanted]
    bad = next((r for r in rows if r.get("ok") is not True), None)
    if bad is not None:
        detail = bad.get("error") or "check_failed"
        return f"failed the compat probe ({bad.get('task')}: {detail})"
    if lane == "cheap" and not rows:
        return "never cleared the compat probe for the cheap lane"
    return None
