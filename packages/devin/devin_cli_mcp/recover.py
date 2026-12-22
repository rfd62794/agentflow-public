"""Resuming a run that stopped, at most twice.

The cap is the safety property, not a convenience. An uncapped self-healing
supervisor is how a run spends credits all night against a command it will never
be permitted to execute. Two attempts covers a transient refusal; a third means
the directive or the rules are wrong, which is a human's problem.

Recovery never widens permission rules to get past a refusal. Changing what a
headless agent may execute has a blast radius, and that decision is Robert's.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from devin_cli_mcp import config, launch, process, prompt, rejection_resume, runs
from devin_cli_mcp.adapters import devin

# The tools that write files; a refusal of one carries a path, not a command.
_WRITE_TOOL = re.compile(
    r"^(write|edit|str_replace|create|notebook_edit)\s+(?P<target>.+)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Outcome:
    resumed: bool
    pid: int | None
    reason: str



def _declared_needs(record) -> list[str]:
    """The directive's CURRENT `## Sandbox needs` rules, minus staging-only
    Copy()/Download() forms, each re-vetted: the same filter a fresh dispatch
    applies before write_devin_config. Reads docs/directives/<record.directive>
    under the queue's WORKSPACE_ROOT/<record.repo>. Never raises: an unreadable
    directive is [], and a rule validate() refuses is dropped one rule at a
    time (a bad declaration never widens the resume)."""
    try:
        from directive_queue_mcp import config as queue_config, sandbox
    except ImportError:
        return []
    try:
        path = (Path(queue_config.WORKSPACE_ROOT) / record.repo
                / "docs" / "directives" / record.directive)
        text = path.read_text(encoding="utf-8")
        needs = sandbox.parse_needs(text)
    except Exception:
        return []
    kept = [rule for rule in needs.rules
            if sandbox.copy_target(rule) is None
            and sandbox.download_url(rule) is None]
    out = []
    for rule in kept:
        try:
            if not sandbox.validate([rule]):
                out.append(rule)
        except Exception:
            continue
    return out


def _with_declared_needs(original: Path, declared: list[str], dest: Path) -> Path:
    """The original launch config plus the grants it lacks, written to `dest`
    (a separate `<slug>-resume.json` under STATE_DIR/configs; the launch config
    is never rewritten). Returns `original` unchanged when there is nothing to
    add or on any failure."""
    try:
        raw = json.loads(Path(original).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return Path(original)
        perms = raw.setdefault("permissions", {})
        if not isinstance(perms, dict):
            perms = raw["permissions"] = {}
        allow = perms.setdefault("allow", [])
        if not isinstance(allow, list):
            allow = perms["allow"] = []
        added = 0
        for rule in declared:
            if rule not in allow:
                allow.append(rule)
                added += 1
        if not added:
            return Path(original)
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        return Path(dest)
    except Exception:
        return Path(original)


def _resume_config(record) -> Path | None:
    """The permissions a resumed run gets: those it was launched with, plus the
    directive's re-vetted declared Sandbox needs.

    Without --config a resumed `devin -p` has no allow rules at all, so it refuses its own
    test runs and queue calls and burns the resume cap (2026-09-22, both roadmap runs).
    Fall back to a freshly composed config for the worktree when the original is gone.

    The fallback is the queue's own run config when the queue package is installed: the
    same rules a queue dispatch launches with, including the literal push grant for the
    run's own directive/* branch. The adapter's plain config has no push grant, so a run
    resumed on it finished its work and then had `git push -u origin <branch>` refused
    until the resume cap ran out (2026-09-22/23: eight runs, the top refusal in
    `agentflow eval failures --cause refused`). The directive's declared Sandbox needs
    are re-read from the directive and re-vetted on each resume, so a grant a human
    pasted in since launch rides along instead of the resume hitting the same wall.
    """
    declared = _declared_needs(record)
    if record.devin_config and Path(record.devin_config).exists():
        if not declared:
            return Path(record.devin_config)
        dest = (Path(config.STATE_DIR) / "configs"
                / f"{record.slug or record.session_id}-resume.json")
        return _with_declared_needs(Path(record.devin_config), declared, dest)
    path = Path(config.STATE_DIR) / "configs" / f"{record.slug or record.session_id}.json"
    try:
        from directive_queue_mcp import runner as queue_runner
    except ImportError:
        queue_runner = None
    try:
        if queue_runner is not None:
            return queue_runner.write_devin_config(
                path, Path(record.worktree), branch=record.branch,
                extra_allow=declared)
        return devin.write_config(path, Path(record.worktree))
    except Exception:
        return None

def _write_target_outside(described: str, worktree: str) -> str | None:
    """The target path when `described` is a write-type call landing outside the
    worktree — the exact failure a run retried four times before dying."""
    match = _WRITE_TOOL.match(described.strip())
    if not match:
        return None
    raw = match.group("target").strip().strip('"')
    target = Path(raw)
    if not target.is_absolute():
        return None
    norm_target = os.path.normpath(str(target)).lower()
    norm_wt = os.path.normpath(worktree).lower()
    if norm_target == norm_wt or norm_target.startswith(norm_wt + os.sep):
        return None
    return raw


def nudge_text(refused_command: str | None, worktree: str | None = None) -> str:
    quoted = refused_command or "a command the harness could not identify"
    parts = [
        "Your previous action was rejected and the run stopped. The refused "
        f"action was: {quoted}",
        "Run shell commands one at a time: no && or ; chains, no $(...), no "
        "heredocs. Commit with a plain single-line git commit -m message. If the "
        "task genuinely cannot be done under that constraint, stop and call "
        "set_directive_status with status='Blocked' and the reason in note.",
    ]
    if worktree:
        outside = _write_target_outside(quoted, worktree)
        if outside:
            parts.append(
                f"The refused write targeted {outside}, which is outside your "
                "worktree. Write only inside the worktree; scratch files go in "
                ".devin-scratch/ inside the worktree, never in TEMP or anywhere "
                "else outside it."
            )
    parts.append("Continue the directive from where you left off.")
    return "\n\n".join(parts)


def restart_text(state: str, worktree: str | None = None) -> str:
    """The resume prompt for a run that stopped without a refusal (it went quiet, or its
    process ended before it reported). Its last step is often a commit or a push whose hook
    was still running, so it must check what landed before redoing anything."""
    why = ("went quiet and was restarted" if state == "stalled"
           else "ended before it reported a status")
    return "\n\n".join([
        f"Your previous run {why}. Nothing was refused.",
        "First check where your work stands, one command at a time: `git status`, then "
        "`git log -1 --oneline`, then `git log -1 --oneline origin/<your branch>` (it fails "
        "when the branch was never pushed). Commit anything uncommitted with a plain "
        "single-line git commit -m message, and push with `git push -u origin <your "
        "branch>` when origin does not have your last commit. A pre-push hook may run the "
        "repo's full test suite and take several minutes: wait for it.",
        "Then report the directive's status (Review with the branch, or Blocked with the "
        "reason in note). Do not redo work that is already committed.",
    ])


def _prompt_for(record: runs.RunRecord) -> str:
    """By this leg's verdict (record.state), not by a refused_command an earlier leg left."""
    if record.state in ("stalled", "exited_unreported", "work_uncommitted"):
        return restart_text(record.state, record.worktree)
    text = nudge_text(record.refused_command, worktree=record.worktree)
    if record.refused_command:
        text += "\n\n" + rejection_resume.rejection_text(record.refused_command)
    return text


