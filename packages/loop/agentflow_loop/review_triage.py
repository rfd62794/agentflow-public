"""`agentflow review-triage`: label each Review row from facts alone - a PR,
a green stored verify report on its head, the diff inside the declared scope,
no hold path, no needs-robert: comment - so the overseer reads a table, not
a model. A report only: opens nothing, posts nothing; exit 0."""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass
from pathlib import Path

from directive_queue_mcp import queue_block as dq_queue_block

from agentflow_loop import (
    merge_builder,
    merge_defer,
    merge_identity,
    merge_ready,
    precheck,
    prs_ensure,
)

_LABEL_ORDER = ("merge-ready", "needs-verify", "needs-pr", "needs-human")


@dataclass(frozen=True)
class TriageFacts:
    """One Review row's evidence; every field optional so a failed lookup is a
    value. `merge_facts` is the MergeFacts gather_facts built for the row, so
    label()'s final gate is defer_reason itself."""
    row: str = ""
    repo: str | None = None
    branch: str | None = None
    pr: dict | None = None
    head: str | None = None
    report: dict | None = None
    scope: list | None = None
    files: list | None = None
    comments: list | None = None
    lookup_errors: list | None = None
    merge_facts: merge_defer.MergeFacts | None = None


def label(facts: TriageFacts) -> tuple[str, str]:
    """(label, reason); first match wins - a doubt never reaches merge-ready."""
    if facts.pr is None and not facts.lookup_errors:
        return "needs-pr", f"no open PR for {facts.branch or '?'}"
    errors = [str(e) for e in facts.lookup_errors or []]
    for name in ("files", "comments", "head"):
        if getattr(facts, name) is None and name not in errors:
            errors.append(name)
    if errors:
        return "needs-human", "lookup failed: " + ", ".join(errors)
    mf = facts.merge_facts
    if merge_defer.hold_comment(
            facts.comments,
            authors=mf.comment_authors if mf else None,
            trusted_logins=(mf.trusted_logins if mf else None) or (),
            head=mf.head if mf else None,
            builder=mf.hold_builder if mf else None,
            files=mf.files if mf else None):
        return "needs-human", "needs-robert comment"
    if facts.repo in merge_ready.PROTECTED:
        return "needs-human", f"{facts.repo} is protected (production service)"
    hold = merge_ready.hold_reason(facts.files, branch=facts.branch or "")
    if hold is not None:
        return "needs-human", hold
    if facts.scope is None:
        return "needs-human", "no <!-- scope: --> marker"
    outside = sorted(f for f in facts.files
                     if not any(fnmatch.fnmatch(f, g) for g in facts.scope))
    if outside:
        return "needs-human", "out of scope: " + ", ".join(outside[:3])
    head, sha = str(facts.head or ""), str((facts.report or {}).get("sha") or "")
    if not facts.report or not sha or not head.startswith(sha):
        return "needs-verify", f"no stored verify report on head {head[:7]}"
    if not facts.report.get("safe"):
        return "needs-verify", f"stored report on {head[:7]} is not green"
    reason = merge_defer.defer_reason(facts.merge_facts or merge_defer.MergeFacts())
    if reason:
        return "needs-human", reason
    return "merge-ready", "all facts pass"


def _view(seams, slug, number) -> dict | None:
    """The `gh pr view` payload gather_facts reads; None on any failure."""
    out = seams.gh("pr", "view", str(number), "--repo", slug, "--json",
                   "files,comments,headRefOid,isDraft,baseRefName,mergeable,author")
    try:
        data = json.loads(out) if out else None
    except ValueError:
        data = None
    return data if isinstance(data, dict) else None


def rows(repo_root, slug, settings, seams) -> list[TriageFacts]:
    """One TriageFacts per Review row: the prs_ensure walk, the PR from
    merge_ready.list_prs, then merge_defer.gather_facts. Reads; never writes."""
    repo = Path(repo_root).name
    actor = merge_identity.resolve_actor()
    prs = merge_ready.list_prs(seams, slug)
    repo_base, out = None, []
    directives = Path(repo_root) / "docs" / "directives"
    for path in sorted(directives.rglob("*.md")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        state = dq_queue_block.parse(text)
        if state is None or state.status != "Review":
            continue
        branch, scope = state.branch or "", precheck.scope_paths(text)
        errors, pr = [], None
        if prs is None:
            errors.append("prs")
        elif branch:
            pr = next((p for p in prs if p.get("headRefName") == branch), None)
        if pr is None:
            out.append(TriageFacts(
                row=path.relative_to(directives).with_suffix("").as_posix(),
                repo=repo, branch=branch,
                scope=scope, lookup_errors=errors))
            continue
        view = _view(seams, slug, pr.get("number"))
        if view is None:
            errors.append("view")
            view = {}
        head = view.get("headRefOid") or pr.get("headRefOid") or None
        if not state.base_branch and repo_base is None:
            repo_base = prs_ensure._repo_base(repo_root, seams)
        mf = merge_defer.gather_facts(
            view, repo=repo, actor=actor,
            expected_base=state.base_branch or repo_base,
            n=pr.get("number") or 0, branch=branch, head=head or "",
            settings=settings, seams=seams,
            builder=merge_builder.builder_of(view, _row_log(path), settings),
            hold_builder=merge_builder.row_builder(_row_log(path)))
        out.append(TriageFacts(
            row=path.relative_to(directives).with_suffix("").as_posix(),
            repo=repo, branch=branch, pr=pr, head=head,
            report=mf.report, scope=scope, files=mf.files,
            comments=mf.comment_bodies,
            lookup_errors=errors + list(mf.lookup_errors or []),
            merge_facts=mf))
    return out


def render(labeled) -> str:
    """`LABEL  repo  row  reason` per row (merge-ready first), then the counts."""
    counts = {n: sum(1 for _t, lab, _r in labeled if lab == n) for n in _LABEL_ORDER}
    lines = [f"{lab}  {t.repo}  {t.row}  {reason}" for t, lab, reason in labeled]
    return "\n".join(lines + [", ".join(f"{n} {counts[n]}" for n in _LABEL_ORDER)])


def main(args, *, settings=None, seams=None) -> int:
    repo_root = Path(args.repo)
    seams = seams or merge_ready.default_seams(repo_root)
    slug = args.slug or merge_ready.slug_of(repo_root)
    if not slug:
        print("review-triage: no github origin to read PRs from")
        return 0
    labeled = sorted(((t, *label(t)) for t in rows(repo_root, slug, settings, seams)),
                     key=lambda r: (_LABEL_ORDER.index(r[1]), r[0].row))
    if getattr(args, "json", False):
        print(json.dumps([{"label": lab, "repo": t.repo, "row": t.row,
                           "reason": reason} for t, lab, reason in labeled]))
    else:
        print(render(labeled))
    return 0


def _row_log(path: Path) -> list[str]:
    """The queue row's lines, for merge_builder's `-> Review` actor ([] on a read error)."""
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
