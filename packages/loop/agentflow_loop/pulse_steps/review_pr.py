"""The flow level's review-pr step: a Review row gets its PR on this pass.

Measured gap 2026-10-10 ~18:04 EDT: nine Review rows across three repos had a
branch on the remote and no PR - the opener, prs_ensure, only ran as step 0 of
merge_ready.sweep, which had last applied five hours before. The pulse runs
every few minutes, so a row moved to Review at minute M has its PR by M+1 on
the install whose flow level sees it first; the sweep's step 0 stays as the
backstop (a no-op once the PR exists).

The queue store announces the branch-pushed moment but never calls gh itself -
it runs inside dispatched sandboxes where gh is refused - so the pose happens
here, on the install's pulse, through merge_ready's seams plus the queue
store's default_branch(repo_root).
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import merge_ready, prs_ensure
from agentflow_loop.pulse_steps import _label, _log


def _repo_seams(repo_root) -> SimpleNamespace:
    """merge_ready's seams with default_branch rebound to the signature
    prs_ensure.ensure resolves the base through: the queue store's
    default_branch(repo_root), not the checkout-local zero-argument form."""
    from directive_queue_mcp import store as dq_store
    seams = merge_ready.default_seams(repo_root)
    seams.default_branch = dq_store.default_branch
    return seams


def _recording(gh, created: list[str]):
    """`gh` with `pr create` outputs - the new PR's URL - collected in order,
    one per "posed" outcome ensure() returns."""
    def wrapped(*args):
        out = gh(*args)
        if args[:2] == ("pr", "create") and out:
            created.append(str(out).strip())
        return out
    return wrapped


class _DeadlineHit(Exception):
    """The cooperative deadline fired inside a repo's scan."""


def review_pr_pass(settings, deps, now: datetime, notify_fn, *, seams=None,
                   deadline_s=None, clock=None) -> dict:
    """Pose the missing PR for every enrolled non-protected repo with a Review row.

    Per repo: the open-PR heads from one `gh pr list`, then prs_ensure.ensure
    (apply=True) - the same scan merge_ready.sweep runs as step 0. Protected
    repos are skipped before any gh call. A gh failure is one `errors` entry,
    a repo raising at all is one `errors` entry - the pass never throws.
    `seams` is the test seam; production builds per-repo via _repo_seams.

    `deadline_s` is a cooperative wall-clock allowance on `clock` (default the
    historical unbounded pass). It is checked before each repo and before every
    gh call; at it the pass stops starting work, returns what it already has,
    and records the bound in the sibling `bounded` list rather than in errors.
    """
    out = {"posed": [], "held": [], "errors": []}
    clock = clock or time.monotonic
    try:
        limit = float(deadline_s) if deadline_s is not None else None
    except (TypeError, ValueError):
        limit = None
    start = clock()

    def check_deadline() -> None:
        if limit is not None and clock() - start >= limit:
            raise _DeadlineHit()

    try:
        directives = deps.directives()
    except Exception as exc:                                            # noqa: BLE001
        out["errors"].append(f"queue unavailable: {exc}")
        return out
    repos: dict[str, object] = {}
    for d in directives:
        path = getattr(d, "path", None)
        if _label(d) == "Review" and path is not None:
            from directive_queue_mcp import scanner as _qscanner
            repos.setdefault(str(getattr(d, "repo", "") or ""),
                             _qscanner.repo_root(path))
    bounded = False
    for repo in sorted(repos):
        if repo in merge_ready.PROTECTED:
            continue                                       # before any gh call
        try:
            check_deadline()
            repo_root = repos[repo]
            repo_seams = (SimpleNamespace(**vars(seams)) if seams is not None
                          else _repo_seams(repo_root))
            slug = merge_ready.slug_of(repo_root)
            if not slug:
                out["errors"].append(f"{repo}: no github origin to pose PRs on")
                continue
            created: list[str] = []
            raw_gh = repo_seams.gh

            def gh_checked(*args):
                check_deadline()
                return raw_gh(*args)

            repo_seams.gh = _recording(gh_checked, created)
            listed = repo_seams.gh("pr", "list", "--repo", slug, "--state", "open",
                                   "--json", "headRefName", "--limit",
                                   str(merge_ready.PR_LIST_LIMIT))
            if listed is None:
                out["errors"].append(f"{repo}: gh pr list failed")
                continue
            open_branches = {p.get("headRefName", "")
                             for p in json.loads(listed or "[]")}
            urls = iter(created)
            for o in prs_ensure.ensure(repo_root, slug=slug,
                                       open_branches=open_branches, apply=True,
                                       seams=repo_seams):
                line = f"{repo}/{o.title}: {o.action} {o.detail}".rstrip()
                if o.action == "posed":
                    out["posed"].append(line)
                    _log(settings, f"review-pr: posed {repo}/{o.title} -> "
                                   f"{next(urls, o.detail)}")
                elif o.action == "pose held":
                    out["held"].append(line)
                else:
                    out["errors"].append(line)
        except _DeadlineHit:
            bounded = True
            break
        except Exception as exc:                                        # noqa: BLE001
            out["errors"].append(f"{repo}: error {exc}")
    if bounded:
        out.setdefault("bounded", []).append("review_pr: bounded")
    if out["posed"] and notify_fn is not None:
        names = ", ".join(s.split(":", 1)[0] for s in out["posed"])
        notify_fn(f"review-pr: posed {len(out['posed'])} PR(s): {names}"[:300])
    return out


def register_steps(registry) -> None:
    """Register the step under the name the flow level calls - tier 1, part of
    the dispatch path a tier-2 overrun must never starve."""
    from agentflow_loop.pulse_steps import TIER_ESSENTIAL
    registry("review_pr", review_pr_pass, tier=TIER_ESSENTIAL)
