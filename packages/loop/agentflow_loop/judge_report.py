"""The calibration report - the artifact the 'calibrated' claim reads.

render_calibration(report) keeps the header, kappa line and confusion table
and now also prints what a failing row needs to be diagnosed: the signal
mode and pinned judge model, the pinned item ids, the marginals (judge
accept rate, send-back recall, accept recall), the [redacted] mean, skips
by reason, the send-back reason-class histogram, kappa on all rows and on
the non-harness 'judgement' subset, and a per-row table carrying the
judge's own one-line evidence.
"""

from __future__ import annotations

import statistics

KAPPA_MIN = 0.6
_EVIDENCE_CHARS = 120


def _esc(text) -> str:
    return str(text or "").replace("|", "\\|")


def _marginals(report: dict) -> str:
    confusion = report.get("confusion") or {}
    scored = report.get("scored") or 0
    judge_accept = sum(row.get("accept", 0) for row in confusion.values())
    accept = (confusion.get("accept") or {})
    sendback = (confusion.get("sendback") or {})
    parts = [
        f"judge accept rate {judge_accept}/{scored}"
        + (f" = {judge_accept / scored:.1%}" if scored else ""),
        f"send-back recall {sendback.get('sendback', 0)}/{sum(sendback.values())}"
        + (f" = {sendback.get('sendback', 0) / sum(sendback.values()):.1%}"
           if sum(sendback.values()) else ""),
        f"accept recall {accept.get('accept', 0)}/{sum(accept.values())}"
        + (f" = {accept.get('accept', 0) / sum(accept.values()):.1%}"
           if sum(accept.values()) else ""),
    ]
    return "; ".join(parts)


