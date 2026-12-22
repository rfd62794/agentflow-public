"""The beat digest's time budget (Beat_Digest_Time_Budget).

`agentflow beat-digest` ran its sources one after another with no limit of
its own - under daytime load the serial `gh pr list` / `git ls-remote` sweep
took over four minutes and stalled the whole beat. Two knobs fix that:

- `total_s` caps the whole gather; `0` means no limit (the old behaviour,
  for scripts that want it);
- `per_source_s` caps each source inside the total.

Precedence is flag, then env (`AGENTFLOW_BEAT_DIGEST_BUDGET_S` /
`AGENTFLOW_BEAT_DIGEST_SOURCE_TIMEOUT_S`), then the defaults (180 s / 130 s).
A malformed env value falls back to the default and is never an error.

The 130 s per-source default is not a guess: it is the 120 s wall clock
`beat_digest.NET_BUDGET_S` gives the inner per-repo pool that the `pushes`/
`prs` sources run under, plus 10 s of headroom so the inner pool can hit its
own deadline and report "K of N repos finished" before the outer timer
abandons the source thread. The two were sized independently once (60 s
outer, 120 s inner) and the outer one abandoned the source before the inner
pool's own documented budget ever got to run out - a steady-state timeout at
this workspace's repo count, not a fluke. Keep `per_source_s > NET_BUDGET_S`;
test_beat_budget.py asserts it so the two cannot drift apart again.

`run_sources` starts every task at once on a DAEMON thread (never a
ThreadPoolExecutor, whose atexit hook joins its workers AND runs every
queued future) and gives each task `min(per_source_s, remaining total)`;
a task still running at its deadline is abandoned - the thread cannot be
killed but ends with the process, and its git/gh child ends within its own
subprocess timeout. `fan_out` is the per-repo version of the same pattern:
one bounded worker pool mapping a callable over the workspace's checkouts,
capped so a 33-repo digest does not start 33 processes at once.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

ENV_TOTAL_S = "AGENTFLOW_BEAT_DIGEST_BUDGET_S"
ENV_SOURCE_S = "AGENTFLOW_BEAT_DIGEST_SOURCE_TIMEOUT_S"


@dataclass(frozen=True)
class Budget:
    """total_s caps the gather (0 = no limit); per_source_s caps one source."""
    total_s: float = 180.0
    per_source_s: float = 130.0

    @classmethod
    def from_env(cls, env: Mapping) -> "Budget":
        """Env overrides for the defaults; a malformed value is the default."""

        def _num(name: str, default: float) -> float:
            try:
                return float(env.get(name))              # type: ignore[arg-type]
            except (TypeError, ValueError):
                return default

        return cls(total_s=_num(ENV_TOTAL_S, cls.total_s),
                   per_source_s=_num(ENV_SOURCE_S, cls.per_source_s))


@dataclass(frozen=True)
class Outcome:
    """One task's result: ok+value, or ok=False with `error`, or abandoned at
    its deadline (timed_out). `limit_s` is the deadline that applied - the
    digest's `timed out after Ns` line prints it."""
    ok: bool
    value: Any = None
    error: BaseException | None = None
    timed_out: bool = False
    elapsed_s: float = 0.0
    limit_s: float = 0.0


def run_sources(tasks: Mapping[str, Callable[[], Any]], budget: Budget,
                *, clock=time.monotonic, start=threading.Thread
                ) -> dict[str, Outcome]:
    """Run every task at once; an Outcome per name, in input order.

    Each task's deadline is `min(per_source_s, total_s)` measured from the
    start (a non-positive bound means "no limit" on that side); a task still
    running when it passes is reported timed_out and abandoned, never killed.
    """
    t0 = clock()
    bounds = [b for b in (budget.per_source_s, budget.total_s) if b > 0]
    limit = min(bounds) if bounds else 0.0              # 0 = wait forever
    done: queue.Queue = queue.Queue()
    for name, fn in tasks.items():
        def work(fn=fn, name=name) -> None:
            try:
                done.put((name, True, fn()))
            except BaseException as exc:                # noqa: BLE001
                done.put((name, False, exc))
        start(target=work, daemon=True, name=f"beat-src-{name}").start()

    out: dict[str, Outcome] = {}
    pending = set(tasks)
    while pending:
        try:
            name, ok, value = done.get(
                timeout=None if not limit else max(0.0, limit - (clock() - t0)))
        except queue.Empty:
            break                                       # the deadline passed
        pending.discard(name)
        out[name] = Outcome(ok=ok, value=value if ok else None,
                            error=None if ok else value,
                            elapsed_s=round(clock() - t0, 3), limit_s=limit)
    for name in pending:
        out[name] = Outcome(ok=False, timed_out=True,
                            elapsed_s=round(clock() - t0, 3), limit_s=limit)
    return {name: out[name] for name in tasks}


def fan_out(items, fn: Callable[[Any], Any], *, workers: int = 8) -> list:
    """`fn` over `items` on up to `workers` daemon threads; results in input
    order. The first exception (in completion order) is re-raised only after
    every item has settled - a caller on a deadline releases the wait by
    abandoning the call's thread (all threads here are daemons, so nothing
    holds the interpreter)."""
    items = list(items)
    total = len(items)
    if not total:
        return []
    todo: queue.Queue = queue.Queue()
    done: queue.Queue = queue.Queue()
    for i, item in enumerate(items):
        todo.put((i, item))

    def work() -> None:
        while True:
            try:
                i, item = todo.get_nowait()
            except queue.Empty:
                return
            try:
                done.put((i, True, fn(item)))
            except BaseException as exc:                # noqa: BLE001
                done.put((i, False, exc))

    for n in range(min(workers, total)):
        threading.Thread(target=work, daemon=True,
                         name=f"beat-fan-{n}").start()
    results: list = [None] * total
    first_error: BaseException | None = None
    for _ in range(total):
        i, ok, value = done.get()
        if ok:
            results[i] = value
        elif first_error is None:
            first_error = value
    if first_error is not None:
        raise first_error
    return results
