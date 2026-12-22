"""The lane's request-ledger read, loud on failure.

`_serve_request` used to swallow every `ledger.read()` error and return None:
on 2026-12-09 a relay fetch that lost a race left an urgent request (#1379)
unserved while the lane ran a two-hour scan suite, and nothing in the lane log
said why. A failed read is now one log line per attempt and one retry; only a
second failure gives up for the pass."""

from __future__ import annotations

import time

RETRIES = 2                      # total attempts per pass
RETRY_WAIT_S = 2.0


def read_records(settings, ledger, seams):
    """The ledger's records (ingested into the verify cache), or None when
    every attempt failed. Logs each failure; never raises."""
    from agentflow_loop import verify_cache, verify_lane
    nap = getattr(seams, "sleep", None) or time.sleep
    log = lambda line: verify_lane._lane_log(seams, settings, line)   # noqa: E731
    for attempt in range(1, RETRIES + 1):
        try:
            return verify_cache.ingest_ledger(settings, ledger.read())
        except Exception as exc:                                  # noqa: BLE001
            last = attempt == RETRIES
            log(f"ledger read failed (attempt {attempt}/{RETRIES}): "
                f"{type(exc).__name__}: {str(exc)[:200]}"
                + (" - requests unserved this pass" if last else " - retrying"))
            if not last:
                try:
                    nap(RETRY_WAIT_S)
                except Exception:                                 # noqa: BLE001
                    pass
    return None
