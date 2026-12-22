"""gh with a REST fallback for sessions where GitHub GraphQL is refused.

Claude Code cloud sessions answer every `gh pr view|list|merge|diff|comment`
with "HTTP 403: GitHub GraphQL is not available from Claude Code sessions; use
the REST API", while `gh api repos/...` (REST) works. `agentflow merge` shells
out to those porcelain calls through a `gh(*args) -> str | None` seam, so on
such a session it reported "no open PR" for a PR that was open.

`gh()` is that seam's real implementation: it runs gh exactly as before and only
when the failure text names the GraphQL refusal does it replay the call over
REST, mapped to the JSON field names the merge path reads. Transport only - the
merge tool's own safety checks are untouched, and the merge call is always
`merge_method=merge` pinned to the head sha (never squash, never rebase).

A REST merge made with an admin token can bypass branch protection where
`gh pr merge` (no --admin) would refuse, so before the PUT the pull is re-read
and the merge is refused unless GitHub itself reports it open, not a draft,
mergeable, on the pinned head, and in a mergeable_state gh would merge.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from typing import Callable

from agentflow_board.prs import _NO_WINDOW, _gh_env, _repo_owner

_PER_PAGE = 100
_MAX_PAGES = 30
_DIFF_ACCEPT = "Accept: application/vnd.github.diff"

# gh's mergeable_state (REST) -> the GraphQL mergeStateStatus gh prints.
_STATE_STATUS = {"clean": "CLEAN", "dirty": "DIRTY", "behind": "BEHIND", "blocked": "BLOCKED",
                 "unstable": "UNSTABLE", "has_hooks": "HAS_HOOKS", "draft": "DRAFT",
                 "unknown": "UNKNOWN"}

# The only mergeable_state values `gh pr merge` (no --admin) would merge; blocked,
# behind, dirty, draft and unknown are refused before any REST merge is sent.
_MERGEABLE_STATES = frozenset({"clean", "unstable", "has_hooks"})
_UNKNOWN_POLLS = 4          # re-reads while GitHub is still computing mergeability
_UNKNOWN_WAIT = 2.0         # seconds between those re-reads
_sleep = time.sleep         # seam for tests

# The cloud harness's exact refusal (gh prints it after "HTTP 403: "). Matched
# verbatim so a genuine GraphQL 403 - "Resource not accessible by integration",
# a scope or SSO error - still surfaces as a failure instead of a REST retry.
REFUSAL_TEXT = "GitHub GraphQL is not available from Claude Code sessions"

Runner = Callable[..., "tuple[int, str, str]"]


def refused(text: str) -> bool:
    """The failure text is the cloud harness's GraphQL refusal, and nothing else."""
    return REFUSAL_TEXT in (text or "")


def _run(args, timeout: float = 60.0) -> tuple[int, str, str]:
    """One gh call: (returncode, stdout, stderr); (-1, '', why) when gh is missing or hangs."""
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
                           timeout=timeout, env=_gh_env(_repo_owner(tuple(args))))
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, "", str(e)
    return r.returncode, r.stdout, r.stderr


def gh(*args: str, timeout: float = 60.0, runner: Runner | None = None) -> str | None:
    """stdout of `gh *args`, or None on failure - REST-replayed on a GraphQL refusal."""
    run = runner or _run
    code, out, err = run(args, timeout=timeout)
    if code == 0:
        return out
    if refused(f"{out}\n{err}"):
        return rest(args, timeout=timeout, runner=run)
    return None


def _flag(args, name: str) -> str | None:
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a[len(name) + 1:]
    return None


def _base(args) -> str:
    slug = _flag(args, "--repo") or _flag(args, "-R")
    return f"repos/{slug}" if slug else "repos/{owner}/{repo}"   # gh fills these from the cwd


def _api(run, *argv, timeout) -> str | None:
    code, out, _ = run(("api", *argv), timeout=timeout)
    return out if code == 0 else None


def _get_json(run, path: str, timeout):
    out = _api(run, path, timeout=timeout)
    if out is None:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def _pages(run, path: str, timeout, limit: int | None = None) -> list | None:
    sep = "&" if "?" in path else "?"
    items: list = []
    for page in range(1, _MAX_PAGES + 1):
        got = _get_json(run, f"{path}{sep}per_page={_PER_PAGE}&page={page}", timeout)
        if not isinstance(got, list):
            return None
        items += got
        if len(got) < _PER_PAGE or (limit and len(items) >= limit):
            break
    return items[:limit] if limit else items


def _user(u) -> dict:
    return {"login": (u or {}).get("login") or ""}


def _state(p: dict) -> str:
    if p.get("merged_at") or p.get("merged"):
        return "MERGED"
    return "OPEN" if p.get("state") == "open" else "CLOSED"


