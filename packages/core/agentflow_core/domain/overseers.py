"""The overseer kinds - one definition so no kind is a lesser tier.

Robert 2026-12-01: the Claude, Devin and agy overseers are fully equal in
rights and permissions AND in checks. Every module that asks "is this an
overseer?" asks here; adding a kind or an install suffix is one edit.

This module grants nothing by itself: membership is a name, and each edge
still needs its own gate in queue_block.check_transition (install opt-in via
[queue] delegate, merged-branch proof, interactive session, verifier is not
the builder, ...). It never widens HUMAN_ACTORS.
"""
from __future__ import annotations

from collections.abc import Iterable

OVERSEER_KINDS = ("claude", "devin", "agy")


def overseer_actors(suffixes: Iterable[str]) -> frozenset[str]:
    """<kind>-overseer plus the install-scoped <kind>-<suffix>-overseer forms."""
    names = {f"{kind}-overseer" for kind in OVERSEER_KINDS}
    for suffix in suffixes:
        names |= {f"{kind}-{suffix}-overseer" for kind in OVERSEER_KINDS}
    return frozenset(names)


def overseer_kind(actor: str, actors: frozenset[str]) -> str | None:
    """The kind ('claude'|'devin'|'agy') of an overseer actor, else None.
    A carried ' (delegated)' log suffix is ignored."""
    name = str(actor or "").removesuffix(" (delegated)").strip()
    return name.split("-", 1)[0] if name in actors else None


def claim_names(suffixes: Iterable[str]) -> frozenset[str]:
    """Install-scoped interactive-claim actors: <kind>-<suffix>-overseer for
    every kind, plus the plain <kind>-<suffix> session for devin and agy. An
    install's own plain Claude claims as robert-claude-<suffix> (a human-grade
    actor), so claude-<suffix> is deliberately NOT a claimer. The bare
    <kind>-overseer is not a claimer for any kind (a delegate is not an
    install's own builder)."""
    names: set[str] = set()
    for suffix in suffixes:
        names |= {f"{kind}-{suffix}-overseer" for kind in OVERSEER_KINDS}
        names |= {f"{kind}-{suffix}" for kind in OVERSEER_KINDS if kind != "claude"}
    return frozenset(names)
