"""The deterministic core closes a queue row after a gate-verified merge.

Core_Merge_Closes_Row WP1+WP2. `agentflow merge --apply` already proves a merge
(verify, pinned `gh pr merge --match-head-commit`, post-merge base re-verify)
and then asked `service.mark_done` to close the row as the merger - which
refused whenever the merger was a Claude session acting as itself, so merged
work piled up in Review. `close` is the same close under the reserved actor
`queue_block.CORE_ACTOR`: no model in the loop, no human-shaped name, and only
with gate evidence for the exact merged head.

The evidence is merge_log.jsonl, written by `agentflow merge` itself: a
`verified` record for repo, PR and head, followed by the `merged` record, with
no later `stopped` record for this repo and base (a red base needs a person).
A bare-branch merge has no PR; it needs the `merged` record and the pushed
head as the merge sha. Ancestry alone never closes anything.

`service.mark_done` still decides after this: excluded repos, the open-children
refusal and the merged-evidence chain all run for the core actor exactly as for
anyone else - the actor gets the gate's verdict, never a bypass. Protected
repos are refused here before any git or gh call.

Every close appends one registered `core-close.jsonl` line with the row's prior
status and `revert_hint`, the `git revert` of the one queue commit that wrote
it. Reversal: that revert; to stop new closes set `[core] merge_closes_row =
false` (safe_merge then calls mark_done as the merger, as before).
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from agentflow_loop import ledgers, merge_ready
from directive_queue_mcp import config as dq_config, queue_block as qb

LEDGER_NAME = "core-close.jsonl"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def enabled(settings) -> bool:
    """`[core] merge_closes_row` (default true: it only changes who signs a
    close the gate already allows)."""
    core = getattr(settings, "core", None) or {}
    return bool(core.get("merge_closes_row", True)) if isinstance(core, dict) else True


def protected(repo_name: str) -> bool:
    """A protected repo is never closed here: merge_ready's tuple and the live
    queue config, both read, before any git or gh call."""
    return repo_name in set(merge_ready.PROTECTED) | set(dq_config.PROTECTED_REPOS)


def merge_commit(gh, slug: str, n: int) -> str:
    """The PR's merge commit sha through the merge's own gh seam; "" on any failure."""
    raw = gh("pr", "view", str(n), "--repo", slug, "--json", "mergeCommit")
    try:
        oid = ((json.loads(raw) or {}).get("mergeCommit") or {}).get("oid") if raw else ""
    except (ValueError, AttributeError):
        return ""
    return str(oid or "")


def _records(settings) -> list[dict]:
    from agentflow_loop import safe_merge
    try:
        lines = safe_merge.log_path(settings).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def gate_evidence(settings, *, repo, pr, branch, head, base, merge_sha):
    """(None, merged record) when merge_log.jsonl proves `agentflow merge`
    verified and merged exactly this head, else (refusal text, None)."""
    recs = _records(settings)
    same = lambda r: r.get("repo") == repo and int(r.get("pr") or 0) == int(pr or 0)   # noqa: E731
    merged_at = next((i for i in range(len(recs) - 1, -1, -1)
                      if recs[i].get("result") == "merged" and same(recs[i])
                      and recs[i].get("head") == head
                      and (pr or recs[i].get("branch") == branch)), None)
    if merged_at is None:
        return "no merged record in merge_log.jsonl for this repo, PR and head", None
    if not any(r.get("result") == "verified" and same(r) and r.get("head") == head
               for r in recs[:merged_at]):
        return "no verified record before the merged record for this head", None
    if not pr and merge_sha != head:
        return "a bare-branch merge closes only at the pushed head", None
    if any(r.get("result") == "stopped" and r.get("repo") == repo
           and r.get("base") == base for r in recs[merged_at + 1:]):
        return f"a later stopped record for {repo}/{base}: the base went red, a person has to look", None
    return None, recs[merged_at]


def _row(repo_root: Path, filename: str):
    """(path, prior status) of the queue row `filename` names in this repo."""
    from directive_queue_mcp import scanner, store
    for path in scanner.discover_directive_files(repo_root):
        if scanner.queue_name(path) == filename:
            try:
                return path, store.read_state(path).status or ""
            except Exception:                                            # noqa: BLE001
                return path, ""
    return None, ""


def _queue_commit(repo_root: Path, path: Path | None) -> str:
    """The sha of the queue commit that wrote this close ("" when queue commits
    are off or git cannot say) - only a commit stamped with the core actor."""
    from directive_queue_mcp import store
    if path is None:
        return ""
    got = store.git(repo_root, "log", "-1", "--format=%H%x09%s", "--", str(path))
    sha, _, subject = (got.stdout.strip().partition("\t") if got.returncode == 0 else ("", "", ""))
    return sha if subject.endswith(f"({qb.CORE_ACTOR})") else ""


def close(repo_root, filename, *, pr, branch, head, base, merge_sha, path, settings,
          evidence="", service=None, now=None) -> dict:
    """Close the Review row `filename` Done as the core actor, or return
    {"error": ...} and write nothing. `path` is "merge" (called from
    `agentflow merge --apply`); `evidence` labels the evidence tier in the ledger (default "A": merge_log).
    A refusal is returned, never retried here, never worked around."""
    repo_root = Path(repo_root)
    repo = repo_root.name
    if protected(repo):                                  # before any git or gh call
        return {"error": f"core close refused: {repo} is protected"}
    if not enabled(settings):
        return {"error": "core close refused: [core] merge_closes_row is false"}
    if not (_SHA_RE.match(str(head or "")) and _SHA_RE.match(str(merge_sha or ""))):
        return {"error": "core close refused: head and merge sha must be full 40-hex shas"}
    err, merged = gate_evidence(settings, repo=repo, pr=pr, branch=branch, head=head,
                                base=base, merge_sha=merge_sha)
    if err:
        return {"error": f"core close refused: {err}"}
    from agentflow_loop import safe_merge
    ref = f"{safe_merge.log_path(settings).as_posix()}@{merged.get('timestamp', '')}"
    note = (f"merge-gate: pr={'#' + str(pr) if pr else 'none'} head={head} "
            f"merge={merge_sha} evidence={ref}; path={path}; closed by {qb.CORE_ACTOR}")
    if service is None:
        from directive_queue_mcp import service
    row_path, prior = _row(repo_root, filename)
    res = service.mark_done(repo, filename, actor=qb.CORE_ACTOR, note=note)
    if not isinstance(res, dict) or res.get("error"):
        return res if isinstance(res, dict) else {"error": f"core close refused: {res!r}"}
    commit = _queue_commit(repo_root, row_path)
    stamp = (now or datetime.now().astimezone())
    record = {"at": stamp.isoformat(timespec="seconds") if hasattr(stamp, "isoformat") else str(stamp),
              "actor": qb.CORE_ACTOR, "repo": repo, "row": filename, "prior_status": prior,
              "outcome": "Done", "pr": pr, "head": head, "merge_sha": merge_sha,
              "evidence": ref, "tier": evidence or "A", "path": path, "queue_commit": commit,
              "revert_hint": f"git -C {repo_root} revert {commit}" if commit else ""}
    try:
        wrote = ledgers.append(settings.state_dir, LEDGER_NAME[:-len(".jsonl")], record, now=now)
        failure = None if wrote is not None else "ledger append returned nothing"
    except Exception as exc:                                             # noqa: BLE001
        failure = str(exc)
    out = {**res, "merge_sha": merge_sha, "queue_commit": commit}
    if failure:
        out["note"] = f"audit ledger write failed: {failure}"
    return out
