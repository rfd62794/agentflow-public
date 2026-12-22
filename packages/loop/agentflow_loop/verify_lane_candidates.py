"""The verify lane's scan candidates: one Candidate per Review-status directive
with a pushed branch, keyed by the sha that must be re-verified if it changes.

Split out of verify_lane.py by a pure move when that file reached the 600-line
size ratchet; verify_lane re-exports Candidate and candidates, so
`verify_lane.Candidate` / `verify_lane.candidates` keep working for callers and
for tests that monkeypatch them (run_one still resolves `candidates` through
verify_lane's own globals).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from directive_queue_mcp import queue_block as dq_queue_block

from agentflow_loop import verify_lane_pr_scan
from agentflow_loop.verify_reports import _remote


@dataclass(frozen=True)
class Candidate:
    repo: str
    file: str
    path: Path
    branch: str
    base_branch: str
    sha: str
    sha_source: str          # "head_commit" | "rev-parse" | "unresolved"
    priority: str | None = None
    queue_log: tuple = ()
    change_class: str | None = None   # the row's `| Change class |` declaration


def candidates(workspace_root: Path, seams, settings=None) -> list[Candidate]:
    """Review-status directives with a pushed branch, one Candidate each, keyed
    by the sha that must be re-verified if it changes. `seams.scan(root)` ->
    list[DirectiveInfo]; `seams.git(repo, *args) -> (code, out)` for the
    rev-parse fallback when a directive predates the Head commit row.
    `[verify_lane] repos` narrows the set: a row whose repo is not allowed is
    never a candidate (settings=None - every repo, as before)."""
    allowed = verify_lane_pr_scan.allowed_repos(settings)
    out = []
    for d in seams.scan(workspace_root):
        if not d.has_queue_block or d.status != "Review" or not d.branch:
            continue
        if allowed is not None and d.repo not in allowed:
            continue
        try:
            text = d.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue                      # unreadable file: nothing to verify yet
        state = dq_queue_block.parse(text)
        sha, source = (state.head_commit, "head_commit") if state and state.head_commit \
            else (None, None)
        if not sha:
            repo_root = Path(workspace_root) / d.repo
            code, rev = seams.git(repo_root, "rev-parse", "--verify", "-q",
                                  f"{_remote(repo_root, d.repo)}/{d.branch}")
            sha, source = (rev.strip().splitlines()[0], "rev-parse") if code == 0 and rev.strip() \
                else (None, "unresolved")
        if not sha:
            continue                      # no cache key available; leave for a later pass
        out.append(Candidate(repo=d.repo, file=getattr(d, "queue_name", "") or d.path.name,
                             path=d.path, branch=d.branch,
                             base_branch=d.base_branch or "main", sha=sha, sha_source=source,
                             priority=getattr(d, "priority", None),
                             queue_log=tuple(getattr(d, "queue_log", ()) or ()),
                             change_class=(state.change_class if state else None)))
    return out
