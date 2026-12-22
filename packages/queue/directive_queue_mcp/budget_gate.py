"""The spawn-time budget gate, queue side (agent totals T7 + T10).

create_directive, approve and every dispatch ask `hold()` before they spawn work. An answer
of [] means go; anything else is a list of reasons the spawn waits - the same posture as the
Depends on gate: the record is written, the status stays, and nothing running is touched.
The arithmetic is agentflow_budget.gates; this module only gathers its inputs:

- caps: [budget] work_cap_usd, [queue] max_child_est_usd (AGENTFLOW_CONFIG), and
  `<!-- est-usd-cap: N -->` markers in directive bodies (tighten downward only);
- the projection: a `<!-- est-usd: N -->` marker in the spawned directive (default 0);
- the charged actor's remaining budget: [budget] devin_budget_usd / [budget.actor."<name>"]
  minus accrued, the assignee naming the actor (every devin lane is "devin").

Absent config = uncapped. Any failure reading an input fails open - an unreadable ledger
must not stop the queue - and no usage recorded on this install means nothing to gate.
"""

from __future__ import annotations

import os
from pathlib import Path

from directive_queue_mcp import spent


def _config(env: dict | None = None) -> dict:
    import tomllib
    from directive_queue_mcp import config
    env = os.environ if env is None else env
    cfg = config._config_path(env)
    if not cfg:
        return {}
    try:
        with open(cfg, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _devin_credits() -> float | None:
    try:
        from agentflow_models import usage
        per = usage.per_model()
    except Exception:                                        # noqa: BLE001
        return None
    return sum(u.credits for u in per.values()) if per else None


def hold(repo_root: Path, filename: str, assigned_to: str | None, *,
         parent_file: str | None = None, text: str | None = None, env: dict | None = None,
         inputs=None, devin_credits=_devin_credits) -> list[str]:
    """Reasons `filename` in `repo_root` may not spawn now, [] to go.

    `parent_file` and `text` describe a directive that does not exist yet (the spawn verb
    checks before it writes); otherwise both are read from the directive itself."""
    try:
        cfg = _config(env)
        budget = cfg.get("budget") if isinstance(cfg.get("budget"), dict) else {}
        queue = cfg.get("queue") if isinstance(cfg.get("queue"), dict) else {}
        from agentflow_budget import gates, lineage
        caps, specs = gates.budgets(budget)
        work_cap = budget.get("work_cap_usd")
        child_cap = queue.get("max_child_est_usd")
        got = (inputs or spent.inputs)(Path(repo_root))
        if got is None:
            return []
        rows, idx = got
        repo = Path(repo_root).name
        work = lineage.directive_slug(repo, filename)
        parents = dict(idx.parents)
        marker_caps = dict(idx.caps)
        if text is None:
            try:
                text = (Path(repo_root) / "docs" / "directives" / filename).read_text(
                    encoding="utf-8")
            except OSError:
                text = ""
        if parent_file:
            parents[work] = lineage.directive_slug(repo, parent_file)
            own_cap = gates.marker(text, gates.CAP_MARKER)
            if own_cap is not None:
                marker_caps[work] = own_cap
        if work_cap is None and child_cap is None and not caps and not marker_caps:
            return []                                        # uncapped
        projected = gates.marker(text, gates.PROJECTED_MARKER) or 0.0
        actor = gates.actor_of(assigned_to)
        remaining = {}
        if actor in caps:
            acc = gates.accrued(budget, rows, {actor: specs[actor]}, devin_credits)[actor]
            remaining[actor] = None if acc is None else float(caps[actor]) - acc
        return gates.check(rows, parents, work, projected=projected, work_cap=work_cap,
                           child_cap=child_cap, marker_caps=marker_caps, actor=actor,
                           remaining=remaining)
    except Exception:                                        # noqa: BLE001
        return []
