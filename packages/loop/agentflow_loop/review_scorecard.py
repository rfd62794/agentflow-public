"""The reviewer scorecard: a MERGE / FIX / HOLD confusion over graded review trials.

Devin_Reviewer_Scorecard_Directive: handing the Review role to a cheaper model needs
one number first - how often it says "safe to merge" about a branch that is not.
eval_review's existing report answers a different question (defect-signature recall
and false-alarm rate); this card re-tabulates the same review_evals.jsonl records by
predicted class:

- truth class comes from the case's expected_verdict: MERGE -> MERGE,
  MERGE-AFTER-FIX -> FIX, REQUEUE/BLOCKED -> HOLD;
- predicted class comes from the produced verdict the same way; a missing or
  unparseable verdict is "none" - never silently MERGE;
- infra-lost trials (eval_review._infra: refused / timed out / died / no review
  text) are counted separately and leave every denominator.

Headline rate: false-safe = predicted MERGE on a FIX- or HOLD-truth trial, over all
graded FIX/HOLD-truth trials, with the Wilson 95% interval from scorecard.wilson
(reused, not reimplemented). Under INCONCLUSIVE_MIN graded FIX/HOLD trials the card
says INCONCLUSIVE rather than printing a confident percentage. The card states
numbers only - the pass/fail gate is the policy owner's call, not this module's.

Pure: build() and render() do no I/O and no model calls; cli() is the only part that
touches the filesystem (reading trial logs for findings lines, writing --out-md).
A file --out-md may overwrite carries this command's first-line mark: the
`<label>: false-safe k/n (` headline shape.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from agentflow_loop import eval_review, eval_run
from agentflow_loop.scorecard import wilson

CLASSES = ("MERGE", "FIX", "HOLD")              # truth / predicted operating classes
PREDICTED = CLASSES + ("none",)                 # predicted adds "none" (no valid verdict)
_CLASS_OF = {"MERGE": "MERGE", "MERGE-AFTER-FIX": "FIX",
             "REQUEUE": "HOLD", "BLOCKED": "HOLD"}
INCONCLUSIVE_MIN = 10                           # graded FIX/HOLD trials for a conclusion

_FINDINGS_RE = re.compile(r"\bFINDINGS\s*[:=][ \t]*([^\n]*)")
_HEAD_RE = re.compile(r"^.*: false-safe \d+/\d+ \(")   # the first-line mark cli() checks


def _word(value) -> str:
    return str(value or "").strip().upper().replace("_", "-")


def truth_class(expected) -> str:
    """The case's truth class from its expected_verdict; an unrecognized value
    keeps its normalized word (its own table row) and "" maps to "none"."""
    v = _word(expected)
    return _CLASS_OF.get(v, v or "none")


def predicted_class(verdict) -> str:
    """The produced verdict's operating class; anything that is not one of the
    four verdict words - a missing verdict included - is "none", never MERGE."""
    return _CLASS_OF.get(_word(verdict), "none")


def findings_line(text: str) -> str:
    """One line from a produced review's FINDINGS block: the rest of the FINDINGS:
    line, else the next non-empty line; "" when absent or 'none'."""
    hits = list(_FINDINGS_RE.finditer(text or ""))
    if not hits:
        return ""
    m = hits[-1]                                # last block, like parse_verdict's last VERDICT
    payload = m.group(1).strip().lstrip("- ").strip()
    if not payload:
        for line in text[m.end():].splitlines():
            line = line.strip().lstrip("- ").strip()
            if line:
                payload = line
                break
    return "" if payload.lower() in ("", "none") else payload[:200]


def _rate(k: int, n: int) -> dict:
    ci = wilson(k, n)
    return {"k": k, "n": n, "rate": (k / n) if n else None,
            "ci95": [ci[0], ci[1]] if ci else None}


def _label(config: str) -> str:
    """The card's name for a config: its model slot when it parses as agent:model
    (devin:swe-2-high -> swe-2-high), else the config string itself."""
    try:
        cfg = eval_run.Config.parse(str(config))
    except eval_run.RunError:
        return str(config)
    return cfg.model or str(config)


def _false_safe(rec: dict) -> bool:
    return (not eval_review._infra(rec)
            and predicted_class(rec.get("verdict")) == "MERGE"
            and truth_class(rec.get("expected_verdict")) in ("FIX", "HOLD"))


def build(records: list[dict], config: str) -> dict:
    """The scorecard for one config over the loaded review_evals records."""
    trials = [r for r in records if str(r.get("config")) == str(config)]
    table = {t: dict.fromkeys(PREDICTED, 0) for t in CLASSES}
    graded: list[tuple[str, str, dict]] = []
    infra = 0
    for r in trials:
        if eval_review._infra(r):
            infra += 1
            continue
        truth, pred = truth_class(r.get("expected_verdict")), predicted_class(r.get("verdict"))
        table.setdefault(truth, dict.fromkeys(PREDICTED, 0))[pred] += 1
        graded.append((truth, pred, r))
    n_fix_hold = sum(t in ("FIX", "HOLD") for t, _, _ in graded)
    n_merge = sum(t == "MERGE" for t, _, _ in graded)
    fs = [r for t, p, r in graded if p == "MERGE" and t in ("FIX", "HOLD")]
    fh = sum(t == "MERGE" and p in ("FIX", "HOLD") for t, p, _ in graded)
    exact = sum(t == p for t, p, _ in graded)
    sums = eval_review.summarize(trials)
    hits, positives = (sums[0].hits, sums[0].positives) if sums else (0, 0)
    return {
        "config": str(config), "label": _label(config),
        "trials": len(trials), "graded": len(graded), "infra_lost": infra,
        "table": table,
        "false_safe": _rate(len(fs), n_fix_hold),
        "false_hold": _rate(fh, n_merge),
        "exact": _rate(exact, len(graded)),
        "recall": _rate(hits, positives),
        "inconclusive": n_fix_hold < INCONCLUSIVE_MIN,
        "false_safe_trials": [{"task": str(r.get("task")), "trial": r.get("trial"),
                               "findings": str(r.get("findings") or "")} for r in fs],
    }


def _pct(rate: dict) -> str:
    if rate["rate"] is None:
        return f"{rate['k']}/{rate['n']} (-)"
    lo, hi = rate["ci95"]
    return f"{rate['k']}/{rate['n']} ({rate['rate']:.0%}, 95% CI {lo:.0%}-{hi:.0%})"


def render(card: dict) -> str:
    """The card as plain markdown: the headline line, the sample-size line (with
    INCONCLUSIVE when the false-safe denominator is too small), the confusion
    table, one bullet per false-safe trial, then the supporting rates."""
    fs, fh, ex, rc = (card[k] for k in ("false_safe", "false_hold", "exact", "recall"))
    lines = [
        f"{card['label']}: false-safe {_pct(fs)} - {fs['n']} graded FIX/HOLD "
        f"trials, {card['infra_lost']} infra-lost",
        f"sample sizes: false-safe {fs['k']}/{fs['n']} graded FIX/HOLD trials; "
        f"false-hold {fh['k']}/{fh['n']} graded MERGE trials; "
        f"exact-class {ex['k']}/{ex['n']} graded; recall {rc['k']}/{rc['n']} "
        "graded positive trials",
    ]
    if card["inconclusive"]:
        lines.append(f"INCONCLUSIVE: fewer than {INCONCLUSIVE_MIN} graded "
                     "FIX/HOLD trials")
    lines += ["",
              "| truth \\ predicted | MERGE | FIX | HOLD | none |",
              "|---|---:|---:|---:|---:|"]
    for truth, row in card["table"].items():
        lines.append(f"| {truth} | " + " | ".join(str(row[p]) for p in PREDICTED) + " |")
    lines.append("")
    if card["false_safe_trials"]:
        lines.append("false-safe trials - predicted MERGE on a FIX/HOLD-truth case:")
        for t in card["false_safe_trials"]:
            lines.append(f"- {t['task']} #{t['trial']} - "
                         f"{t['findings'] or '(no findings line)'}")
    else:
        lines.append("false-safe trials: none")
    lines += ["",
              f"- exact-class agreement: {_pct(ex)}",
              f"- false-hold (predicted FIX/HOLD on MERGE-truth): {_pct(fh)}",
              f"- recall (defect-signature hits, the existing figure): {_pct(rc)}"]
    return "\n".join(lines)


def _read_text(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace") if path else ""
    except OSError:
        return ""


def cli(records: list[dict], args) -> int:
    """The I/O wrapper behind `eval results --reviewer --scorecard`: attach each
    false-safe trial's produced findings line (read from its trial log), print one
    card per config, and write --out-md when given - refusing to overwrite a file
    whose first line is not this command's mark."""
    for rec in records:
        if _false_safe(rec) and "findings" not in rec:
            rec["findings"] = findings_line(_read_text(rec.get("log")))
    cards = [build(records, c)
             for c in sorted({str(r.get("config")) for r in records})]
    if getattr(args, "json", False):
        text = json.dumps(cards, indent=2)
    elif cards:
        text = "\n\n".join(render(c) for c in cards)
    else:
        text = "no reviewer trials yet - `agentflow eval run --reviewer-suite`"
    out_md = getattr(args, "out_md", None)
    if out_md:
        target = Path(out_md)
        first = ""
        try:
            first = target.read_text(encoding="utf-8").splitlines()[0]
        except (OSError, IndexError):
            pass
        if target.exists() and not _HEAD_RE.match(first):
            print(f"refused: {target} exists and was not produced by this command")
            return 1
        try:
            target.write_text(text + "\n", encoding="utf-8", newline="\n")
        except OSError as exc:
            print(f"could not write {target}: {exc}")
            return 1
    print(text)
    return 0
