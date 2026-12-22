"""The queue-side enforcer for [install] exclude_repos (Strict Pools part 1).

Every queue entry point that acts on a directive row calls check() BEFORE any
fetch, worktree, lease, status write or network call. A refusal is never
quiet: one stderr line (the same `queue: <noun>` style the pipeline-v2 D2
collision counter uses), one append-only record in
<state_dir>/repo_exclusion.jsonl, and a RepoExcluded raise. The record is an
audit trail only - no gate ever reads it back - so a state dir that cannot be
resolved or written still leaves the stderr line and the refusal standing;
the logging can never swallow a refusal into an allow.

offerable() is the read-side twin for the tick's Approved scan: a pooled row
(assignee devin or devin-any - the check is on the repo, not the assignee)
for an excluded repo is simply never offered to this install.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime

from agentflow_core.domain.repo_exclusion import decide

from directive_queue_mcp import config


class RepoExcluded(ValueError):
    """check()'s refusal - a ValueError so callers that already map bad input
    to an error dict keep working unchanged."""


_UNSET = object()     # excluded= sentinel: "read config" vs an injected value
                      # (None = present-but-malformed, which still fails closed)


def _record(action: str, repo: str, install: str, actor: str, reason: str) -> None:
    """The append-only audit line. Only OSError is absorbed - anything worse
    propagates, which fails closed the same way the refusal itself does."""
    try:
        state_dir = config._state_dir()
        if state_dir is None:
            return
        state_dir.mkdir(parents=True, exist_ok=True)
        with open(state_dir / "repo_exclusion.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "at": datetime.now().isoformat(timespec="seconds"),
                "action": action, "repo": repo, "install": install,
                "actor": actor, "reason": reason}) + "\n")
    except OSError:
        pass


def check(repo, *, action, actor="", install=None, excluded=_UNSET):
    """Refuse `action` on `repo` when this install's exclusion rule names it.

    install/excluded are injectable for tests; the live reads are
    config.INSTALL_NAME and config.exclude_repos(). Returns the Verdict on an
    allow; on a refusal writes the stderr line, appends the jsonl record and
    raises RepoExcluded - it never returns quietly on a refusal.
    """
    if install is None:
        install = config.INSTALL_NAME
    if excluded is _UNSET:
        excluded = config.exclude_repos()
    verdict = decide(str(repo or ""), install, excluded)
    if verdict.allowed:
        return verdict
    print(f"queue: EXCLUDED {action} of {repo} on {install} by {actor}: "
          f"{verdict.reason}", file=sys.stderr)
    _record(action, str(repo or ""), install, actor, verdict.reason)
    raise RepoExcluded(verdict.reason)


def refusal_dict(exc) -> dict:
    """The {"error": ...} form for the entry points that report refusals as
    dicts (the same shape _dispatch uses on a RunnerError)."""
    return {"error": str(exc), "status": None}


def offerable(rows, *, install=None, excluded=_UNSET, actor=""):
    """The rows this install may take out of the Approved rows a dispatcher is
    about to consider. Each dropped row gets the standard log line with
    action='offer' - once per row per call, never raising."""
    kept = []
    for row in rows:
        try:
            check(getattr(row, "repo", row), action="offer", actor=actor,
                  install=install, excluded=excluded)
        except RepoExcluded:
            continue
        kept.append(row)
    return kept
