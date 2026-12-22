"""The headless run's death-classifier seam, extracted from headless.py
under the 600-line source cap: the inputs classify() consumes (log tail,
worktree facts), the queue-rule-gated actions it names, and the unknown-
record fallback. `headless` re-imports every name here, so callers and
tests keep using `headless.X`.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import config, exitwatch, queue_block, store, worktree

from agentflow_loop import death_classifier, free_ramp, refusals

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if __import__("os").name == "nt" else 0


# --- death classifier seam -------------------------------------------------
#
# Everything below is the "exited" path's classifier support: the inputs
# classify() consumes (log tail, worktree facts) are gathered here because the
# module itself has no filesystem/git access, and the actions it names land
# through the queue's own transition rules. On a miss the model path above runs
# unchanged and its diagnosis is recorded beside the inputs that produced it.


def _git(repo: Path, *args: str) -> tuple[int, str]:
    """One git call in a repo/worktree; (exit code, combined output)."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    except OSError:
        return 1, ""


def _log_tail(log_path) -> str:
    """The last precheck.LOG_TAIL_CHARS of the dead run's dispatch log; '' when unreadable."""
    try:
        text = Path(str(log_path)).read_text(encoding="utf-8", errors="replace")
    except (OSError, TypeError):
        return ""
    from agentflow_loop import precheck
    return text[-precheck.LOG_TAIL_CHARS:]


def _repo_root(directive_path: Path) -> Path | None:
    """<repo>/docs/directives/[.../]<file>.md -> <repo>; None when the path is not
    under a docs/directives/ tree (a nested row counts - rebuild/Foo.md's repo is
    the same as a top-level row's)."""
    try:
        parts = directive_path.parts
        i = parts.index("directives")
        if i < 2 or parts[i - 1] != "docs":
            return None
        return Path(*parts[:i - 1])
    except (IndexError, TypeError, ValueError):
        return None


