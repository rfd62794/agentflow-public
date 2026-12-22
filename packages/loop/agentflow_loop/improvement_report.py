"""`agentflow report improvement` - the pure half: a before/after comparison
over two FIXED, NON-OVERLAPPING windows, per install and fleet.

docs/directives/Harness_Improvement_Before_After_Report_Directive.md. Hand
arithmetic used to subtract two cumulative `eval report --since` runs, which
is wrong because the windows overlap; this report takes two inclusive
calendar-day windows instead and an attempt belongs to a window by
`Attempt.started[:10]`.

Everything is computed from scorecard's own pieces - `wilson` for every
interval, `score`-identical finished filtering (open/superseded are not
verdicts on the agent) - and from improvement_report_sources' fail-soft
readers, which the verb packs into `extras`. Nothing here touches the
filesystem, git or a ledger: build() is pure and render() only formats.
"""

from __future__ import annotations

from agentflow_loop import scorecard
from agentflow_loop.improvement_report_sources import death_class_counts

#: A group smaller than this in EITHER window gets no verdict - the Wilson
#: intervals still print, with their k/n.
MIN_TRIES = 30

#: Printed verbatim at the end of text output and under `caveats` in --json.
CAVEATS = (
    "Selection effect: later directives are better specified, so part of any "
    "gain is easier work, not a better harness.",
    "This counts only dispatched Devin attempts from the queue logs; "
    "Claude-driven and interactive work is excluded, and merged-PR throughput "
    "includes all merges.",
    "Sample sizes: a group with n < 30 in either window gets no verdict; "
    "every rate prints its k/n.",
    "Windows are fixed and non-overlapping; this is a comparison of two "
    "periods, not proof of cause.",
)

MAIN_RED_UNINSTRUMENTED = (
    "main-red incidents: not instrumented (no dated ledger records them; "
    "follow-up: have verify --baseline append to a ledger)")

FINISHED = ("open", "superseded")       # outcomes that are NOT a verdict


def _day(value) -> str:
    """ISO YYYY-MM-DD from a date/datetime or a string."""
    return value.isoformat()[:10] if hasattr(value, "isoformat") else str(value)[:10]


def _shown(install: str) -> str:
    """A `-` install is shown as `unknown`; every other name stays as written."""
    return install if install and install != "-" else "unknown"


def _rate(k: int, n: int) -> dict:
    """k/n with scorecard.wilson's 95% interval - Row.rate's own shape."""
    ci = scorecard.wilson(k, n)
    return {"k": k, "n": n, "rate": (k / n) if n else None,
            "ci95": [round(ci[0], 3), round(ci[1], 3)] if ci else None}


def _window_stats(rows, window) -> dict:
    """One group's numbers inside one window, over the finished attempts."""
    start, end = _day(window[0]), _day(window[1])
    fin = [a for a in rows
           if start <= a.started[:10] <= end and a.outcome not in FINISHED]
    review = [a for a in fin if a.outcome == "review"]
    judged = [a for a in review if a.accepted is not None]
    refused = sum(1 for a in fin
                  if a.outcome in ("blocked", "killed") and a.cause == "refused")
    accepted = sum(1 for a in judged if a.accepted)
    # Unjudged review rows are the majority -> the accepted rate means nothing yet.
    comparable = not (len(judged) < len(review) / 2)
    return {"finished": len(fin), "review": len(review),
            "review_rate": _rate(len(review), len(fin)),
            "refusal_share": _rate(refused, len(fin)),
            "judged": len(judged), "accepted": accepted,
            "accept_rate": _rate(accepted, len(judged)) if comparable else None,
            "accept_note": "" if comparable else "not comparable yet",
            "deaths": death_class_counts(fin)}


def _verdict(before: dict, after: dict) -> str:
    """The plain-text CI verdict on the reached-Review rates."""
    if before["finished"] < MIN_TRIES or after["finished"] < MIN_TRIES:
        return "too few tries (n < 30 in a window) - no verdict"
    blo, bhi = before["review_rate"]["ci95"]
    alo, ahi = after["review_rate"]["ci95"]
    if alo > bhi:
        return "CIs do not overlap (after higher)"
    if ahi < blo:
        return "CIs do not overlap (after lower)"
    return "CIs overlap"


def build(attempts, before, after, *, installs=(), extras=None) -> dict:
    """The report dict: a `fleet` group plus one per install seen in either
    window (or named in `installs`), each with both windows' numbers and the
    reached-Review verdict. extras carries the sources' readings - readiness,
    review_pile, merged_prs and main_red - through to the top-level keys."""
    before = (_day(before[0]), _day(before[1]))
    after = (_day(after[0]), _day(after[1]))
    if before[0] > before[1] or after[0] > after[1]:
        raise ValueError("window start after end")
    if before[0] <= after[1] and after[0] <= before[1]:
        raise ValueError("windows overlap")
    if after[0] <= before[1]:
        raise ValueError("before window must precede after window")
    extras = dict(extras or {})
    # follow-up: hardware-health rows join here
    names = sorted({_shown(a.install) for a in attempts}
                   | {_shown(i) for i in installs or ()})
    groups = {}
    for name in ("fleet", *names):
        rows = attempts if name == "fleet" else [
            a for a in attempts if _shown(a.install) == name]
        groups[name] = {"before": _window_stats(rows, before),
                        "after": _window_stats(rows, after)}
        groups[name]["verdict"] = _verdict(groups[name]["before"],
                                           groups[name]["after"])
    return {"windows": {"before": list(before), "after": list(after)},
            "groups": groups,
            "readiness": extras.get("readiness"),
            "review_pile": extras.get("review_pile"),
            "merged_prs": extras.get("merged_prs"),
            "main_red": extras.get("main_red"),
            "caveats": list(CAVEATS)}


