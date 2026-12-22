"""The read-only dispatch gates, in one place (Queue_Pickup_Janitor WP1).

`explain` runs the gates `service._dispatch` checks before it writes anything:
repo exclusion, protected repo, host scope, self-claiming assignee, `Depends
on`, prose-only dependencies, budget, the per-repo in-progress cap, the
hot-file overlap hold and the claim-checkout guard. `_dispatch` calls this
same function (first_only=True, quiet=False), so the queue-pickup report and
the dispatcher cannot drift: a gate change moves both.

Gates after the checkout guard (lane ceiling, sandbox needs, gate-death
retry, admission, the remote vote, the claim compare-and-swap) have side
effects or need a launch, so they stay in `_dispatch`; the report quotes the
row's last refusal from the log for those instead.

quiet=True is the report's mode: no stderr line and no exclusion record from
repo_guard (its pure `decide` answers), `Depends on` read through
gates.offline_seams (no fetch), and no "overlap hold expired" log line on
the row. Nothing here pushes, fetches or writes a ledger in that mode.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from directive_queue_mcp import (
    budget_gate,
    checkout_guard,
    config,
    gates,
    prose_deps,
    repo_guard,
    store,
)
from directive_queue_mcp import queue_block as qb


@dataclass(frozen=True)
class GateHold:
    """One gate holding a row: its name, the refusal text, what would open it,
    and the exact dict `_dispatch` returns for it."""
    gate: str
    reason: str
    fix_hint: str
    result: dict[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class Explanation:
    """Every hold found, and the row state the later gates read (re-read from
    the file after the identity gates, exactly as `_dispatch` always did)."""
    holds: list[GateHold]
    state: Any


def _status(info, quiet: bool) -> str | None:
    """The row's current Status for a refusal dict. The dispatcher's mode reads
    it exactly as `_dispatch` always did (an unreadable file raises); the
    report's mode answers None instead of crashing the whole pass."""
    if not quiet:
        return store.read_state(info.path).status
    try:
        return store.read_state(info.path).status
    except Exception:                                                # noqa: BLE001
        return None


def explain(info, state, *, force: str | None = None, first_only: bool = False,
            quiet: bool = True, agent: str | None = None) -> Explanation:
    """The read-only gates for `info` in `_dispatch`'s order.

    first_only stops at the first hold (the dispatcher's behaviour); the
    report wants them all. `force` skips the gates `approve(force=...)`
    overrides (prose deps, wip cap, overlap) - same as `_dispatch`.
    `agent` is the effective dispatch agent: `_dispatch` passes the lane's
    pick when a router reroutes the row (lane_kind), so host scope,
    self-claiming and the budget gate judge that agent, as before WP1.
    None reads the row's own assignee.
    """
    from directive_queue_mcp import service  # lazy: service imports this module
    holds: list[GateHold] = []

    def add(gate, reason, hint, result) -> bool:
        holds.append(GateHold(gate, reason, hint, result))
        return first_only

    agent = state.assigned_to if agent is None else agent
    if quiet:
        verdict = repo_guard.decide(str(info.repo or ""), config.INSTALL_NAME,
                                    config.exclude_repos())
        if not verdict.allowed and add(
                "repo_excluded", verdict.reason,
                "this install excludes the repo; another install takes it",
                {"error": verdict.reason, "status": None}):
            return Explanation(holds, state)
    else:
        try:
            repo_guard.check(info.repo, action="dispatch")
        except repo_guard.RepoExcluded as exc:
            add("repo_excluded", str(exc),
                "this install excludes the repo; another install takes it",
                repo_guard.refusal_dict(exc))
            return Explanation(holds, state)
    if agent != "robert" and info.repo in config.PROTECTED_REPOS:
        msg = service._protected_error(info.repo)
        if add("protected", msg, "protected repo: Robert works it by hand",
               {"error": msg, "status": _status(info, quiet)}):
            return Explanation(holds, state)
    scoped = service._host_scope_error(agent)
    if scoped and add("host_scope", scoped, "approve it from the install it names",
                      {"error": scoped, "status": _status(info, quiet)}):
        return Explanation(holds, state)
    if agent in qb.SELF_CLAIMING:
        msg = f"{agent} claims its own work; nothing to dispatch"
        if add("self_claiming", msg, f"{agent} picks this up itself",
               {"error": msg, "status": _status(info, quiet)}):
            return Explanation(holds, state)
    state = store.read_state(info.path)
    # The report must not fetch: offline_seams answers what local refs prove
    # and keeps an unprovable dependency held (gates.offline_seams docstring).
    seams = gates.offline_seams() if quiet else gates.default_seams()
    unmet = gates.unmet(info.repo, state, config.WORKSPACE_ROOT, seams,
                        file=info.queue_name)
    if unmet and add("depends_on", f"held for unmet dependencies: {'; '.join(unmet)}",
                     "finish the named dependencies, or fix the Depends on row",
                     {"error": f"held for unmet dependencies: {'; '.join(unmet)}",
                      "status": state.status, "held": unmet}):
        return Explanation(holds, state)
    h = None if force else prose_deps.hold(info, state, config.WORKSPACE_ROOT)
    if h and add("prose_deps", h.get("error", ""),
                 "add a Depends on row, or approve with force=<reason>", h):
        return Explanation(holds, state)
    over = budget_gate.hold(config.WORKSPACE_ROOT / info.repo, info.queue_name, agent)
    if over and add("budget", f"held for budget: {'; '.join(over)}",
                    "wait for the budget window, or raise the agent's budget",
                    {"error": f"held for budget: {'; '.join(over)}",
                     "status": state.status, "held": over}):
        return Explanation(holds, state)
    if not force:
        wip_hold = service._wip_in_progress_hold(info)
        if wip_hold and add("wip_cap", f"held: {wip_hold}",
                            "a slot frees when a row in this repo leaves In progress",
                            {"error": f"held: {wip_hold}", "status": state.status,
                             "held": [wip_hold]}):
            return Explanation(holds, state)
        overlap = service._file_overlap_hold(info, state, quiet=quiet)
        if overlap and add("file_overlap", f"held: {overlap[0]}",
                           "wait for the overlapping row, or approve with force=<reason>",
                           {"error": f"held: {overlap[0]}", "status": state.status,
                            "held": overlap}):
            return Explanation(holds, state)
    repo_root = config.WORKSPACE_ROOT / info.repo
    refusal = checkout_guard.claim_checkout_error(
        store.queue_branch(repo_root), store.default_branch(repo_root),
        state.base_branch)
    if refusal is not None:
        add("checkout", refusal,
            "claim from the queue's home checkout, or set the Base branch row",
            {"error": refusal, "status": state.status})
    return Explanation(holds, state)
