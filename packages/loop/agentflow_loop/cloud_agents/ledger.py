"""The runs.jsonl row for a cloud run (spec 3.4).

The row keeps runner.record_run's core fields (repo, file, agent, pid, log) -
`where` and the provider keys are additive extras old readers ignore. pid is
0: a cloud session has no local process, which is exactly why write_cloud_row
is refused unless the caller passes live=True - every pid consumer today
(record_alive, pulse's dead-dispatch, kill.py, dead_agents.py) reads pid 0 as
dead. The row must be written immediately after create returns and BEFORE the
first status poll (spec 1.4 step 5), so a harness crash cannot orphan a paid
session. Nothing in D1 passes live=True; the live wiring is a later directive.
"""

from __future__ import annotations

from agentflow_loop.cloud_agents.adapter import CloudHandle


def is_cloud_record(rec: dict) -> bool:
    """A runs.jsonl record belongs to a cloud lane: `where` starts "cloud-".
    Records predating the field carry none and read as local."""
    try:
        return str((rec or {}).get("where") or "local").startswith("cloud-")
    except Exception:                                            # noqa: BLE001
        return False


def is_cloud_run(rec: dict) -> bool:
    """A runs.jsonl record pid-liveness must not judge: a cloud lane row, or
    any row carrying a provider session id. Cloud rows are pid 0 by design."""
    try:
        return is_cloud_record(rec) or bool((rec or {}).get("provider_session_id"))
    except Exception:                                            # noqa: BLE001
        return False


def open_session(rows, repo: str, filename: str, *, provider: str = "devin"):
    """The newest open cloud session row for one directive file, or None.

    runs.jsonl is append-only: rows sharing a provider_session_id are one
    session, and any row in the group carrying final_status closes it. Only a
    row for the same repo/file can dedup a launch for that file."""
    where = f"cloud-{provider}"
    repo_l = str(repo or "").lower()
    file_l = str(filename or "").lower()
    groups: dict[str, list] = {}
    order: list[str] = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        row_where = str(row.get("where") or "")
        if row_where.startswith("cloud-") and row_where != where:
            continue
        if not row_where.startswith("cloud-") \
                and not row.get("provider_session_id"):
            continue
        if row.get("provider") and row.get("provider") != provider:
            continue
        if str(row.get("repo") or "").lower() != repo_l \
                or str(row.get("file") or "").lower() != file_l:
            continue
        session_id = str(row.get("provider_session_id") or "")
        if not session_id:
            continue
        if session_id not in groups:
            groups[session_id] = []
            order.append(session_id)
        groups[session_id].append(row)
    for session_id in reversed(order):
        session = groups[session_id]
        if not any(r.get("final_status") for r in session):
            return session[0]
    return None


def cloud_row_extra(handle: CloudHandle, *, provider: str, acus=None,
                    cost_usd=None, quota_pct_before=None, quota_pct_after=None,
                    final_status=None) -> dict:
    """The additive fields a cloud run's row carries. `cost_estimated` marks a
    cost read off the quota delta rather than a provider figure - Devin
    documents no per-session cost, so any cost_usd present IS an estimate."""
    return {
        "where": handle.where or f"cloud-{provider}",
        "provider": provider,
        "provider_session_id": handle.session_id,
        "provider_url": handle.url,
        # mode/branch/pr: a review row's transport is the PR's head branch,
        # not directive/<slug> - the row must record it so session_watch's
        # rebuild reads the same branch the gate checked.
        "mode": getattr(handle, "mode", "build") or "build",
        "branch": handle.branch,
        "pr": getattr(handle, "pr", None),
        "acus": acus,
        "cost_usd": cost_usd,
        "quota_pct_before": quota_pct_before,
        "quota_pct_after": quota_pct_after,
        "final_status": final_status,
        "cost_estimated": cost_usd is not None,
    }


def write_cloud_row(repo: str, filename: str, handle: CloudHandle, log_path,
                    *, provider: str = "devin", live: bool = False,
                    **fields) -> None:
    """record_run(repo, filename, "cloud-devin", 0, log_path, extra=...) - the
    existing writer, so the row keeps its core fields. Refused (RuntimeError)
    unless live=True: a cloud row in the live ledger before the pid-0
    consumers learn `where` reads as a dead local run."""
    if not live:
        raise RuntimeError(
            "cloud rows may not reach the live runs.jsonl yet - pid-0 "
            "consumers would read the row as a dead local run")
    from directive_queue_mcp import runner
    runner.record_run(repo, filename, "cloud-devin", 0, log_path,
                      extra=cloud_row_extra(handle, provider=provider, **fields))
