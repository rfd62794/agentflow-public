"""The tobor specialist lane: `assigned_to: tobor` + a `## Specialist` section.

directive_queue_mcp.service._dispatch calls dispatch() after the remote claim
check. It returns the dispatch result dict, or None when the directive carries
no `## Specialist` section — the caller then takes the legacy `openclaw agent`
path unchanged.

The lane never spawns a CLI process: the definition's identity + task go to one
call_model callable and the answer is committed as
`docs/notes/<date>-tobor-<slug>.md` on the directive branch, then the directive
moves In progress -> Review. Budget and lane checks run before the status
write, so a refused or unconfigured job stays Approved with the reason in the
error — never launched.

Deterministic first (Robert, 2026-09-21): the summarizer runs the queue's own
`runner.diagnose_run` (which calls `diagnose_log`) on the run's log before any
model call; a known cause becomes the note directly and no model is spent.
"""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import base_backfill, config, store, worktree
from directive_queue_mcp import runner as queue_runner

from agentflow_agents import ladder, lane_records, registry, runner
from agentflow_agents.directive import specialist_request
from agentflow_agents.registry import RegistryError
from agentflow_agents.runner import RunnerError


class LaneError(Exception):
    """The specialist ran but could not deliver its note (model failure, write
    or commit failure) — the directive goes Blocked with this as the reason."""


# Specialists whose task material is task text plus a run's log tail: the
# summarizer reads a dead run's log, the verifier a finished run's.
LOG_READERS = ("summarizer", "verifier")


def dispatch(info, state, *, seams=None) -> dict | None:
    """Run the specialist a tobor directive names, or None when it names none."""
    try:
        text = info.path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    request = specialist_request(text)
    if request is None:
        return None
    name, task = request
    seams = seams or default_seams()
    repo_root = config.WORKSPACE_ROOT / info.repo
    current = store.read_state(info.path)

    # Everything up to the worktree happens before the "In progress" write: a
    # refusal at this point leaves the directive Approved with the reason in the
    # error — the job was never launched.
    try:
        definition = seams.registry(name)
    except RegistryError as exc:
        return {"error": f"specialist {name}: {exc}", "status": current.status}
    if definition.model_lane == "deterministic":
        # Tier 0 (spec D3): no model client to resolve and nothing to meter, so
        # the lane config and the budget gate are skipped - the command is the work.
        call_model = None
    else:
        try:
            call_model = seams.call_model(definition)
        except RunnerError as exc:
            return {"error": f"specialist {name}: {exc}", "status": current.status}
        except Exception as exc:  # an unreadable install config is fail-closed too
            return {"error": f"specialist {name}: cannot read install config: {exc}",
                    "status": current.status}
        refused = seams.budget_refused()
        if refused:
            return {"error": f"specialist {name}: budget refused: {refused}",
                    "status": current.status}

    # Same worktree discipline as a code-agent dispatch: the note commits on the
    # directive's own branch so Robert's checkout is never touched and Review
    # has real work to point at. A retry reuses the recorded branch.
    base = current.base_branch or store.default_branch(repo_root)
    branch = current.branch or worktree.branch_name(info.repo, info.queue_name)
    retry = bool(current.branch)
    existed = retry and store.branch_exists(repo_root, branch)
    created_worktree = False
    base_note = ""
    base_commit = None
    try:
        if not existed:
            resolved = worktree.fresh_base(repo_root, base)
            if resolved != base:
                base_note = f"; base {resolved} (local {base} differs)"
                base = resolved
            sha = store.git(repo_root, "rev-parse", "--verify", base)
            if sha.returncode == 0:
                base_commit = sha.stdout.strip()
        elif not current.base_commit:
            # A retry on an existing branch whose row predates the Base commit
            # row - the same derivation _dispatch's retry path makes, never a
            # guess and never overwriting a recorded base.
            derived, how = base_backfill.guarded(
                repo_root, current,
                base_backfill.branch_tip(repo_root, branch),
                base_backfill.target_ref(repo_root, base))
            if derived:
                base_commit = derived
                base_note = f"; base commit derived: {how}"
        workdir = worktree.create_worktree(repo_root, branch, base,
                                           config.WORKTREES_ROOT, reuse=retry)
        created_worktree = not existed
    except worktree.WorktreeError as exc:
        return {"error": str(exc), "status": current.status}

    try:
        store.update_status(
            info.path, repo_root, "In progress", "Approved", "dispatcher",
            branch=branch, base_commit=base_commit,
            note=f"dispatched tobor specialist {name} on "
                 f"{config.INSTALL_NAME or 'unconfigured'} in {workdir}{base_note}",
        )
    except store.StoreError as exc:
        if created_worktree:
            worktree.remove_worktree(repo_root, workdir, branch)
        return {"error": str(exc), "status": store.read_state(info.path).status}

    try:
        note_rel = _execute(seams, definition, info, task, workdir, call_model)
    except LaneError as exc:
        try:
            store.update_status(info.path, repo_root, "Blocked", "In progress",
                                "dispatcher", note=f"specialist {name} failed: {exc}")
        except store.StoreError:
            pass  # someone else moved it; still report the failure
        return {"error": f"specialist {name} failed: {exc}",
                "status": store.read_state(info.path).status}

    # A Review write now verifies the branch is on the remote
    # (store.remote_review_tip): the lane pushes its own note commit first — the
    # same contract a code agent's Review is held to. The push is the lane's
    # own, not a rescue of someone else's work.
    try:
        pushed = store.git(repo_root, "push", "origin", branch, timeout=worktree.FETCH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": f"could not push {branch} for the Review claim: {exc}",
                "status": store.read_state(info.path).status}
    if pushed.returncode != 0:
        detail = (pushed.stderr or pushed.stdout).strip().splitlines() or ["unknown error"]
        return {"error": f"could not push {branch} for the Review claim: {detail[-1]}",
                "status": store.read_state(info.path).status}

    try:
        new_state = store.update_status(info.path, repo_root, "Review", "In progress",
                                        "dispatcher", branch=branch,
                                        note=f"specialist {name}: {note_rel}")
    except store.StoreError as exc:
        return {"error": str(exc), "status": store.read_state(info.path).status}
    return {"repo": info.repo, "file": info.path.name, "rel": info.queue_name,
            "status": new_state.status,
            "assigned_to": new_state.assigned_to, "branch": branch, "note_path": note_rel}


