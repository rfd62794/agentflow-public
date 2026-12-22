"""`agentflow report cadence` - the shell over agentflow_budget.cadence
(spec docs/superpowers/specs/2026-10-11-cadence-experiment.md); all input
through an injected ``seams`` object (``read_plan_usage()``,
``eval_report_json(since)``, ``queue_rows()``, ``now()``, ``state_dir``);
``verdict`` applies spec s.3 against the frozen baseline."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from agentflow_budget import cadence as cadence_mod
from agentflow_loop import ledgers, scorecard

# Spec s.3 thresholds, fixed once the window opened - constants, not config.
MIN_DAYS, PASS_BURN_PER_DAY, FAIL_BURN_PER_DAY, FAIL_BURN_STREAK_DAYS = 7, 4.0, 8.0, 3
ACCEPT_PASS_WITHIN, ACCEPT_FAIL_BELOW = 0.05, 0.10      # number 2
REVIEW_AGE_GROW_DAYS, HANDS_PER_DAY_MAX = 5, 15         # numbers 3 and 5
PLUMBING_CAUSES = ("process_died", "refused", "budget")  # number 4's classes


@dataclass(frozen=True)
class Verdict:
    status: str                       # pass | fail-cost | fail-work | insufficient
    reasons: tuple = ()


_g = lambda o, n: o.get(n) if isinstance(o, dict) else getattr(o, n, None)


def line_for(day: date, seams) -> dict:
    """Local `day` -> the day's line dict (the five numbers' keys)."""
    burn = cadence_mod.weekly_burn(_g(seams, "read_plan_usage")(), day,
                                   _g(seams, "now")().astimezone().tzinfo)
    recs = [{"row": f"{_g(e, 'repo')}/{_g(e, 'directive')}",
             **{k: _g(e, k) for k in ("when", "actor", "frm", "to", "note")}}
            for e in _g(seams, "queue_rows")() or ()]
    in_day = [r for r in recs if isinstance(r["when"], datetime)
              and r["when"].date() == day]
    judged = accepted = 0
    for row in _g(seams, "eval_report_json")(day.isoformat()) or ():
        key, rate = str(_g(row, "key") or ""), _g(row, "accept_rate") or {}
        if key == "devin" or key.startswith("devin-"):      # pooled devin* lane
            judged += int(_g(rate, "n") or 0)
            accepted += int(_g(rate, "k") or 0)
    age = cadence_mod.review_age_hours(recs, day)
    return {"day": day.isoformat(), "burn_points": round(burn.points, 1),
            "burn_by_model": {m: round(v, 1) for m, v in sorted(burn.by_model.items())},
            "rows_review": len({r["row"] for r in in_day if r["to"] == "Review"}),
            "accepted_rate": round(accepted / judged, 3) if judged else None,
            "review_age_h": round(age, 1) if age is not None else None,
            "blocks": sum(1 for r in in_day if (r["to"] == "Blocked" or "killed"
                          in str(r["to"]).lower()) and scorecard.cause_of(
                              str(r["note"] or "")) in PLUMBING_CAUSES),
            "claude_hand_actions": cadence_mod.claude_hand_actions(recs, day)}


def render(line: dict, baseline: dict) -> str:
    """The day's five numbers on one line, baseline beside; `-` = unmeasured."""
    b = lambda k: (baseline or {}).get(k, "-")
    ak, an = (baseline or {}).get("devin_accepted") or (0, 0)
    pct = lambda v: f"{v:.0%}" if v is not None else "-"
    models = " ".join(f"{m} {v:g}" for m, v in
                      (line.get("burn_by_model") or {}).items()) or "-"
    age = f"{line['review_age_h']:g}h" if line.get("review_age_h") is not None else "-"
    return (f"{line['day']}: burn {line['burn_points']:g}pts ({models}) "
            f"· review {line['rows_review']} · accept {pct(line.get('accepted_rate'))} "
            f"· age {age} · blocks {line['blocks']} · hand {line['claude_hand_actions']} "
            f"| base burn {b('burn_points')}pts/{b('burn_hours')}h "
            f"accept {pct(ak / an if an else None)} "
            f"blocks {b('failures_24h')} hand {b('claude_hand_actions')}")


