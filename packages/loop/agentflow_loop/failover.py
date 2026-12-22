"""Overseer failover: the per-install coordinator lease.

docs/superpowers/specs/2026-09-27-pipeline-v2.md section 4.E. The lease this
module reads IS the D2 hub-side presence row, kind="overseer" - renewed by
that live session calling hello() before its own TTL lapses. This module
calls no hello() itself and keeps no second lease store.

    known_installs()  the fixed install set (queue_block.INSTALL_SUFFIXES).
    lease_states()    pure: presence rows + prior misses -> per-install
                      LeaseState (live now? consecutive misses?).
    decide()          pure: LeaseState + "any overseer live anywhere" +
                      [queue] delegate -> per-install FailoverDecision.
    beat()            the tick hook's entry point: reads presence, updates
                      the saved beat-state, and on every AUTHORITY CHANGE
                      sends one mail + one pulse line.
    doctor_rows()     read-only: the last saved state, doctor.checks()-shaped.

Every action a takeover or stand-in performs (an approval, a requeue, a
review) is an ordinary, already-legal service.approve/set_status call made by
whoever holds authority that beat - already legal for a live overseer (PR
#347, COLLABORATION.md SS3a) and already bounded for devin-overseer
(DELEGATE_ACTORS, config.delegate_enabled). This module adds no transition
edge and makes no queue write; it only names who holds authority, and
whether that just changed.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_core.domain.overseers import OVERSEER_KINDS as OVERSEER_KINDS_ORDER
from directive_queue_mcp import queue_block

OVERSEER_KIND = "overseer"                 # D2's fixed kind vocabulary (SS3.1)
# Any overseer kind may stand in (Robert 2026-12-01: all kinds equal); the order
# is the stable listing order, not a preference. All are queue_block delegates.
STAND_IN_ACTORS = tuple(f"{k}-overseer" for k in OVERSEER_KINDS_ORDER)
STAND_IN_ACTOR = "/".join(STAND_IN_ACTORS)  # the decision's holder: the whole set
DEFAULT_LAPSE_BEATS = 3                    # spec 4.E point 2's proposed N
BEAT_STATE_FILENAME = "failover_beats.json"

AUTHORITY_HOME, AUTHORITY_TAKEOVER = "home", "takeover"
AUTHORITY_STAND_IN, AUTHORITY_NONE = "stand-in", "none"


@dataclass(frozen=True)
class LeaseState:
    install: str
    live: bool                 # a live kind="overseer" row names this install, right now
    holder: str | None         # that row's entity (falls back to actor), else None
    misses: int                # consecutive beats with no live row (0 if live)


@dataclass(frozen=True)
class FailoverDecision:
    install: str
    authority: str              # one of the AUTHORITY_* constants above
    holder: str | None
    reason: str


def known_installs() -> tuple[str, ...]:
    """queue_block.INSTALL_SUFFIXES' keys (queue_block.py:28) - the same fixed
    set HOST_SCOPED assignees are drawn from. An install not named here gets
    no lease tracking, the same fail-safe INSTALL_SUFFIXES itself commits to."""
    return tuple(queue_block.INSTALL_SUFFIXES)


def default_seams() -> SimpleNamespace:
    from directive_queue_mcp import mailbox_client

    def presence_rows() -> tuple[list[dict], str | None]:
        s = mailbox_client.settings()
        if s.problems:
            return [], "; ".join(s.problems)
        try:
            return mailbox_client.presence(s.hubs, mailbox_client.token(s.token_file)), None
        except mailbox_client.MailboxError as exc:
            return [], str(exc)

    def send_mail(actor: str, text: str) -> None:
        s = mailbox_client.settings(actor=actor)
        if s.problems:
            return                               # best-effort, like intro.py's own hello send
        try:
            mailbox_client.send(s.hubs, mailbox_client.token(s.token_file), actor, "all", text)
        except mailbox_client.MailboxError:
            pass

    return SimpleNamespace(presence=presence_rows, send_mail=send_mail)


def _state_path(state_dir: Path) -> Path:
    return Path(state_dir) / BEAT_STATE_FILENAME


def _load_beats(state_dir: Path) -> dict:
    try:
        data = json.loads(_state_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_beats(state_dir: Path, data: dict) -> None:
    path = _state_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def lease_states(rows: list[dict], installs: tuple[str, ...], prior: dict,
                 n_beats: int = DEFAULT_LAPSE_BEATS) -> dict[str, LeaseState]:
    """Pure. `rows` is mailbox_client.presence()'s own shape: [{"entity",
    "actor", "install", "kind", ...}, ...]. `n_beats` is accepted but unused
    here - this only counts misses; decide() turns a count into a grace/lapsed
    call, so the same states can be re-judged against a different n_beats
    without re-reading presence."""
    by_install: dict[str, dict] = {}
    for r in rows:
        if str(r.get("kind")) == OVERSEER_KIND:
            by_install.setdefault(str(r.get("install") or ""), r)
    out: dict[str, LeaseState] = {}
    for install in installs:
        row = by_install.get(install)
        prior_misses = int((prior.get(install) or {}).get("misses") or 0)
        if row is not None:
            holder = str(row.get("entity") or row.get("actor") or "") or None
            out[install] = LeaseState(install, True, holder, 0)
        else:
            out[install] = LeaseState(install, False, None, prior_misses + 1)
    return out


def decide(states: dict[str, LeaseState], any_overseer_live: bool, delegate_enabled: bool,
          n_beats: int = DEFAULT_LAPSE_BEATS) -> dict[str, FailoverDecision]:
    """Pure: spec 4.E's decision table. `any_overseer_live` (point 3's "no
    live overseer anywhere" test) is passed in, not derived from `states`,
    since a peer could present under an install this module doesn't track."""
    out: dict[str, FailoverDecision] = {}
    for install, st in states.items():
        if st.live:
            out[install] = FailoverDecision(install, AUTHORITY_HOME, st.holder, "live")
        elif st.misses < n_beats:
            out[install] = FailoverDecision(
                install, AUTHORITY_HOME, None, f"grace: missed {st.misses}/{n_beats} beats")
        elif any_overseer_live:
            out[install] = FailoverDecision(
                install, AUTHORITY_TAKEOVER, None,
                f"lapsed {st.misses} beats; a live peer overseer covers it")
        elif delegate_enabled:
            out[install] = FailoverDecision(
                install, AUTHORITY_STAND_IN, STAND_IN_ACTOR,
                f"lapsed {st.misses} beats; no live overseer anywhere; an overseer ({STAND_IN_ACTOR}) stands in")
        else:
            out[install] = FailoverDecision(
                install, AUTHORITY_NONE, None,
                f"lapsed {st.misses} beats; no live overseer and [queue] delegate is not enabled")
    return out


