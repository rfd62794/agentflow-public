"""`finished` -> the branch probe -> the existing set_status path (spec 3.5).

The branch is the transport: a finished session is trusted only after its
directive/<slug> branch exists on the remote ahead of base, and only when its
verdict parses against the contract. A missing branch, a not-ahead branch or a
missing/schema-mismatched verdict is a failed run - never a pass. The cloud
verdict is a claim: ingest only moves the row; the existing verify lane and
review precheck then run unchanged on the fetched branch.
"""

from __future__ import annotations

from agentflow_loop.cloud_agents.adapter import CloudHandle, SessionStatus

IngestResult = str                     # "review" | "failed"


def contract_verdict(raw) -> dict | None:
    """The review-step verdict from a session's structured_output (a dict) or,
    the documented fallback, from text holding the fenced json block. None on
    a missing or schema-mismatched verdict."""
    data = raw
    if isinstance(raw, str):
        from agentflow_loop import headless
        data = headless.parse_result(raw)
    if not isinstance(data, dict):
        return None
    if not isinstance(data.get("summary"), str):
        return None
    if not isinstance(data.get("verdict"), str):
        return None
    return data


def ingest(handle: CloudHandle, status: SessionStatus, *, probe, set_status,
           result_parser, mode: str = "build") -> IngestResult:
    """`probe(repo, branch) -> (exists, ahead)` is injected - the real one runs
    `git ls-remote` and `git rev-list --count`; `set_status` is the queue's own
    transition (service.py line 1606) so the row moves exactly the local way.

    mode="review" is the Tower pilot's verdict-only path: a read-only session
    pushes nothing, so no branch probe runs - a schema-valid structured_output
    IS the completion signal (a session may never reach exit on its own,
    live-smoke fact, docs PR #1063). The verdict stays a claim; the existing
    verify lane re-runs on the reviewed branch."""
    if mode == "review":
        verdict = result_parser(status.structured_output)
        if verdict is not None:
            set_status(handle.repo, handle.slug, "Review", "In progress",
                       branch=handle.branch,
                       note=(f"cloud-devin review session finished "
                             f"(PR #{handle.pr}): {handle.url}"),
                       actor="cloud-devin")
            return "review"
        set_status(handle.repo, handle.slug, "Blocked", "In progress",
                   branch=handle.branch,
                   note=("cloud-devin review session failed (missing or "
                         f"schema-mismatched verdict): {handle.url}"),
                   actor="cloud-devin")
        return "failed"
    try:
        exists, ahead = (bool(x) for x in probe(handle.repo, handle.branch))
    except Exception:                                            # noqa: BLE001
        exists, ahead = False, False
    verdict = result_parser(status.structured_output)
    if exists and ahead and verdict is not None:
        set_status(handle.repo, handle.slug, "Review", "In progress",
                   branch=handle.branch,
                   note=f"cloud-devin session finished: {handle.url}",
                   actor="cloud-devin")
        return "review"
    if verdict is None:
        why = "missing or schema-mismatched verdict"
    elif not exists:
        why = "the directive branch is not on the remote"
    else:
        why = "the directive branch is not ahead of base"
    set_status(handle.repo, handle.slug, "Blocked", "In progress",
               branch=handle.branch,
               note=f"cloud-devin session failed ({why}): {handle.url}",
               actor="cloud-devin")
    return "failed"
