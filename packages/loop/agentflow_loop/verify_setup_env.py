"""The verify lane's subprocess run seam and the setup-stage env override.

`_run` is verify's default `run` seam: (command, cwd, timeout) -> (code, out).
`_setup_env_seams` wraps it so a recipe's setup-stage steps (a throwaway
worktree's `uv sync --frozen`) run with SETUP_ENV_OVERRIDES merged in - uv's
copy link mode, since hard-linking the shared uv cache into yet another
worktree .venv hits NTFS's per-file link cap (Windows error 1142): the same
setup death runner.py's setup_env fixes for dispatch provisioning. Build and
test steps run exactly as before.

Split out of verify.py when it re-reached the 600-line architecture ratchet
(2026-10); verify.py re-imports the names it still uses so `verify._run` (the
seam tests and eval_run's default) and `verify._setup_env_seams` keep working.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import procs, repo_env, verify_adaptive
from agentflow_loop.verify_recipe import Recipe

_NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)   # nt; procs adds _NO_WINDOW
# Windows-only like _NEW_GROUP: the priority class the verify suite's whole
# process tree launches at (Verify_Suite_Priority_Directive). POSIX is a no-op
# on purpose - no nice is added: every install is Windows today, and a
# half-working POSIX path is worse than a documented gap.
_BELOW_NORMAL = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)

_SHELL_OPS = re.compile(r"&&|\|\||[;|]")

#: Recipe setup steps (a throwaway worktree's `uv sync --frozen`) get uv's copy
#: link mode: hard-linking the shared uv cache into yet another worktree .venv
#: hits NTFS's per-file link cap (Windows error 1142) - the same setup death
#: runner.py's setup_env fixes for dispatch provisioning.
SETUP_ENV_OVERRIDES = {"UV_LINK_MODE": "copy"}

#: The worktree env build's own ceiling, OUTSIDE the suite's timed limit:
#: `uv sync` on a cold verify worktree rebuilds ~95 packages plus the
#: workspace's local wheels (minutes under Defender), and when that build
#: happened inside the suite's budget it starved both pytest and the docs
#: tier's lint_scope inner calls
#: (docs/notes/2026-11-10-verify-lane-timeout-and-starvation.md). Matches
#: verify.DEFAULT_TIMEOUT_S's 1800s convention.
ENV_PREP_TIMEOUT_S = 1800


def _sampler_for(sample, extra_holder=None):
    """The suite's resource Sampler for one run, or None (Agent_Resource_Tracking
    item 2b). A missing/malformed sample spec or an unresolvable state_dir is a
    no-sample - never a run failure; a constructed sampler's thread is daemon,
    so it can never outlive or stall the run. `extra_holder` is the shared dict
    the suite governor publishes its samples into (Verify_Suite_Governor): the
    sampler copies it into the run's own record, so governor telemetry rides
    resource-runs.jsonl instead of inventing a second runtime store."""
    if not isinstance(sample, dict):
        return None
    try:
        from agentflow_loop import resource_sampler
        state_dir = sample.get("state_dir")
        interval = sample.get("interval_s")
        if state_dir is None:
            install = resource_sampler.install_sampling()
            if install is None:
                return None
            state_dir, default_interval = install
            if interval is None:
                interval = default_interval
        return resource_sampler.Sampler(
            agent_kind=sample.get("kind") or resource_sampler.VERIFY_KIND,
            state_dir=state_dir, workers=sample.get("workers"),
            interval_s=interval, readers=sample.get("readers"),
            extra_holder=extra_holder)
    except Exception:                                                    # noqa: BLE001
        return None


def _governor_for(spec, extra_holder, priority):
    """The suite's Governor for one run, or None - _sampler_for's twin
    (Verify_Suite_Governor). `spec` is verify_gov.resolve()'s dict: a disabled
    or unresolvable governor is a no-governor (byte-identical pre-governor
    behaviour), never a run failure. Its thread is daemon, so it can never
    outlive the run."""
    if not isinstance(spec, dict):
        return None
    try:
        from agentflow_loop import verify_gov
        return verify_gov.governor_for(spec, extra_holder=extra_holder,
                                       priority=priority)
    except Exception:                                                    # noqa: BLE001
        return None


def _enforcer_for(priority):
    """The suite's post-launch priority ceiling, or None when the launch did
    not opt into a lowered class. Construction is fail-soft for the same reason
    the sampler and governor are: evidence/enforcement never decide whether the
    suite may run."""
    try:
        from agentflow_loop import priority_enforcer
        return priority_enforcer.enforcer_for(priority)
    except Exception:                                                    # noqa: BLE001
        return None


#: run_watched's kill codes -> the marker text appended to the output (the
#: same shape `<timed out>` always had; verify reads it to name the stop).
#: Keyed by run_watched's kill codes ("timeout" | "stalled" | "projected"),
#: not the report reasons KILL_MARKERS names.
_KILL_MARKS = {"timeout": "<timed out>", "stalled": "<stalled>",
               "projected": "<projected over limit>"}


def _run(command, cwd, timeout, extra_env=None, sample=None, priority="normal",
         governor=None, adaptive=None):
    # A repo check may chain tools (`npx vitest run && uv run pytest`): those need a shell.
    shell = bool(_SHELL_OPS.search(command))
    # On Windows a string reaches CreateProcess verbatim, so quoting is left to
    # Windows itself; shlex.split(posix=False) would keep the quotes in the args.
    argv = command if shell or os.name == "nt" else shlex.split(command)
    # PYTEST_ADDOPTS is this session's pin, never the child's: a dispatcher points it
    # at the run's own --basetemp (and, with workers, -n N). A check that spawns its
    # own pytest - an eval oracle, verify's suite in a throwaway worktree - inherits
    # it otherwise, and pytest rm_rf's an explicit --basetemp at getbasetemp: the
    # child wipes the live suite's tmp tree (the eval "not a git repository" errors).
    # repo_env.clean_env also scrubs the CALLER's venv (VIRTUAL_ENV plus its
    # leading PATH entries): under `uv run agentflow verify` a bare `pytest` in
    # a non-uv target repo would otherwise resolve AgentFlow's interpreter -
    # the 2026-10-12 Svc_Dashboard leak this file's directive fixes.
    env = {k: v for k, v in repo_env.clean_env(cwd).items()
           if k != "PYTEST_ADDOPTS"}
    if extra_env:
        env.update(extra_env)
    holder: dict = {}
    sampler = _sampler_for(sample, extra_holder=holder)
    governor = _governor_for(governor, holder, priority)
    enforcer = _enforcer_for(priority)
    # The watchers ride the one on_spawn seam procs already owns; a governor's
    # job object rides the run's own spawn so the whole tree is capped. The
    # priority enforcer starts first so the root is re-capped before any slower
    # telemetry setup, and then keeps catching the uv/xdist relaunch fan-out.
    spawn_kwargs: dict = {}
    if sampler is not None or governor is not None or enforcer is not None:
        def on_spawn(proc):
            if enforcer is not None:
                enforcer.start(proc)
            if sampler is not None:
                sampler.start(proc)
            if governor is not None:
                governor.start(proc)
        spawn_kwargs["on_spawn"] = on_spawn
    job = getattr(governor, "job", None) if governor is not None else None
    if job is not None:
        spawn_kwargs["job"] = job
    # "below_normal" still ORs the class into the creation flags - the cheap
    # first half of the enforcement - but inheritance is not trusted across the
    # uv/venv relaunch; the enforcer above re-caps the tree while the suite runs.
    flags = _NEW_GROUP | (_BELOW_NORMAL if priority == "below_normal" else 0)
    cfg = verify_adaptive.install_config() if adaptive is None else adaptive
    if verify_adaptive.enabled(cfg):
        # The watched runner streams the suite's output while it runs, so the
        # stall watchdog and the projection math see progress the old
        # communicate()-at-the-end seam never could. A kill lands as the
        # reason's marker line; enabled is opt-in ([verify.adaptive]).
        watch_spawn = spawn_kwargs.get("on_spawn")
        if job is not None:
            try:
                job.create()
            except Exception:                                    # noqa: BLE001
                pass                    # unjobbed degrade, as in procs

            def watch_spawn(proc, _inner=spawn_kwargs.get("on_spawn")):
                try:
                    job.assign(proc)
                except Exception:                                # noqa: BLE001
                    pass
                if _inner is not None:
                    _inner(proc)
        try:
            code, out = verify_adaptive.run_watched(
                argv, cwd, shell=shell, timeout=timeout, env=env,
                creationflags=flags, cfg=cfg, on_spawn=watch_spawn)
        except OSError as exc:
            if enforcer is not None:
                enforcer.finish()
            if governor is not None:
                governor.finish("never-spawned")
            if sampler is not None:
                sampler.finish("never-spawned")
            return 1, f"could not run {command!r}: {exc}"
        if enforcer is not None:
            enforcer.finish()
        if governor is not None:
            governor.finish(code)
        if sampler is not None:
            sampler.finish(code)
        marker = _KILL_MARKS.get(code)
        if marker:
            return 1, f"{out}\n{marker}"
        if governor is not None and governor.killed_reason:
            return 1, f"{out}\n<resource-kill: {governor.killed_reason}>"
        if governor is not None and governor.mem_note:
            return code, f"{out}\n<governor: {governor.mem_note}>"
        return code, out
    try:  # a timeout kills the whole tree: orphaned xdist workers held the pipes forever
        code, out = procs.run_killing_tree(argv, cwd, shell=shell, timeout=timeout,
                                           env=env, creationflags=flags,
                                           **spawn_kwargs)
    except OSError as exc:
        if enforcer is not None:
            enforcer.finish()
        if governor is not None:
            governor.finish("never-spawned")
        if sampler is not None:
            sampler.finish("never-spawned")
        return 1, f"could not run {command!r}: {exc}"
    # The enforcer's daemon stops here; the governor then finishes before the
    # sampler so its final publish lands inside the run's resource record.
    if enforcer is not None:
        enforcer.finish()
    if governor is not None:
        governor.finish(code)
    if sampler is not None:
        sampler.finish(code)
    if code == "timeout":
        return 1, f"{out}\n<timed out>"
    if governor is not None and governor.killed_reason:
        return 1, f"{out}\n<resource-kill: {governor.killed_reason}>"
    if governor is not None and governor.mem_note:
        return code, f"{out}\n<governor: {governor.mem_note}>"
    return code, out


def _setup_env_seams(seams, recipe: Recipe) -> SimpleNamespace:
    """`seams` with a `run` that merges SETUP_ENV_OVERRIDES into the env of the
    recipe's setup-stage steps; build/test steps run exactly as before.

    The public run seam is (command, cwd, timeout) - it cannot carry an env -
    so the override only reaches a run that IS this module's own _run (the
    default seam); any other run callable is used unchanged."""
    if seams.run is not _run:
        return seams
    setup = set(recipe.setup)

    def run(command, cwd, timeout):
        extra = SETUP_ENV_OVERRIDES if command in setup else None
        return _run(command, cwd, timeout, extra_env=extra)

    return SimpleNamespace(**{**vars(seams), "run": run})


def env_prepare(seams, tree) -> tuple[int | str, str]:
    """Build the worktree's uv env BEFORE the timed suite starts: `uv sync`
    in `tree` when it carries a uv.lock, else (0, "") without touching the
    run seam. `uv sync` (not --frozen) mirrors what `uv run` itself would do
    with a stale lock in the throwaway tree; SETUP_ENV_OVERRIDES ride along
    through this module's own _run so the NTFS hard-link cap applies here
    exactly as it does to recipe setup steps. The caller decides what a
    non-zero code means - verify() fails the run on it."""
    if not (Path(tree) / "uv.lock").is_file():
        return 0, ""
    run = seams.run
    if run is _run:
        run = lambda command, cwd, timeout: _run(           # noqa: E731
            command, cwd, timeout, extra_env=SETUP_ENV_OVERRIDES)
    return run("uv sync", tree, ENV_PREP_TIMEOUT_S)