def _mapped(p: dict) -> dict:
    """Every field of a REST pull the merge path reads, under gh's JSON names."""
    mergeable = p.get("mergeable")
    return {
        "number": p.get("number"), "title": p.get("title"), "url": p.get("html_url"),
        "body": p.get("body") or "", "state": _state(p), "isDraft": bool(p.get("draft")),
        "headRefOid": (p.get("head") or {}).get("sha"),
        "headRefName": (p.get("head") or {}).get("ref"),
        "baseRefName": (p.get("base") or {}).get("ref"),
        "author": _user(p.get("user")),
        "labels": [{"name": lb.get("name")} for lb in p.get("labels") or []],
        "mergeable": "UNKNOWN" if mergeable is None else ("MERGEABLE" if mergeable else "CONFLICTING"),
        "mergeStateStatus": _STATE_STATUS.get(str(p.get("mergeable_state") or "unknown"), "UNKNOWN"),
        "mergeCommit": {"oid": p["merge_commit_sha"]} if p.get("merged_at") and p.get("merge_commit_sha")
        else None,
    }


def _view(args, run, timeout) -> str | None:
    if len(args) < 3:
        return None
    base, n = _base(args), args[2]
    pull = _get_json(run, f"{base}/pulls/{n}", timeout)
    if not isinstance(pull, dict):
        return None
    wanted = [f for f in (_flag(args, "--json") or "").split(",") if f]
    view = _mapped(pull)
    if "files" in wanted:
        files = _pages(run, f"{base}/pulls/{n}/files", timeout)
        if files is None:
            return None
        view["files"] = [{"path": f.get("filename"), "additions": f.get("additions", 0),
                          "deletions": f.get("deletions", 0)} for f in files]
    if "comments" in wanted:
        comments = _pages(run, f"{base}/issues/{n}/comments", timeout)
        if comments is None:
            return None
        view["comments"] = [{"body": c.get("body") or "", "author": _user(c.get("user")),
                             "createdAt": c.get("created_at")} for c in comments]
    return json.dumps({k: view[k] for k in wanted if k in view})


def _list(args, run, timeout) -> str | None:
    state = (_flag(args, "--state") or "open").lower()
    limit = int(_flag(args, "--limit") or 30)
    pulls = _pages(run, f"{_base(args)}/pulls?state={state}", timeout, limit)
    if pulls is None:
        return None
    wanted = [f for f in (_flag(args, "--json") or "").split(",") if f]
    return json.dumps([{k: v for k, v in _mapped(p).items() if not wanted or k in wanted}
                       for p in pulls])


def merge_refusal(pull, sha: str) -> str | None:
    """Why GitHub's view of this pull forbids the pinned merge; None when gh would merge it."""
    if not isinstance(pull, dict):
        return "could not read the PR"
    if pull.get("state") != "open" or pull.get("merged_at") or pull.get("merged"):
        return f"PR is not open (state {pull.get('state') or 'unknown'})"
    if pull.get("draft"):
        return "PR is a draft"
    head = (pull.get("head") or {}).get("sha")
    if head != sha:
        return f"head moved: GitHub reports {head or 'no head'}, merge was pinned to {sha}"
    state = str(pull.get("mergeable_state") or "unknown")
    if state not in _MERGEABLE_STATES:
        return f"mergeable_state is {state}" + (" (still unknown after polling)"
                                                if state == "unknown" else "")
    if pull.get("mergeable") is not True:
        return f"GitHub reports mergeable={pull.get('mergeable')}"
    return None


def _pending(pull) -> bool:
    """GitHub has not finished computing mergeability yet."""
    return isinstance(pull, dict) and (pull.get("mergeable_state") in (None, "unknown")
                                       or pull.get("mergeable") is None)


def _merge(args, run, timeout) -> str | None:
    sha = _flag(args, "--match-head-commit")
    # Only the one shape the safe-merge path issues: a real merge commit pinned to a head.
    if len(args) < 3 or "--merge" not in args or not sha or "--squash" in args or "--rebase" in args:
        return None
    base, n = _base(args), args[2]
    pull = _get_json(run, f"{base}/pulls/{n}", timeout)
    for _ in range(_UNKNOWN_POLLS):
        if not _pending(pull):
            break
        _sleep(_UNKNOWN_WAIT)
        pull = _get_json(run, f"{base}/pulls/{n}", timeout)
    why = merge_refusal(pull, sha)
    if why:
        print(f"gh_rest: refusing REST merge of #{n}: {why}", file=sys.stderr, flush=True)
        return None
    out = _api(run, "-X", "PUT", f"{base}/pulls/{n}/merge",
               "-f", "merge_method=merge", "-f", f"sha={sha}", timeout=timeout)
    return "" if out is not None else None


def _comment(args, run, timeout) -> str | None:
    body = _flag(args, "--body")
    if len(args) < 3 or body is None:
        return None
    return _api(run, "-X", "POST", f"{_base(args)}/issues/{args[2]}/comments",
                "-f", f"body={body}", timeout=timeout)


def _diff(args, run, timeout) -> str | None:
    if len(args) < 3:
        return None
    return _api(run, "-H", _DIFF_ACCEPT, f"{_base(args)}/pulls/{args[2]}", timeout=timeout)


_HANDLERS = {"view": _view, "list": _list, "merge": _merge, "comment": _comment, "diff": _diff}


def rest(args, *, timeout: float = 60.0, runner: Runner | None = None) -> str | None:
    """The REST replay of one `gh pr <verb> ...` call; None for any call it does not cover."""
    if len(args) < 2 or args[0] != "pr" or args[1] not in _HANDLERS:
        return None
    try:
        return _HANDLERS[args[1]](args, runner or _run, timeout)
    except (ValueError, TypeError):
        return None
