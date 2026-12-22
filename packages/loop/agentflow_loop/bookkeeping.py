"""Carry queue bookkeeping commits to their remotes (the `full` level's sweep).

`store.commit_status()` commits every queue status write on main/master as
`Queue: <file> <old> -> <new> (<actor>)`, and chat's roadmap approval commits
`Roadmap approved (<actor>)` - but nothing pushes them, so checkouts drift
ahead of their remotes and remote queue checks refuse ("cannot verify the
remote queue"). When `[queue] push_bookkeeping = true`, the full level sweeps
every repo checkout the queue's workspace scan sees.

A repo is pushed only when ALL of these hold:

- it is not a protected repo (those are never even queried);
- the checkout is on `main` or `master` with an upstream configured;
- its upstream tracking ref already says HEAD is ahead - a level or behind
  repo is skipped before any `git fetch` (the fetch is the expensive step:
  ~40 repos x a network round-trip inside a 300s level was the 2026-11-15
  bookkeeping hard-stop, and most repos have nothing to push most passes);
- after that fetch it is still not behind (never merge/rebase here);
- every `@{u}..HEAD` subject is `Queue: ...`, `Roadmap approved [(...)]` or
  `coverage: ...`.

Anything else is skipped and reported. A failure in one repo is that repo's
result - the sweep never raises out of the pulse. The pass itself is bounded:
`sweep(budget_s=...)` is checked BETWEEN repos (a repo in flight always
finishes - a push is never torn in half), an exhausted budget stops the pass
with an honest `*` truncation row naming how many repos were not reached, and
each pass starts one repo past the last one swept so a bounded pass cannot
starve the tail of the sorted list - every repo is swept within ceil(N/K)
passes. The rotation cursor (and the push-failure backoff map) lives in
`<state_dir>/bookkeeping-sweep.json` - never in the checkout - with an
in-process fallback when state_dir is unusable. A repo whose push failed is
skipped for PUSH_BACKOFF_PASSES passes: a dead remote or dead auth is almost
always still dead eleven minutes later, and the push is the most expensive
call the sweep makes. Push is a plain `git push <remote> HEAD` to every
configured remote: hooks run, never `--no-verify`, never `--force`.

Every git call goes through `seams.git(repo, *args) -> (code, output)` - the
collective seam - so tests inject results.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import collective

BRANCHES = ("main", "master")

#: The sweep's own ceiling inside the level's budget ([queue]
#: bookkeeping_budget_s overrides it) - sized so a pass that finds many ahead
#: repos still leaves the level room to report, fixing the 300s hard-stop the
#: unbounded sweep kept hitting (2026-11-15/16).
DEFAULT_BUDGET_S = 120.0

#: Passes a repo is skipped after a push failure - a dead remote is nearly
#: always still dead on the next beat, and fetch+push is the sweep's
#: expensive path.
PUSH_BACKOFF_PASSES = 3

_STATE_FILE = "bookkeeping-sweep.json"

#: In-process rotation/backoff fallback when state_dir is missing or
#: unwritable - keyed by the state path so installs (and tests) never share a
#: cursor.
_MEM_STATE: dict[str, dict] = {}


def _all_seams(seams) -> SimpleNamespace:
    """The caller's seams over collective's defaults (git, scan, push, ...)."""
    merged = dict(vars(collective.default_seams()))
    if seams is not None:
        merged.update(vars(seams))
    return SimpleNamespace(**merged)


def _result(repo: str, action: str, reason: str, count: int = 0) -> dict:
    return {"repo": repo, "action": action, "reason": reason, "count": count}


def _announce_main(settings, repo: str, remote: str, root: Path, seams) -> None:
    """Tell fast-path peers this repo's main advanced on `remote`. The push the
    sweep just landed is exactly the update a sibling install's stale mirror
    cannot see (the 24-behind false red, 2026-09-23). Fire-and-forget."""
    try:
        code, sha = seams.git(root, "rev-parse", "HEAD")
        if code != 0 or not sha.strip():
            return
        from directive_queue_mcp import relay
        from agentflow_loop import tick
        relay.announce("main_advanced",
                       {"repo": repo, "remote": remote, "sha": sha.strip(),
                        "suite": None},
                       log=lambda line: tick._log(settings, line))
    except Exception:
        pass


def _bookkeeping_subject(subject: str) -> bool:
    """The only subjects an unpushed commit may carry: queue status writes
    (`Queue: <file> <old> -> <new> (<actor>)`, store.commit_status), roadmap
    approvals (`Roadmap approved (<actor>)`, chat services.approve_roadmap) and
    the daily coverage snapshot (`coverage: ...`, coverage.commit_snapshot)."""
    return (subject.startswith("Queue: ")
            or subject == "Roadmap approved"
            or subject.startswith("Roadmap approved (")
            or subject.startswith("coverage: "))


def _divergence(root: Path, seams) -> tuple[tuple[int, int] | None, str | None]:
    """(behind, ahead) of HEAD vs its upstream tracking ref, or a skip reason.

    Runs against the tracking ref the checkout already holds, so before a
    `git fetch` the numbers can only be stale in one direction: a behind
    here stays behind after the fetch (the ref only moves forward), and an
    ahead of zero can only mean there is nothing to push yet."""
    code, counts = seams.git(root, "rev-list", "--left-right", "--count",
                             "@{u}...HEAD")
    parts = counts.split()
    if code != 0 or len(parts) != 2:
        return None, f"cannot compare upstream: {counts or f'exit {code}'}"
    try:
        return (int(parts[0]), int(parts[1])), None
    except ValueError:
        return None, f"cannot compare upstream: {counts}"


def _repos(settings, seams) -> list[str]:
    """Repo folder names under the workspace that the queue scan sees."""
    names = set()
    for d in seams.scan(settings.workspace) or []:
        repo = getattr(d, "repo", None)
        if repo:
            names.add(str(repo))
    return sorted(names)


def _state_path(settings) -> Path | None:
    sd = getattr(settings, "state_dir", None)
    return Path(sd) / _STATE_FILE if sd else None


def _load_state(settings) -> dict:
    """{"last": last repo swept, "backoff": {repo: passes left}}. The state_dir
    file wins; when it is absent or unreadable the in-process cursor for the
    same path stands in, so rotation still works where the state file cannot
    be read."""
    path = _state_path(settings)
    if path is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                last = data.get("last")
                raw = data.get("backoff")
                return {"last": last if isinstance(last, str) else None,
                        "backoff": dict(raw) if isinstance(raw, dict) else {}}
        except (OSError, ValueError):
            pass
    saved = _MEM_STATE.get(str(path)) or {}
    return {"last": saved.get("last"), "backoff": dict(saved.get("backoff") or {})}


def _save_state(settings, last: str | None, backoff: dict) -> None:
    """The same tempfile.mkstemp + os.replace atomic shape wip._save uses; a
    state file must never stop the loop, so a failed write just leaves the
    in-process cursor."""
    path = _state_path(settings)
    _MEM_STATE[str(path)] = {"last": last, "backoff": dict(backoff)}
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"last": last, "backoff": backoff},
                                    indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except OSError:
        pass


def _rotated(repos: list[str], last: str | None) -> list[str]:
    """The sorted list starting one repo past `last`, wrapping. With a budget
    that reaches K of N repos a pass, every repo is swept within ceil(N/K)
    passes - sorted() alone would always spend the budget on the same
    early-alphabet repos."""
    if last in repos:
        start = repos.index(last) + 1
        return repos[start:] + repos[:start]
    return repos


def _sweep_repo(repo: str, settings, seams) -> dict:
    if repo in getattr(settings, "protected", ()):
        return _result(repo, "skipped", "protected repo")
    root = Path(settings.workspace) / repo

    code, out = seams.git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        return _result(repo, "skipped", f"cannot read branch: {out or f'exit {code}'}")
    branch = out.strip()
    if branch not in BRANCHES:
        return _result(repo, "skipped", f"on branch {branch or 'detached'}, not main/master")

    code, out = seams.git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if code != 0 or not out.strip():
        return _result(repo, "skipped", "no upstream")
    upstream = out.strip().split("/", 1)[0]        # "origin/main" -> "origin"

    counts, err = _divergence(root, seams)
    if counts is None:
        return _result(repo, "skipped", err)
    behind, ahead = counts
    if behind:
        return _result(repo, "skipped", "behind upstream", count=ahead)
    if not ahead:
        return _result(repo, "skipped", "nothing to push")

    # Only an ahead repo earns the network round-trip. The count re-runs
    # after the fetch: behind/ahead may have moved.
    code, out = seams.git(root, "fetch")
    if code != 0:
        return _result(repo, "skipped", f"fetch failed: {out or f'exit {code}'}")

    counts, err = _divergence(root, seams)
    if counts is None:
        return _result(repo, "skipped", err)
    behind, ahead = counts
    if behind:
        return _result(repo, "skipped", "behind upstream", count=ahead)
    if not ahead:
        return _result(repo, "skipped", "nothing to push")

    code, log = seams.git(root, "log", "--format=%s", "@{u}..HEAD")
    subjects = log.splitlines() if code == 0 else []
    if code != 0 or len(subjects) != ahead or any(
            not _bookkeeping_subject(s) for s in subjects):
        return _result(repo, "skipped", "has non-bookkeeping commits", count=ahead)

    # Push every remote the checkout has, the loop shape store.push_status uses
    # (git remote -> push <remote> HEAD): the checkout's tracked upstream is not
    # always the canonical fork, and a plain `git push` lands the bookkeeping
    # commits on @{u}'s remote only (the forkcopy-only failure, 2026-09-25).
    # Per-remote best-effort, same as push_status: a remote that refuses is its
    # own failure line, not a failed sweep, when another remote took it. An
    # empty `git remote` answers with the plain push - @{u}'s remote alone.
    code, remotes_out = seams.git(root, "remote")
    remotes = remotes_out.split() if code == 0 else []
    if not remotes:
        remotes = [None]                 # enumerate failed/empty: @{u}'s remote stands in
    pushed_to, failures = [], []
    for remote in remotes:
        push_args = ("push", remote, "HEAD") if remote else ("push",)
        code, out = seams.git(root, *push_args)
        if code == 0:
            pushed_to.append(remote or upstream)
        else:
            failures.append(f"{remote or upstream}: {out or f'exit {code}'}")
    if not pushed_to:
        return _result(repo, "skipped",
                       f"push failed: {'; '.join(failures)}", count=ahead)
    for remote in pushed_to:
        _announce_main(settings, repo, remote, root, seams)
    return _result(repo, "pushed", "; ".join(failures), count=ahead)


def sweep(settings, seams=None, *, budget_s=None, clock=None) -> list[dict]:
    """One {repo, action: pushed|skipped, reason, count} per repo the pass
    reached, plus a `*` truncation row when the budget ran out mid-list.

    `budget_s` (seconds on `clock`, default time.monotonic) is checked BETWEEN
    repos: a repo in flight always finishes, and an exhausted budget ends the
    pass with `sweep budget exhausted: N repos unchecked`. `None` sweeps every
    repo - the pre-budget behavior. Each pass starts one repo past the last one
    swept and a repo whose push failed backs off for PUSH_BACKOFF_PASSES
    passes; both live in the state_dir cursor with an in-process fallback.
    """
    seams = _all_seams(seams)
    clock = clock or time.monotonic
    deadline = clock() + float(budget_s) if budget_s is not None else None
    state = _load_state(settings)
    order = _rotated(_repos(settings, seams), state["last"])
    keep = set(order)
    backoff = {r: int(n) for r, n in state["backoff"].items()
               if isinstance(n, (int, float)) and n > 0 and r in keep}
    out = []
    for i, repo in enumerate(order):
        if deadline is not None and clock() >= deadline:
            out.append(_result("*", "skipped",
                               f"sweep budget exhausted: {len(order) - i} repos unchecked"))
            break
        if backoff.get(repo, 0) > 0:
            backoff[repo] -= 1
            out.append(_result(repo, "skipped",
                               f"push backoff: {backoff[repo]} passes left"))
            _save_state(settings, repo, backoff)
            continue
        try:
            res = _sweep_repo(repo, settings, seams)
        except Exception as exc:
            res = _result(repo, "skipped", f"error: {exc}")
        out.append(res)
        if res["reason"].startswith("push failed"):
            backoff[repo] = PUSH_BACKOFF_PASSES
        else:
            backoff.pop(repo, None)
        _save_state(settings, repo, backoff)
    return out
