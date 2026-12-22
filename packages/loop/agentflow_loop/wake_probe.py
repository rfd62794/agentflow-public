"""The read-only quiet probe behind `wake check` (Adaptive_Overseer_Beat_Cadence).

`wake check` used to gate on a healthy watcher plus the PREVIOUS beat-digest's
stored verdict - wired off without `[wake] enabled`, and one beat stale when
wired on. The probe replaces that: `beat_digest.peek` re-reads every digest
source and diffs them against the stored baseline without consuming it, while
the two network gathers (`prs`, `pushes`) run in parallel under one wall-clock
budget - `[wake] probe_budget_s`, default 25s - instead of the sequential
per-repo `gh pr list` / `git ls-remote` that cost a quiet check minutes. A
healthy watcher's pending `wake.json` reasons join as an extra signal.

A source that raises, times out or returns nothing readable lands in
`unknown` and counts as CHANGED - there is no "assume quiet" path anywhere.
Nothing here writes: the digest baseline, the fingerprint store, the shared
mail cursor and `wake.json` are all exactly where the beat left them.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from agentflow_loop import beat_digest
from agentflow_loop.wake import read_health, read_wake
from agentflow_loop.wake_lock import _utc, watcher_healthy

DEFAULT_BUDGET_S = 25.0          # [wake] probe_budget_s: the network phase's wall clock

#: (peek source name, seams attribute) - the two gathers that hit the network;
#: everything else the peek runs is a cheap local signal.
_NET = (("prs", "prs"), ("pushes", "heads"))


@dataclass(frozen=True)
class ProbeResult:
    """What the probe saw. `changed` already folds in every failure mode -
    `unknown` sources, pending wake reasons, a missing baseline - so False
    here is "fully read and quiet", the only answer that may SKIP. The
    default `changed` is True: a result that carries no verdict reads as
    changed, never as quiet."""
    changed: bool = True
    sources: dict = field(default_factory=dict)   # per-source change lines
    unknown: tuple = ()                           # source names not read
    reasons: int = 0                              # pending wake.json reasons
    elapsed_s: float = 0.0


def _utc_now(seams, now) -> datetime:
    if now is not None:
        return _utc(now)
    clock = getattr(seams, "clock", None) or (lambda: datetime.now(timezone.utc))
    return _utc(clock())


def _fetch_net(seams, budget_s: float) -> dict:
    """`prs` and `heads` concurrently under one shared wall-clock budget.

    Returns source name -> value-or-exception. Each gather runs in its own
    DAEMON thread (never a ThreadPoolExecutor: concurrent.futures joins its
    workers in an atexit hook, so a stuck `gh pr list` / `git ls-remote`
    would keep the process alive long after the budget). A gather still
    running at the deadline is abandoned - its thread cannot hold the
    interpreter open - and the source reads as a TimeoutError (unknown).
    """
    out = {}
    deadline = time.monotonic() + max(0.0, float(budget_s))
    workers = {}
    for source, attr in _NET:
        gather = getattr(seams, attr, None)
        if gather is None:
            out[source] = RuntimeError(f"probe: seams has no {attr}()")
            continue
        box = {}
        done = threading.Event()

        def work(gather=gather, box=box, done=done):
            try:
                box["value"] = gather()
            except BaseException as exc:                         # noqa: BLE001
                box["value"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=work, name=f"wake-probe-{source}",
                                  daemon=True)
        try:
            thread.start()
        except Exception as exc:                                 # noqa: BLE001
            out[source] = exc
            continue
        workers[source] = (done, box)
    for source, (done, box) in workers.items():
        if done.wait(timeout=max(0.0, deadline - time.monotonic())):
            out[source] = box.get("value")
        else:
            out[source] = TimeoutError(
                f"probe: {source} gather exceeded the {budget_s}s budget")
    return out


class _PeekSeams:
    """Delegates every attribute to the caller's seams except `prs`/`heads`,
    which replay the prefetched network results: an exception re-raises (peek
    marks the source `unknown`), a None is "nothing readable" (same), a value
    diffes as normal. Watched refs are exactly the refs the digest diffs -
    this only changes WHEN they are fetched, never WHAT."""

    def __init__(self, inner, fetched: dict):
        self._inner = inner
        self._fetched = fetched

    def __getattr__(self, name):
        if name == "prs":
            return lambda: self._value("prs")
        if name == "heads":
            return lambda: self._value("pushes")
        return getattr(self._inner, name)

    def _value(self, source: str):
        got = self._fetched.get(source)
        if isinstance(got, BaseException):
            raise got
        if got is None:
            raise RuntimeError(f"probe: {source} returned nothing readable")
        return got


def probe(settings, seams=None, *, budget_s=DEFAULT_BUDGET_S,
          now=None) -> ProbeResult:
    """peek plus the local wake signal.

    The digest's own sources answer the quiet question - mail, Review/Blocked
    rows, run liveness (dead/stalled/live) and the hardware alert lines arrive
    with the peek; the network two went first, in parallel, under `budget_s`
    of real wall clock. A healthy watcher's pending `wake.json` reasons count
    as changed; a missing or stale watcher is simply no extra signal (probe
    mode needs none), while a CORRUPT health file is unreadable -> `unknown`.
    """
    started = time.monotonic()
    # the bundle's own net deadline is the same budget the probe enforces
    # from outside, so a slow per-repo call is abandoned once, not twice.
    seams = seams or beat_digest.default_seams(settings, budget_s=budget_s)
    now = _utc_now(seams, now)
    result = beat_digest.peek(settings, _PeekSeams(seams,
                                                   _fetch_net(seams, budget_s)))

    unknown = list(result["unknown"])
    sources = {name: list(lines) for name, lines in result["sources"].items()}
    reasons = 0
    state_dir = getattr(settings, "state_dir", None)
    health, herr = read_health(state_dir)
    if herr == "corrupt":
        unknown.append("wake")
    elif watcher_healthy(health, now):
        wake_, werr = read_wake(state_dir)
        if werr == "corrupt":
            unknown.append("wake")
        else:
            pending = [r for r in (wake_ or {}).get("reasons") or []
                       if isinstance(r, dict)]
            reasons = len(pending)
            sources["wake"] = [f"wake: {r.get('kind') or '?'} "
                               f"{r.get('who') or '?'} {r.get('id')}"
                               for r in pending]
    changed = bool(result["changed"] or reasons or "wake" in unknown)
    return ProbeResult(changed=changed, sources=sources,
                       unknown=tuple(unknown), reasons=reasons,
                       elapsed_s=round(time.monotonic() - started, 3))