def exhausted(record: runs.RunRecord) -> bool:
    """True when the record's next attempt() would give up - the watch loop's
    exit test. A rejection leg caps on rejection_resumes; every other state on
    the shared resumes cap."""
    if rejection_resume.is_sandbox_rejection(record.state, record.refused_command):
        return record.rejection_resumes >= rejection_resume.MAX_REJECTION_RESUMES
    return record.resumes >= config.MAX_RESUMES


def attempt(record: runs.RunRecord) -> Outcome:
    # Read BEFORE the `stopped = record.state` snapshot below: a sandbox
    # rejection spends its own counter, not the shared resume cap.
    rejection = rejection_resume.is_sandbox_rejection(record.state, record.refused_command)
    if rejection:
        capped = record.rejection_resumes >= rejection_resume.MAX_REJECTION_RESUMES
        cap_reason = (f"rejection resume cap reached ({record.rejection_resumes}/"
                      f"{rejection_resume.MAX_REJECTION_RESUMES})")
    else:
        capped = record.resumes >= config.MAX_RESUMES
        cap_reason = f"resume cap reached ({record.resumes}/{config.MAX_RESUMES})"
    if capped:
        # Giving up used to leave the run's process alive: on 2026-09-22 a run
        # Blocked at the cap held a devin.exe (and its slot) for 18 minutes after
        # the harness stopped watching it. Reap the recorded pid's tree — it is
        # the process this harness launched, never anything else.
        process.kill_tree(record.pid or 0)
        return Outcome(resumed=False, pid=None, reason=cap_reason)

    stopped = record.state                   # this leg's verdict, before the resume resets it
    prompt_file = prompt.write(_prompt_for(record), f"{record.session_id}-resume")
    export = Path(config.EXPORTS_DIR) / f"{record.session_id}.md"
    # Same as dispatch: the CLI's --export fails with "os error 3" on a missing dir.
    export.parent.mkdir(parents=True, exist_ok=True)
    log = Path(config.LOGS_DIR) / f"{record.session_id}-resume{record.resumes + 1}.log"
    argv = devin.build_argv(
        prompt_file=prompt_file,
        devin_config=_resume_config(record),
        model=record.model,
        export_path=export,
        resume_session=record.session_id,
    )
    try:
        pid = launch.launch_detached(argv, Path(record.worktree), log)
    except launch.LaunchError as exc:
        # "Could not launch" is still giving up: reap the dead-again run's tree so
        # it does not keep running against a directive the queue will mark Blocked.
        process.kill_tree(record.pid or 0)
        return Outcome(resumed=False, pid=None, reason=f"resume could not launch: {exc}")

    record.pid = pid
    record.proc_started = process.process_started(pid)
    record.state = "running"
    # spent.py and agentflow_budget.devin.usage() both measure a run's elapsed
    # time as (mtime of record.log) - (record.started). A resume launches
    # against a brand-new log file (`log`, above) but this field used to stay
    # on the original leg's log - a run that kept working for real minutes
    # under the new file was billed against the OLD file's frozen mtime,
    # reading as ~0 minutes even though it pushed commits (2026-09-25:
    # Unattended_Devin_Refusals, laptop 10:18 - 0-byte dispatch log, "devin 0
    # min", real run ~8 min).
    record.log = str(log)
    record.last_activity = datetime.now().isoformat(timespec="seconds")
    if rejection:
        record.rejection_resumes += 1
        record.note = (f"resumed after refusal (rejection {record.rejection_resumes}/"
                       f"{rejection_resume.MAX_REJECTION_RESUMES}; resume cap untouched)")
    else:
        record.resumes += 1
        what = stopped.replace("_", " ") if stopped in (
            "stalled", "exited_unreported", "work_uncommitted") else "refusal"
        record.note = f"resumed after {what} ({record.resumes}/{config.MAX_RESUMES})"
    runs.save(record)
    # A resumed leg is a new pid over a new log, so it needs its own exit
    # watcher keyed to this leg's log (<log>.exit.json) - same rule as the
    # queue's dispatch-side watcher, guarded for a standalone install.
    try:
        from directive_queue_mcp import exitwatch
    except ImportError:
        exitwatch = None
    if exitwatch is not None:
        try:
            exitwatch.spawn(pid, log)
        except Exception:                                            # noqa: BLE001
            pass                            # the watcher is evidence, never a gate
    return Outcome(resumed=True, pid=pid, reason=record.note)
