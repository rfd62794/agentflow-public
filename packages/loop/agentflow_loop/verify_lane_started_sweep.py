"""The verify lane's request-claim died-sweep: close this install's own
claims whose `started` marker aged past limit + grace with no live process.

Split out of verify_lane_started.py to keep that module under the
architecture size ratchet (docs/architecture/violations-baseline.txt's
600-line guard) - a pure move, no behaviour change, the same move
verify_lane_overdue.py was. verify_lane_started re-imports every name so
verify_lane_started.sweep_requests/_sweep/_claim_swept keep working for
callers and monkeypatching tests; this module reads verify_lane_started's
own names through the module object so a patch there lands exactly where
it always did (the verify_lane_overdue.py convention).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path


def _claim_swept(slot: dict, holder: str, data: dict) -> bool:
    """True only when the slot's claim is this install's, has no result, and
    the marker is strictly LATER than the claim (see the module docstring)."""
    if "claim" not in slot or "result" in slot or "unclaimed" in slot:
        return False
    claim = slot["claim"]
    if not isinstance(claim, dict) or claim.get("install") != holder:
        return False
    try:
        claim_at = datetime.fromisoformat(str(claim.get("at")))
        if claim_at.tzinfo is None:
            claim_at = claim_at.replace(tzinfo=timezone.utc)
        return float(data["at"]) > claim_at.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def sweep_requests(seams, settings, workspace_root, holder: str, ledger,
                   records, now) -> int:
    """Close this install's claims whose `started` marker aged past limit +
    grace with no live process: a `died - no outcome recorded` result plus
    the verdict mail, once each. Never raises (a failure is logged and the
    marker stands for the next pass)."""
    from agentflow_loop import verify_lane_started as _started
    from agentflow_loop.verify_lane import _lane_log

    def log(line):
        _lane_log(seams, settings, line)
    try:
        return _sweep(seams, settings, workspace_root, holder, ledger,
                      records, now, log)
    except Exception as exc:                                     # noqa: BLE001
        _started._say(log, f"died-sweep failed: {type(exc).__name__}: {exc}")
        return 0


def _sweep(seams, settings, workspace_root, holder, ledger, records, now, log) -> int:
    from agentflow_loop import verify_lane_started as _started
    sd = getattr(settings, "state_dir", None)
    if sd is None:
        return 0
    from agentflow_loop.verify_ledger import _fold, _now
    from agentflow_loop.verify_lane_requests import _deliver, _seam
    pid_alive = _seam(seams, "pid_alive", None)
    try:
        now_ts = float(now.timestamp())
    except (AttributeError, TypeError, ValueError):
        now_ts = time.time()
    closed = 0
    for rid, slot in _fold(records or []).items():
        req = slot.get("request")
        if not isinstance(req, dict) or not all(
                isinstance(req.get(k), str) and req.get(k)
                for k in ("repo", "branch", "sha")):
            # A result-only or otherwise request-less slot (compacted ledger,
            # malformed record): nothing provable about it, and it must not
            # crash the pass in path_for (repo=None TypeError) before every
            # other slot's sweep.
            continue
        path = _started.path_for(sd, req.get("repo"), req.get("branch"),
                                 req.get("sha"))
        data = _started._read(path)
        if data is None or not _claim_swept(slot, holder, data):
            continue
        killed = data.get("tick_killed")
        kill_limited = False
        if killed:
            # Teardown-by-owner, not silence-in-suite: the marker comes down
            # and the claim stands - _serve_request re-serves it on this pass -
            # until the kill count reaches [verify] tick_kill_max, when the
            # head matures to `died` below instead of retrying forever.
            limit = _started.tick_kill_max(settings)
            if _started._kill_count(path, data) < limit:
                _started.remove_started(path)
                _started._say(log, f"tick-killed: {rid} re-served "
                                  "(owner teardown, claim stands)")
                continue
            kill_limited = True
        elif not _started._stale(data, now_ts, pid_alive):
            continue
        result = {"type": "result", "id": rid, "install": holder,
                  "repo": req.get("repo"), "branch": req.get("branch"),
                  "sha": req.get("sha"), "requested_sha": req.get("sha"),
                  "outcome": "died", "safe": False, "counts": {},
                  # died before the classifier ran - "none", never a guess
                  "smell": "none",
                  "reasons": ([f"died: tick-killed retry limit ({limit}) reached"]
                              if kill_limited else
                              ["died: no outcome recorded"]),
                  "duration_s": 0.0, "tail": "",
                  "tier": req.get("tier") or "full", "files_checked": 0,
                  "at": _now()}
        try:
            _deliver(seams, settings,
                     Path(workspace_root) / str(req.get("repo") or ""), req, result)
            ledger.append(result, f"verify: {rid} died - no outcome recorded")
        except Exception as exc:                                 # noqa: BLE001
            _started._say(log, f"died-sweep: {rid} not closed ({type(exc).__name__}); "
                          "marker stands, retry next pass")
            continue
        _started.remove_started(path, reset_kills=True)
        _started._say(log, f"died-sweep: {rid} closed - "
                          + ("tick-killed retry limit reached" if kill_limited
                             else "no outcome recorded"))
        closed += 1
    return closed
