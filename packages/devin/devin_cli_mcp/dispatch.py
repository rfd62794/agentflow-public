"""Starting a supervised run.

Order is deliberate: everything that can refuse happens before anything is
launched. A dispatch that fails leaves no process, no branch litter and no run
record claiming work is under way.

The session id is not known until Devin creates it, so the record is written under
a provisional slug and renamed once the real session appears. That is why the
supervisor tolerates a record whose session is not yet in the database.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from devin_cli_mcp import (
    config, launch, preflight, process, prompt, registry, rules, runs, verify,
)
from devin_cli_mcp.adapters import devin


@dataclass
class DispatchResult:
    ok: bool
    session_id: str | None = None
    pid: int | None = None
    failures: list[str] = field(default_factory=list)


def dispatch(
    repo: str,
    directive_path: Path,
    worktree: Path,
    branch: str | None,
    model: str | None = None,
) -> DispatchResult:
    try:
        directive_text = directive_path.read_text(encoding="utf-8")
    except OSError as exc:
        return DispatchResult(ok=False, failures=[f"cannot read {directive_path}: {exc}"])

    check = verify.check_command(directive_text)
    outputs = verify.output_paths(directive_text)
    report = preflight.check(worktree, check, output_paths=outputs)
    if not report.ok:
        return DispatchResult(ok=False, failures=report.failures)

    slug = f"{repo}-{directive_path.stem}".lower()
    try:
        devin_config = devin.write_config(
            Path(config.STATE_DIR) / "configs" / f"{slug}.json", worktree
        )
    except devin.ConfigError as exc:
        return DispatchResult(ok=False, failures=[str(exc)])

    rules.write_rules(worktree)
    text = prompt.build(directive_path, repo, directive_path.name, branch, worktree)
    prompt_file = prompt.write(text, slug)
    export = Path(config.EXPORTS_DIR) / f"{slug}.md"
    # The CLI's --export writes this path itself and fails with "os error 3" when
    # the dir is missing - every dir the harness hands the CLI is created here.
    export.parent.mkdir(parents=True, exist_ok=True)
    log = Path(config.LOGS_DIR) / f"{slug}.log"
    effective_model = model or config.DEFAULT_MODEL or None
    argv = devin.build_argv(prompt_file, devin_config, effective_model, export)

    # Reaping deliberately leaves old worktrees in place, so sessions_for may
    # already hold a previous run's session. Bind only to a session that did not
    # exist before this launch; a reused worktree must never bind the new run
    # record to the old session's activity and refusals.
    before = {s.id for s in registry.sessions_for(worktree)}
    try:
        pid = launch.launch_detached(argv, worktree, log)
    except launch.LaunchError as exc:
        return DispatchResult(ok=False, failures=[str(exc)])

    record = supervise_launched(
        repo, directive_path, worktree, branch, pid, log,
        before_sessions=before, model=effective_model,
    )

    return DispatchResult(ok=True, session_id=record.session_id, pid=pid)


def supervise_launched(
    repo: str,
    directive_path: Path,
    worktree: Path,
    branch: str | None,
    pid: int,
    log_path: Path,
    *,
    before_sessions: set[str],
    model: str | None = None,
    devin_config: Path | None = None,
    agent_id: str | None = None,
) -> runs.RunRecord:
    """Adopt a Devin process that is already running.

    The queue launches its own dispatches and calls this afterward; dispatch()
    uses it for the post-launch half of its own flow. Either way the work is
    the same: bind the freshest session that postdates the launch (the record
    stays under its slug until one appears), write the run record, spawn the
    detached watcher.

    `before_sessions` is the worktree's session ids captured before the process
    started — the caller must take that snapshot itself, because by the time
    this runs the new session may already exist.

    `agent_id` is the queue-dispatched run's own ULID when one was minted —
    it is what silver's agent_id -> RunRecord -> session_id join reads; an
    interactive dispatch() leaves it None.

    An unsupervised run is worse than a supervised one — but killing a healthy
    run to report a supervisor failure is worse still, so a watcher that cannot
    launch leaves the run going and the record says it is unsupervised.
    """
    slug = f"{repo}-{directive_path.stem}".lower()
    fresh = [s for s in registry.sessions_for(worktree) if s.id not in before_sessions]
    session_id = fresh[0].id if fresh else slug

    try:
        # The resource sampler, same supervision posture as the run watcher:
        # this process exits in seconds, so the watch is its own detached
        # process (a thread would die with us). No agentflow_loop import -
        # devin_cli_mcp may not edge into it; the detached -m resolves the
        # install's state dir itself.
        launch.launch_detached(
            [sys.executable, "-m", "agentflow_loop.resource_sampler",
             "--pid", str(pid), "--kind", "devin",
             "--repo", repo, "--file", directive_path.name,
             "--log", str(log_path)],
            worktree, Path(config.LOGS_DIR) / f"{slug}-sampler.log")
    except Exception:                                                    # noqa: BLE001
        pass                    # the sampler never blocks or breaks a dispatch

    record = runs.RunRecord(
        session_id=session_id,
        repo=repo,
        directive=directive_path.name,
        worktree=str(worktree),
        branch=branch,
        model=model,
        pid=pid,
        proc_started=process.process_started(pid),
        started=datetime.now().isoformat(timespec="seconds"),
        state="running",
        last_activity=datetime.now().isoformat(timespec="seconds"),
        pre_launch_sessions=sorted(before_sessions),
        slug=slug,
        agent_id=agent_id,
        log=str(log_path),
        export=str(Path(config.EXPORTS_DIR) / f"{slug}.md"),
        devin_config=str(devin_config) if devin_config else None,
    )
    runs.save(record)

    # Supervision must outlive the session that started it, so the watcher is
    # its own detached process.
    watch_argv = [
        sys.executable, "-m", "devin_cli_mcp.cli", "watch",
        "--session", session_id, "--directive", str(directive_path),
    ]
    try:
        launch.launch_detached(
            watch_argv, worktree, Path(config.LOGS_DIR) / f"{slug}-watch.log"
        )
    except launch.LaunchError as exc:
        record.note = f"running unsupervised: supervisor could not launch ({exc})"
        runs.save(record)

    return record