def _default_branch_of(repo_root: Path | None) -> str:
    """The repo's own default branch via origin/HEAD (precheck._default_branch's
    resolution); 'main' when unreadable or there is no repo."""
    if repo_root is not None:
        code, out = _git(repo_root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if code == 0 and "/" in (out or ""):
            return out.strip().rsplit("/", 1)[-1]
    return "main"


def _directive_state(path: Path):
    """The directive's queue state from its own file, or None when unreadable."""
    try:
        from directive_queue_mcp import store
        return store.read_state(path)
    except Exception:
        return None


def _worktree_dir(repo: str, branch: str) -> Path | None:
    if not repo or not branch:
        return None
    try:
        from directive_queue_mcp import config as queue_config
        return queue_config.WORKTREES_ROOT / f"{repo}--{branch.split('/', 1)[-1]}"
    except Exception:
        return None


def _worktree_facts(trigger: dict) -> dict:
    """The booleans classify() reads, derived here because the module has no
    filesystem/git access of its own (precheck.py's seam pattern). Anything
    unreadable reports False - an unverifiable fact simply does not fire."""
    facts = {"uncommitted": False, "tracks_default_branch": False,
             "stale_base": False, "behind_upstream": False}
    repo = str(trigger.get("repo") or "")
    branch = str(trigger.get("branch") or "")
    directive_path = Path(str(trigger.get("path") or ""))
    state = _directive_state(directive_path)
    repo_root = _repo_root(directive_path)
    base_branch = getattr(state, "base_branch", None) or _default_branch_of(repo_root)
    worktree = _worktree_dir(repo, branch)
    if worktree is not None and worktree.is_dir():
        code, out = _git(worktree, "status", "--porcelain")
        facts["uncommitted"] = code == 0 and bool(out.strip())
        code, out = _git(worktree, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        upstream = out.strip() if code == 0 else ""
        # e.g. "origin/main": the run's branch is stale-tracked when its upstream
        # is the default branch rather than its own directive/<slug> remote.
        if upstream and "/" in upstream:
            facts["tracks_default_branch"] = upstream.split("/", 1)[1] == base_branch
        code, out = _git(worktree, "rev-list", "--left-right", "--count", "HEAD...@{u}")
        parts = out.split() if code == 0 else []
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            facts["behind_upstream"] = int(parts[1]) > 0
    base_commit = getattr(state, "base_commit", None)
    if base_commit and repo_root is not None:
        # merge-base --is-ancestor exits 1 only when the recorded base really is
        # no longer an ancestor of the base tip (a rebased or force-pushed base);
        # any other failure is unreadable, not stale.
        for ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
            code, _out = _git(repo_root, "rev-parse", "--verify", "--quiet", ref)
            if code != 0:
                continue
            code, _out = _git(repo_root, "merge-base", "--is-ancestor", base_commit, ref)
            facts["stale_base"] = code == 1
            break
    return facts


def _death_inputs(trigger: dict) -> tuple[str, dict]:
    """The log tail + worktree facts classify() consumes, computed once per
    exited trigger so an unclassified death's record shows the same inputs."""
    return _log_tail(trigger.get("log")), _worktree_facts(trigger)


def _death_dir() -> Path:
    """Where the death records live: beside runs.jsonl in the queue's dispatch-log dir."""
    from directive_queue_mcp import config as queue_config
    return Path(queue_config.DISPATCH_LOG_DIR)


def _exit_extra(log_path) -> dict | None:
    """The dead run's <log>.exit.json, when the exit watcher wrote one - the
    additive fields record_death merges into its death_events line (exit_code,
    exited_at, peak_working_set_mb, free_ram_gb_at_death). Best-effort: a
    missing/unreadable record or an unimportable queue package is None."""
    try:
        from directive_queue_mcp import exitwatch
        record = exitwatch.load_exit(log_path)
    except Exception:                                                    # noqa: BLE001
        return None
    return dict(record) if isinstance(record, dict) else None


def _set_status(repo: str, file: str, status: str, expected: str | None,
                *, note: str | None = None, assigned_to: str | None = None) -> dict:
    """The queue write a classified death applies. Actor is agentflow-tick: the
    same identity the tick's own set_status calls use, and the only one whose
    Blocked -> Queued edge exists (the auto-retry marker)."""
    from directive_queue_mcp import service
    return service.set_status(repo, file, status, expected, assigned_to=assigned_to,
                              note=note, actor="agentflow-tick")


def _requeues_used(repo: str, file: str, limit_death: bool = False) -> int:
    """How many classifier requeues this directive has already spent, read from
    death_events.jsonl - Policy.max_requeues is per directive, lifetime.
    lane_limit requeues are counted on their own, apart from every other cause."""
    try:
        lines = (_death_dir() / "death_events.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    used = 0
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if (str(record.get("repo")) == repo and str(record.get("directive")) == file
                and record.get("action") == "requeue"
                and (record.get("signature") == "lane_limit") == limit_death):
            used += 1
    return used


def _sibling_assignee(trigger: dict) -> str | None:
    """The host-scoped assignee naming the OTHER install, for reroute_install.

    Derived from the directive's own queue state: 'devin' was dispatched 'on
    tower-b', so a reroute names 'devin-laptop'. None when nothing names a
    sibling - the directive then just blocks for a human to reroute.
    """
    try:
        from directive_queue_mcp import queue_block
    except Exception:
        return None
    state = _directive_state(Path(str(trigger.get("path") or "")))
    if state is None:
        return None
    current = str(state.assigned_to or "")
    prefix = current.split("-", 1)[0] if current else ""
    if not prefix:
        return None
    installs = {}                                   # install -> {agent prefix: assignee}
    for assignee, install in queue_block.HOST_SCOPED.items():
        installs.setdefault(install, {})[assignee.split("-", 1)[0]] = assignee
    # Which install ran it: a scoped assignee names it directly; an unscoped one
    # is read back from the dispatch note ("dispatched devin-tower on tower-b").
    install = queue_block.HOST_SCOPED.get(current)
    if install is None:
        for entry in reversed(list(state.log or ())):
            match = re.search(r"\bon\s+(\S+)", entry)
            if match and match.group(1).rstrip(";,.") in installs:
                install = match.group(1).rstrip(";,.")
                break
    if install is None:
        return None
    sibling = next((i for i in installs if i != install), None)
    return installs.get(sibling, {}).get(prefix) if sibling else None


def _salvage(trigger: dict) -> str | None:
    """Commit the dead run's uncommitted worktree work before its directive
    moves on - tick._salvage_dead_worktree's mechanism (handoff._commit_wip, and
    dead_run_wip's checkpoint push of the worktree HEAD to wip/<slug>). Returns
    the salvaged commit sha for the note, or None: a clean tree, a missing
    worktree or a failed save all read as nothing salvaged."""
    repo = str(trigger.get("repo") or "")
    branch = str(trigger.get("branch") or "")
    file = str(trigger.get("file") or Path(str(trigger.get("path") or "")).name)
    if not repo or not branch:
        return None
    try:
        from agentflow_loop import tick as tick_mod
        from directive_queue_mcp import config as queue_config
        settings = SimpleNamespace(workspace=queue_config.WORKSPACE_ROOT)
        return tick_mod._salvage_dead_worktree(settings, repo, file, branch, datetime.now())
    except Exception:
        return None


def _requeue(repo: str, file: str, note: str, *, assigned_to: str | None = None) -> str:
    """Blocked -> Queued -> Approved under the tick's auto-retry marker - the
    one once-per-directive edge the queue gives agentflow-tick
    (queue_block._auto_retry). A refused edge just stops where the last good
    write landed; a spent marker means the directive stays Blocked."""
    from directive_queue_mcp import queue_block
    blocked = _set_status(repo, file, "Blocked", "In progress", note=note)
    if "error" in blocked:
        return f"block refused: {blocked['error']}"
    marker = f"{queue_block.AUTO_RETRY_MARKER} {note}"
    queued = _set_status(repo, file, "Queued", "Blocked", note=marker, assigned_to=assigned_to)
    if "error" in queued:
        return f"blocked (requeue refused: {queued['error']})"
    approved = _set_status(repo, file, "Approved", "Queued", note=marker)
    if "error" in approved:
        return f"queued (approve refused: {approved['error']})"
    return "requeued" + (f" to {assigned_to}" if assigned_to else "")


def _gate_retry_veto(trigger: dict, repo: str, file: str) -> str | None:
    """The veto a requeue/reroute must honour (Dispatch_Permission_Policy
    WP3): the run record carries `gate_rejected` and the policy answer is
    unchanged since - a retry dies at the same gate. Returns the stamped
    tool name to put in the Blocked note, or None to proceed."""
    try:
        from directive_queue_mcp import permission_policy, runner as _dq_runner
        rec = _dq_runner.last_runs().get((repo.lower(), str(file).lower()))
        if not rec or not rec.get("gate_rejected"):
            return None
        try:
            text = Path(str(trigger.get("path") or "")).read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if permission_policy.retry_allowed_after_gate(rec, text):
            return None
        return str(rec["gate_rejected"])
    except Exception:                                                    # noqa: BLE001
        return None


def _apply_death_action(trigger: dict, policy, repo: str, file: str, note: str) -> str:
    """Land the directive where the policy says, through the queue's own rules.
    Every write fails closed - a refused transition stops where the last good
    write landed rather than forcing anything."""
    if policy.action in ("requeue", "reroute_install"):
        veto = _gate_retry_veto(trigger, repo, file)
        if veto:
            _set_status(repo, file, "Blocked", "In progress",
                        note=f"{note}; gate_rejected: {veto} on the last run - "
                             "not retried under the same mode/grants")
            return "blocked (gate_rejected, not retried)"
    if policy.limit_death:
        sha = _salvage(trigger)          # None on a clean tree
        if sha:
            note = f"{note}; salvaged WIP {sha}"
    if policy.action == "salvage_wip":
        sha = _salvage(trigger)
        if sha:
            note = f"{note}; salvaged WIP {sha}"
        _set_status(repo, file, "Blocked", "In progress", note=note)
        return "blocked" + (f", WIP salvaged at {sha}" if sha else "")
    if policy.action == "block_human":
        _set_status(repo, file, "Blocked", "In progress", note=note)
        return "blocked"
    if policy.action == "requeue":
        used = (_requeues_used(repo, file, True) if policy.limit_death
                else _requeues_used(repo, file))
        if used >= policy.max_requeues:
            _set_status(repo, file, "Blocked", "In progress",
                        note=f"{note}; requeue cap {policy.max_requeues} spent")
            return "blocked (requeue cap spent)"
        return _requeue(repo, file, note)
    if policy.action == "reroute_install":
        sibling = _sibling_assignee(trigger)
        if sibling is None:
            _set_status(repo, file, "Blocked", "In progress", note=note)
            return "blocked (no sibling install to reroute to)"
        return _requeue(repo, file, note, assigned_to=sibling)
    return f"no handler for action {policy.action!r}"


def _classified_death(trigger: dict, log_tail: str, facts: dict) -> tuple[dict, str] | None:
    """Classify an "exited" trigger's death and apply the policy without a model
    call; None leaves today's `claude -p` path untouched.

    On a hit, returns the (result, raw) pair run() would have returned: `result`
    is the contract shape act.apply() already reads (a summary, no status_change
    - the status write already happened through the queue's own rules), `raw` a
    one-line record of what code decided."""
    from agentflow_loop import death_classifier
    from directive_queue_mcp import lane_deaths
    facts = {**facts, **lane_deaths.facts(trigger.get("log"), str(trigger.get("repo") or ""),
                                          str(trigger.get("file") or ""))}
    signature = death_classifier.classify(log_tail, facts)
    if signature is None:
        try:
            # Free_Lane_Ramp: at blocked-classify's autonomous stage the free
            # label replaces this paid `claude -p` fallback; below it, None.
            from agentflow_loop import free_ramp
            return free_ramp.handled_unknown(trigger, (log_tail, facts))
        except Exception:
            return None
    policy = death_classifier.action_for(signature)
    repo = str(trigger.get("repo") or "")
    file = str(trigger.get("file") or Path(str(trigger.get("path") or "")).name)
    note = policy.note_template.format(reason=signature.name)
    if signature.name == "refused_confirmation":
        note = refusals.evidence_note(repo, file, note)
        # WP3: stamp the run record so the sweep's retry gate and doctor can
        # read the gate death off the record itself, not the log again.
        try:
            from directive_queue_mcp import runner as _dq_runner
            rec = _dq_runner.last_runs().get((repo.lower(), str(file).lower()))
            if rec:
                tool = _dq_runner.gate_rejection(trigger.get("log")) \
                    or "a tool call"
                _dq_runner.mark_gate_rejected(rec, tool)
        except Exception:                                                # noqa: BLE001
            pass
    outcome = _apply_death_action(trigger, policy, repo, file, note)
    death_classifier.record_death(_death_dir() / "death_events.jsonl",
                                  repo=repo, directive=file, signature=signature, policy=policy,
                                  extra=_exit_extra(trigger.get("log")))
    # Every classified death: a run that died another way may still have
    # refused calls earlier in its log worth recording.
    refusals.record(repo, file, trigger.get("log"))
    summary = f"{note}; {outcome}"
    return {"summary": summary}, f"death-classifier: {signature.name} -> {policy.action} ({outcome})"


def _record_unknown(trigger: dict, parsed: dict, death_inputs) -> None:
    """The model fallback's one-line diagnosis, logged beside the log tail and
    facts that produced it (unknown_signatures.jsonl). This directive only
    writes the record - promoting a repeated unknown into a seed signature is a
    human/Claude decision, never automatic."""
    try:
        from agentflow_loop import death_classifier, free_ramp
        log_tail, facts = death_inputs if death_inputs is not None else _death_inputs(trigger)
        repo = str(trigger.get("repo") or "")
        file = str(trigger.get("file") or Path(str(trigger.get("path") or "")).name)
        death_classifier.record_unknown(
            _death_dir() / "unknown_signatures.jsonl",
            repo=repo, directive=file,
            diagnosis=str(parsed.get("summary") or ""),
            log_tail=log_tail, facts=facts,
            # The free lane's label rides as evidence at blocked-classify
            # gated+ (Free_Lane_Ramp); None at advisory.
            free_hint=free_ramp.unknown_hint(repo, file))
    except Exception:
        pass                   # the record is advisory; never fail a dead run's handling over it


def _envelope(text: str) -> dict | None:
    """The `--output-format json` envelope, or None if the CLI printed plain text instead."""
    text = text or ""
    start = text.find("{")
    while start != -1:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            start = text.find("{", start + 1)
            continue
        if isinstance(data, dict) and "result" in data and "session_id" in data:
            return data
        start = text.find("{", start + 1)
    return None
