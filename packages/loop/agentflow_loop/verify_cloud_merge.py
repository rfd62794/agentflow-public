"""Merge-time ledger-cloud lookup (`safe_merge` item 3a) and request-filing
auto-stamp (`[verify.cloud] auto`, Deliverable B).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import merge_ready, verify_cloud_lane
from agentflow_loop.verify_cloud_paths import check_paths, parse_skip_list, skipped_files
from agentflow_loop.verify_cloud_provenance import read_skip_list_at


def _live_sha(git, repo_root, remote: str, branch: str) -> str:
    """The sha `branch` heads at on `remote` right now; "" when it cannot say."""
    ref = f"refs/heads/{branch}"
    code, out = git(repo_root, "ls-remote", remote, ref)
    rows = [ln.split() for ln in out.splitlines()] if code == 0 else []
    return next((r[0] for r in rows if len(r) == 2 and r[1] == ref), "")


def merge_rep(settings, seams, repo_name: str, repo_root, *, head: str,
              base_sha: str, facts=None, view=None, branch: str = "",
              remote: str = "", base: str = ""):
    """Consult the shared ledger for an accepted `ledger-cloud` result at
    `head`/`base_sha`. When `facts` is provided, expects the `"ledger-cloud"`
    report produced by `merge_defer` (returns None for other tiers).
    Returns a report-like namespace (no merged_tree) or None."""
    from agentflow_loop import verify_cloud_evidence
    if not verify_cloud_evidence.accept_enabled(settings) or not head or not base_sha:
        return None
    if facts is not None and (facts.report or {}).get("tier") != "ledger-cloud":
        return None
    from agentflow_loop import verify_lane_requests
    from agentflow_loop.verify_ledger import _fold
    ledger = getattr(seams, "ledger", None) or verify_lane_requests.default_ledger(settings)
    if ledger is None:
        return None
    git = getattr(seams, "git", None)
    # `base_sha` is a tracking ref after a best-effort fetch: ask the remote.
    if git is None or not remote or not base \
            or _live_sha(git, repo_root, remote, base) != base_sha:
        return None
    list_at_tip = read_skip_list_at(git, repo_root, base_sha)
    author = str(((view or {}).get("author") or {}).get("login") or "")
    pr_body = str((view or {}).get("body") or "")
    files = getattr(facts, "files", None)
    diff = getattr(facts, "diff", None)
    builder = getattr(facts, "builder", None)
    for slot in reversed(list(_fold(ledger.read()).values())):
        req, claim, res = slot.get("request"), slot.get("claim"), slot.get("result")
        if not req or not res or res.get("repo") != repo_name or res.get("sha") != head:
            continue
        list_at_base = read_skip_list_at(git, repo_root, str(res.get("base_sha") or ""))
        ok, _ = verify_cloud_evidence.accept(
            settings, req, claim, res, head=head, files=files, diff=diff,
            builder=builder, branch_ref=branch, author=author,
            list_at_base=list_at_base, list_at_tip=list_at_tip,
            repo_root=repo_root, git=git, ledger=ledger, pr_body=pr_body,
            base_tip=base_sha)
        if ok:
            n_skip = verify_cloud_evidence.raw_skipped(res)
            line = verify_cloud_evidence.report_line(
                head, n_skip, str(res.get("skip_list_sha") or ""))
            return SimpleNamespace(head=head, base_sha=base_sha, safe=True,
                                   line=line, reasons=[], merged_tree="",
                                   evidence_tier="ledger-cloud")
        return None
    return None


def auto_stamp_eligible(settings, repo: str, branch: str, sha: str, *,
                        base: str = "main", tier: str = "full", files=None,
                        diff: str | None = None, repo_root=None, git=None) -> bool:
    """True when `[verify.cloud] auto = true` may stamp `cloud_ok: true` at filing time."""
    from agentflow_loop import verify_cloud_evidence
    if verify_cloud_lane._cloud(settings).get("auto") is not True:
        return False
    if str(tier or "full") != "full":
        return False
    try:
        verify_cloud_lane.check_cloud_ok(repo, settings)
    except ValueError:
        return False
    if repo in merge_ready.PROTECTED or repo in set(getattr(settings, "protected", None) or ()):
        return False
    skipped_set: set[str] = set()
    if files is None or diff is None:
        if repo_root is None:
            ws = getattr(settings, "workspace", None)
            cand = Path(ws) / repo if ws else None
            repo_root = cand if cand is not None and (cand / ".git").exists() else None
        if repo_root is not None:
            if git is None:
                from agentflow_loop import verify as verify_mod
                git = verify_mod._git
            from agentflow_loop.verify_reports import _remote
            remote = _remote(Path(repo_root), repo)
            c_ref, _ = git(repo_root, "rev-parse", "--verify", "-q", f"{remote}/{base}")
            base_ref = f"{remote}/{base}" if c_ref == 0 else base
            if files is None:
                c1, out1 = git(repo_root, "diff", "--name-only", "--no-renames", f"{base_ref}...{sha}")
                files = [ln.strip() for ln in out1.splitlines() if ln.strip()] if c1 == 0 else None
            if diff is None:
                c2, out2 = git(repo_root, "diff", f"{base_ref}...{sha}")
                diff = out2 if c2 == 0 else None
            lt = read_skip_list_at(git, repo_root, base_ref)
            if lt:
                skipped_set = skipped_files(parse_skip_list(lt))
    if files is None or diff is None:
        return False
    ok, _ = check_paths(
        files, diff, pure_globs=verify_cloud_evidence.pure_globs(settings),
        deny_globs=verify_cloud_evidence.deny_globs(settings),
        skipped_test_files=skipped_set, check_closure=False)
    return ok
