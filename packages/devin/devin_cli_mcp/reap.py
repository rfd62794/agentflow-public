"""Cleaning up after runs, conservatively.

Two rules, both absolute: never remove a worktree holding uncommitted work, and
never remove anything belonging to a run that may still be live — its session,
its worktree, its scratch. Cleanup is the harness's job precisely because asking
an agent to delete its own .devin-scratch put a refused `rm` immediately before
the commit step and killed a finished run on 2026-09-19.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from devin_cli_mcp import config, launch, process, registry, runs

WORKTREE_ROOT = Path(r"C:\GitHub\.worktrees")
SCRATCH_DIRNAME = ".devin-scratch"


@dataclass
class Plan:
    sessions: list[str] = field(default_factory=list)
    worktrees: list[str] = field(default_factory=list)
    scratch: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def _candidate_worktrees() -> list[Path]:
    if not WORKTREE_ROOT.exists():
        return []
    return [p for p in WORKTREE_ROOT.iterdir() if p.is_dir()]


def _is_dirty(worktree: Path) -> bool:
    result = launch.run_blocking(["git", "status", "--porcelain"], worktree, timeout=60)
    return bool(result.stdout.strip()) or result.exit_code != 0


def plan() -> Plan:
    out = Plan()
    for record in runs.all_records():
        if record.state == "running" or process.pid_alive(record.pid, record.proc_started):
            if record.state in ("verified", "reported"):
                out.skipped.append(
                    f"{record.session_id}: marked {record.state} but pid "
                    f"{record.pid} is still alive"
                )
            continue
        if record.state in ("verified", "reported"):
            out.sessions.append(record.session_id)
        scratch = Path(record.worktree) / SCRATCH_DIRNAME
        if scratch.is_dir():
            out.scratch.append(str(scratch))
    for worktree in _candidate_worktrees():
        if _is_dirty(worktree):
            out.skipped.append(f"{worktree}: uncommitted changes")
            continue
        if registry.sessions_for(worktree):
            out.skipped.append(f"{worktree}: a session still references it")
            continue
        out.worktrees.append(str(worktree))
    return out


def _remove_worktree(path: Path) -> str:
    """Remove one planned orphan through git, so the owning repo's worktree
    metadata goes with the directory.

    The plan already vetted it clean and unreferenced; apply re-checks nothing
    and forces nothing — a dir that is not a linked worktree, or one git now
    refuses (dirtied since the plan ran), is reported and left for a human.
    """
    if not (path / ".git").is_file():
        return f"left {path}: not a linked worktree"
    common = launch.run_blocking(
        ["git", "rev-parse", "--git-common-dir"], path, timeout=60
    )
    if common.exit_code != 0:
        return f"could not remove {path}: {common.stdout.strip() or 'not a git worktree'}"
    gitdir = Path(common.stdout.strip().splitlines()[0])
    if not gitdir.is_absolute():
        gitdir = (path / gitdir).resolve()
    result = launch.run_blocking(
        ["git", f"--git-dir={gitdir}", "worktree", "remove", str(path)],
        path.parent, timeout=120,
    )
    if result.exit_code != 0 or path.exists():
        return f"could not remove {path}: {result.stdout.strip() or 'git left it in place'}"
    return f"removed worktree {path}"


def apply(plan_to_apply: Plan) -> list[str]:
    done: list[str] = []
    for session_id in plan_to_apply.sessions:
        result = launch.run_blocking(
            [str(config.DEVIN_CLI_PATH), "rm", session_id], Path.cwd(), timeout=60
        )
        if result.exit_code == 0:
            done.append(f"removed session {session_id}")
    for entry in plan_to_apply.worktrees:
        worktree = Path(entry)
        if worktree.is_dir():
            done.append(_remove_worktree(worktree))
    for entry in plan_to_apply.scratch:
        scratch = Path(entry)
        # only ever a .devin-scratch directory, whatever the plan was handed
        if scratch.name != SCRATCH_DIRNAME or not scratch.is_dir():
            continue
        try:
            shutil.rmtree(scratch)
        except OSError as exc:
            done.append(f"could not remove {scratch}: {exc}")
            continue
        done.append(f"removed scratch {scratch}")
    return done
