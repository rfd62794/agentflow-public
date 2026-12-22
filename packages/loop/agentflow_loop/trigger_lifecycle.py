"""The trigger lifecycle, named in one place.

inbox.py owns the file moves; this module names the states a trigger file can
sit in and the terminal transitions into done/, so a stale outcome is a named
transition - not an outcome-string convention negotiated between inbox.finish,
inbox.failed_keys and state.handled three files apart:

    pending   inbox/          the trigger waits for a claim
    claimed   processing/     a worker owns it (inbox.claim re-stamps mtime)
    done      done/ + result.outcome == "ok" and no stale marker
    stale     done/ + result.summary starts "stale: "  (terminal, key stays
              handled - deliberately outcome "ok" so failed_keys leaves it alone)
    dead      done/ + result.outcome != "ok"           (the key rejoins
              detection through failed_keys and the trigger may regenerate)
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop import inbox

PENDING = "pending"
CLAIMED = "claimed"
DONE = "done"
STALE = "stale"
DEAD = "dead"

#: The summary prefix marking the stale terminal state. inbox.finish's result
#: is {"by", "outcome", "summary"}; outcome stays "ok" on purpose - anything
#: else lands the key in inbox.failed_keys, which the next tick removes from
#: state.handled so the trigger regenerates forever (see inbox_janitor).
STALE_PREFIX = "stale: "


def state_of(path, *, inbox_dir, processing_dir, done_dir) -> str:
    """Where this trigger file sits in the lifecycle. Location decides pending
    vs claimed; inside done/ the recorded result decides done vs stale vs dead.
    A file outside the three folders reads pending - it is work not yet
    claimed as far as the lifecycle knows."""
    parent = Path(path).parent
    if parent == Path(processing_dir):
        return CLAIMED
    if parent == Path(done_dir):
        try:
            result = inbox.read(path).get("result") or {}
        except Exception:                                               # noqa: BLE001
            return DEAD          # a done/ file whose result is unreadable is no success
        if str(result.get("summary") or "").startswith(STALE_PREFIX):
            return STALE
        return DONE if result.get("outcome") == "ok" else DEAD
    return PENDING


def finish_stale(path, done_dir, reason: str, *, by: str = "janitor") -> Path:
    """pending/claimed -> stale: the named terminal for a trigger whose work
    is gone. Returns the moved path, as inbox.finish does."""
    return inbox.finish(path, done_dir,
                        {"by": by, "outcome": "ok",
                         "summary": f"{STALE_PREFIX}{reason}"})
