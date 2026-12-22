"""The cloud lane's hold/refusal ledger (Cloud_Status_Hold_Counter_Directive).

`agentflow cloud status` recomputes each provider's verdict fresh and throws it
away, so a lane that refused 40 launches reads the same as one that held once.
This module keeps the record: every non-allow verdict (`hold`) and every
refused launch (`refused`) appends `{provider, verdict, reason}` to
`<state_dir>/cloud/holds.jsonl` through the shared ledger writer (registered
in ledgers.LEDGERS, so the janitor's age/size rotation covers it). The reason
is the text status already prints - nothing new is computed.

Allow verdicts are not ledger rows (the ledger answers "why held", not "why
fine"). The streak is the run of rows after a per-provider clear mark in the
sidecar `<state_dir>/cloud/holds.clear.json`. Two things move the mark
(Cloud_Status_Streak_Clear_Directive): a launched session
(dispatch_launch.launch -> clear) ends any streak, and an allow verdict from
`cloud status` (clear_holds) ends a streak made only of `hold` rows. A
`refused` row is a launch outcome a read-only verdict cannot vouch for, so a
streak holding one survives a status allow and clears only on a launch -
otherwise launches failing behind an allowing lane would be wiped by merely
looking. The mark is {"ts", "seen"}: ledger stamps are whole seconds, so
`seen` counts the rows already in the mark's own second, and a row landing
in that same second after the clear still counts.

A held Execute-On row is refused again on every dispatcher pass, so the count
is refusal events (status calls, spawn attempts, dispatcher passes), not
distinct rows.

Every write here is best effort: a ledger error never breaks status or a
launch.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

LEDGER = "cloud/holds"
RELPATH = "cloud/holds.jsonl"           # ledgers.LEDGERS entry LEDGER's file
CLEAR_FILE = "cloud/holds.clear.json"
VERDICTS = ("hold", "refused")


def _now(now=None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    return now


def _state(settings) -> Path | None:
    state_dir = getattr(settings, "state_dir", None)
    return Path(state_dir) if state_dir else None


def record(settings, provider: str, verdict: str, reason: str, *, now=None) -> dict | None:
    """One ledger row for a non-allow outcome. `verdict` is "hold" or
    "refused"; anything else (an allow) is refused here by design."""
    if verdict not in VERDICTS:
        return None
    try:
        state = _state(settings)
        if state is None:
            return None
        from agentflow_loop import ledgers
        return ledgers.append(state, LEDGER, {"provider": provider,
                                              "verdict": verdict,
                                              "reason": str(reason or "")},
                              now=_now(now))
    except Exception:                                            # noqa: BLE001
        return None


def _read_clear(state: Path) -> dict:
    try:
        data = json.loads((state / CLEAR_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _mark(marks: dict, provider: str) -> tuple[datetime | None, int]:
    """(cleared_at, seen) for the provider; a bare-string mark (the #1358
    sidecar shape) reads as seen=0."""
    value = marks.get(provider)
    if isinstance(value, dict):
        try:
            seen = max(0, int(value.get("seen") or 0))
        except (TypeError, ValueError):
            seen = 0
        return _parse(value.get("ts")), seen
    return _parse(value), 0


def _parse(ts) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo is not None else ts.astimezone()


def _provider_rows(state: Path, provider: str) -> list:
    """(row, parsed_ts) for every hold/refused row of the provider, oldest
    first. Raises on an unreadable ledger; callers decide the fallback."""
    from agentflow_loop import ledgers
    rows, _bad = ledgers.read(state, LEDGER)
    out = []
    for row in rows:
        if not isinstance(row, dict) or row.get("provider") != provider:
            continue
        if row.get("verdict") not in VERDICTS:
            continue
        ts = _parse(row.get("ts"))
        out.append((row, _aware(ts) if ts is not None else None))
    return out


def open_rows(settings, provider: str) -> list:
    """The provider's ledger rows after its clear mark (the open streak),
    oldest first; [] when there is none or the ledger is unreadable."""
    state = _state(settings)
    if state is None:
        return []
    try:
        rows = _provider_rows(state, provider)
    except Exception:                                            # noqa: BLE001
        return []
    cleared, seen = _mark(_read_clear(state), provider)
    if cleared is None:
        return [row for row, _ts in rows]
    cleared = _aware(cleared)
    out = []
    for row, ts in rows:
        if ts is None or ts < cleared:
            continue
        if ts == cleared and seen > 0:
            seen -= 1                     # was already in the mark's second
            continue
        out.append(row)
    return out


def clear(settings, provider: str, *, now=None) -> None:
    """A launched session: the provider's streak ends now. Writes only when a
    streak is open, so a lane that keeps launching touches nothing."""
    _clear(settings, provider, now=now, holds_only=False)


def clear_holds(settings, provider: str, *, now=None) -> None:
    """An allow verdict from read-only `cloud status`: ends the streak only
    when every open row is a `hold`. A streak with a `refused` row stays open
    until a launch clears it."""
    _clear(settings, provider, now=now, holds_only=True)


def _clear(settings, provider: str, *, now, holds_only: bool) -> None:
    state = _state(settings)
    if state is None:
        return
    try:
        current = open_rows(settings, provider)
        if not current:
            return
        if holds_only and any(r.get("verdict") != "hold" for r in current):
            return
        stamp = _now(now).isoformat(timespec="seconds")
        at = _aware(_parse(stamp))
        seen = sum(1 for _row, ts in _provider_rows(state, provider) if ts == at)
        marks = _read_clear(state)
        marks[provider] = {"ts": stamp, "seen": seen}
        path = state / CLEAR_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(marks, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except Exception:                                            # noqa: BLE001
        return


def streak(settings, provider: str) -> tuple[int, str | None]:
    """(count, since_ts) of the provider's open streak; (0, None) when there
    is none or the ledger is unreadable."""
    rows = open_rows(settings, provider)
    if not rows:
        return 0, None
    return len(rows), rows[0].get("ts")


def suffix(settings, provider: str) -> str:
    """The status line's addition: " (N consecutive since TS)", or "" for a
    zero streak."""
    count, since = streak(settings, provider)
    if count == 0:
        return ""
    parsed = _parse(since)
    if parsed is not None:
        since = _aware(parsed).astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")
    return f" ({count} consecutive since {since})"
