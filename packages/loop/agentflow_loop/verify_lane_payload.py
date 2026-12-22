"""Stored-row payloads and bounded request-lifecycle log lines for the verify lane."""
from __future__ import annotations

from datetime import datetime, timezone

from agentflow_loop import verify_reports, verify_smell


def _log_text(value, limit=60) -> str:
    """One bounded single-line metadata fragment (never payload/output text)."""
    return " ".join(str(value or "").split())[:limit]


def _request_claim_line(req: dict, *, priority: str = "") -> str:
    """The successful-claim line: id/ref plus the request's tier/priority."""
    meta = []
    tier = _log_text(req.get("tier"), 24)
    if tier:
        meta.append(f"tier {tier}")
    priority = _log_text(priority, 24)
    if priority:
        meta.append(f"priority {priority}")
    suffix = f" ({', '.join(meta)})" if meta else ""
    rid = _log_text(req.get("id")) or "unknown"
    repo = _log_text(req.get("repo")) or "unknown"
    branch = _log_text(req.get("branch")) or "unknown"
    sha = _log_text(req.get("sha"), 64)[:7] or "unknown"
    return f"request {rid} {repo}/{branch} @ {sha}: claimed{suffix}"


def _request_result_line(result: dict) -> str:
    """The produced-result line: id, outcome, safe and duration when present."""
    duration = result.get("duration_s")
    spent = f" duration={duration:.1f}s" \
        if isinstance(duration, (int, float)) else ""
    rid = _log_text(result.get("id")) or "unknown"
    outcome = _log_text(result.get("outcome"), 40) or "unknown"
    safe = str(bool(result.get("safe"))).lower()
    return f"request {rid}: result {outcome} safe={safe}{spent}"


def _payload(c, rep, *, tier: str = "full", files_checked=None,
             declared_class=None) -> dict:
    return {
        "repo": c.repo, "branch": c.branch, "file": c.file, "sha": c.sha,
        "sha_source": c.sha_source, "outcome": verify_reports.outcome_of(rep), "safe": rep.safe,
        # the merge target this run verified onto - additive; a future
        # merge-side check compares it to expected_base
        "base": getattr(rep, "base", ""),
        "line": rep.line, "reasons": list(rep.reasons), "conflicts": list(rep.conflicts),
        "counts": dict(rep.counts), "new_failures": list(rep.new_failures),
        "integrity": list(rep.integrity),
        "suite_cmd": str(getattr(rep, "suite_cmd", "") or ""),
        "tier": tier, "files_checked": files_checked,
        # the declared class the row carried and the tier it resolved to -
        # intent vs the run merge evidence shows
        "declared_class": declared_class or "",
        "effective_tier": tier,
        **({"skip_reason": rep.skip_reason} if getattr(rep, "skip_reason", "") else {}),
        "smell": verify_smell.of(rep),
        # additive, only on an --allow-stale-head run - never current-head evidence
        **({"head_mismatch": True} if getattr(rep, "head_mismatch", False) else {}),
        **({"verify_error": rep.verify_error} if getattr(rep, "verify_error", "") else {}),
        **({"queue_timeout": True} if getattr(rep, "queue_timeout", False) else {}),
        **({"resource_kill": True, "resource_kill_reason":
            getattr(rep, "resource_kill_reason", "") or ""}
           if getattr(rep, "resource_kill", False) else {}),
        # additive (P2): the early stop an inconclusive record names + projection
        **({"kill_reason": rep.kill_reason} if getattr(rep, "kill_reason", "") else {}),
        **({"projected_total_s": rep.projected_total_s}
           if getattr(rep, "projected_total_s", None) else {}),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
