"""`agentflow free outcomes`: the free lane's outcome-gap report
(Free_Outcome_Loop_Close).

The ledger records predictions and the sweep's joiners append outcome rows
as verdicts land - but a prediction no joiner can yet judge is invisible:
neither right nor wrong, never inside a precision window, and nothing said
why. This report makes the gap explicit: per workload the
predictions/resolved/unresolved counts, and for every unresolved row a
deterministic one-line reason read from the same ctx facts the joiner reads.

"Unresolved" and "stale" are report states, never ledger rows - nothing here
writes (a stale prediction is not evidence of wrongness; the joiners' own
horizons still govern discards), and no "unresolved" verdict exists because
one would corrupt the SCORES arithmetic.
"""

from __future__ import annotations

import json
from datetime import datetime

from agentflow_free import outcomes
from agentflow_loop import free_provider_report, free_ramp
from agentflow_loop.free_ramp_joiners import DISCARD_AFTER_S, _age_s, \
    _id_parts

#: An unresolved prediction older than this is tagged stale - a report label
#: only, aligned with the joiners' DISCARD_AFTER_S horizon.
STALE_AFTER_S = 7 * 86400

#: The unresolved list prints at most this many rows before a tail count.
MAX_UNRESOLVED_LINES = 20


def _live_predictions(rows) -> list[dict]:
    return outcomes._predictions(rows, None, False)


def _resolved(rows) -> list[dict]:
    """Live joined rows - outcomes.join, the one shared join (shadow rows
    stay out; their own report reads join(shadow=True))."""
    return outcomes.join(rows)


def _unresolved(rows) -> list[dict]:
    done = {(r.get("workload"), r.get("id")) for r in rows
            if r.get("outcome") is not None and not r.get("shadow")}
    return [r for r in outcomes._predictions(rows, None, False)
            if (r.get("workload"), r.get("id")) not in done]


def _fewshot_n(row) -> int:
    """The case count the prediction row recorded; a missing or malformed
    value reads as 0 - the row ran without retrieved cases."""
    try:
        return int(row.get("fewshot") or 0)
    except (TypeError, ValueError):
        return 0


def _fewshot_split(resolved_rows, window) -> dict:
    """Free_Lane_Fewshot's measurement: the same outcomes.precision run
    twice over a workload's resolved rows - once on rows whose prompt
    carried retrieved cases (fewshot > 0), once on the rest - with n for
    each, so Robert sees whether the block helped before he turns it on."""
    on = [r for r in resolved_rows if _fewshot_n(r) > 0]
    off = [r for r in resolved_rows if _fewshot_n(r) <= 0]
    return {"on": outcomes.precision(on, window),
            "off": outcomes.precision(off, window)}


def _workload_order(rows) -> list[str]:
    """WORKLOADS order, then any workload the ledger holds but the tuple
    does not, in first-seen order."""
    names = list(free_ramp.WORKLOADS)
    seen = set(names)
    for row in rows:
        name = str(row.get("workload") or "")
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def summarize(rows, now, window) -> dict:
    """{workload: counts} over the raw ledger rows: predictions, resolved,
    unresolved, the oldest unresolved age and the precision window - the
    arithmetic is free_ramp.precision's, never reimplemented here."""
    resolved = _resolved(rows)
    unresolved = _unresolved(rows)
    by_w: dict[str, dict] = {}
    for name in _workload_order(rows):
        by_w[name] = {"predictions": [], "resolved": [], "unresolved": []}
    for row in _live_predictions(rows):
        name = str(row.get("workload") or "")
        if name in by_w:
            by_w[name]["predictions"].append(row)
    for row in resolved:
        name = str(row.get("workload") or "")
        if name in by_w:
            by_w[name]["resolved"].append(row)
    for row in unresolved:
        name = str(row.get("workload") or "")
        if name in by_w:
            by_w[name]["unresolved"].append(row)
    out = {}
    for name, bucket in by_w.items():
        score, samples = free_ramp.precision(bucket["resolved"], window)
        by_verdict = {v: 0 for v in outcomes.VERDICTS}
        for row in bucket["resolved"]:
            verdict = str(row.get("outcome") or "")
            if verdict in by_verdict:
                by_verdict[verdict] += 1
        ages = [_age_s(row.get("at"), now) for row in bucket["unresolved"]]
        out[name] = {"predictions": len(bucket["predictions"]),
                     "resolved": len(bucket["resolved"]),
                     "unresolved": len(bucket["unresolved"]),
                     "oldest_unresolved_age_s": max(ages) if ages else None,
                     "precision": score,
                     "samples": samples,
                     "by_verdict": by_verdict,
                     "fewshot": _fewshot_split(bucket["resolved"], window)}
    return out


