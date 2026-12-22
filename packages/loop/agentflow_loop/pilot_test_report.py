"""The free-lane test-writer pilot's report (Free_Lane_Test_Writer_Pilot).

Pilot design (defined by the directive; nothing here executes it):

- The same N queued `Auto_untested-module-*` directives are split by hash
  into two arms: a free lane (`assigned_to: aider*`, a free model) and the
  incumbent `swe-2-high`.
- A run is 'accepted' when the gate (pilot_test_gate.check) passes AND the
  review is accepted - both halves, because a tests-only diff that sails
  the gate could still be a file a human reviewer would bounce.
- The pilot rides the daily-eval machinery (eval_daily.py, eval_stats.py):
  dispatch rows already record model=/lane= and the attempt's outcome, so
  the controller gathers rows shaped {"directive", "lane", "accepted"} and
  this module renders the comparison. Neither eval file is edited.

compare(rows) prints the accepted rate per lane with a Wilson 95% interval
(scorecard.wilson - imported, never reimplemented, the harness's standing
rule for small-n rates) and a verdict line. The verdict is 'inconclusive'
whenever the two arms' intervals overlap OR either arm has n < 15 - below
that the interval is so wide the comparison is noise even before the
overlap check runs. With no overlap and n >= 15 on both arms the verdict
names the arm with the higher accepted rate.

`rows` are dicts carrying "lane" and a truthy/falsy "accepted". The free
arm is every row whose lane is not the control lane (the pilot can field
several free models under `aider*`); when one non-control lane is present
its name is printed verbatim.
"""

from __future__ import annotations

from agentflow_loop.scorecard import wilson

#: The directive's floor: below n=15 per arm the Wilson interval is too
#: wide for the comparison to mean anything.
MIN_N = 15

#: The incumbent arm's lane name.
CONTROL = "swe-2-high"


def _stats(rows) -> dict:
    n = len(rows)
    k = sum(1 for r in rows if r.get("accepted"))
    ci = wilson(k, n)
    return {"k": k, "n": n,
            "rate": (k / n) if n else None,
            "ci95": (round(ci[0], 3), round(ci[1], 3)) if ci else None}


def _line(label: str, s: dict) -> str:
    if s["rate"] is None:
        return f"  {label:<28} 0/0   - [no rows]"
    lo, hi = s["ci95"]
    return (f"  {label:<28} {s['k']}/{s['n']} {s['rate']:>5.0%} "
            f"[{lo:.0%}-{hi:.0%}]")


def _overlaps(a: tuple, b: tuple) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def compare(rows, *, control: str = CONTROL) -> str:
    """Render the two-arm comparison. `control` is the incumbent's lane
    name; every other lane in `rows` folds into the free arm."""
    lanes: dict[str, list] = {}
    for r in rows:
        lanes.setdefault(str(r.get("lane") or "unknown"), []).append(r)

    free_rows = [r for lane, lane_rows in lanes.items() if lane != control
                 for r in lane_rows]
    ctl_rows = lanes.get(control, [])
    free = _stats(free_rows)
    ctl = _stats(ctl_rows)

    free_names = sorted(l for l in lanes if l != control)
    free_label = ("free lane" if not free_names else
                  "free lane (" + ", ".join(free_names) + ")")
    lines = ["accepted rate per lane (Wilson 95%):",
             _line(free_label, free),
             _line(control, ctl)]

    if free["n"] < MIN_N or ctl["n"] < MIN_N:
        lines.append(f"verdict: inconclusive (n < {MIN_N} per lane: "
                     f"free {free['n']}, {control} {ctl['n']})")
    elif _overlaps(free["ci95"], ctl["ci95"]):
        lines.append("verdict: inconclusive (intervals overlap)")
    elif free["ci95"][0] > ctl["ci95"][1]:
        lines.append(f"verdict: {free_label} accepted rate above "
                     f"{control}")
    else:
        lines.append(f"verdict: {control} accepted rate above "
                     f"{free_label}")
    return "\n".join(lines)
