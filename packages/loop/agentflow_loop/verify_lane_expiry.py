"""The verify-request TTL: a real age ceiling across claims and requeues.

`request_timeout` (2h) is a WAIT bound - it only expires an unclaimed
request, and `_serve_request`'s requeue used to stamp a fresh `requested_at`,
so a request could stay serviceable for days (the 2026-11-15/16 Tower C
night: a request filed 2026-11-04 was still worked twelve days later).
`request_ttl` (default 3 days) is the whole-life ceiling, measured from the
request's ORIGINAL filing time: `origin_at` when the record carries one,
else `requested_at`. A stale request is closed `expired` - never run, never
requeued - whether it sits open or under this install's own claim.

A requeue (expiry or the queue-wait front requeue) copies `origin_at`
forward unchanged, so requeueing can never reset the clock. The `expired`
outcome is not a code verdict: merge_defer/merge_ready read stored reports
and `safe` only, so a stale close is invisible to the merge gate - the same
posture as "no stored report for this head".
"""

from __future__ import annotations

REQUEST_TTL_S = 3 * 86400                     # [verify] request_ttl default: 3 days
STALE_REASON = "expired: stale request"
EXPIRED_OUTCOME = "expired"


def request_ttl_s(settings) -> float:
    """[verify] request_ttl: seconds or a duration ("72h", "3d"); default 3d.
    Same shape as verify_lane_requests._request_timeout_s."""
    raw = (getattr(settings, "verify", None) or {}).get("request_ttl")
    if raw is None:
        return float(REQUEST_TTL_S)
    if isinstance(raw, str):
        from agentflow_loop import power
        text = raw.strip().lower()
        if text.endswith("d"):
            try:                                # power's parser knows h/m
                text = f"{float(text[:-1]) * 24:g}h"
            except ValueError:
                pass
        delta = power.parse_duration(text)
        return delta.total_seconds() if delta else float(REQUEST_TTL_S)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(REQUEST_TTL_S)


def _origin(req: dict) -> str:
    """The request's authoritative filing time: `origin_at` when the record
    carries it (requeues stamp it), else its own `requested_at`."""
    return str(req.get("origin_at") or req.get("requested_at") or "")


def is_stale(req: dict, now, ttl_s: float) -> bool:
    """True when the request's original filing time is older than `ttl_s`.
    An unparseable timestamp reads as infinitely old through
    verify_ledger._age_s - a broken record expires, never runs."""
    from agentflow_loop.verify_ledger import _age_s
    return _age_s(_origin(req), now) > ttl_s


def expire_record(req: dict, holder: str) -> dict:
    """The stored `result` that closes a stale request: outcome `expired`,
    safe false, one reason - appended like every other close (a result,
    not an `unclaimed` marker, so it reads as answered, not timed-out-open)."""
    from agentflow_loop.verify_ledger import _now
    return {"type": "result", "id": req["id"], "install": holder,
            "repo": req.get("repo"), "branch": req.get("branch"),
            "sha": req.get("sha"), "requested_sha": req.get("sha"),
            "outcome": EXPIRED_OUTCOME, "safe": False, "counts": {},
            "smell": "none",
            "reasons": [STALE_REASON], "duration_s": 0.0, "tail": "",
            "tier": req.get("tier") or "full", "files_checked": 0,
            "at": _now()}


def front_requeue(req: dict) -> dict:
    """The re-filed request a queue-wait timeout earns ONCE: urgent (ahead of
    every normal request next pass), `requeues` + 1, `origin_at` preserved so
    the retry still dies on the original clock, and `queue_timeout_requeue`
    stamped so a second queue-timeout stores the final result instead."""
    from agentflow_loop.verify_ledger import _now
    from directive_queue_mcp import ids
    new = dict(req)
    new.pop("id", None)
    new.update({"type": "request", "id": f"vr-{ids.new_id().lower()}",
                "requested_at": _now(),
                "origin_at": _origin(req) or _now(),
                "priority": "urgent",
                "requeues": int(req.get("requeues") or 0) + 1,
                "requeue_of": req["id"],
                "queue_timeout_requeue": True})
    return new


def starved_requeue(req: dict) -> dict:
    """The re-filed request a `starved` timeout earns once: the same shape
    as front_requeue (urgent, origin_at preserved, `requeues` + 1 so the
    requeue spends the same request_requeues budget an expiry would - part
    (c)'s "never a free pass"), stamped `starved_requeue` so a second
    starved timeout stores the final result instead."""
    new = front_requeue(req)
    new.pop("queue_timeout_requeue", None)
    new["starved_requeue"] = True
    return new


def expire_stale(workspace_root, holder: str, settings, seams, ledger,
                 req: dict, now, ttl_s: float) -> None:
    """Close a TTL-stale request: an `expired` result record (not a code
    verdict - merge reads `safe`/stored reports only), the requester's
    verdict mail, one lane line. Fail-soft like the died-sweep; a stale
    request is never served regardless."""
    from pathlib import Path

    from agentflow_loop import verify_lane
    from agentflow_loop.verify_lane_requests import _deliver
    from agentflow_loop.verify_ledger import _age_s
    result = expire_record(req, holder)
    try:
        _deliver(seams, settings,
                 Path(workspace_root) / str(req.get("repo") or ""), req, result)
    except Exception:                                            # noqa: BLE001
        pass
    try:
        ledger.append(result, f"verify: {req['id']} expired stale")
    except Exception as exc:                                     # noqa: BLE001
        verify_lane._lane_log(seams, settings,
                              f"request {req['id']} expired-close failed: "
                              f"{type(exc).__name__} - retry next pass")
        return
    age = _age_s(str(req.get("origin_at") or req.get("requested_at") or ""), now)
    verify_lane._lane_log(
        seams, settings,
        f"request {req['id']} {req.get('repo')}/{req.get('branch')} expired: "
        f"stale request ({age / 86400:.1f}d old, ttl {ttl_s / 86400:g}d)")
