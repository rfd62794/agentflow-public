"""The tick's gating steps: the account/resource/budget preflight that decides
whether the tick runs at all, and the budget gate that pauses or resumes
unattended work on the install's ceilings."""

from __future__ import annotations

from datetime import datetime

from agentflow_loop import resources, spend
from agentflow_loop.pulse_steps import _log, account_gate


def budget_gates(settings, now: datetime, notify_fn, check_budget=None) -> tuple[bool, bool]:
    """(claude_ok, devin_ok) for unattended work. Off unless the install has a [budget]
    section; any failure to measure allows the work, because an unreadable source must never
    stop the loop (spec B5)."""
    if not getattr(settings, "budget", None):
        return True, True
    try:
        picture = (check_budget or spend.refresh)(settings, now.astimezone())
        spend.announce(settings, picture, notify_fn)
        spend.plan_notices(settings, picture, notify_fn)
        devin_row = spend.verdict(picture, "devin")
        # The dispatch lane is open when EITHER view of it is: paid `ok` or
        # `free_ok`. A paid-model directive that still reaches _dispatch is
        # held at the admission choke point instead (Approved, next tick).
        devin_ok = bool(devin_row.get("ok", True)) or bool(devin_row.get("free_ok", False))
        return bool(spend.verdict(picture, "claude").get("ok", True)), devin_ok
    except Exception as exc:
        _log(settings, f"budget unreadable, not gating: {exc}")
        return True, True


def preflight(settings, now: datetime, notify_fn, check_accounts, check_ram,
              check_budget) -> dict:
    """The tick's three go/no-go gates in order: accounts verify (writing the
    `accounts-ok` stamp the flow level dispatches under), machine resources,
    then the budget ceilings. The budget read is captured in `budget_picture`
    so the same picture feeds the AIMD limit signals. `skipped` is the reason
    the tick must return early, or None."""
    skipped = account_gate(settings, now, notify_fn, check_accounts)
    if skipped is not None:
        return {"skipped": skipped}
    # check_ram keeps its (settings) -> (ok, why) seam; unset it defaults to the
    # composite RAM + sustained-CPU + battery gate bound to this tick's clock.
    gate = check_ram or (lambda s: resources.resources_ok(s, now))
    ok_ram, why = gate(settings)
    if not ok_ram:
        _log(settings, why)
        return {"skipped": why}

    # Wrap the budget read so the same picture also feeds the AIMD signals
    # (limit hits halve the refill rate; a devin limit calibrates the day).
    budget_picture: dict = {}

    def _check(s_, n_):
        pic = (check_budget or spend.refresh)(s_, n_)
        if isinstance(pic, dict):
            budget_picture.update(pic)
        return pic

    claude_ok, devin_ok = budget_gates(settings, now, notify_fn, _check)
    return {"skipped": None, "claude_ok": claude_ok, "devin_ok": devin_ok,
            "budget_picture": budget_picture}


def register_steps(registry) -> None:
    """Register this module's steps under the names run() has always used. The
    go/no-go gates are tier 1: nothing may dispatch before they answer."""
    from agentflow_loop.pulse_steps import TIER_ESSENTIAL
    registry("budget_gates", budget_gates, tier=TIER_ESSENTIAL)
    registry("preflight", preflight, tier=TIER_ESSENTIAL)
