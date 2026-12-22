"""The stored verify report: where lane reports live on disk, and the one
report that needs no suite run - a deleted remote branch's merge verdict.

A remote branch that is gone leaves nothing to check out and merge: verify()
would stop at "origin/<branch> not found" before any suite ran (2026-10-02's
false not_safe on a deleted-after-merge branch). Whether its recorded head
already landed is a merge-evidence question, answered here through
service.merge_verdict - the pinned edge for agentflow_loop - never by
importing the queue package's verdict module and never by re-deriving a tip
from a deleted ref.

`merged` lands as `already_merged` and caches: a verdict on a fixed sha
cannot change. `unmerged` reports the lost-work shape and `unknown` (or an
unreadable row) reports cannot-verify - both uncached, so a landing that
arrives later or a transient unknown clearing is picked up next pass.
`safe` stays False throughout: no suite ran, so no suite-verified claim
exists for verify_cache/review_step to consume.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from agentflow_loop import verify_smell

if TYPE_CHECKING:
    from agentflow_loop.verify_lane import Candidate

DIR_NAME = "verify"


def _slug(branch: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", branch)


def _remote(repo_root: Path, repo: str) -> str:
    """The remote this checkout fetches PR branches from: the configured
    canonical remote when one resolves (the Tower's `upstream` - its `origin`
    is the fork and holds no directive branches), else `origin`."""
    try:
        from directive_queue_mcp import config as qconfig
        name = qconfig.canonical_remote_name(repo_root, repo)
    except Exception:                                            # noqa: BLE001
        name = None
    return name or "origin"


def report_path(state_dir: Path, repo: str, branch: str, sha: str) -> Path:
    return Path(state_dir) / DIR_NAME / repo / f"{_slug(branch)}@{sha}.json"


def stored_report(state_dir: Path, repo: str, branch: str, sha: str) -> dict | None:
    try:
        data = json.loads(report_path(state_dir, repo, branch, sha)
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_report(state_dir: Path, repo: str, branch: str, sha: str, payload: dict) -> None:
    path = report_path(state_dir, repo, branch, sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    # tmp + replace: a concurrent verify or a merge-side read never sees a
    # torn report (evidence.write's posture). replace() can refuse where the
    # old plain write_text succeeded (a transient Windows lock on the
    # destination) - fall back to the non-atomic write rather than kill a
    # finished suite run over evidence bookkeeping.
    text = json.dumps(payload, indent=1)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        tmp.replace(path)
    except OSError:
        path.write_text(text, encoding="utf-8")
        tmp.unlink(missing_ok=True)
    # opt-in trial ([verify] intoto_statements): the same verdict as a signed
    # in-toto test-result statement beside the report. Off by default; never
    # raises and never touches the report just written.
    from agentflow_loop import verify_intoto
    verify_intoto.maybe_write(state_dir, repo, branch, sha, payload)


def outcome_of(rep) -> str:
    """The stored-report outcome for a verify() Report - the names the lane
    writes: conflict / queue-timeout / verify-error / inconclusive / safe /
    not_safe. `inconclusive` (Verify_Adaptive_Time_Limits P2) is a suite kill
    - hard-ceiling timeout, stall, projection abort - where the suite never
    judged the branch: still safe=False, but never readable as a defect."""
    if getattr(rep, "conflicts", None) or any(
            r.startswith("merge conflicts") or r == "merge failed"
            for r in getattr(rep, "reasons", []) or []):
        return "conflict"
    if getattr(rep, "queue_timeout", False):
        return "queue-timeout"      # waited on the machine's one suite slot
    if getattr(rep, "resource_kill", False):
        return "resource-kill"      # the suite governor killed it: machine
                                    # pressure, no verdict on the diff
    if getattr(rep, "verify_error", ""):
        return "verify-error"       # the runner failed: no verdict on the diff
    if getattr(rep, "timed_out", False):
        return "inconclusive"       # killed early: the suite never judged
    return "safe" if getattr(rep, "safe", False) else "not_safe"


def run_payload(repo: str, branch: str, rep, *, tier: str = "full",
                files_checked=None, sha_source: str = "", file: str = "",
                declared_class: str = "", effective_tier: str = "") -> dict:
    """The stored-report payload for a finished verify() run - the same shape
    the lane's _payload writes, so a served request leaves the merge evidence
    a lane candidate does, keyed to the exact head the run resolved. (A direct
    `agentflow verify` is deliberately NOT persisted here - post-#1023 the
    sha-keyed Evidence record verify() already writes is what merge's
    gather_facts reads for the local-verify path; a tier-"full" stored report
    with no verifier would shadow that fallback and park the merge on "no
    stored review verdict".)"""
    return {
        "repo": repo, "branch": branch, "file": file, "sha": rep.head,
        "sha_source": sha_source, "outcome": outcome_of(rep),
        # the merge target this run verified onto - additive; the merge gate
        # predates the field and ignores it, persistence-side gating is the
        # defense (save_run's merge_base)
        "base": getattr(rep, "base", ""),
        "safe": bool(getattr(rep, "safe", False)), "line": rep.line,
        "reasons": list(rep.reasons), "conflicts": list(rep.conflicts),
        "counts": dict(rep.counts), "new_failures": list(rep.new_failures),
        "integrity": list(rep.integrity),
        "suite_cmd": str(getattr(rep, "suite_cmd", "") or ""), "tier": tier,
        "files_checked": files_checked,
        # the declared class the request/row carried and the tier it resolved
        # to - intent vs the run merge evidence shows
        "declared_class": declared_class,
        "effective_tier": effective_tier or tier,
        **({"skip_reason": rep.skip_reason}
           if getattr(rep, "skip_reason", "") else {}),
        # additive: the killed run's starved|hung|none smell - an annotation,
        # never a verdict field
        "smell": verify_smell.of(rep),
        # additive, only on an --allow-stale-head run - never current-head evidence
        **({"head_mismatch": True} if getattr(rep, "head_mismatch", False) else {}),
        **({"verify_error": rep.verify_error}
           if getattr(rep, "verify_error", "") else {}),
        **({"queue_timeout": True}
           if getattr(rep, "queue_timeout", False) else {}),
        **({"resource_kill": True,
            "resource_kill_reason":
                getattr(rep, "resource_kill_reason", "") or ""}
           if getattr(rep, "resource_kill", False) else {}),
        # additive (P2): which early stop an inconclusive record names and
        # the projection it carried - absent on a run that ended on its own
        **({"kill_reason": rep.kill_reason}
           if getattr(rep, "kill_reason", "") else {}),
        **({"projected_total_s": rep.projected_total_s}
           if getattr(rep, "projected_total_s", None) else {}),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def save_run(state_dir, repo: str, branch: str, rep, *, merge_base=None,
             **kw) -> str:
    """Store a GREEN verify() run as the report merge reads. `repo` is the
    repo's identity - the name merge's gather_facts looks under - never the
    calling checkout's folder name (a worktree like
    AgentFlow--<branch> would miskey the report where merge cannot find
    it); callers pass the queue/request repo field. "" when the run
    is not safe (a non-green report would park the sha for the lane's
    _reported check and could overwrite an earlier green one - merge only
    ever consumes safe reports anyway), there is no head to key on, the run
    was a stale-head override (head_mismatch - stamped evidence must never
    serve as current-head merge evidence, the same bar the lane's early
    return sets), the run verified onto a base other than merge_base (the
    repo's canonical merge target - merge cannot tell bases apart, so a
    green --base dev run must never satisfy a main merge), the repo name is
    not a plain workspace-folder name (the ledger admits hand-written
    records; '..' must never steer the write outside verify/<repo>/), no
    state_dir, or the write fails. A stored report is evidence, never a
    verdict, so it can never change the run's outcome."""
    try:
        if (state_dir is None or not getattr(rep, "head", "")
                or getattr(rep, "head_mismatch", False)
                or not getattr(rep, "safe", False)
                or (merge_base is not None
                    and getattr(rep, "base", "") != merge_base)
                or not re.fullmatch(r"[\w-]+", str(repo))):
            return ""
        sd = Path(state_dir)
        save_report(sd, repo, branch, rep.head, run_payload(repo, branch, rep, **kw))
        return str(report_path(sd, repo, branch, rep.head))
    except Exception:                                            # noqa: BLE001
        return ""


def _verdict_payload(c: Candidate) -> dict:
    """The lane-payload shape built from a merge verdict instead of a suite
    Report - the outcome a deleted remote branch earns without a test run."""
    from directive_queue_mcp import service
    verdict = service.merge_verdict(c.repo, c.file)
    kind = getattr(verdict, "kind", None)
    if kind == "merged":
        outcome, reasons = "already_merged", [verdict.reason]
    elif kind == "unmerged":
        outcome = "not_safe"
        reasons = [f"branch {c.branch} deleted; recorded head {c.sha[:12]} "
                   f"is not an ancestor of {c.base_branch} - possible lost work"]
    else:
        outcome = "not_safe"
        reasons = ["cannot verify merge state: " +
                   (getattr(verdict, "reason", "") or
                    "the row's merge verdict could not be read")]
    return {
        "repo": c.repo, "branch": c.branch, "file": c.file, "sha": c.sha,
        "sha_source": c.sha_source, "outcome": outcome, "safe": False,
        "line": reasons[0], "reasons": reasons,
        "conflicts": [], "counts": {}, "new_failures": [], "integrity": [],
        "tier": "merge-evidence", "files_checked": 0,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def deleted_branch(seams, repo_root: Path, state_dir: Path,
                   c: Candidate) -> dict | None:
    """None when <remote>/<branch> still resolves - the suite runs as usual.
    Gone: the verdict payload, cached only when it proves merged."""
    # verify() fetches before it looks; so does this precheck, or a branch
    # pushed since the last fetch reads as gone. A failed fetch changes
    # nothing - the local tracking ref answers as it always did.
    remote = _remote(repo_root, c.repo)
    seams.git(repo_root, "fetch", "-q", remote)
    code, _ = seams.git(repo_root, "rev-parse", "--verify", "-q",
                        f"{remote}/{c.branch}")
    if code == 0:
        return None
    payload = _verdict_payload(c)
    if payload["outcome"] == "already_merged":
        save_report(state_dir, c.repo, c.branch, c.sha, payload)
    return payload