# ---- render -----------------------------------------------------------------


def _rate_str(rate: dict | None) -> str:
    if not rate or rate["rate"] is None:
        return "-"
    lo, hi = rate["ci95"]
    return f"{rate['rate']:.0%} ({rate['k']}/{rate['n']}) [{lo:.0%}-{hi:.0%}]"


def _accept_str(stats: dict) -> str:
    return stats["accept_note"] or _rate_str(stats["accept_rate"])


def _deaths_str(stats: dict) -> str:
    return " · ".join(f"{k} {v}" for k, v in stats["deaths"].items() if v) or "-"


def _readiness_line(readiness) -> str:
    if not readiness or "unavailable" in readiness:
        reason = (readiness or {}).get("unavailable", "no data")
        return f"eval readiness: unavailable ({reason})"
    share = readiness.get("skill_share")
    return (f"eval readiness: ready={'yes' if readiness.get('ready') else 'no'} "
            f"· trajectories {readiness.get('trajectories', 0)} "
            f"· eval_health {'OK' if readiness.get('eval_health') else 'FAIL'} "
            "· skill_share " + (f"{share:.0%}" if share is not None else "-"))


def _pile_lines(pile) -> list[str]:
    if pile is None:
        return ["review pile: unavailable"]
    if not pile:
        return ["review pile: nothing waiting at Review"]
    out = ["review pile (directives at status Review now):"]
    for repo, d in pile.items():
        out.append(f"  {repo}: {d['count']} waiting · median {d['median_age_h']:.1f}h · "
                   f"oldest {d['oldest']['directive']} ({d['oldest']['age_h']:.1f}h)")
    return out


def _merged_lines(merged) -> list[str]:
    out = ["merged PRs per day (per install):"]
    for which in ("before", "after"):
        m = (merged or {}).get(which)
        if not m:
            out.append(f"  {which}: unavailable")
            continue
        parts = ", ".join(f"{k} {v['per_day']:g}/d ({v['count']})"
                          for k, v in m["by_install"].items()) or "-"
        out.append(f"  {which}: total {m['per_day']:g}/d ({m['count']} in {m['days']}d)"
                   f" · {parts} · source: {m['source']}")
    return out


def _main_red_line(main_red) -> str:
    if not any((main_red or {}).values()):
        return MAIN_RED_UNINSTRUMENTED
    parts = []
    for which in ("before", "after"):
        m = (main_red or {}).get(which)
        parts.append(f"{which} {m['count']} ({m['per_day']:g}/d)" if m else f"{which} -")
    return "main-red incidents: " + " · ".join(parts)


def render(report: dict) -> str:
    """One block per group (fleet first), then the readiness line, review-pile
    table, throughput, main-red line and the four caveats."""
    w = report["windows"]
    lines = [f"improvement report: before {w['before'][0]}..{w['before'][1]} "
             f"· after {w['after'][0]}..{w['after'][1]}",
             f"{'':22}{'before':36} after"]
    for name, group in report["groups"].items():
        b, a = group["before"], group["after"]
        judged_b = (f"{b['judged']}/{b['review']} ({b['judged'] / b['review']:.0%})"
                    if b["review"] else "-")
        judged_a = (f"{a['judged']}/{a['review']} ({a['judged'] / a['review']:.0%})"
                    if a["review"] else "-")
        lines += [
            name,
            f"  reached-Review   {_rate_str(b['review_rate']):36} {_rate_str(a['review_rate'])}",
            f"                   verdict: {group['verdict']}",
            f"  refused share    {_rate_str(b['refusal_share']):36} {_rate_str(a['refusal_share'])}",
            f"  judged reviews   {judged_b:36} {judged_a}",
            f"  accepted/judged  {_accept_str(b):36} {_accept_str(a)}",
            f"  deaths           {_deaths_str(b)}",
            f"                   {_deaths_str(a)}",
        ]
    lines.append(_readiness_line(report.get("readiness")))
    lines += _pile_lines(report.get("review_pile"))
    lines += _merged_lines(report.get("merged_prs"))
    lines.append(_main_red_line(report.get("main_red")))
    lines.append("caveats:")
    lines += [f"  {i}. {c}" for i, c in enumerate(report["caveats"], 1)]
    return "\n".join(lines)