def render_calibration(report: dict) -> str:
    """The calibration report - the artifact the 'calibrated' claim reads."""
    from agentflow_loop import judge_pin
    kappa = report["kappa"]
    verdict = ("PASS" if kappa is not None and kappa >= KAPPA_MIN else "FAIL")
    kappa_text = "undefined" if kappa is None else f"{kappa:.2f}"
    rate = report["rate"]
    items = list(report.get("items") or [])
    jm = report.get("judge_model")
    ids = [judge_pin.item_id(i) for i in items]
    lines = [
        f"# Eval judge calibration - {report['date']}",
        "",
        f"Judge: free lane ({', '.join(report['models']) or 'no model answered'}). "
        f"Signal: {report.get('signal') or 'log'}. "
        f"Scored: {report['scored']} labelled Reviews "
        f"({report['skipped']} skipped/unreadable of {report['limit']} requested).",
        ("Judge model pinned: " + f"{jm['provider']}:{jm['slug']}")
        if jm else "Judge model: unpinned (lane order and inventory picks apply)",
    ]
    if report.get("pin_file"):
        lines.append(f"Pinned set: {report['pin_file']} "
                     f"({len(ids)} ids: {', '.join(ids)})")
    missing = report.get("missing") or []
    if missing:
        lines.append("Missing pinned ids (no longer resolve): "
                     + ", ".join(_esc(m.get("id") or "?") for m in missing))
    lines += [
        "",
        f"**Kappa: {kappa_text} (needs >= {KAPPA_MIN}) - {verdict}**; "
        f"raw agreement {report['matches']}/{report['scored']}"
        + (f" = {rate:.1f}%" if rate is not None else ""),
    ]
    sub = report.get("kappa_subset")
    lines.append("Kappa on the judgement subset (send-back rows classed "
                 f"'harness' excluded): "
                 f"{'undefined' if sub is None else f'{sub:.2f}'} "
                 "- informational; the number above is the one that counts.")
    reds = [i["redactions"] for i in items
            if isinstance(i.get("redactions"), (int, float))]
    if reds:
        lines.append(f"[redacted] mean per prompt: {sum(reds) / len(reds):.2f}")
    exact = sum(1 for i in items if i.get("join") == "exact")
    timed = sum(1 for i in items if i.get("join") == "time")
    attached = [i for i in items if i.get("log_chars")]
    truncated = sum(1 for i in attached if i.get("tail_truncated"))
    med_len = (int(statistics.median(i["log_chars"] for i in attached))
               if attached else "-")
    lines += [
        "",
        f"exact joins {exact} / time joins {timed}",
        f"tail truncated on {truncated} of {report['scored']} scored "
        f"(median log length {med_len} chars)",
        "",
        "Labels: accept = Robert's Review went to Done, sendback = sent back for "
        "rework (scorecard's accepted). The judge is advisory only until this "
        "passes; it never gates a merge or an eval gate.",
        "",
        "## Confusion table (Robert's label x judge verdict)",
        "",
    ]
    cols = sorted({g for row in report["confusion"].values() for g in row})
    if cols:
        lines += ["| label \\ verdict | " + " | ".join(cols) + " | total |",
                  "|" + "---|" * (len(cols) + 2)]
        for truth in sorted(report["confusion"]):
            row = report["confusion"][truth]
            lines.append(f"| {truth} | "
                         + " | ".join(str(row.get(c, 0)) for c in cols)
                         + f" | {sum(row.values())} |")
        lines.append("| judge total | "
                     + " | ".join(str(sum(r.get(c, 0)
                                          for r in report["confusion"].values()))
                                 for c in cols)
                     + f" | {report['scored']} |")
        lines += ["", _marginals(report)]
    else:
        lines.append("(no scored rows)")
    if report.get("shortfall"):
        lines += ["", str(report["shortfall"]).rstrip()]
    skips: dict[str, int] = {}
    for i in items:
        if i.get("skip"):
            skips[str(i["skip"])] = skips.get(str(i["skip"]), 0) + 1
    if missing:
        skips["missing"] = skips.get("missing", 0) + len(missing)
    if skips:
        lines += ["", "Skipped by reason:"] + [f"- {k}: {v}"
                                              for k, v in sorted(skips.items())]
    classes: dict[str, int] = {}
    for i in items:
        if i.get("label") == "sendback" and i.get("reason_class"):
            rc = str(i["reason_class"])
            classes[rc] = classes.get(rc, 0) + 1
    for m in missing:
        if m.get("label") == "sendback" and m.get("reason_class"):
            rc = str(m["reason_class"])
            classes[rc] = classes.get(rc, 0) + 1
    if classes:
        lines += ["", "Send-back reason classes (from the queue log's own "
                  "send-back note):"] + [f"- {k}: {v}"
                                         for k, v in sorted(classes.items())]
    lines += ["", "## Rows", "",
              "| id | repo | directive | label | join | judge | model "
              "| reason_class | evidence |", "|---|---|---|---|---|---|---|---|---|"]
    for i in items:
        evidence = _esc(i.get("evidence"))[:_EVIDENCE_CHARS]
        lines.append(f"| {judge_pin.item_id(i)} | {_esc(i['repo'])} "
                     f"| {_esc(i['directive'])} | {i['label']} "
                     f"| {i.get('join') or '-'} | {i.get('judge', '-')} | {_esc(i.get('model')) or '-'} "
                     f"| {_esc(i.get('reason_class')) or '-'} | {evidence} |")
    for m in missing:
        lines.append(f"| {_esc(m.get('id') or '?')} | {_esc(m.get('repo'))} "
                     f"| {_esc(m.get('directive'))} | {m.get('label') or '-'} "
                     "| - | missing | - | "
                     f"{_esc(m.get('reason_class')) or '-'} | - |")
    header_model = (jm or {}).get("slug") or (
        report["models"][0] if len(report.get("models") or []) == 1 else None)
    if header_model:
        for i in items:
            model = i.get("model")
            if model and model != header_model:
                lines.append(f"NOTE: {judge_pin.item_id(i)} was judged by "
                             f"{model}, not the header model {header_model}")
    return "\n".join(lines) + "\n"
