"""Agent totals T8: three spend anomalies, surfaced to the overseer as attention rows.

Spec docs/superpowers/specs/2026-09-23-agent-totals-lineage.md; Agent_Totals_Gates_Directive.md.
Signals, never actions: nothing here holds, kills or blocks - termination stays Robert's (or
explicit delegate authority). Each condition fires once while it holds; when it clears its
key is forgotten, so a later recurrence is news again.

- fan-out: an agent's descendants spent more than `factor` x its own spend (per source and
  unit - sources never sum, T5). Agents with no spend of their own (an approving actor)
  are skipped: every child of theirs would otherwise read as an explosion.
- dominant subagent: one subagent carried more than `share` of its session's total. Only
  subagents known individually count (rows that carry their transcript's `agent` id).
- retries: a directive that is not Done or Superseded has been dispatched more than
  `floor` extra times.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import rollup

TERMINAL = ("Done", "Superseded")


@dataclass(frozen=True)
class Anomaly:
    key: str
    kind: str
    text: str


def fan_out(rows, factor: float = 2.0) -> list[Anomaly]:
    tree = rollup.agent_tree(rows)
    out = []
    for node in sorted(tree.own):
        if not tree.children.get(node):
            continue
        own, incl = tree.totals(node)
        for key in sorted(own.by_source):
            mine = own.by_source[key].amount
            kids = incl.by_source[key].amount - mine
            if mine > 0 and kids > factor * mine:
                src, unit = key.split("/", 1)
                out.append(Anomaly(
                    f"fan-out:{node}:{key}", "fan-out",
                    f"fan-out: {node}'s descendants spent {rollup.fmt_amount(kids, unit)} of "
                    f"{src} against its own {rollup.fmt_amount(mine, unit)} "
                    f"({kids / mine:.1f}x, threshold {factor:g}x)"))
    return out


def dominant_subagent(rows, share: float = 0.4) -> list[Anomaly]:
    tree = rollup.agent_tree(rows)
    out = []
    for node in sorted(tree.children):
        subs = sorted(c for c in tree.children[node]
                      if c.startswith(f"{node}/") and c != f"{node}/subagents")
        if not subs:
            continue
        _, incl = tree.totals(node)
        for child in subs:
            own, _ = tree.totals(child)
            for key, s in own.by_source.items():
                total = incl.by_source[key].amount
                if total > 0 and s.amount / total > share:
                    out.append(Anomaly(
                        f"subagent:{child}:{key}", "dominant subagent",
                        f"dominant subagent: {child} is {s.amount / total * 100:.0f}% of "
                        f"session {node}'s {key.split('/')[0]} "
                        f"({rollup.fmt_amount(s.amount, s.unit)}; threshold {share * 100:.0f}%)"))
    return out


def retries(rows, status: dict[str, str], floor: int = 3) -> list[Anomaly]:
    runs: dict[str, int] = {}
    for r in rows:
        if r.source == "devin" and r.work:
            runs[r.work] = runs.get(r.work, 0) + 1
    out = []
    for work in sorted(runs):
        extra = runs[work] - 1
        st = status.get(work)
        if st is not None and st not in TERMINAL and extra > floor:
            out.append(Anomaly(
                f"retries:{work}", "retries",
                f"retries: {work} ({st}) has been dispatched {runs[work]} times - "
                f"{extra} retries, past the floor of {floor}"))
    return out


def detect(rows, status: dict[str, str], *, factor: float = 2.0, share: float = 0.4,
           floor: int = 3) -> list[Anomaly]:
    return fan_out(rows, factor) + dominant_subagent(rows, share) + retries(rows, status, floor)


def fresh(found: list[Anomaly], fired: list[str]) -> tuple[list[Anomaly], list[str]]:
    """(the anomalies not yet announced, the keys to remember). A key stays remembered
    while its condition holds and is dropped once it clears."""
    seen = set(fired or [])
    new = [a for a in found if a.key not in seen]
    return new, sorted({a.key for a in found})