def _execute(seams, definition, info, task: str, workdir: Path, call_model) -> str:
    """Produce the note (deterministic first) and commit it in the worktree.
    Returns the repo-relative note path."""
    if definition.name in LOG_READERS:
        # The log the specialist judges: explicit path in the task first, else
        # this directive's own last run record. Summarizer also short-circuits
        # on a known cause; verifier always asks — its question (does the log
        # support the report?) is not one diagnose_run answers.
        log = _log_for(info, task, seams)
        cause = seams.diagnose(info.repo, info.queue_name, log) \
            if definition.name == "summarizer" and log else None
        if cause:
            body = f"{cause} (known cause - no model asked)"
        else:
            tail = seams.read_tail(log) if log else ""
            material = task + (f"\n\nLog tail:\n{tail}" if tail else "")
            body = _model_note(definition, material, call_model, workdir,
                               seams=seams, info=info)
    else:
        body = _model_note(definition, task, call_model, workdir, seams=seams, info=info)

    slug = worktree.slugify(
        Path(info.queue_name.replace("/", "-")).stem, limit=None)
    rel = f"docs/notes/{datetime.now():%Y-%m-%d}-tobor-{slug}.md"
    path = workdir / rel
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        iso = datetime.now().isoformat(timespec="seconds")
        path.write_text(
            f"# {definition.name}: {info.repo}/{info.queue_name} ({iso})"
            " - advisory, from the specialist lane\n\n"
            f"{body}\n", encoding="utf-8")
    except OSError as exc:
        raise LaneError(f"could not write {rel}: {exc}") from exc
    staged = store.git(workdir, "add", "--", rel)
    if staged.returncode != 0:
        raise LaneError(f"could not stage {rel}: {staged.stderr.strip()}")
    # An explicit -c identity, not the install's git config: a tobor-lane commit
    # is visibly tobor's, and the write works where no user.name is configured.
    committed = store.git(
        workdir, "-c", "user.name=tobor", "-c", "user.email=tobor@agentflow.local",
        "commit", "-q", "-m", f"tobor {definition.name}: {info.repo}/{info.queue_name}",
        "--", rel)
    if committed.returncode != 0:
        raise LaneError(f"note commit failed: {committed.stderr.strip()}")
    return rel


