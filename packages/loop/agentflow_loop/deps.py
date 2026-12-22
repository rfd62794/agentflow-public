"""The real queue and agent calls the tick uses. Tests replace this whole namespace."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import config as queue_config, gates, ids, queue_block, runner, scanner, service, store

from agentflow_loop import accounts, detect, headless
from agentflow_loop.pulse import _git
from agentflow_loop.config import REPO_ROOT

ACTOR = "agentflow-tick"
MODEL = "sonnet"
HEADLESS_TIMEOUT_S = 600


def _dispatch_model(settings) -> str:
    """Spec L7: a dispatched Claude run rides the Opus tier while the 7-day
    window is under opus_ceiling and the opus family window (once observed) is
    under weekly_reserve; past those it drops to Sonnet. Without a [budget]
    section - or on any read failure - the historical default stands."""
    if not getattr(settings, "budget", None):
        return MODEL
    try:
        from agentflow_budget import policy as budget_policy
        from agentflow_loop import spend
        # latest() is the dispatch path's stale-ok read: None (missing,
        # unreadable or bound-expired picture) keeps the unreadable-source
        # fallback, the historical MODEL default.
        picture = spend.latest(settings)
        return MODEL if picture is None else budget_policy.claude_model(picture, settings)
    except Exception:
        return MODEL


def _log(settings, line: str) -> None:
    """One line on the tick's own log; a write failure never eats the run."""
    try:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        with open(settings.log_file, "a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
    except Exception:                                                # noqa: BLE001
        pass


def _smart_ceilings(settings) -> dict | None:
    """smart_ceilings' {(model, step): tokens} when [context] smart_size is on,
    else None - a ledger read failure keeps the configured cap, never a tighter one."""
    if not getattr(getattr(settings, "context", None), "smart_size", False):
        return None
    try:
        from agentflow_budget import context as budget_context
        from agentflow_budget import store as budget_store
        state = budget_store.load(settings.state_dir / "budget.json")
        return budget_context.smart_ceilings(state, registry=ids.registry(settings.state_dir))
    except Exception:                                                # noqa: BLE001
        return None


def _headless_work_id(trig: dict, task: str) -> str:
    """The work bucket a headless run's context tokens charge to: the directive's
    slug when the trigger names one (tokens_by_work joins the scorecard on it),
    else the trigger's task string."""
    repo, file = trig.get("repo"), trig.get("file")
    if repo and file:
        try:
            from agentflow_budget import lineage
            return lineage.directive_slug(str(repo), str(file))
        except Exception:                                            # noqa: BLE001
            pass
    return task


def default(settings, ledger) -> SimpleNamespace:
    def run_headless(trig: dict):
        from agentflow_loop import context
        harness = str(trig.get("harness") or "claude")
        cwd = Path(trig.get("workdir") or settings.workspace)
        run_cwd = cwd if cwd.is_dir() else settings.workspace
        # The ledger groups spend by this string, so it names the directive, not just the kind.
        target = "/".join(x for x in (trig.get("repo"), trig.get("file")) if x)
        task = f"{trig['kind']}:{target}" if target else trig["kind"]
        model = trig.get("model") or _dispatch_model(settings)
        if harness == "devin":
            # The read-only review roles run through `devin -p` under their own
            # role-scoped config: no Write() grant, no push grant, no queue
            # writes - the verdict travels back over stdout (fenced json) and
            # the lane stores it. trig["model"] is a claude slug; the devin
            # run rides this install's cheap lane instead.
            conn = runner.write_devin_config(
                settings.state_dir / "agentflow-devin-review.json",
                repo_root=run_cwd,
                extra_env={"AGENTFLOW_CONFIG": str(settings.source)},
                rules=(queue_config.READONLY_ALLOW_RULES,
                       queue_config.DEVIN_DENY_RULES + queue_config.READONLY_EXTRA_DENY_RULES))
            cli = getattr(settings, "devin_cli", None) or queue_config.devin_cli_path() or "devin"
            # The lane slugs come from THIS install's toml, not the ambient env:
            # a tick without AGENTFLOW_CONFIG exported must still not hand
            # `devin --model` a claude slug.
            _cfg_env = {"AGENTFLOW_CONFIG": str(settings.source)}
            model = (queue_config.cheap_model(_cfg_env)
                     or queue_config.default_model(_cfg_env) or model)
        else:
            conn = headless.write_mcp_config(
                settings.state_dir / "agentflow-mcp.json", REPO_ROOT, settings.workspace,
                settings.memory_sse,
                actor=ACTOR, extra_env={"AGENTFLOW_CONFIG": str(settings.source)},
                memory_mcp=settings.memory_mcp)
            cli = settings.claude_cli
        # The context cap: --max-turns for a claude launcher, reported-only
        # otherwise; Smart Size may tighten it per (model, step kind).
        report = []
        turns = context.subagent_turns(settings, model=str(model), step=str(trig.get("kind") or ""),
                                     smart=_smart_ceilings(settings), report=report)
        for line in report:
            _log(settings, f"headless {task}: {line}")
        # The run's own agent identity: the child env carries it (ids.child_env)
        # and the transcript's session id registers against it after the run.
        work_id = _headless_work_id(trig, task)
        env = accounts.child_env(settings)
        parent = ids.current(env, actor=ACTOR, work_id=work_id)
        env.update(ids.child_env(parent, actor=ACTOR, work_id=work_id))
        seen = {}
        result, raw = headless.run(cli, headless.build_prompt(trig), conn,
                                   model, run_cwd, HEADLESS_TIMEOUT_S,
                                   task=task, ledger=ledger, env=env, max_turns=turns,
                                   harness=harness, on_envelope=seen.update)
        headless.register_session(settings.state_dir, seen, parent=parent,
                                  kind=str(trig.get("kind") or ""), model=str(model),
                                  install=str(getattr(settings, "name", "") or ""))
        return result, raw

    def set_status(repo, file, status, expected, *, assigned_to=None, branch=None, note=None):
        return service.set_status(repo, file, status, expected, assigned_to=assigned_to, branch=branch,
                                  note=note, actor=ACTOR)

    def set_priority(repo, file, band, expected_status=None, *, note=None):
        """The death-class sweep's stamp - a queue-block Priority write only,
        never a status move."""
        return service.set_priority(repo, file, band, expected_status,
                                    note=note, actor=ACTOR)

    def stamp_escalation(repo, file, *, lane_from, lane_to, reason, model,
                         note=None):
        """The [dispatch.escalation] bump - a queue-block Model + Escalated
        write only, never a status move."""
        return service.stamp_escalation(repo, file, lane_from=lane_from,
                                        lane_to=lane_to, reason=reason,
                                        model=model, actor=ACTOR, note=note)

    def redispatch(repo, file):
        return service.redispatch(repo, file, actor=ACTOR)

    def approve(repo, file):
        return service.approve(repo, file, assigned_to="devin", actor=queue_block.POLICY_ACTOR)

    def unmet(repo, file):
        """The directive's unsatisfied `Depends on` entries (gates.py), one line each."""
        info = service._find(repo, file)
        if info is None:
            return [f"{file}: not found"]
        return gates.unmet(repo, store.read_state(info.path), queue_config.WORKSPACE_ROOT,
                           gates.default_seams(), file=file)

    def unmet_offline(repo, file):
        """unmet with gates.offline_seams: no fetches. For advisory reads
        (decisions digest, health) that must stay cheap - an unprovable dep
        stays held, which is the honest answer for a display list. Dispatch
        and mark_done keep unmet's real evidence fetches."""
        info = service._find(repo, file)
        if info is None:
            return [f"{file}: not found"]
        return gates.unmet(repo, store.read_state(info.path), queue_config.WORKSPACE_ROOT,
                           gates.offline_seams(), file=file)

    def read_state(repo, file):
        """The directive's full queue state, or None when the file is not found."""
        info = service._find(repo, file)
        return store.read_state(info.path) if info is not None else None

    def read_state_of(info):
        """Queue state for an already-scanned DirectiveInfo - the fan-in pass
        reads every child's row without a workspace rescan per row (_find
        walks all ~1500 directives each call; hundreds of calls hard-stopped
        the flow level's fan-in step at 300s, 2026-11-16)."""
        return store.read_state(info.path) if info is not None else None

    def subtask_approve(repo, file, kind):
        """The tick's sub-task approval (sub-tasks spec S8): the actor stays
        agentflow-tick — only a `subtask:<kind>` policy row lets that actor
        across Queued -> Approved — and the log line records it as
        policy-driven, not as a human approval."""
        return service.approve(repo, file, actor=ACTOR, note=f"policy subtask:{kind}")

    def append_log(repo, file, note):
        """A status-log line with no transition (store.append_log under the
        tick's actor) - the reassembler's surface-on-the-parent write."""
        info = service._find(repo, file)
        if info is None:
            return {"error": f"{repo}/{file}: not found"}
        try:
            store.append_log(info.path, queue_config.WORKSPACE_ROOT / info.repo,
                             note, ACTOR)
        except store.StoreError as exc:
            return {"error": str(exc)}
        return {"status": "logged"}

    def branch_has_commits(repo: str, branch: str) -> bool:
        """Does this directive's branch hold work of its own? Used to keep the
        tick's auto-retry off a directive whose run already produced commits
        (2026-09-22: Shared_UI_Wave1 was relaunched over three finished commits).
        Any failure reads as "no work", so a git problem can never block a retry."""
        root = settings.workspace / repo
        code, out = _git(root, "rev-list", "--count", f"main..{branch}")
        if code != 0:
            code, out = _git(root, "rev-list", "--count", f"master..{branch}")
        try:
            return code == 0 and int(out.strip()) > 0
        except ValueError:
            return False

    def branch_tip_ts(repo: str, branch: str):
        """Epoch seconds of the branch's newest commit (git log -1 %ct),
        measured on the remote-first resolved ref like the queue's own branch
        reads. None on any failure - the decisions digest lists only what it
        can date (decisions._stale_claim_note's seam)."""
        root = settings.workspace / repo
        code, out = _git(root, "log", "-1", "--format=%ct",
                         store.resolved_branch_ref(root, branch))
        if code != 0:
            return None
        try:
            return float(out.strip())
        except ValueError:
            return None

    def commit_time(repo: str, sha: str):
        """When this sha committed on the repo's own checkout (%cI), naive. The
        roadblock sweep (roadblocks.run_cause_fix_sweep) compares it against a
        Blocked log stamp; a git problem reads as None so the sweep skips the row
        rather than requeueing on a guess - branch_has_commits' own discipline."""
        root = settings.workspace / repo
        code, out = _git(root, "show", "-s", "--format=%cI", sha)
        if code != 0 or not out.strip():
            return None
        try:
            return datetime.fromisoformat(out.strip().splitlines()[0]).replace(tzinfo=None)
        except ValueError:
            return None

    return SimpleNamespace(
        # One workspace walk per deps build (WP6): every directives() call in
        # this pass shares the memo instead of rescanning ~50 repos per caller.
        directives=(lambda _s=scanner.memoized_scan(): _s(settings.workspace)),
        branch_has_commits=branch_has_commits,
        branch_tip_ts=branch_tip_ts,
        commit_time=commit_time,
        last_runs=runner.last_runs, pid_alive=runner.pid_alive, head=detect.branch_head,
        diagnose_run=runner.diagnose_run, run_headless=run_headless, set_status=set_status,
        set_priority=set_priority, stamp_escalation=stamp_escalation,
        redispatch=redispatch, approve=approve, service=service, unmet=unmet,
        read_state=read_state, read_state_of=read_state_of,
        subtask_approve=subtask_approve, append_log=append_log,
        unmet_offline=unmet_offline,
        prefer=queue_config.queue_prefer,
    )
