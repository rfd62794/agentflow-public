"""Agent totals, build step 3: spawn-time budget gates (T7) and per-actor budgets (T10).

Spec docs/superpowers/specs/2026-09-23-agent-totals-lineage.md; Agent_Totals_Gates_Directive.md.
Pure: the queue passes rows, Parent links, caps and budgets in and gets hold reasons back.

A gate never kills and never refuses the record. An over-cap spawn is *held*: the directive
exists, keeps its status, and dispatches once the cap is raised or the accrual is corrected.
Caps are est-USD - the one comparison unit every priced source shares (T5); unpriced rows
(no catalog price) do not count toward a cap, which errs toward letting work run.

Caps tighten downward only (sub-tasks S4): a directive's `est-usd-cap` marker applies to its
own tree, and a spawn is checked against every cap on its path to the root plus the
configured ones, so a child's effective cap is the minimum of them all - a looser marker on
a child can never lift a parent's.
"""

from __future__ import annotations

import re

from . import rollup

CAP_MARKER = re.compile(r"<!--\s*est-usd-cap:\s*([0-9]+(?:\.[0-9]+)?)\s*-->", re.I)
PROJECTED_MARKER = re.compile(r"<!--\s*est-usd:\s*([0-9]+(?:\.[0-9]+)?)\s*-->", re.I)


def marker(text: str, pattern: re.Pattern) -> float | None:
    m = pattern.search(text or "")
    return float(m.group(1)) if m else None


def usd(t: rollup.Totals) -> float:
    """Priced est-USD across sources - a comparison figure, never billed money."""
    return sum(s.est_usd for s in t.by_source.values())


def path_to_root(work: str, parents: dict[str, str]) -> list[str]:
    """[work, parent, ..., root]; a cycle in bad data stops at the first repeat."""
    path, seen = [work], {work}
    while parents.get(path[-1]) and parents[path[-1]] not in seen:
        path.append(parents[path[-1]])
        seen.add(path[-1])
    return path


# ---- per-actor budgets (T10) -------------------------------------------------------------

def budgets(budget_cfg: dict | None) -> tuple[dict[str, float], dict[str, dict]]:
    """({actor: usd}, {actor: its [budget.actor] table}).

    [budget] devin_budget_usd                budgets the "devin" actor
    [budget.actor."<name>"] usd = 250        budgets any actor (a queue assignee name);
        sources = ["claude"]                 accrues this install's rows of those sources
        reported_usd = 12.5                  plus spend the actor reports itself
    Absent keys = uncapped."""
    b = budget_cfg or {}
    caps: dict[str, float] = {}
    specs: dict[str, dict] = {}
    if b.get("devin_budget_usd") is not None:
        caps["devin"], specs["devin"] = b["devin_budget_usd"], {}
    actors = b.get("actor")
    for name, spec in (actors.items() if isinstance(actors, dict) else ()):
        if isinstance(spec, dict) and spec.get("usd") is not None:
            caps[str(name)], specs[str(name)] = spec["usd"], spec
    return caps, specs


def accrued(budget_cfg: dict | None, rows, specs: dict[str, dict],
            devin_credits=lambda: None) -> dict[str, float | None]:
    """{actor: accrued est-USD, or None when nothing says what it spent}. The devin actor
    accrues Devin's credit ledger times [budget] devin_usd_per_credit - without that rate
    its dollars are unknown, never guessed. Other actors: est-USD of this install's rows
    of their `sources`, plus `reported_usd`."""
    b = budget_cfg or {}
    out: dict[str, float | None] = {}
    for actor, spec in specs.items():
        total, known = 0.0, False
        if actor == "devin" and b.get("devin_usd_per_credit") is not None:
            credits = devin_credits()
            if credits is not None:
                total += credits * float(b["devin_usd_per_credit"])
                known = True
        sources = spec.get("sources") or []
        if sources:
            total += sum(r.est_usd for r in rows
                         if r.source in sources and r.est_usd is not None)
            known = True
        if spec.get("reported_usd") is not None:
            total += float(spec["reported_usd"])
            known = True
        out[actor] = total if known else None
    return out


def actor_of(assignee: str | None) -> str:
    """The budget an assignee's spawns charge: every devin lane is the "devin" actor."""
    a = str(assignee or "")
    return "devin" if a.startswith("devin") else a


# ---- the spawn gate (T7) -----------------------------------------------------------------

def check(rows, parents: dict[str, str], work: str, *, projected: float = 0.0,
          work_cap: float | None = None, child_cap: float | None = None,
          marker_caps: dict[str, float] | None = None, actor: str = "",
          remaining: dict[str, float | None] | None = None) -> list[str]:
    """Hold reasons for spawning or dispatching `work`; [] = go.

    - work_cap ([budget] work_cap_usd): the whole root tree's accrued + projected
    - child_cap ([queue] max_child_est_usd): a child's own tree accrued + projected
      (a root directive is not a child; work_cap covers it)
    - marker_caps ({slug: cap} from est-usd-cap markers): each on the path to the root
    - actor: the charged actor's remaining (budget - accrued) must cover the projection;
      an actor with no budget, or unknown accrual, is not gated"""
    parents = parents or {}
    tree = rollup.work_tree(rows, parents)
    path = path_to_root(work, parents)
    root = path[-1]
    reasons = []

    def over(node: str, cap: float, label: str) -> None:
        spent = usd(tree.totals(node)[1])
        if spent + projected >= cap:          # holds at the cap, passes under it
            reasons.append(f"{label}: {node} at est. ${spent:,.2f}"
                           + (f" + projected ${projected:,.2f}" if projected else "")
                           + f" over cap ${cap:,.2f}")

    if work_cap is not None:
        over(root, float(work_cap), "[budget] work_cap_usd")
    if child_cap is not None and len(path) > 1:
        over(work, float(child_cap), "[queue] max_child_est_usd")
    for node in path:
        cap = (marker_caps or {}).get(node)
        if cap is not None:
            over(node, cap, "est-usd-cap")
    left = (remaining or {}).get(actor) if actor else None
    if left is not None and left - projected <= 0:
        reasons.append(f"actor budget: {actor} has est. ${left:,.2f} remaining"
                       + (f", projected ${projected:,.2f}" if projected else ""))
    return reasons
