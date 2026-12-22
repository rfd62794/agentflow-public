"""The free ramp's probation rules for newly live workloads.

A workload that reaches ``gated`` or ``autonomous`` is evidence-thin by
definition: it just arrived there. This module owns the first-fortnight
probation clock, the stricter demotion rules that apply only inside it, the
owner pins, and the append-only move ledger. The arithmetic is pure and every
clock is injected; ``apply`` is the one filesystem edge, appending ledger rows
under ``<state_dir>/free/`` and returning the probation fields the rebuilding
``free_ramp.sweep`` must preserve.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from agentflow_free import outcomes
from agentflow_loop import free_ramp
from agentflow_loop.free_ramp_joiners import _age_s

MOVE_FILE = "ramp_moves.jsonl"
DEFAULT_PROBATION_DAYS = 14
PIN_LIVE = "pin-live"
PIN_SHADOW = "pin-shadow"
PINS = (PIN_LIVE, PIN_SHADOW)
PROBATION_FIELDS = ("probation_started", "probation_days", "probation_passed")
#: Remembers the last pin-block written for a workload ("<target>:<reason>") so
#: a pin that keeps blocking the same move logs once, not once per tick.
PIN_BLOCKED_FIELD = "pin_blocked"


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="seconds")


def configured_probation_days(cfg: dict, workload: str) -> int:
    """[free.ramp.workloads.<name>].probation_days, defaulting to 14.
    Zero disables probation; a non-numeric or negative value is a bad value
    and falls back to the default rather than loosening or widening anything."""
    own = free_ramp.workload_cfg(cfg, workload)
    try:
        days = int(own.get("probation_days", DEFAULT_PROBATION_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_PROBATION_DAYS
    return days if days >= 0 else DEFAULT_PROBATION_DAYS


def pin_for(cfg: dict, workload: str) -> str:
    """The workload's owner pin, or an empty string. Anything outside the two
    pin spellings is ignored, as the directive requires."""
    pin = str(free_ramp.workload_cfg(cfg, workload).get("stage") or "")
    return pin if pin in PINS else ""


def _window(cfg: dict) -> int:
    try:
        return int(cfg.get("window", free_ramp.DEFAULTS["window"]))
    except (TypeError, ValueError):
        return int(free_ramp.DEFAULTS["window"])


def _thresholds(workload: str, cfg: dict) -> tuple[int, float, float]:
    """(min_samples, promote_at, demote_below), mirroring evaluate()'s
    per-workload overrides and bad-value fallback exactly."""
    own = free_ramp.workload_cfg(cfg, workload)
    try:
        min_samples = int(own.get("min_samples",
                                  cfg.get("min_samples", free_ramp.DEFAULTS["min_samples"])))
        promote_at = float(own.get("promote_at",
                                   cfg.get("promote_at", free_ramp.DEFAULTS["promote_at"])))
        demote_below = float(own.get("demote_below",
                                     cfg.get("demote_below", free_ramp.DEFAULTS["demote_below"])))
    except (TypeError, ValueError):
        min_samples, promote_at, demote_below = (
            free_ramp.DEFAULTS["min_samples"], free_ramp.DEFAULTS["promote_at"],
            free_ramp.DEFAULTS["demote_below"])
    return min_samples, promote_at, demote_below


def _cooldown_s(cfg: dict) -> int:
    """cooldown_s, with 0/None coerced to the default exactly as main's sweep
    did (``or DEFAULTS``): a zero cooldown never loosens the one-move-a-day cap."""
    try:
        return int(cfg.get("cooldown_s") or free_ramp.DEFAULTS["cooldown_s"])
    except (TypeError, ValueError):
        return int(free_ramp.DEFAULTS["cooldown_s"])


def _elapsed_days(started, now: datetime) -> int | None:
    """Whole elapsed days, or None when the timestamp is missing/unparseable.
    Naive/aware mismatches compare on their naive clock, the joiners' _age_s
    discipline; tests and production stamps are naive ISO strings."""
    if not started:
        return None
    try:
        then = datetime.fromisoformat(str(started))
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None and now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    elif then.tzinfo is not None and now.tzinfo is None:
        then = then.replace(tzinfo=None)
    try:
        elapsed = (now - then).total_seconds()
    except TypeError:
        return None
    return max(0, int(elapsed // 86400))


def days_left(entry: dict, now: datetime) -> int:
    """max(0, probation_days - elapsed whole days). Bad bookkeeping never
    counts as active probation: a missing or unparseable start reads as zero."""
    try:
        days = int((entry or {}).get("probation_days", DEFAULT_PROBATION_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_PROBATION_DAYS
    if days <= 0:
        return 0
    elapsed = _elapsed_days((entry or {}).get("probation_started"), now)
    if elapsed is None:
        return 0
    return max(0, days - elapsed)


def in_probation(entry: dict, now: datetime) -> bool:
    return days_left(entry, now) > 0


def _newest_three_wrong(rows: list[dict]) -> bool:
    newest = [str(row.get("outcome") or "") for row in list(rows)[-3:]]
    return len(newest) == 3 and all(verdict == "wrong" for verdict in newest)


def demote_decision(workload, rows, cfg, entry, now) -> tuple[bool, str]:
    """The probation-only demotion rules. The three-wrong streak is tested
    first because it bypasses cooldown; when both rules fire, the streak is
    the reason and the immediate move wins."""
    if not in_probation(entry, now):
        return False, ""
    if _newest_three_wrong(rows):
        return True, "probation-demote-streak"
    min_samples, _promote_at, demote_below = _thresholds(str(workload), cfg)
    score, samples = outcomes.precision(rows, _window(cfg))
    if samples >= min_samples and score < demote_below + 0.10:
        return True, "probation-demote-precision"
    return False, ""


def _move_path(settings):
    state_dir = getattr(settings, "state_dir", None)
    return Path(state_dir) / "free" / MOVE_FILE if state_dir else None


def _append_move(settings, row: dict) -> dict | None:
    """Append one complete line with one O_APPEND write. A missing state_dir
    or an unwritable file is advisory bookkeeping failure, never a dead sweep."""
    path = _move_path(settings)
    if path is None:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(row, sort_keys=True, default=str) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
        fd = os.open(str(path), flags, 0o666)
        try:
            written = os.write(fd, payload)
        finally:
            os.close(fd)
        return row if written == len(payload) else None
    except (OSError, TypeError, ValueError):
        return None


def _ledger(settings, workload: str, from_stage: str, to_stage: str,
            reason: str, score: float, samples: int, pin: str,
            now: datetime) -> None:
    _append_move(settings, {"at": _iso(now), "workload": workload,
                            "from": from_stage, "to": to_stage,
                            "reason": reason, "precision": round(score, 3),
                            "samples": samples, "pin": pin or None})


def _direction_reason(current: str, target: str, *, blocked: bool = False) -> str:
    direction = "promote" \
        if free_ramp.STAGES.index(target) > free_ramp.STAGES.index(current) \
        else "demote"
    return f"pin-blocked-{direction}" if blocked else direction


def _probation_fields(entry: dict) -> dict:
    """The probation keys worth preserving through sweep's rebuild. Empty or
    None values are simply absent, which is also how a cleared start disappears."""
    out = {}
    for key in PROBATION_FIELDS:
        value = (entry or {}).get(key)
        if value is not None and value != "":
            out[key] = value
    return out


def _start(state: dict, days: int, now: datetime) -> None:
    state["probation_started"] = _iso(now)
    state["probation_days"] = days


def apply(settings, workload: str, entry: dict, rows: list[dict], cfg: dict,
          now: datetime, evaluated_stage: str) -> tuple[str, dict]:
    """Apply probation, pins and cooldown to evaluate()'s pre-clamp stage.

    Returns ``(stage, probation_fields)``: the stage sweep must use, plus the
    probation keys sweep must merge into its rebuilt ramp.json entry. The
    cooldown clamp lives here (not in sweep) so the three-wrong streak can
    bypass it while every other move still honours it.
    """
    stages = free_ramp.STAGES
    entry = entry if isinstance(entry, dict) else {}
    current = entry.get("stage") if entry.get("stage") in stages else stages[0]
    evaluated = evaluated_stage if evaluated_stage in stages else current
    pin = pin_for(cfg, workload)
    score, samples = outcomes.precision(rows, _window(cfg))
    state = _probation_fields(entry)
    configured_days = configured_probation_days(cfg, workload)

    stamped = bool(entry.get("probation_started"))
    stamp_valid = stamped \
        and _elapsed_days(entry.get("probation_started"), now) is not None
    stamp_invalid = stamped and not stamp_valid

    # An upgraded install can already have a live workload in ramp.json. Its
    # first read starts probation once - but not when probation was already
    # seen (probation_days/probation_passed survive expiry as that history),
    # and never when the workload is pinned or probation is configured off.
    decision_entry = dict(entry)
    if not pin and current != stages[0] and not stamped and configured_days > 0 \
            and "probation_days" not in entry and "probation_passed" not in entry:
        _start(state, configured_days, now)
        decision_entry.update(state)

    demote, probation_reason = demote_decision(
        workload, rows, cfg, decision_entry, now)
    streak = probation_reason == "probation-demote-streak"
    if demote and current != stages[0]:
        target = stages[stages.index(current) - 1]
        reason = probation_reason
    elif demote:
        # Already at the floor: hold there while the probation demotion still
        # holds, rather than letting the old window re-promote after cooldown.
        target, reason, streak = current, "", False
    else:
        target = evaluated
        reason = _direction_reason(current, target) if target != current else ""
        streak = False

    if pin:
        final = current if pin == PIN_LIVE else stages[0]
        fields = _probation_fields(state)
        if final != current:
            # The pin itself moved the workload (pin-shadow forcing advisory).
            _ledger(settings, workload, current, final, "demote",
                    score, samples, pin, now)
        elif target != current:
            # The pin held the stage. Log the block only when it is new, so a
            # pin that keeps blocking the same move writes one line, not one per tick.
            blocked = _direction_reason(current, target, blocked=True)
            key = f"{target}:{blocked}"
            if entry.get(PIN_BLOCKED_FIELD) != key:
                _ledger(settings, workload, current, target, blocked,
                        score, samples, pin, now)
            fields[PIN_BLOCKED_FIELD] = key
        return final, fields

    # Probation expiry is bookkeeping before the ordinary move. Passing never
    # promotes by itself; it only records probation_passed and clears the clock.
    clock_entry = dict(entry)
    clock_entry.update(state)
    if _elapsed_days(clock_entry.get("probation_started"), now) is not None \
            and days_left(clock_entry, now) == 0 \
            and clock_entry.get("probation_started"):
        min_samples, promote_at, _demote_below = _thresholds(workload, cfg)
        if samples >= min_samples and score >= promote_at:
            state["probation_passed"] = _iso(now)
            _ledger(settings, workload, current, current, "probation-passed",
                    score, samples, "", now)
        state.pop("probation_started", None)

    final = target
    moved_at = str(entry.get("moved_at") or "")
    if final != current and not streak and moved_at \
            and _age_s(moved_at, now) < _cooldown_s(cfg):
        final = current
    if final != current:
        _ledger(settings, workload, current, final, reason,
                score, samples, "", now)

    # Bad bookkeeping never blocks this evaluation: the unparseable stamp was
    # invisible to demote_decision above, then is re-stamped once for the next.
    if stamp_invalid:
        state["probation_started"] = _iso(now)
        if "probation_days" not in state:
            state["probation_days"] = configured_days

    # A real promotion (not one held by cooldown or blocked by a pin) starts a
    # fresh probation for the new live stage, even when an earlier probation
    # has just expired in this same evaluation.
    if stages.index(final) > stages.index(current) and configured_days > 0:
        _start(state, configured_days, now)

    return final, _probation_fields(state)


def probation_label(workload: str, entry: dict, cfg: dict, now: datetime) -> str:
    """The compact `agentflow free ramp` column: pin, days left, or '-'."""
    pin = pin_for(cfg, workload)
    if pin:
        return pin
    if in_probation(entry, now):
        return f"{days_left(entry, now)}d left"
    return "-"
