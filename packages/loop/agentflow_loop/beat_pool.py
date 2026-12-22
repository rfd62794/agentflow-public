"""The beat digest's per-repo pool: rows fanned out under one shared deadline.

Split out of beat_digest.default_seams. All-or-nothing: a row unfinished at the
deadline raises TimeoutError, a row whose fn raised re-raises that error.
"""

from __future__ import annotations

import threading
import time

from agentflow_loop import beat_budget


# A single flaky `gh pr list` / `git ls-remote` (a transient network or auth
# hiccup under the pool's concurrent workers) used to make the whole source
# `unknown`. A `retry=True` pool re-runs a row whose fn raised ONCE, after this
# pause - but only when the pause still ends before `end`, so a retry never
# stretches a source past its net budget (and so never past beat_budget's
# per_source_s, which sits above it).
RETRY_PAUSE_S = 2.0
_sleep = time.sleep                         # seam: tests zero the pause


class Skipped(Exception):
    """A pooled row that never started (stop flag or deadline already passed):
    not a repo result - the waiter's TimeoutError is the report, not this."""


def pooled(rows: list[dict], fn, phase: str, *, end: float, workers: int,
           budget_s: float, retry: bool = False) -> dict:
    """`{row["name"]: fn(row)}` in rows order, fanned out over up to `workers`
    daemon threads until the monotonic `end`. Once the stop flag is set
    (deadline or failure) workers pick up no new row, so no new spawn starts;
    the fan_out itself runs on a daemon collect thread so a hung row can
    neither delay the TimeoutError nor hold the process open."""
    if not rows:
        return {}
    total = len(rows)
    if time.monotonic() >= end:
        raise TimeoutError(f"{phase}: 0 of {total} repos finished "
                           f"(net budget already spent)")
    stop = threading.Event()
    woke = threading.Event()
    box: dict = {}
    done = {"n": 0}

    def guarded(row):
        if stop.is_set() or time.monotonic() >= end:
            raise Skipped()                # never started: not a result
        try:
            try:
                value = fn(row)
            except Exception:                                    # noqa: BLE001
                if not (retry and not stop.is_set()
                        and time.monotonic() + RETRY_PAUSE_S < end):
                    raise
                _sleep(RETRY_PAUSE_S)       # one bounded retry, then its verdict
                value = fn(row)
        except BaseException as exc:                         # noqa: BLE001
            box.setdefault("error", exc)
            stop.set()                      # no new spawns after a failure
            woke.set()                      # fail fast, like the serial pool
            raise
        done["n"] += 1
        return value

    def collect():
        try:
            box["map"] = beat_budget.fan_out(rows, guarded,
                                             workers=workers)
        except BaseException as exc:                         # noqa: BLE001
            box.setdefault("error", exc)
        finally:
            woke.set()

    threading.Thread(target=collect, daemon=True,
                     name=f"beat-digest-{phase}").start()
    if not woke.wait(timeout=max(0.0, end - time.monotonic())):
        stop.set()
        raise TimeoutError(
            f"{phase}: {done['n']} of {total} repos finished "
            f"before the net budget ({budget_s}s)")
    if "error" in box:
        err = box["error"]
        if isinstance(err, Skipped):
            # the deadline cut the pool mid-flight; report it like the
            # deadline it is, not like a repo's own failure
            raise TimeoutError(
                f"{phase}: {done['n']} of {total} repos finished "
                f"before the net budget ({budget_s}s)") from None
        raise err
    return {row["name"]: box["map"][i] for i, row in enumerate(rows)}

