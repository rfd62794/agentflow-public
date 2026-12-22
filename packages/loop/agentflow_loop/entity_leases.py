"""Entity action leases: which IDE/CLI overseer instance owns an action.

spec docs/superpowers/specs/2026-10-07-multi-instance-ide-overseer-design.md §8:
with several IDE/CLI instances joined to one install, two entities can race to
act on the same directive row, trigger the same beat signal, or tail the same
child run - the result is duplicate dispatches and conflicting queue writes.
These leases ride the existing claims.json namespace (leases.py) as
`entity-<what>:<key>` entries, so only one entity holds a slot at a time. Every
mutation runs inside leases.locked() - the same atomic load-decide-save the
lease server and claim-draft use; TTLs clamp through leases.clamp_ttl and
expired entries drop on every read, so the store stays self-cleaning.

| kind           | key           | holder         | meaning                              |
| entity-row     | <repo>/<file> | entity         | one entity inspects/acts on the row  |
| entity-signal  | <install>     | entity         | a coalesced "please beat now" for    |
|                |               |                | the resident driver                  |
| entity-child   | <repo>/<file> | entity         | one entity tails/nudges the child run|
| driver-signal  | <install>     | devin-overseer | the resident driver's claim on a     |
|                |               |                | pending entity signal - reserved;    |
|                |               |                | entities never write this kind       |

A lease is advisory and same-install only: the resident driver may still act
without one (the signal path is the canonical way for entities to request a
beat, not a gate on it), and mutual exclusion across installs stays on the
git-plane machinery.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import leases, overseer_entities

#: claims.json kinds (the `kind` in "kind:key").
ENTITY_ROW = "entity-row"
ENTITY_SIGNAL = "entity-signal"
ENTITY_CHILD = "entity-child"
DRIVER_SIGNAL = "driver-signal"

#: handoff moves only the "I am working this" kinds: an entity-signal is a
#: momentary "please beat" that outlives its TTL by seconds, and driver-signal
#: belongs to the resident driver - neither transfers.
HANDOFF_KINDS = (ENTITY_ROW, ENTITY_CHILD)

ROW_TTL_S = 300
SIGNAL_TTL_S = 60
CHILD_TTL_S = 300
#: The driver-signal marker's lifetime: one entity signal, one consumed marker.
#: A fresh signal can land once this expires; the driver's 30 s poll and the
#: entity signal's own TTL are both inside this window.
DRIVER_SIGNAL_TTL_S = 60


class EntityLeaseError(ValueError):
    """A refused lease operation: a bad entity slug, a handoff whose target
    holds no live presence lease, or a claims.json write that could not be
    recorded."""


def _row_key(repo: str, file: str) -> str:
    """`<repo>/<file>` - the key entity-row and entity-child share. A colon in
    the repo would make the "kind:key" spelling ambiguous."""
    repo, file = str(repo or "").strip(), str(file or "").strip()
    if not repo or not file or ":" in repo:
        raise EntityLeaseError("entity leases key a row as <repo>/<file> - "
                               "repo and file must both be non-empty")
    return f"{repo}/{file}"


def _claim(state_dir: Path, entity: str, kind: str, key: str, ttl_s: int) -> bool:
    """True when `entity` holds `kind:key` after the call: a fresh claim, or a
    renewal of its own lease (re-claiming refreshes expires_at and keeps the
    original claimed_at, exactly like the server's renew). False when another
    live holder owns the key, or the claims lock or save failed - a lease that
    cannot be proven held must not pretend to be."""
    ttl = leases.clamp_ttl(ttl_s)
    ck = f"{kind}:{key}"
    now = time.time()
    try:
        with leases.locked(state_dir, now=now) as held:
            existing = held.get(ck)
            if existing is not None and str(existing.get("holder") or "") != entity:
                return False
            held[ck] = {**(existing or {}), "kind": kind, "key": key,
                        "holder": entity, "ttl_s": ttl,
                        "claimed_at": (existing or {}).get("claimed_at", now),
                        "expires_at": now + ttl}
            return leases.save(state_dir, held)
    except TimeoutError:
        return False


def claim_entity_row(state_dir: Path, entity: str, repo: str, file: str,
                     ttl_s: int = ROW_TTL_S) -> bool:
    """Lease `entity-row:<repo>/<file>` for `entity` - the spec's "only one
    entity inspects/acts on this directive row right now"."""
    entity = overseer_entities._entity(entity)
    return _claim(state_dir, entity, ENTITY_ROW, _row_key(repo, file), ttl_s)


def claim_entity_signal(state_dir: Path, entity: str, install: str,
                        ttl_s: int = SIGNAL_TTL_S) -> bool:
    """Lease `entity-signal:<install>` for `entity` - the coalesced "please
    beat now" the resident driver reads on its next poll. The key is
    install-scoped so two entities signaling at once collapse into the first
    claim; the loser gets False (the spec's "coalesced" answer)."""
    entity = overseer_entities._entity(entity)
    install = str(install or "").strip()
    if not install:
        raise EntityLeaseError("claim_entity_signal needs the install name")
    return _claim(state_dir, entity, ENTITY_SIGNAL, install, ttl_s)


def claim_entity_child(state_dir: Path, entity: str, repo: str, file: str,
                       ttl_s: int = CHILD_TTL_S) -> bool:
    """Lease `entity-child:<repo>/<file>` for `entity` - reserves the right to
    tail or nudge a dispatched child run so two instances do not both answer
    the same children block."""
    entity = overseer_entities._entity(entity)
    return _claim(state_dir, entity, ENTITY_CHILD, _row_key(repo, file), ttl_s)


def release_entity_lease(state_dir: Path, entity: str, kind: str, key: str) -> bool:
    """Drop `kind:key` when `entity` holds it; True (a no-op) when it is
    already free or expired - releasing nothing is not a conflict. False only
    when a different live holder owns the key, or the claims lock or save
    failed."""
    entity = overseer_entities._entity(entity)
    kind, key = str(kind or "").strip(), str(key or "").strip()
    if not kind or not key:
        raise EntityLeaseError("release needs the lease kind and key")
    ck = f"{kind}:{key}"
    try:
        with leases.locked(state_dir) as held:
            existing = held.get(ck)
            if existing is None:
                return True
            if str(existing.get("holder") or "") != entity:
                return False
            del held[ck]
            return leases.save(state_dir, held)
    except TimeoutError:
        return False


def _presence_live(state_dir: Path, entity: str, now: float) -> bool:
    """True when the entity's session.json records a presence lease still in
    the future. The hub's presence row lives on whichever install serves it;
    the copy every local reader can check is the lease_expires_at the entity's
    own hello stamped into its session metadata (overseer_entities's
    SESSION_FIELDS)."""
    try:
        session = json.loads(overseer_entities.entity_session_path(state_dir, entity)
                             .read_text(encoding="utf-8"))
        expires = datetime.fromisoformat(str(session.get("lease_expires_at") or ""))
    except (OSError, ValueError):
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires.timestamp() > now


def handoff_entity_leases(state_dir: Path, from_entity: str, to_entity: str) -> int:
    """Transfer every entity-row/entity-child lease `from_entity` holds to
    `to_entity`; returns the count moved. Signal leases never transfer - an
    entity-signal is momentary and driver-signal is the resident driver's.

    Refuses (EntityLeaseError) when `to_entity` holds no live presence lease:
    handing work to a dead or never-joined instance strands it. This is the
    spec's replacement for "kill the other session and take over"."""
    from_entity = overseer_entities._entity(from_entity)
    to_entity = overseer_entities._entity(to_entity)
    if from_entity == to_entity:
        return 0
    now = time.time()
    if not _presence_live(state_dir, to_entity, now):
        raise EntityLeaseError(
            f"{to_entity} holds no live presence lease - handoff needs a live "
            "target (it must have hello'd within its lease window)")
    moved = 0
    try:
        with leases.locked(state_dir, now=now) as held:
            for entry in held.values():
                if entry.get("kind") not in HANDOFF_KINDS:
                    continue
                if str(entry.get("holder") or "") != from_entity:
                    continue
                entry["holder"] = to_entity
                moved += 1
            if moved and not leases.save(state_dir, held):
                raise EntityLeaseError("could not record the handoff")
    except TimeoutError as exc:
        raise EntityLeaseError(str(exc)) from exc
    return moved


def release_entity_leases(state_dir: Path, entity: str) -> int:
    """Drop every entity-* lease `entity` holds, in one leases.locked() pass -
    `overseer leave`'s lease half: the entity's row/child/signal claims end
    together, so nothing it owned can wake up held by a departed instance.
    Returns the count released; raises EntityLeaseError when the claims lock
    or the save fails (a leave that cannot prove its releases must say so)."""
    entity = overseer_entities._entity(entity)
    released = 0
    try:
        with leases.locked(state_dir) as held:
            for ck in [ck for ck, e in held.items()
                       if str(e.get("holder") or "") == entity
                       and str(e.get("kind") or "").startswith("entity-")]:
                del held[ck]
                released += 1
            if released and not leases.save(state_dir, held):
                raise EntityLeaseError(f"could not record {entity}'s leave")
    except TimeoutError as exc:
        raise EntityLeaseError(str(exc)) from exc
    return released


def take_driver_signal(state_dir: Path, install: str, holder: str,
                       ttl_s: int = DRIVER_SIGNAL_TTL_S) -> dict | None:
    """The resident driver's half of the entity-signal handshake, in one
    leases.locked() pass so the check and the claim cannot race:

    - a live `driver-signal:<install>` already exists -> None (the spec's "no
      change": a signal is already claimed, and further entity signals stay
      coalesced behind the single lease slot until it expires);
    - no live `entity-signal:<install>` -> None;
    - otherwise record `driver-signal:<install>` for `holder` and return a copy
      of the entity-signal entry - its `holder` names the entity that signaled
      (the event stream's signaled_by) and an optional `reason` rides along.

    Advisory like every lease here: a lock timeout or a failed save returns
    None rather than breaking the driver's step."""
    install = str(install or "").strip()
    if not install:
        return None
    ttl = leases.clamp_ttl(ttl_s)
    now = time.time()
    driver_ck = f"{DRIVER_SIGNAL}:{install}"
    try:
        with leases.locked(state_dir, now=now) as held:
            if driver_ck in held:
                return None
            sig = held.get(f"{ENTITY_SIGNAL}:{install}")
            if sig is None:
                return None
            held[driver_ck] = {"kind": DRIVER_SIGNAL, "key": install,
                               "holder": str(holder), "ttl_s": ttl,
                               "claimed_at": now, "expires_at": now + ttl,
                               "signaled_by": str(sig.get("holder") or "")}
            if not leases.save(state_dir, held):
                return None
            return dict(sig)
    except TimeoutError:
        return None
