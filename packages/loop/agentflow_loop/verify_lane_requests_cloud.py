"""Mail, PR-comment and report helpers for the verify lane's request path.

Split out of verify_lane_requests.py (size ratchet); that module re-exports
every name here so callers and monkeypatches are unchanged.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from agentflow_loop import mailbox_relay

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


#: requester labels used by automatic scans (beat_known, verify_lane_pr_scan): not mailboxes
LABEL_REQUESTERS = frozenset({"agentflow-beat", "agentflow-lane-scan"})


def _mailer(env):
    """send(to, kind, text) through the mailbox (hub first, relay otherwise);
    the sender is verify-<install>, so a requester sees which install answered."""
    from directive_queue_mcp import config as dq_config
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block(env)
    sender = mailbox_client.run_name("verify", dq_config.install_name(env))
    s = mailbox_client.settings(env, block=block, actor=sender or "verify-lane")
    def send(to, kind, text):
        if to in LABEL_REQUESTERS:  # a literal label, no inbox: the verdict is in the result record / PR comment
            return None
        return mailbox_relay.send_any(s, block, to, text, kind=kind)

    return send


def _pr_commenter(repo_root: Path):
    """comment(n, text) via `gh pr comment` on the request repo's own origin."""
    def comment(n: int, text: str) -> None:
        from agentflow_loop import merge_ready
        slug = merge_ready.slug_of(repo_root)
        if not slug:
            raise RuntimeError(f"no GitHub origin on {repo_root}")
        r = subprocess.run(["gh", "pr", "comment", str(n), "--repo", slug,
                            "--body", text], cwd=str(repo_root), capture_output=True,
                           text=True, timeout=60, stdin=subprocess.DEVNULL,
                           creationflags=_NO_WINDOW)
        if r.returncode != 0:
            raise RuntimeError(f"gh pr comment failed: "
                               f"{(r.stderr or r.stdout).strip()[:200]}")
    return comment


def _verdict_text(req: dict, result: dict) -> str:
    """The verdict mail body: `{"evidence_ref": "<repo>__<sha>", ...}` plus the
    outcome for a human skimming mail."""
    from agentflow_loop import evidence
    return json.dumps({"evidence_ref": evidence.ref(req["repo"],
                                                    result.get("sha") or req["sha"]),
                       "outcome": result["outcome"], "safe": result["safe"],
                       "tier": result.get("tier"),
                       "declared_class": result.get("declared_class"),
                       "effective_tier": result.get("effective_tier"),
                       "request": req["id"]})


def save_request_report(state_dir, repo: str, branch: str, rep, repo_root,
                        *, tier: str, files_checked: int,
                        declared_class: str = "") -> str:
    """Persist a served request's run as the stored report merge reads -
    gated to the repo's canonical merge base (default_base.resolve_base):
    a request may name any --base, but merge cannot tell bases apart, so a
    green run that verified onto a non-default base must never mint evidence
    for the default merge. Fail-soft like verify_reports.save_run itself."""
    from agentflow_loop import default_base, verify_reports
    return verify_reports.save_run(
        state_dir, repo, branch, rep, tier=tier, files_checked=files_checked,
        sha_source="request",
        merge_base=default_base.resolve_base(repo_root),
        declared_class=declared_class, effective_tier=tier)


def _request_timeout_s(settings) -> float:
    """[verify] request_timeout: seconds or a duration ("2h"); default 2h."""
    raw = (getattr(settings, "verify", None) or {}).get("request_timeout")
    if raw is None:
        return 2 * 3600.0
    if isinstance(raw, str):
        from agentflow_loop import power
        delta = power.parse_duration(raw)
        return delta.total_seconds() if delta else 2 * 3600.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 2 * 3600.0


def _request_requeues(settings) -> int:
    """[verify] request_requeues: fresh windows before marking unclaimed."""
    try:
        n = int((getattr(settings, "verify", None) or {}).get(
            "request_requeues", 1))
    except (TypeError, ValueError):
        n = 1
    return max(0, n)


def _accepts_requests(settings) -> bool:
    return settings is not None and bool(
        (getattr(settings, "verify", None) or {}).get("accept_requests"))
