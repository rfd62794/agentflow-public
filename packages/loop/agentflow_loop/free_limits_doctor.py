"""Adaptive per-model limits: the `agentflow free limits` lines and the doctor row.

The limits lines read `<state_dir>/free/model_limits.json` (agentflow_free.model_limits
owns the file); the failing-streak warning reads usage rows. Numbers only: the store
never holds a key, prompt or answer, so the text built here cannot leak one. The
limits row is always `(True, ...)`; a dead-provider streak warns `(False, ...)`.
"""

from __future__ import annotations

from datetime import datetime

TRUNCATING_MIN_CALLS = 5
TRUNCATING_SHARE = 0.20
#: This many failed calls in a row, with no success after them, warns.
STREAK_WARN = 20


def _load(settings) -> dict:
    from agentflow_free import model_limits
    return model_limits.load_store(getattr(settings, "state_dir", None))


def _int(value, default=0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def is_truncating(entry: dict) -> bool:
    """truncations + null_content is at least 20% of calls over 5 or more calls."""
    calls = _int(entry.get("calls"))
    if calls < TRUNCATING_MIN_CALLS:
        return False
    bad = _int(entry.get("truncations")) + _int(entry.get("null_content"))
    return bad >= TRUNCATING_SHARE * calls


def _backoff(entry: dict, now: datetime) -> str:
    from agentflow_free import model_limits
    until = model_limits.parse_dt(entry.get("backoff_until"))
    if until is None or until <= now:
        return "-"
    return str(entry.get("backoff_until"))


def _num(value) -> str:
    number = float(value or 0)
    return str(int(number)) if number == int(number) else f"{number:g}"


def lines(settings, now: datetime | None = None) -> list[str]:
    """One line per learned entry plus `updated <iso>`; [] when nothing is learned."""
    store = _load(settings)
    if not store:
        return []
    moment = now or datetime.now().astimezone()
    out = []
    for key in sorted(store):
        e = store[key]
        out.append(
            f"{key}  out-cap {_int(e.get('max_tokens'))} tok  "
            f"timeout {_num(e.get('timeout_s'))}s  calls {_int(e.get('calls'))}  "
            f"trunc {_int(e.get('truncations'))}  null {_int(e.get('null_content'))}  "
            f"err {_int(e.get('errors'))}  "
            f"p95 {_num(e.get('p95_tokens'))} tok / {_num(e.get('p95_s'))} s  "
            f"backoff {_backoff(e, moment)}")
    stamps = sorted(str(e["last_update"]) for e in store.values() if e.get("last_update"))
    if stamps:
        out.append(f"updated {stamps[-1]}")
    return out


def limits_main(settings, args=None) -> int:
    """`agentflow free limits`: 0 with the table, 1 when nothing is learned yet."""
    rows = lines(settings)
    if not rows:
        print("no model limits learned yet")
        return 1
    for row in rows:
        print(row)
    return 0


def streak_checks(settings) -> list[tuple[bool, str]]:
    """One warning per configured provider whose last STREAK_WARN or more calls
    all failed, with the newest row's error class and HTTP status."""
    from agentflow_free import usage
    state_dir = getattr(settings, "state_dir", None)
    providers = (getattr(settings, "free", None) or {}).get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    rows = usage.rows(state_dir) if state_dir and providers else []
    out = []
    for provider in providers:
        failed = []
        for row in reversed(rows):
            if row.get("provider") != provider or row.get("kind") == usage.CREDITS_KIND:
                continue
            if row.get("ok"):
                break
            # Only an explicit ok:false counts as a failure - a legacy or
            # malformed row (no ok, a null) neither breaks nor pads the streak.
            if row.get("ok") is False:
                failed.append(row)
        if len(failed) < STREAK_WARN:
            continue
        why = str(failed[0].get("error_class") or "not recorded")
        if failed[0].get("http_status"):
            why += f" (HTTP {failed[0]['http_status']})"
        out.append((False, f"free lane: {provider} 0 successes in its last {len(failed)} "
                           f"calls (since {failed[-1].get('ts')}); latest error: {why}"))
    return out


def doctor_checks(settings) -> list[tuple[bool, str]]:
    """The limits line (always True), then any lane warnings."""
    return _limits_line(settings) + streak_checks(settings)


def _limits_line(settings) -> list[tuple[bool, str]]:
    """`free model limits: N models, M truncating` - always (True, ...)."""
    store = _load(settings)
    if not store:
        return [(True, "free model limits: none learned yet")]
    truncating = sum(1 for e in store.values() if is_truncating(e))
    return [(True, f"free model limits: {len(store)} models, {truncating} truncating")]