def _announce(seams, settings, install: str, old_authority: str, d: FailoverDecision) -> None:
    """One mail to "all", one pulse line - spec 4.E point 4. Called only on an
    actual authority change (beat() checks that first)."""
    if d.authority in (AUTHORITY_TAKEOVER, AUTHORITY_STAND_IN) and old_authority == AUTHORITY_HOME:
        text = (f"failover: {install}'s coordinator lease lapsed; "
                f"{d.holder or 'a peer overseer'} taking over as {d.authority} ({d.reason})")
    elif d.authority == AUTHORITY_HOME and old_authority in (AUTHORITY_TAKEOVER, AUTHORITY_STAND_IN):
        text = (f"failover: {install}'s own overseer is back; "
                f"the {old_authority} stands down at the next beat")
    else:
        text = f"failover: {install} authority {old_authority} -> {d.authority} ({d.reason})"
    seams.send_mail(getattr(settings, "name", "") or "agentflow-tick", text)
    from agentflow_loop import tick               # lazy: tick.py is this module's own caller
    tick._log(settings, text)


def beat(settings, seams=None, *, now: datetime | None = None,
        n_beats: int = DEFAULT_LAPSE_BEATS) -> list[FailoverDecision]:
    """The tick hook's entry point. Never raises: a presence-fetch failure is
    "no data this beat" (every miss count grows by one, as if every row were
    absent) rather than a faster-than-real lapse or a crash - tick.py's own
    `except Exception` around this call (SS3.3) is a second, belt line."""
    from directive_queue_mcp import config as qconfig
    seams = seams or default_seams()
    now = now or datetime.now(timezone.utc)
    installs = known_installs()
    prior = _load_beats(settings.state_dir)
    rows, _err = seams.presence()
    states = lease_states(rows, installs, prior, n_beats)
    any_overseer_live = any(str(r.get("kind")) == OVERSEER_KIND for r in rows)
    decisions = decide(states, any_overseer_live, qconfig.delegate_enabled(), n_beats)
    prior_authority = {install: (prior.get(install) or {}).get("authority", AUTHORITY_HOME)
                       for install in installs}
    for install, d in decisions.items():
        old = prior_authority[install]
        if old != d.authority:
            _announce(seams, settings, install, old, d)
    _save_beats(settings.state_dir, {
        install: {"misses": states[install].misses, "authority": d.authority,
                  "holder": d.holder, "updated_at": now.isoformat()}
        for install, d in decisions.items()})
    return list(decisions.values())


def doctor_rows(settings) -> list[tuple[bool, str]]:
    """Read-only: the last beat's saved state, doctor.checks()-shaped. Never
    calls presence() - beat() (the tick hook) is the only writer, so
    `agentflow doctor` never blocks on the hub. Minutes are an approximation
    (misses * this install's tick_minutes) - good enough for a nag, never a
    gate."""
    data = _load_beats(settings.state_dir)
    tick_minutes = float(getattr(settings, "tick_minutes", 30) or 30)
    out: list[tuple[bool, str]] = []
    for install in known_installs():
        row = data.get(install) or {}
        authority = row.get("authority", AUTHORITY_HOME)
        misses = int(row.get("misses") or 0)
        default_holder = "this install's own overseer" if authority == AUTHORITY_HOME else "nobody"
        holder = row.get("holder") or default_holder
        lapsed_m = round(misses * tick_minutes)
        out.append((authority != AUTHORITY_NONE,
                    f"coordinator lease: {install} held by {holder} / lapsed {lapsed_m}m"))
    return out
