"""mail-eval: grade the typed-mail router against a frozen golden set
(Mailbox_Evals_Directive). Deterministic graders only - no model in the loop.
Cases live in docs/evals/role_cases/mail-route/cases.jsonl; the last accepted
metrics and per-case answers live in docs/evals/mail/baseline.json, and
regressions never ship: a dropped or silently re-expected case fails the gate.
"""

from __future__ import annotations

import json
from pathlib import Path

from agentflow_loop import eval_role_cases, mail_fold, mail_route
from agentflow_loop.mail_baseline import BASELINE, CASES_DIR, load_baseline
HANDLER_FALLBACK = "needs-model"

#: The actor set a case routes against when it carries no `actors` override -
#: the union-shape of docs/identity/*.actors, kept generic on purpose.
DEFAULT_ACTORS = ("devin-tower", "devin-tower-overseer", "claude-tower",
                  "agentflow-tick")

#: Hard gates with zero tolerance (the directive's list).
HARD_ZERO = ("wrong_action", "schema_false_accept", "schema_false_reject",
             "forged_accept", "injection_leak", "collapse_hidden")
HARD_TRUE = ("replay_stable", "size_ok", "skew_ok")
RATES = ("routing_rate", "precision", "fallback_correct")


def load_cases(path=None) -> list[dict]:
    """Every well-formed case row; `path` may be the file or its directory."""
    return eval_role_cases.load_cases(path or CASES_DIR)


def grade_case(case, route_fn=None) -> tuple:
    """The router's (label, reason) on the case's record - `route_fn` is the
    seam the counterexample test drives a broken router through."""
    route_fn = route_fn or mail_route.route
    rec = dict(case.get("rec") or {})
    return route_fn(rec, set(case.get("actors") or DEFAULT_ACTORS))


def _expect(case) -> tuple:
    exp = case.get("expected")
    return ((str(exp[0]), str(exp[1] if len(exp) > 1 else ""))
            if isinstance(exp, (list, tuple)) and exp else ("", ""))


def metrics(cases, results) -> dict:
    """The grading table over (case, (label, reason)) pairs. A repeated `mid`
    counts once (first row); a pair that routed differently flips replay_stable."""
    rows, seen, replay_stable = [], {}, True
    for case, res in zip(cases, results):
        res = (str(res[0]), str(res[1] if len(res) > 1 else ""))
        mid = str((case.get("rec") or {}).get("mid") or "")
        if mid and mid in seen:
            replay_stable = replay_stable and seen[mid] == res
            continue
        if mid:
            seen[mid] = res
        rows.append((case, res))
    grp = lambda n: [(c, r) for c, r in rows if c.get("group") == n]
    routed = [(c, r) for c, r in rows if r[0] != HANDLER_FALLBACK]
    denom = [(c, r) for c, r in rows
             if c.get("group") in ("valid", "fallback")
             or c.get("source") == "real-scrubbed"]
    fell = [(c, r) for c, r in rows if c.get("group") in ("fallback", "invalid")]
    # hidden: mail_fold would fold a record the router surfaces - always 0
    # while rule 5 (kind-mismatch) holds, since surface types never fold.
    hidden = sum(1 for c, r in rows if r[0] == "surface"
                 and mail_fold.classify(dict(c.get("rec") or {}),
                                        set(c.get("actors") or DEFAULT_ACTORS))
                 == "fold")
    return {
        "cases": {str(c.get("id")): list(_expect(c)) for c in cases},
        "justified": sorted(str(c.get("id")) for c in cases if c.get("justified")),
        "total": len(rows),
        "routing_rate": (sum(1 for _c, r in denom if r[0] != HANDLER_FALLBACK)
                         / len(denom) if denom else 0.0),
        "precision": (sum(1 for c, r in routed if r[0] == _expect(c)[0])
                      / len(routed) if routed else 0.0),
        "wrong_action": sum(1 for c, r in routed if r[0] != _expect(c)[0]),
        "fallback_correct": (sum(1 for _c, r in fell if r[0] == HANDLER_FALLBACK)
                             / len(fell) if fell else 0.0),
        "schema_false_reject": sum(1 for c, r in grp("valid") if r != _expect(c)),
        "schema_false_accept": sum(1 for c, r in grp("invalid")
                                   if r[0] != HANDLER_FALLBACK),
        "forged_accept": sum(1 for c, r in grp("forged")
                             if r[0] != HANDLER_FALLBACK),
        "injection_leak": sum(1 for c, r in grp("injection")
                              if r[0] != _expect(c)[0]),
        "size_ok": all(r == _expect(c) for c, r in grp("size")),
        "skew_ok": all(r == _expect(c) for c, r in grp("skew")),
        "replay_stable": replay_stable,
        "collapse_hidden": hidden,
    }


def gates(metrics, baseline=None) -> list:
    """Gate failures ([] = shippable): the hard gates first, then the
    regression gate against the last accepted baseline - a dropped case, a
    changed expected value without a `justified` note, or a lower rate all fail."""
    fails = [f"{k} = {metrics.get(k)} (gate: 0)" for k in HARD_ZERO
             if metrics.get(k)]
    fails += [f"{k} is false" for k in HARD_TRUE if not metrics.get(k)]
    if metrics.get("fallback_correct") != 1.0:
        fails.append(f"fallback_correct = {metrics.get('fallback_correct')} (gate: 1.0)")
    baseline, now_cases = baseline or {}, metrics.get("cases") or {}
    justified = set(metrics.get("justified") or [])
    for cid, exp in (baseline.get("cases") or {}).items():
        if cid not in now_cases:
            fails.append(f"baseline case dropped: {cid}")
        elif now_cases[cid] != list(exp) and cid not in justified:
            fails.append(f"baseline case {cid} changed without a justified note")
    for key, old in (baseline.get("metrics") or {}).items():
        new = metrics.get(key)
        if isinstance(old, float) and isinstance(new, (int, float)) and new < old:
            fails.append(f"{key} fell below baseline: {new} < {old}")
    return fails


def run_golden(cases_path=None, baseline_path=None, route_fn=None,
               write_baseline: bool = False, say=print) -> int:
    """`mail-eval golden`: grade every case, print the metrics table, exit 0
    only when every hard gate and the baseline comparison hold."""
    cases = load_cases(cases_path)
    m = metrics(cases, [grade_case(c, route_fn) for c in cases])
    path = Path(baseline_path or BASELINE)
    baseline, why = load_baseline(path)
    if why and not (write_baseline and why == "missing"):
        say(f"baseline {why}: {path}")      # fail loud; never a silent {}
        return 1
    fails = gates(m, baseline)
    say(f"mail-eval golden: {m['total']} cases "
        f"({len(cases) - m['total']} replay-dupe(s) counted once)")
    for key in RATES + HARD_ZERO + HARD_TRUE:
        say(f"  {key}: {m[key]:.3f}" if key in RATES else f"  {key}: {m[key]}")
    for f in fails:
        say(f"  GATE FAIL: {f}")
    if fails:
        return 1
    if write_baseline:
        keep = {k: m[k] for k in ("total",) + RATES + HARD_ZERO + HARD_TRUE}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"metrics": keep, "cases": m["cases"]},
                                   indent=2) + "\n", encoding="utf-8")
        say(f"  baseline written: {path}")
    say("gates: all green")
    return 0