def _model_note(definition, material: str, call_model, workdir: Path, *,
                seams=None, info=None) -> str:
    """One specialist answer. `call_model` is either a single prompt->text
    callable (one rung, the original path) or the ladder's resolved rungs
    (agentflow_agents.ladder): cheapest first, stepping up a lane only when an
    answer breaks the contract. Each rung's attempt goes to the lane record
    when the seams carry a recorder."""
    try:
        if isinstance(call_model, list):
            make_recorder = getattr(seams, "recorder", None)
            recorder = make_recorder() if make_recorder else None
            context = {}
            if info is not None:
                context = {"repo": str(info.repo), "directive": str(info.queue_name)}
            skipped = getattr(call_model, "skipped", None)
            if skipped:
                context["skipped"] = "; ".join(skipped)
            won: dict = {}
            note = ladder.run(definition, material, call_model, cwd=workdir,
                              recorder=recorder, context=context,
                              budget_refused=getattr(seams, "budget_refused", None),
                              result=won)
            if recorder is not None and won.get("id") and len(call_model) > 1:
                # Cite the attempt a later grade joins on (lane_records.record_outcome).
                note += (f"\n\n_lane {won['lane']} ({won['spec']}), "
                         f"lane record {won['id']}_")
            return note
        return runner.run(definition, material, call_model=call_model, cwd=workdir)
    except RunnerError as exc:
        raise LaneError(str(exc)) from exc


def _log_for(info, task: str, seams) -> str | None:
    """The run log a log-reading specialist judges: an explicit path in the
    task text first, else this directive's own last run record."""
    for token in task.split():
        candidate = token.strip("`'\"")
        if "/" not in candidate and "\\" not in candidate:
            continue
        path = Path(os.path.expandvars(candidate)).expanduser()
        if not path.is_absolute():
            path = config.WORKSPACE_ROOT / info.repo / path
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    run = seams.last_runs().get((info.repo.lower(), info.queue_name.lower()))
    return (run or {}).get("log") or None


# --- the machine-touching defaults; tests replace this whole namespace ---------


def _settings():
    from agentflow_loop import config as af_config
    return af_config.load()


def _budget_refused() -> str | None:
    """The refusal reason, or None when the tobor lane may spend a model call.
    An unreadable budget refuses — the gate fails closed, never open."""
    try:
        from agentflow_loop import spend
        row = spend.verdict(spend.current(_settings()), "tobor")
        if not row.get("ok", True):
            return str(row.get("reason") or "budget gate")
    except Exception as exc:
        return f"budget unreadable: {exc}"
    return None


def _call_model(definition):
    """The resolved ladder rungs for `definition` - one rung, its own lane,
    unless [agents.ladder] names a cheaper-first climb. RunnerError when no
    rung resolves, the same fail-closed refusal a single lane always gave."""
    try:
        settings = _settings()
    except Exception as exc:
        raise RunnerError(f"cannot read install config: {exc}") from exc
    rungs, _skipped = ladder.resolve(settings, definition)
    return rungs


def _recorder():
    """The lane-record writer for this install, or None (recording off, no
    state_dir, or an unreadable config - recording never blocks a lane)."""
    try:
        return lane_records.recorder_for(_settings())
    except Exception:
        return None


def _read_tail(path, n=3000) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - n))
            return handle.read().decode("utf-8", errors="replace")
    except (OSError, TypeError, ValueError):
        return ""


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(
        registry=registry.load,
        call_model=_call_model,
        recorder=_recorder,
        budget_refused=_budget_refused,
        last_runs=queue_runner.last_runs,
        diagnose=queue_runner.diagnose_run,
        read_tail=_read_tail,
    )
