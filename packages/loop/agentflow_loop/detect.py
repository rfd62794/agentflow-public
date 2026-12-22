"""No-LLM detectors: find work for Claude in the directive queue."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import inbox
from agentflow_loop.run_alive import run_alive

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def import_queue(queue_repo: Path):
    """Put the queue repo on sys.path if needed, then return its (scanner, runner) modules."""
    if str(queue_repo) not in sys.path:
        sys.path.insert(0, str(queue_repo))
    from directive_queue_mcp import runner, scanner
    return scanner, runner


def _measured_ref(repo_root: Path, branch: str) -> str:
    """The ref a directive branch's head is read from: the canonical remote's
    tracking ref, else the queue's own resolution (first remote that has it, then
    the local branch). Never the bare local ref first - a local directive/* ref
    left behind by an old worktree sits at the base commit while the remote holds
    the real tip (2026-09-26: Small_Fixes_4 pre-check "no commits beyond main"
    with 7 work commits on rfd62794)."""
    try:
        from directive_queue_mcp import config as dq_config, store
        canon = dq_config.canonical_remote_name(repo_root, repo_root.name)
        return (canon and store.canonical_ref(repo_root, canon, branch)) \
            or store.resolved_branch_ref(repo_root, branch)
    except Exception:                                                    # noqa: BLE001
        return f"refs/heads/{branch}"


def branch_head(repo_root: Path, branch: str) -> str | None:
    """Return the first 12 characters of the commit a branch resolves to, or None if git cannot resolve it."""
    result = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet",
         f"{_measured_ref(repo_root, branch)}^{{commit}}"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
    )
    return (result.stdout.strip()[:12] or None) if result.returncode == 0 else None


def _workdir(workspace: Path, repo: str, branch: str) -> Path:
    worktree = workspace / ".worktrees" / f"{repo}--{branch.split('/', 1)[-1]}"
    return worktree if worktree.is_dir() else workspace / repo


def review(directives, handled, workspace: Path, now: datetime, ok: bool, head=branch_head) -> list[dict]:
    """Build a "review" trigger for each directive in Review status whose branch head is known and not yet handled."""
    out = []
    for d in directives:
        if not (d.has_queue_block and d.explicit_status == "Review" and d.branch):
            continue
        sha = head(workspace / d.repo, d.branch)
        qname = getattr(d, "queue_name", "") or d.path.name
        key = f"review:{d.repo}/{qname}@{sha}"
        if not sha or key in handled:
            continue
        out.append(inbox.new_trigger(
            "review", now, key, ok, repo=d.repo, file=qname, path=str(d.path), branch=d.branch,
            base_branch=d.base_branch, sha=sha, workdir=str(_workdir(workspace, d.repo, d.branch)),
        ))
    return out


def exited(directives, last_runs, pid_alive, handled, now: datetime, ok: bool,
           state_dir=None) -> list[dict]:
    """Build an "exited" trigger for each In progress directive whose last run is no longer alive and not yet handled.

    Interactive claims are skipped. When state_dir is given, a resource-kill suspicion is recorded for dead runs.
    """
    from directive_queue_mcp.queue_block import interactive_claimed
    out = []
    for d in directives:
        if not (d.has_queue_block and d.explicit_status == "In progress"):
            continue
        # An interactive claim never has a run record to exit; a record left
        # behind predates the claim (a dispatch writes its own -> In progress
        # entry) and describes an older, finished attempt - never this one.
        if interactive_claimed(getattr(d, "queue_log", ()) or ()):
            continue
        from directive_queue_mcp import scanner as _qscanner
        qname = _qscanner.queue_name(d.path)
        run = last_runs.get((d.repo.lower(), qname.lower()))
        if not run:
            continue
        pid = run.get("pid")
        alive = run_alive(run, pid_check=pid_alive)      # malformed reads dead, not a crash
        if alive:
            continue
        key = f"exited:{d.repo}/{qname}@{pid}"
        if key in handled:
            continue
        # Resource-kill suspicion (Agent_Resource_Tracking item 5): a dead
        # dispatch with no exit code files its last pre-death sample under
        # exit="resource-kill-suspected". A measured exit, an already-filed
        # record or a never-sampled run each leave nothing to write.
        if state_dir is not None:
            try:
                from agentflow_loop import resource_sampler
                resource_sampler.suspected(state_dir, repo=d.repo,
                                           file=qname, pid=pid,
                                           log=run.get("log"), now=now)
            except Exception:                                        # noqa: BLE001
                pass                # suspicion is evidence; it never stalls a tick
        out.append(inbox.new_trigger(
            "exited", now, key, ok, repo=d.repo, file=qname, path=str(d.path), branch=d.branch,
            pid=pid, log=run.get("log", ""),
        ))
    return out


def triage(directives, handled, now: datetime, ok: bool, days: int) -> list[dict]:
    """Build a "triage" trigger for each directive with no queue block or status that was modified within `days` days and is not yet handled."""
    out = []
    cutoff = now - timedelta(days=days)
    for d in directives:
        if d.has_queue_block or d.explicit_status is not None:
            continue
        if datetime.fromtimestamp(d.last_modified) < cutoff:
            continue
        qname = getattr(d, "queue_name", "") or d.path.name
        key = f"triage:{d.repo}/{qname}@{int(d.last_modified)}"
        if key in handled:
            continue
        out.append(inbox.new_trigger("triage", now, key, ok, repo=d.repo,
                                     file=qname, path=str(d.path)))
    return out


def memory(handled, now: datetime, ok: bool) -> list[dict]:
    """Build a once-per-day "memory" trigger, returned only at or after 07:00 and when its daily key is not yet handled."""
    key = f"memory:{now:%Y-%m-%d}"
    if now.hour < 7 or key in handled:
        return []
    return [inbox.new_trigger("memory", now, key, ok)]
