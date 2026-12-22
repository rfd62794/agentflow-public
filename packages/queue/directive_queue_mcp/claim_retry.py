"""The dispatch claim's remote-race vocabulary, retry loop and lease release.

The 2026-10-04 Tower incident: a claim push that lost a plain fetch-to-push
race - the canonical remote's tip moved for any reason (another directive's
status commit) while the row itself still read Approved - stood down with the
same "claim lost to a peer" text as a real peer claim. The local lease then
sat for its whole ttl and the tick counted the stand-down as a run failure,
opening the circuit breaker for ~55 minutes over a race nobody won.

This module gives _dispatch the pieces to tell that case apart and ride
through it: RACE_REASON is the stand-down text, is_race() recognizes it,
claim_with_retry() is the bounded re-claim loop (fetch, fast-forward, re-offer
- never a force, never a merge commit), and release_lease() frees the
same-install advisory lease so the row is claimable again on the next tick.

It must not import service: service imports this module.
"""

from __future__ import annotations

import sys
import time

from directive_queue_mcp import relay

RACE_REASON = "claim push lost to a remote race"   # the stand-down reason after the retries
RACE_RETRIES = 2                                    # N: re-claims after the first attempt
RACE_BACKOFF_S = (1.0, 3.0)                         # sleep before retry 1 and retry 2


def is_race(err: str | None) -> bool:
    """True for the reason _claim_cas returns for a push lost to the remote moving, with no peer
    claim: it starts with RACE_REASON. 'claim lost to <owner>' and 'claim lost to a peer' are NOT
    races: those stay real peer stand-downs."""
    return bool(err) and err.startswith(RACE_REASON)


#: git writes one of these when a refused push is the remote tip having moved
#: ('! [rejected] <ref> (non-fast-forward | fetch first | stale info)', then
#: 'Updates were rejected ...'). Any other refusal - a pre-receive hook
#: decline, a protected branch, '! [remote rejected] ...' - refuses every
#: retry until something outside the queue changes.
_TIP_MOVE_MARKERS = ("rejected", "non-fast-forward", "fetch first")


def tip_move_refusal(stderr: str | None) -> bool:
    """True when a refused claim push is the remote tip having moved - the only
    refusal _dispatch may retry as a race. A refusal whose stderr carries none
    of the tip-move markers (a pre-receive hook decline, a protected branch)
    will refuse every retry the same way; retried as a 'race' it would loop
    every tick and - race stand-downs skip the breaker - never trip it, so it
    must stay a normal refusal. '[remote rejected]' is excluded by name: it
    contains 'rejected' but is exactly the hook-decline case."""
    text = (stderr or "").lower()
    if "remote rejected" in text:
        return False
    return any(marker in text for marker in _TIP_MOVE_MARKERS)


def claim_with_retry(claim, catch_up, *, sleep=time.sleep, retries=RACE_RETRIES,
                     backoff=RACE_BACKOFF_S, log=None):
    """claim() -> (state, err) is one _claim_cas attempt. Return its result unchanged when it won or
    when err is not a race (a true peer claim, a status-changed refusal, anything else: never
    retried). On a race: for each retry, sleep(backoff[i]), call catch_up() -> bool (False means
    the checkout cannot be brought level with the remote: stop retrying), then claim() again.
    After the last failed retry return (None, f"{RACE_REASON} after {retries} retries").
    log(line) is optional and gets one line per retry."""
    state, err = claim()
    attempt = 0
    while is_race(err) and attempt < retries:
        wait = backoff[min(attempt, len(backoff) - 1)]
        if log is not None:
            log(f"{err}; catching up to the remote and re-claiming "
                f"({attempt + 1}/{retries} in {wait}s)")
        sleep(wait)
        attempt += 1
        if not catch_up():
            break
        state, err = claim()
    if is_race(err):
        return None, f"{RACE_REASON} after {attempt} retries"
    return state, err


def release_lease(info_name: str, actor: str, *, release=None) -> None:
    """Free the same-install advisory lease so the row is retried next tick. release defaults to
    relay.claim(info_name, actor, release=True); it never raises, and a result that is not a 200
    is one stderr line, never an error."""
    if not actor:
        return
    call = release if release is not None else \
        (lambda: relay.claim(info_name, actor, release=True))
    try:
        out = call()
    except Exception as exc:                                   # noqa: BLE001 - never raise
        print(f"queue: lease release for {info_name} failed ({exc}); "
              "the lease expires on its own", file=sys.stderr)
        return
    status = out.get("status") if isinstance(out, dict) else None
    if status != 200:
        detail = out.get("error") if isinstance(out, dict) else None
        print(f"queue: lease release for {info_name} answered "
              f"{status or detail or out}; the lease expires on its own",
              file=sys.stderr)