def _dict(raw):
    try:
        obj = json.loads(raw)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def load_lines(path) -> list[dict]:
    """Every well-formed line of a cadence.jsonl (missing file -> [])."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [o for r in text.splitlines() if (o := _dict(r))]


def append(line: dict, path) -> None:
    """One JSON line per day in `path`; same day replaces, never duplicates.
    Rows carry the registry's schema stamp (ledgers "cadence" entry); a row's
    own `v` wins the merge, matching ledgers.append."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    days = sorted([r for r in load_lines(path) if r.get("day") != line.get("day")]
                  + [dict(line)], key=lambda r: str(r.get("day") or ""))
    ver = ledgers.ledger("cadence").schema_version
    out = "".join(json.dumps({"v": ver, **r}, sort_keys=True) + "\n"
                  for r in days)
    path.write_text(out, encoding="utf-8")


def verdict(lines, baseline) -> Verdict:
    """Spec s.3: fails fire early; pass needs MIN_DAYS days, else `insufficient`."""
    days = sorted((l for l in lines if l.get("day")), key=lambda l: str(l["day"]))
    streak, run, grown, prev = 0, 0, 0, None
    for l in days:
        run = run + 1 if (l.get("burn_points") or 0) > FAIL_BURN_PER_DAY else 0
        streak = max(streak, run)
        a = l.get("review_age_h")
        grown = grown + 1 if (a is not None and prev is not None and a > prev) \
            else int(a is not None)
        prev = a
    ak, an = (baseline or {}).get("devin_accepted") or (0, 0)
    base = ak / an if an else None
    rates = [l["accepted_rate"] for l in days if l.get("accepted_rate") is not None]
    accept = sum(rates) / len(rates) if rates else None
    accept_fail = accept is not None and base is not None \
        and accept < base - ACCEPT_FAIL_BELOW
    cost = streak >= FAIL_BURN_STREAK_DAYS
    work = grown >= REVIEW_AGE_GROW_DAYS or accept_fail
    reasons = ([f"burn>{FAIL_BURN_PER_DAY:g}pts/d x{FAIL_BURN_STREAK_DAYS}"] * cost
               + [f"age grew {REVIEW_AGE_GROW_DAYS}d"] * (grown >= REVIEW_AGE_GROW_DAYS)
               + ([f"accept {accept:.0%}<base-{ACCEPT_FAIL_BELOW:.0%}"]
                  if accept_fail else []))
    if len(days) < MIN_DAYS:
        if cost or work:
            return Verdict("fail-cost" if cost else "fail-work", tuple(reasons))
        return Verdict("insufficient",
                       tuple(reasons) + (f"{len(days)} of {MIN_DAYS} days",))
    avg = lambda k: sum(l.get(k) or 0 for l in days) / len(days)
    accept_ok = accept is not None and base is not None \
        and accept >= base - ACCEPT_PASS_WITHIN
    blocks_base = (baseline or {}).get("failures_24h")
    fails = [(True, avg("burn_points") > PASS_BURN_PER_DAY,
              f"burn {avg('burn_points'):g}pts/day > pass {PASS_BURN_PER_DAY:g}"),
             (False, not accept_ok,
              "accept " + ("unmeasured" if accept is None else
                           f"{accept:.0%} < needed {base - ACCEPT_PASS_WITHIN:.0%}")),
             (False, blocks_base is not None and avg("blocks") > blocks_base,
              f"blocks {avg('blocks'):g}/day > baseline {blocks_base}"),
             (False, avg("claude_hand_actions") > HANDS_PER_DAY_MAX,
              f"hand {avg('claude_hand_actions'):g}/day > pass {HANDS_PER_DAY_MAX:g}")]
    reasons += [t for _c, hit, t in fails if hit]
    if cost or fails[0][1]:
        return Verdict("fail-cost", tuple(reasons))
    if work or any(f[1] for f in fails[1:]):
        return Verdict("fail-work", tuple(reasons))
    return Verdict("pass", ())
