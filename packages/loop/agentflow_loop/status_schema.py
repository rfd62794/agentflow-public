"""Pydantic models for the collective status document - status.json on
refs/heads/status/<install>, GET /status on the fast path, and every peer's read of either.
See docs/superpowers/specs/2026-09-27-boundary-schemas.md (boundary 2a/3c). Writes strict
(publish_if_changed refuses an invalid build), reads fail closed but LOUD (read_status names
the field). Every block is extra="ignore": a peer on newer code may publish keys this
version does not know, and that must never make the peer unreadable.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, ValidationError

STATUS_SCHEMA_VERSION = 1
#: A reader accepts the current version and exactly one back (spec rule 4). A document with
#: no schema_version at all was written before this directive and is treated as version 1.
STATUS_ACCEPTED_VERSIONS = frozenset({STATUS_SCHEMA_VERSION, STATUS_SCHEMA_VERSION - 1})


class PowerBlock(BaseModel):
    model_config = ConfigDict(extra="ignore")
    mode: str = "normal"
    until: str | None = None
    set_by: str | None = None
    reason: str | None = None
    effective: str | None = None              # adaptive only: full/normal/low band in force
    beat_minutes: int | float | None = None   # power.beat_minutes() returns float; a
                                             # fractional [power] beat_minutes is legal


class RunRecord(BaseModel):
    """collective.py publishes {"repo", "file", "since", "agent", "lane", "model"}.
    "directive"/"pid" (the names this model was specified with) stay optional so
    either shape validates."""
    model_config = ConfigDict(extra="ignore")
    repo: str | None = None
    file: str | None = None
    directive: str | None = None
    pid: int | None = None
    since: str | None = None
    agent: str | None = None
    lane: str | None = None
    model: str | None = None


class RunsBlock(BaseModel):
    model_config = ConfigDict(extra="ignore")
    agentflow: tuple[RunRecord, ...] = ()
    other_count: int = 0


class QueueBlock(BaseModel):
    model_config = ConfigDict(extra="ignore")
    agentflow: dict[str, tuple[str, ...]] = {}
    other: dict[str, int] = {}


class CapacityBlock(BaseModel):
    """Numbers and lane names only (capacity-sharing spec C2) - the model must never grow a
    path or repo-name field."""
    model_config = ConfigDict(extra="ignore")
    free_ram_mb: int | None = None
    agents_running: int | None = None
    agents_max: int | None = None
    min_free_ram_mb: int | None = None
    accepts: tuple[str, ...] = ()
    budget_headroom: dict | None = None
    busy_until: str | None = None
    notes: str | None = None


class FocusBlock(BaseModel):
    model_config = ConfigDict(extra="ignore")
    project: str | None = None
    level: str | None = None
    until: str | None = None
    set_by: str | None = None


class ConfigBlock(BaseModel):
    """The published install-knob block (docs/schemas/install-knob-matrix.json):
    matrix_version plus one entry per declared knob - a scalar for
    publish:"value" knobs, "sha256:<first 12>" for digests, null when a key
    could not resolve. Raw agentflow.toml values never appear in `knobs`."""
    model_config = ConfigDict(extra="ignore")
    matrix_version: str = ""
    knobs: dict = {}


class IdentityBlock(BaseModel):
    model_config = ConfigDict(extra="ignore")
    pub: str
    fingerprint: str


class ResourceCostBlock(BaseModel):
    """One agent kind's measured cost in the resources block's `typical` map:
    the p90s the sampler priced plus how many runs they cover and whether
    admission would use them (min_samples met) or the flat guesses."""
    model_config = ConfigDict(extra="ignore")
    peak_mb: float | None = None
    peak_cpu: float | None = None
    n: int = 0
    source: str = "flat guess"


class ResourcesBlock(BaseModel):
    """Per-agent live samples plus per-kind typical costs
    (Agent_Resource_Tracking item 4). Live docs carry whatever keys the
    sampler wrote, so `agents` stays a free-form map of dicts."""
    model_config = ConfigDict(extra="ignore")
    agents: dict[str, dict] = {}
    typical: dict[str, ResourceCostBlock] = {}


class StatusDocument(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = STATUS_SCHEMA_VERSION
    install: str
    label: str
    updated_at: str
    head: str = ""
    behind: int | None = None
    pulse: dict[str, str | None] = {}
    power: PowerBlock = PowerBlock()
    servers: dict[str, str | None] = {}
    runs: RunsBlock = RunsBlock()
    queue: QueueBlock = QueueBlock()
    # Per-repo counts of waiting rows by status (Queue_Pickup_Janitor WP4).
    # None = an older publisher that never sent it: readers say "no data".
    pending: dict[str, dict[str, int]] | None = None
    focus: FocusBlock | None = None
    config: ConfigBlock | None = None
    budget: tuple[str, ...] = ()
    capacity: CapacityBlock = CapacityBlock()
    resources: ResourcesBlock | None = None
    inflight: tuple[str, ...] = ()
    last_error: str | None = None
    identity: IdentityBlock | None = None


def _first_error(exc: ValidationError) -> str:
    first = exc.errors()[0]
    field = ".".join(str(p) for p in first["loc"]) or "<root>"
    return f"{field}: {first['msg']}"


def validate_status(doc: dict) -> str:
    """"" when `doc` is a valid current-version document, else "field: reason". The write
    side: publish_if_changed refuses to commit when this is non-empty."""
    try:
        StatusDocument.model_validate(doc)
    except ValidationError as exc:
        return _first_error(exc)
    return ""


def read_status(doc) -> tuple[dict | None, str]:
    """The read side. (the ORIGINAL dict, "") when `doc` is a dict whose schema_version is
    accepted and whose shape validates; else (None, "status invalid: <why>"). The original
    dict - not the model's dump - is what callers get, so every existing `.get()` consumer
    sees exactly the keys the peer published (including ones this version does not model)."""
    if not isinstance(doc, dict):
        return None, "status invalid: not an object"
    version = doc.get("schema_version", 1)
    if not isinstance(version, int) or version not in STATUS_ACCEPTED_VERSIONS:
        return None, (f"status invalid: schema_version {version!r} not in "
                      f"{sorted(STATUS_ACCEPTED_VERSIONS)}")
    try:
        StatusDocument.model_validate(doc)
    except ValidationError as exc:
        return None, f"status invalid: {_first_error(exc)}"
    return doc, ""
