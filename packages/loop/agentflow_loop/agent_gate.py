"""agentflow hooks agent-gate | agent-start | agent-release: the Claude Code hooks that
enforce the budget-derived subagent allowance. Spec: docs/superpowers/specs/
2026-09-25-dynamic-agent-allowance.md section 3.3. Every function here must be safe to
call from an unattended hook: a bad stdin payload, an unreadable config, or any other
internal error must ALLOW the spawn (never break the session) and say so on stderr -
the same rule the rest of this repo's hooks (agentflow_loop.hooks, cli.py's _news) use."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime


def _tier(raw) -> str | None:
    """"sonnet" or "haiku" from a bare word or a full model id (e.g. "claude-sonnet-5");
    opus/fable/missing/anything else -> None."""
    if not raw:
        return None
    low = str(raw).lower()
    if "sonnet" in low:
        return "sonnet"
    if "haiku" in low:
        return "haiku"
    return None


def _deny(reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": reason}}))
    sys.exit(2)


def _read_payload() -> dict:
    data = json.loads(sys.stdin.read() or "{}")
    return data if isinstance(data, dict) else {}


def agent_gate() -> None:
    try:
        payload = _read_payload()
        if payload.get("tool_name") != "Agent":
            return                              # not a spawn; nothing to gate
        from agentflow_loop import config, power, resources
        from agentflow_budget import allowance as allowance_mod, leases as leases_mod
        settings = config.load()
        now = datetime.now().astimezone()
        # Under gaming/overseer, and under adaptive's capacity-tightened low band,
        # the same live CPU/RAM gate the tick runs also paces subagent spawns:
        # deny outright, before the lease file is touched.
        mode = power.effective_mode(settings, now)
        recorded = power.current(settings, now)
        if mode in ("gaming", "overseer") or (mode == "low" and recorded == "adaptive"):
            ok, why = resources.resources_ok(settings, now)
            if not ok:
                _deny(f"held: {why}")
                return
        state = leases_mod.read(settings.agent_leases_file, now)
        agent_id = payload.get("agent_id")
        caller = leases_mod.caller_lease(state["leases"], agent_id)
        if agent_id and caller is None:
            _deny("no lease on record for this caller; retry")
            return
        caller_model = caller["model"] if caller else None       # None = controller
        caller_depth = caller["depth"] if caller else 0
        tool_input = payload.get("tool_input") or {}
        requested = tool_input.get("model")
        # Per_Directive_Cost_Directive.md (2026-09-26): an optional tag, never required -
        # a controller spawning a subagent FOR a directive's work (a review, a fix) names
        # its slug here so `agentflow report cost` can count it later; absent, work_id
        # stays None throughout and nothing changes for every other spawn.
        work_id = tool_input.get("work_id") or None
        tier = _tier(requested)
        if tier is None:
            _deny("name a model (sonnet or haiku)")
            return
        allowed_next = {"sonnet", "haiku"} if caller_model is None else (
            {"haiku"} if caller_model == "sonnet" else set())
        if tier not in allowed_next:
            who = "controller" if caller_model is None else f"a {caller_model} caller"
            what = " or ".join(sorted(allowed_next)) if allowed_next else "nothing"
            _deny(f"{who} may spawn {what} only")
            return
        depth = caller_depth + 1
        max_depth = int((getattr(settings, "allowance", None) or {}).get("max_depth", 2))
        if depth > max_depth:
            _deny(f"depth {depth} exceeds max_depth {max_depth}")
            return
        from agentflow_loop import spend
        # latest() is the spawn path's stale-ok read: a picture inside its
        # bound gates exactly as before; None (missing, unreadable or
        # bound-expired) skips the compute/deny block - this hook's rule that
        # an unreadable source must allow the spawn, unchanged.
        picture = spend.latest(settings)
        running = leases_mod.counts(state["leases"])
        try:
            # Queue-dispatched claude runs spend the same allowance the leases
            # track (Claude_Model_Lanes §3.3): admission counts them via
            # runner.claude_lane_counts, so the gate must see them too — a
            # dispatch storm and a spawn storm would otherwise each hide from
            # the other's half of the counter.
            from directive_queue_mcp import runner as queue_runner
            for lane, n in queue_runner.claude_lane_counts().items():
                running[lane] = running.get(lane, 0) + n
        except Exception:                                             # noqa: BLE001
            pass                  # an unreadable runs.jsonl never gates a spawn
        if picture is not None:
            a = allowance_mod.compute(picture, running, resources.free_ram_gb(), settings)
            left = a.sonnet if tier == "sonnet" else a.haiku
            if left <= 0:
                _deny(f"held: {tier} full ({a.reason}); "
                      f"use {'haiku' if tier == 'sonnet' else 'wait'}")
                return
        leases_mod.add_pending(settings.agent_leases_file, now,
                               session_id=payload.get("session_id", ""),
                               parent=agent_id or "controller",
                               parent_depth=caller_depth, model=tier, work_id=work_id)
    except SystemExit:
        raise
    except Exception as exc:                                         # noqa: BLE001
        print(f"agent-gate: error {exc!r} (allowed)", file=sys.stderr)


def agent_start() -> None:
    try:
        payload = _read_payload()
        from agentflow_loop import config
        settings = config.load()
        from agentflow_budget import leases as leases_mod
        now = datetime.now().astimezone()
        leases_mod.start(settings.agent_leases_file, now,
                         session_id=payload.get("session_id", ""),
                         agent_id=payload.get("agent_id", ""),
                         agent_type=payload.get("agent_type", ""))
        _start_lease_sampler(settings, payload.get("agent_id", ""))
    except Exception as exc:                                         # noqa: BLE001
        print(f"agent-start: error {exc!r} (allowed)", file=sys.stderr)


def _start_lease_sampler(settings, agent_id: str) -> None:
    """The lease's resource watcher (Agent_Resource_Tracking item 2c): one
    detached sampler keyed `lease-<agent_id>` on the session's process tree
    (the hook's parent is the Claude session; session_root_pid climbs to the
    claude root). Stops on the stop file agent-release drops or the lease
    TTL plus grace - whichever lands first. Evidence, never a gate: a failed
    spawn must never touch the session."""
    try:
        if not agent_id:
            return
        from agentflow_budget import leases as leases_mod
        from agentflow_loop import resource_sampler
        root = resource_sampler.session_root_pid(os.getppid())
        resource_sampler.spawn(
            root, agent_kind="claude-subagent",
            state_dir=settings.state_dir, file=str(agent_id),
            key=f"lease-{agent_id}",
            stop_file=resource_sampler.stop_path(settings.state_dir, agent_id),
            max_seconds=leases_mod.DEFAULT_LEASE_TTL_MINUTES * 60 + 300,
            interval_s=getattr(settings.limits, "sample_interval_s", None))
    except Exception:                                                # noqa: BLE001
        pass


def agent_release() -> None:
    try:
        payload = _read_payload()
        from agentflow_loop import config
        settings = config.load()
        from agentflow_budget import leases as leases_mod
        leases_mod.release(settings.agent_leases_file, payload.get("agent_id", ""),
                           now=datetime.now().astimezone())
        try:
            from agentflow_loop import resource_sampler
            resource_sampler.stop_lease(settings.state_dir,
                                        payload.get("agent_id", ""))
        except Exception:                                            # noqa: BLE001
            pass              # the stop file is a nicety; the watcher's age cap covers it
    except Exception as exc:                                         # noqa: BLE001
        print(f"agent-release: error {exc!r} (allowed)", file=sys.stderr)


def main(hooks_cmd: str) -> int:
    {"agent-gate": agent_gate, "agent-start": agent_start,
     "agent-release": agent_release}[hooks_cmd]()
    return 0
