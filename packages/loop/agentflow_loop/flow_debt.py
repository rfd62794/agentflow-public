"""Skip debt, row-deferral streaks and the doctor row for Flow_Tail_Guarantee.

Pure, like flow_slices: state dicts in, no clock, file or settings access, and
malformed state reads as empty. Split from flow_slices to keep each module small.
"""

from __future__ import annotations

from agentflow_loop.flow_slices import (KEEP, MARKS, MAX_DEFER_PASSES, PROLOGUE_STEPS, _f,
                                        _read, _sub, p90, plan)


# --- row deferral streaks (starvation guard) ----------------------------------


def defer_count(state, key: str) -> int:
    return int(_f(_read(state, "row_defer").get(key)))


def note_deferred(state, key: str) -> int:
    streaks = _sub(state, "row_defer")
    streaks[key] = defer_count(state, key) + 1
    return streaks[key]


def clear_deferred(state, key: str) -> None:
    if key in _read(state, "row_defer"):
        _sub(state, "row_defer").pop(key, None)


def heavy_last(state) -> bool:
    """True when the previous pass ran a heavy row (the next one yields to light rows)."""
    return bool(_read(state, "heavy").get("last"))


def note_heavy_pass(state, ran: bool) -> None:
    _sub(state, "heavy")["last"] = bool(ran)


def note_oob(state, key: str, reason: str | None) -> bool:
    """Record (reason) or clear (None) a row's out-of-band flag; True when it changed,
    so the reason is logged once, not every pass."""
    flags = _sub(state, "out_of_band")
    if reason is None:
        return flags.pop(key, None) is not None
    changed = flags.get(key) != reason
    flags[key] = reason
    return changed


def starved_rows(state, keys, max_passes=MAX_DEFER_PASSES) -> list[str]:
    """Rows deferred max_passes consecutive passes: admitted next, first in the ring."""
    return [k for k in keys if defer_count(state, k) >= max_passes]


# --- the prologue's skip debt ---------------------------------------------------


def tail_debt(state) -> dict:
    """{step: consecutive skips}, only steps with debt."""
    return {k: int(_f(v)) for k, v in _read(state, "tail_debt").items() if _f(v) > 0}


def note_prologue(state, step: str, result: str) -> None:
    """result: ran | starved | skipped. A completed run clears the debt; a
    skip or a starved run adds one. The last 20 results are kept for doctor."""
    debt = _sub(state, "tail_debt")
    if result == "ran":
        debt.pop(step, None)
    else:
        debt[step] = int(_f(debt.get(step))) + 1
    hist = _sub(state, "tail_log")
    rows = hist.get(step)
    rows = list(rows) if isinstance(rows, list) else []
    rows.append(result)
    hist[step] = rows[-KEEP:]


def run_order(state) -> list[str]:
    """Prologue steps in run order: a step carrying debt goes first."""
    debt = tail_debt(state)
    return sorted(PROLOGUE_STEPS, key=lambda s: (-debt.get(s, 0), PROLOGUE_STEPS.index(s)))


def account_pass(state, marks, *, timed_out: bool) -> None:
    """levels.run's single accounting point, from the step journal's marks.
    A step whose mark is absent was not reached: one skip. A step reached in a
    hard-stopped pass cleared its debt (the pass's own snapshot was discarded);
    a returning pass recorded its own ran/starved result."""
    seen = set(marks or ())
    for step in PROLOGUE_STEPS:
        if MARKS[step] not in seen:
            note_prologue(state, step, "skipped")
        elif timed_out:
            note_prologue(state, step, "ran")


def doctor_row(state, hard_stop_s) -> tuple[bool, str] | None:
    """`flow slices: tail need ...`; None until a pass recorded anything."""
    budget = _read(state, "units")
    log = _read(state, "tail_log")
    if not budget and not log:
        return None
    pl = plan(state, hard_stop_s=hard_stop_s or 0.0, elapsed_s=0.0, prologue_pending=())
    row_p90 = p90(state, "row:approved")
    if row_p90 is None:
        row_p90 = p90(state, "row:other")
    debt = tail_debt(state)
    skipped = sum(1 for rows in log.values() if isinstance(rows, list)
                  for r in rows[-KEEP:] if r == "skipped")
    ok = True
    for rows in log.values():
        rows = [r for r in rows if isinstance(r, str)] if isinstance(rows, list) else []
        if any(a == b == "skipped" for a, b in zip(rows, rows[1:])):
            ok = False
        if sum(1 for r in rows[-5:] if r == "starved") >= 3:
            ok = False
    debt_text = ", ".join(f"{k} x{v}" for k, v in sorted(debt.items())) or "none"
    row_text = "n/a" if row_p90 is None else f"{row_p90:.0f}s"
    return ok, (f"flow slices: tail need {pl.tail_need_s:.0f}s of {_f(hard_stop_s):.0f}s, "
                f"queue share {pl.queue_share_s:.0f}s, row p90 {row_text}, "
                f"tail debt {debt_text}, prologue skipped {skipped} (last {KEEP})")
