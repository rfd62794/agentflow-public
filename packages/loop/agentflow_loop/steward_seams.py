"""The steward's seam layer - every effect a steward pass can reach, behind
one fakeable namespace (the queue_bookkeeping pattern; split out of
steward.py to keep both modules under the size ratchet).

`default_seams(settings)` builds the real seams; tests hand run() a
SimpleNamespace of fakes instead, so the duties' logic is exercised without
gh, git or mail.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace


def repo_root(settings, repo) -> Path:
    from directive_queue_mcp import config as queue_config
    root = getattr(settings, "workspace", None) or queue_config.WORKSPACE_ROOT
    return Path(root) / repo


def protected_names(settings) -> frozenset[str]:
    """Protected repo names, casefolded: the install's `settings.protected`
    ([repos] protected) UNION merge_ready.PROTECTED (the set safe_merge itself
    refuses on). One definition for every steward duty."""
    from agentflow_loop import merge_ready
    names = set(getattr(settings, "protected", ()) or ())
    names |= set(merge_ready.PROTECTED or ())
    return frozenset(str(n).strip().casefold() for n in names if str(n).strip())


def is_protected(settings, repo) -> bool:
    return str(repo or "").strip().casefold() in protected_names(settings)


#: A branch name the resync may be asked to push to: no leading '-' (option
#: injection), no '..', no whitespace/ref punctuation git forbids.
_SAFE_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


def safe_branch(branch) -> bool:
    branch = str(branch or "")
    return bool(_SAFE_BRANCH.fullmatch(branch)) and ".." not in branch         and not branch.endswith((".lock", "/", "."))


def _remote_for(repo_root) -> str:
    """The remote resync pushes to: the canonical remote when this checkout
    has one (on the Tower the fork is origin while upstream carries
    the PRs), else origin."""
    from directive_queue_mcp import config as queue_config
    canon = queue_config.canonical_remote_name(repo_root, repo_root.name)
    return canon or "origin"


def _gh(*args):
    from agentflow_board.prs import _gh as board_gh
    return board_gh(*args)


def _list_conflicted(repo_root, slug) -> list[dict] | None:
    """Open PRs GitHub reports CONFLICTING: (number, headRefName, headRefOid,
    isDraft). None when gh itself failed - an unreadable signal, never an
    empty list."""
    out = _gh("pr", "list", "--repo", slug, "--state", "open", "--json",
              "number,title,headRefName,headRefOid,isDraft,mergeable",
              "--limit", "50")
    if out is None:
        return None
    try:
        prs = json.loads(out or "[]")
    except ValueError:
        return None
    if not isinstance(prs, list):
        return None
    return [p for p in prs if str(p.get("mergeable") or "") == "CONFLICTING"
            and p.get("headRefName")]


def _verified_head(settings, repo: str, head: str) -> bool:
    """evidence suite_is_clean for this exact (repo, head) - the resync's
    'on a verified head' pin."""
    from agentflow_loop import evidence
    ev = evidence.read(repo, head, settings.state_dir)
    return ev is not None and evidence.suite_is_clean(
        ev.suite, ev.merged_tree)


def _default_mailer():
    """send(to, text) through the mailbox the same way pr_conflicts' own
    conflict mail does."""
    from agentflow_loop import pr_conflicts
    return pr_conflicts._default_mailer()


def _wake(state_dir, reasons, now):
    from agentflow_loop import wake
    return wake.write_wake(state_dir, reasons, now=now)


def _branch_of(repo_root, slug, number) -> str:
    """The merged PR's head branch: owner_of needs the branch, not the PR
    title the Outcome carries."""
    out = _gh("pr", "view", str(number), "--repo", slug,
              "--json", "headRefName")
    try:
        return str(json.loads(out or "{}").get("headRefName") or "")
    except ValueError:
        return ""


def _merge_eval(settings, repo_root, apply, limit):
    from agentflow_loop import safe_merge
    return safe_merge.merge(repo_root, (), apply=apply, limit=limit,
                            settings=settings)


def _resync_call(repo_root, branch, apply, remote, base):
    from agentflow_loop import steward_resync
    return steward_resync.resync_branch(repo_root, branch, base=base,
                                        remote=remote, apply=apply)


def _owner_of(repo_root, branch):
    from agentflow_loop import pr_conflicts
    return pr_conflicts.owner_of(repo_root, branch)


def _stall_findings(settings, now):
    from agentflow_loop import stall_checks
    return [line for ok, line in stall_checks.doctor_checks(settings, now=now)
            if not ok]


def _dispatched() -> str | None:
    from agentflow_loop import merge_identity
    return merge_identity.refuse_if_dispatched()


def default_seams(settings) -> SimpleNamespace:
    return SimpleNamespace(
        repo_root=lambda repo: repo_root(settings, repo),
        merge_eval=lambda root, apply, limit:
            _merge_eval(settings, root, apply, limit),
        slug_of=_slug_of,
        branch_of=_branch_of,
        list_conflicted=_list_conflicted,
        verified_head=lambda repo, head: _verified_head(settings, repo, head),
        resync=lambda root, branch, apply, remote, base:
            _resync_call(root, branch, apply, remote, base),
        owner_of=lambda root, branch: _owner_of(root, branch),
        mail=_default_mailer(),
        wake=lambda reasons, now: _wake(settings.state_dir, reasons, now),
        stall=lambda now: _stall_findings(settings, now),
        dispatched=_dispatched,
        remote_for=_remote_for,
    )


def _slug_of(repo_root):
    from agentflow_loop import merge_ready
    return merge_ready.slug_of(repo_root)


#: One steward pass at a time per install: `steward run` holds it for the
#: pass, and the tick's spawn (pulse_steps.lane_sweeps) probes it first - a
#: pass's verify can outlive the spawn interval.
LOCK_NAME = "steward.lock"


def pass_lock(settings):
    from agentflow_loop.verify_lane import _LaneLock
    return _LaneLock(settings.state_dir, name=LOCK_NAME, info={"verb": "steward"})
