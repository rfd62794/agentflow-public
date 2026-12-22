"""Core types for the context pack. Frozen dataclasses, no I/O - the pack is a
pure function of its inputs so the same inputs give the same hash (spec 4.1)."""

from __future__ import annotations

from dataclasses import dataclass, field

PACK_VERSION = 1
SECTION_ORDER = ("rules", "snapshot", "memory", "handoff")


@dataclass(frozen=True)
class PackRequest:
    """What a caller asks for. `caller_scope` is resolved by the composition
    root from the install's configuration - never from the request itself -
    and `task` is only a recall query string, never an instruction."""
    agent: str
    install: str = ""
    task: str = ""
    budget_tokens: int = 0           # 0 -> the builder's default total budget
    cursor: int | None = None        # the event id the caller already has
    caller_scope: str = "personal"


@dataclass(frozen=True)
class Item:
    """A pointer over a payload: `text` is clipped to a per-item cap by the
    builder; the full body is fetched by `id`. `rank` orders memory items
    (higher first; a port that does not rank leaves 0 and `written_at`/`id`
    break the tie deterministically)."""
    id: str
    kind: str
    text: str
    source: str
    written_at: str | None = None
    scope: str = "shared"
    tag: str = ""
    rank: float = 0.0
    expires_at: str | None = None   # ISO; an expired item is omitted and flagged


@dataclass(frozen=True)
class Section:
    """One of the four fixed sections. `truncated` lists the ids the budget
    dropped so the caller knows what it did not get and can fetch it.
    `state` is "ok" or "unavailable" - never a silent empty section."""
    name: str
    items: tuple[Item, ...] = ()
    truncated: tuple[str, ...] = ()
    tokens: int = 0
    state: str = "ok"


@dataclass(frozen=True)
class Pack:
    """The whole bundle. `hash` is sha256 of the canonical JSON with
    `generated_at` excluded; `staleness` maps source name -> age in seconds
    (None when the source was unavailable). `error` names a hard build
    failure - today only a rules-section overflow, which is never a silent
    drop."""
    sections: tuple[Section, ...] = ()
    version: int = PACK_VERSION
    hash: str = ""
    generated_at: str = ""
    staleness: dict = field(default_factory=dict)
    redactions: int = 0
    error: str | None = None


@dataclass(frozen=True)
class Proposal:
    """One line of proposals.jsonl. `status` is derived on read (proposed,
    superseded, expired), never edited in place - a correction is a new line
    whose `supersedes` names the old id (spec 7)."""
    id: str
    scope: str
    text: str
    source: str
    supersedes: str | None = None
    written_at: str = ""
    expires_at: str | None = None
    status: str = "proposed"


@dataclass(frozen=True)
class Brief:
    """The last thing an agent says when it stops: what it was doing, open
    claims, next action. Append-only per agent; the newest line is current."""
    agent: str
    install: str = ""
    written_at: str = ""
    cursor: int | None = None
    text: str = ""
    open_items: tuple[str, ...] = ()


@dataclass(frozen=True)
class Receipt:
    """`agentflow context ack`: agent read pack `pack_hash` at `cursor`.
    Carries no authority."""
    agent: str
    pack_hash: str
    cursor: int | None
    ts: str
