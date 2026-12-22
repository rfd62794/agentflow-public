"""shadow-review's prescreen stage: deprioritise, never skip
(Free_Promotion_Gate).

The promotion gate's only consumer. When shadow-review has earned prescreen,
an item whose latest recorded shadow-review prediction is FIX or HOLD moves
to the back of the verify-lane claim list; items predicted MERGE, `other`,
or carrying no prediction stay in place and are the ones the stronger
reviewer (the existing verify lane and its reviewers) confirms first.

That is the whole behaviour: ordering only. Deprioritise, never skip, never
close, never approve, never merge. Skipping the stronger review for a
FIX/HOLD would be an action the lane has not earned - a later directive,
only after a month of prescreen with zero demotions.
"""

from __future__ import annotations

from agentflow_free import outcomes
from agentflow_loop import free_promotion_gate, free_ramp
from agentflow_loop.free_ramp_joiners import _id_parts


def _latest_by_sha(settings) -> dict:
    """sha -> newest recorded shadow-review prediction row ({"prediction",
    "id"}). Ledger order is emit order, so the last match wins; resolved or
    not, a recorded prediction already spoke."""
    path = free_ramp._outcomes_path(settings)
    if path is None:
        return {}
    out = {}
    try:
        for row in outcomes.predictions(path, "shadow-review"):
            _repo, _file, sha = _id_parts(row.get("id"))
            if sha:
                out[sha] = {"prediction": str(row.get("prediction") or ""),
                            "id": str(row.get("id") or "")}
    except Exception:                                   # noqa: BLE001
        pass
    return out


def reorder(settings, items, sha_of, repo_of) -> list:
    """items whose latest shadow-review prediction is FIX or HOLD move to the
    back; everything else keeps its place. Below prescreen, on a missing
    piece, or for a protected repo the list passes through untouched. Every
    item in is an item out - reorder, never a drop."""
    items = list(items)
    if settings is None:
        return items
    if free_promotion_gate.stage_for(settings, "shadow-review") != "prescreen":
        return items
    protected = getattr(settings, "protected", None) or frozenset()
    predicted = _latest_by_sha(settings)
    path = free_ramp._outcomes_path(settings)
    front, back = [], []
    for i in items:
        if (predicted.get(str(sha_of(i) or "")) or {}).get("prediction") \
                in ("FIX", "HOLD") \
                and str(repo_of(i) or "") not in protected:
            back.append(i)
        else:
            front.append(i)
    for i in back:
        try:
            outcomes.record_action(
                path, id=(predicted.get(str(sha_of(i) or "")) or {}).get("id"),
                action="prescreen")
        except Exception:                               # noqa: BLE001
            pass
    return front + back