def explain(row, ctx) -> str:
    """The one-line reason an unresolved prediction still has no outcome,
    deterministic off the same facts its joiner reads. A raising ctx
    accessor yields 'reason unavailable', never an exception."""
    workload = str(row.get("workload") or "")
    try:
        if workload == "review-triage":
            repo, file, _sha = _id_parts(row.get("id"))
            d = ctx.directive(repo, file)
            if d is None:
                return (f"no queue row for {repo}/{file} "
                        f"(discards at {_fmt_age(DISCARD_AFTER_S)})")
            label = str(getattr(d, "queue_label", "") or "").strip()
            return f"row is {label or 'unlabelled'}, head unchanged"
        if workload == "blocked-classify":
            return ("no death event or unknown record at or after "
                    "the prediction")
        if workload == "mail-draft":
            hours = int(_age_s(row.get("at"), ctx.now) // 3600)
            return f"send pending (age {hours}h)"
        if workload == "eval-digest":
            return "awaiting manual rating"
        if workload == "skeletal-draft":
            parts = str(row.get("id") or "").split(":")
            sig = parts[1] if len(parts) >= 3 else ""
            status = ctx.draft_status(sig)
            if status == "Draft":
                return "fix file still Draft"
            if status is None:
                return "no fix file yet"
            return f"fix file at {status}"
        return "no joiner"
    except Exception:                                   # noqa: BLE001
        return "reason unavailable"


def _fmt_age(age_s) -> str:
    if age_s is None:
        return "-"
    secs = int(age_s)
    if secs >= 86400:
        return f"{secs // 86400}d"
    if secs >= 3600:
        return f"{secs // 3600}h"
    if secs >= 60:
        return f"{secs // 60}m"
    return f"{secs}s"


def _fewshot_lines(summary) -> list[str]:
    """The few-shot split section of `agentflow free outcomes`: one line
    per workload with resolved rows, precision on vs off side by side with
    n for each. A side with no rows shows '-'."""
    lines = []
    for name, info in summary.items():
        split = info.get("fewshot") or {}
        on_p, on_n = split.get("on") or (0.0, 0)
        off_p, off_n = split.get("off") or (0.0, 0)
        if not (on_n or off_n):
            continue
        on_s = f"{on_p:.2f} (n={on_n})" if on_n else "- (n=0)"
        off_s = f"{off_p:.2f} (n={off_n})" if off_n else "- (n=0)"
        lines.append(f"{name:<16} on {on_s:<14} off {off_s}")
    if not lines:
        return []
    return ["", "few-shot (precision on vs off, n each):"] + lines


def _unresolved_list(rows, now, ctx) -> list[dict]:
    items = [{"workload": str(row.get("workload") or ""),
              "id": str(row.get("id") or ""),
              "age_s": _age_s(row.get("at"), now),
              "reason": explain(row, ctx),
              "stale": _age_s(row.get("at"), now) > STALE_AFTER_S}
             for row in _unresolved(rows)]
    items.sort(key=lambda item: item["age_s"])          # newest first
    return items


def _ctx_or_default(settings, now, ctx):
    """An injected ctx wins (tests); otherwise the sweep's own seams, so the
    reasons read the same world the joiners do."""
    if ctx is not None:
        return ctx
    try:
        return free_ramp.default_seams(settings, now)
    except Exception:                                   # noqa: BLE001
        return None


def _rows_and_window(settings, now):
    path = free_ramp._outcomes_path(settings)
    rows = outcomes.rows(path) if path else []
    window = int(free_ramp.ramp_cfg(settings).get("window")
                 or free_ramp.DEFAULTS["window"])
    return rows, window


def summary_json(settings, now=None, ctx=None) -> dict:
    """The report as data for the commands that build on it - the routing
    directive adds a providers key, the promotion gate reads workloads."""
    now = now or datetime.now()
    ctx = _ctx_or_default(settings, now, ctx)
    rows, window = _rows_and_window(settings, now)
    return {"at": now.isoformat(timespec="seconds"),
            "workloads": summarize(rows, now, window),
            "unresolved": _unresolved_list(rows, now, ctx),
            "providers": free_provider_report.provider_usage(settings, now)}


def text(settings, now=None, ctx=None) -> str:
    """`agentflow free outcomes`: the per-workload table, then one line per
    unresolved row (newest first, stale-tagged past STALE_AFTER_S)."""
    now = now or datetime.now()
    rows, window = _rows_and_window(settings, now)
    if not _live_predictions(rows):
        return "no free-lane predictions recorded yet"
    ctx = _ctx_or_default(settings, now, ctx)
    summary = summarize(rows, now, window)
    lines = [f"free outcomes - {now.date().isoformat()}", "",
             f"{'workload':<16} {'predictions':>11} {'resolved':>8} "
             f"{'unresolved':>10} {'oldest':>6} {'precision':>9} {'samples':>7}"]
    for name, info in summary.items():
        prec = f"{info['precision']:.2f}" if info["samples"] else "-"
        lines.append(f"{name:<16} {info['predictions']:>11} "
                     f"{info['resolved']:>8} {info['unresolved']:>10} "
                     f"{_fmt_age(info['oldest_unresolved_age_s']):>6} "
                     f"{prec:>9} {info['samples']:>7}")
    lines += _fewshot_lines(summary)
    pending = _unresolved_list(rows, now, ctx)
    if pending:
        lines += ["", f"unresolved ({len(pending)}, newest first):"]
        for item in pending[:MAX_UNRESOLVED_LINES]:
            tag = " stale" if item["stale"] else ""
            lines.append(f"{item['workload']} {item['id']} "
                         f"{_fmt_age(item['age_s'])} {item['reason']}{tag}")
        rest = len(pending) - MAX_UNRESOLVED_LINES
        if rest > 0:
            lines.append(f"... and {rest} more")
    try:
        from agentflow_loop import free_promotion_gate
        lines += free_promotion_gate.status_lines(settings)
    except Exception:                                   # noqa: BLE001
        pass                                            # the gate never kills the report
    lines += free_provider_report.text_lines(settings, now)
    return "\n".join(lines)


def report_main(settings, args) -> int:
    """The `outcomes` CLI seam - text by default, the JSON document on
    --json."""
    if getattr(args, "json", False):
        print(json.dumps(summary_json(settings), indent=2, sort_keys=True,
                         default=str))
    else:
        print(text(settings))
    return 0
