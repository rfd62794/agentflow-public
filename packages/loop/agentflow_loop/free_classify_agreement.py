"""The free-lane blocked-classify agreement experiment (one-shot, offline).

`free_fill`'s classify stage labels dead runs with a free model; the
deterministic `death_classifier` records its own verdict per death. Nothing
has ever compared the two, so nobody knows whether the free label can carry
`blocked-classify` up the ramp. This harness replays the newest `--limit`
recorded deaths through the free lane and measures agreement - the promotion
decision rests on a number, not a guess.

`death_events.jsonl` rows carry the truth (`signature`) but no tail - the tail
comes from the run's log, found through the `runs.jsonl` record for
`(repo, directive)` in the same dir. `unknown_signatures.jsonl` rows carry
their `log_tail` already and have truth `unknown`. A death whose run log is
gone is counted `unreadable`, never guessed; a death in a protected repo is
counted `protected-skipped` and its log is never opened.

Advisory only: the free reply is parsed for a label and shown in the report -
it changes nothing else (no queue write, no ledger row beyond `client.ask`'s
own usage accounting, no status change).

`uv run python -m agentflow_loop.free_classify_agreement --limit 30`
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from agentflow_loop import death_classifier, free_fill, precheck

DEATH_EVENTS = "death_events.jsonl"
UNKNOWN_SIGNATURES = "unknown_signatures.jsonl"
RUNS_FILE = "runs.jsonl"
DEFAULT_LIMIT = 30
PASS_AT = 90.0
REPORT_PATH = Path("docs/state/FreeLane_BlockedClassify_Agreement.md")

#: The prompt's answer space: every SIGNATURES name plus `unknown` - the
#: deterministic table's own vocabulary (it includes signatures the prompt's
#: prose list hasn't been updated to name, which is fine to measure).
LABELS = tuple(s.name for s in death_classifier.SIGNATURES) + ("unknown",)
SKIP_LABELS = ("unreadable", "protected-skipped")


def _jsonl(path: Path) -> list[dict]:
    """A .jsonl file's dict rows; a missing file is empty, a malformed line is
    skipped."""
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _runs_by_key(death_dir: Path) -> dict:
    """{(repo, file): run record} from runs.jsonl beside the death files - the
    record's `log` field is the path the dead run's tail lives at."""
    out = {}
    for rec in _jsonl(Path(death_dir) / RUNS_FILE):
        repo, file = rec.get("repo"), rec.get("file")
        if repo and file:
            out[(str(repo).lower(), str(file).lower())] = rec
    return out


def _tail_of(log_path) -> str:
    """The last precheck.LOG_TAIL_CHARS of the run's log; '' when unreadable -
    the same length the death classifier saw."""
    try:
        return Path(str(log_path)).read_text(
            encoding="utf-8", errors="replace")[-precheck.LOG_TAIL_CHARS:]
    except (OSError, TypeError):
        return ""


def load_deaths(death_dir, limit: int = DEFAULT_LIMIT, *,
                protected=frozenset()) -> list[dict]:
    """The newest `limit` death records across both files, sorted by `at`
    descending, shaped {at, repo, directive, truth, log_tail, source, skip}.

    `skip` is "protected-skipped" for a protected repo (its log is never
    opened) or "unreadable" when a death_events row's run log is gone."""
    runs = _runs_by_key(Path(death_dir))
    rows = []
    for rec in _jsonl(Path(death_dir) / DEATH_EVENTS):
        rows.append({
            "at": str(rec.get("at") or ""), "repo": str(rec.get("repo") or ""),
            "directive": str(rec.get("directive") or ""),
            "truth": str(rec.get("signature") or rec.get("cause") or "unknown"),
            "log_tail": "", "source": "death_events", "skip": None})
    for rec in _jsonl(Path(death_dir) / UNKNOWN_SIGNATURES):
        rows.append({
            "at": str(rec.get("at") or ""), "repo": str(rec.get("repo") or ""),
            "directive": str(rec.get("directive") or ""), "truth": "unknown",
            "log_tail": str(rec.get("log_tail") or ""),
            "source": "unknown_signatures", "skip": None})
    rows.sort(key=lambda r: r["at"], reverse=True)
    rows = rows[:limit]
    for row in rows:
        if row["repo"] in protected:
            row["skip"] = "protected-skipped"
            continue
        if row["source"] == "death_events":
            run = runs.get((row["repo"].lower(), row["directive"].lower()))
            tail = _tail_of((run or {}).get("log"))
            if not tail:
                row["skip"] = "unreadable"
            else:
                row["log_tail"] = tail
        elif not row["log_tail"]:
            row["skip"] = "unreadable"
    return rows


def _label_set() -> frozenset:
    return frozenset(LABELS)


def _parse_label(text: str) -> str:
    """The reply's first punctuation-stripped token that is a label, or ''."""
    labels = _label_set()
    for tok in (text or "").split():
        word = tok.strip("`*_.,:;!()[]{}\"'").lower()
        if word in labels:
            return word
    return ""


def _evidence(text: str, label: str) -> str:
    """The reply's one line of evidence - the first line after the label's
    own, trimmed; '' when there is none."""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    for i, line in enumerate(lines):
        if label and label in line.lower().replace("-", "_"):
            return (lines[i + 1] if i + 1 < len(lines) else "")[:200]
    return (lines[-1] if lines else "")[:200]


def ask_label(tail: str, ask) -> str:
    """The free lane's label for `tail`: a SIGNATURES/unknown name, `error`
    when the call failed, `unparseable` when no label token came back. Both
    failure shapes count as disagreements."""
    ok, text, _meta = ask(free_fill.CLASSIFY_PROMPT.format(tail=tail))
    if not ok:
        return "error"
    return _parse_label(text) or "unparseable"


def _score_rows(rows: list[dict], ask) -> tuple[list[dict], list[str]]:
    """Attach free_label/evidence/model to each row. `ask(prompt)` returns
    client.ask's (ok, text, meta); one call per scored row, never retried."""
    from agentflow_free import call_meta
    models = []
    for row in rows:
        if row.get("skip"):
            row["free_label"] = row["skip"]
            continue
        prompt = free_fill.CLASSIFY_PROMPT.format(tail=row["log_tail"])
        with call_meta.repo_scope(row.get("repo")):
            ok, text, meta = ask(prompt)
        meta = meta if isinstance(meta, dict) else {}
        model = str(meta.get("model") or "")
        if model and model not in models:
            models.append(model)
        if not ok:
            row["free_label"] = "error"
            row["evidence"] = str(text or "")[:200]
        else:
            label = _parse_label(text) or "unparseable"
            row["free_label"] = label
            row["evidence"] = _evidence(text, label)
        row["model"] = model
    return rows, models


def compare(rows: list[dict]) -> dict:
    """Pure arithmetic: agreement over scored rows, the truth x free-label
    confusion table, and per-class misses. `error`/`unparseable` are
    disagreements; skipped rows never enter the scored set."""
    scored = [r for r in rows if r.get("free_label")
              and r["free_label"] not in SKIP_LABELS]
    matches = sum(1 for r in scored if r["free_label"] == r["truth"])
    confusion: dict[str, dict[str, int]] = {}
    for row in scored:
        confusion.setdefault(row["truth"], {})
        given = confusion[row["truth"]]
        given[row["free_label"]] = given.get(row["free_label"], 0) + 1
    misses = {}
    for row in scored:
        bucket = misses.setdefault(row["truth"],
                                   {"n": 0, "matched": 0, "wrong": []})
        bucket["n"] += 1
        if row["free_label"] == row["truth"]:
            bucket["matched"] += 1
        else:
            bucket["wrong"].append({"directive": row["directive"],
                                    "free_label": row["free_label"]})
    return {"scored": len(scored), "matches": matches,
            "rate": (matches / len(scored) * 100) if scored else None,
            "confusion": confusion,
            "misses": {k: v for k, v in misses.items() if v["wrong"]},
            "unreadable": sum(1 for r in rows
                              if r.get("free_label") in SKIP_LABELS)}


def render(report: dict) -> str:
    """The markdown report: header, agreement line, confusion table, per-class
    misses, the small-sample note, then the raw rows (no log tails)."""
    rate = report["rate"]
    rate_text = "n/a" if rate is None else f"{rate:.1f}%"
    verdict = "PASS" if rate is not None and rate >= PASS_AT else "FAIL"
    lines = [
        f"# Free-lane blocked-classify agreement - {report['date']}",
        "",
        f"Models: {', '.join(report['models']) or 'none'}. "
        f"Scored: {report['scored']} of {report['requested']} requested "
        f"({report['unreadable']} unreadable/skipped).",
        "",
        f"**Agreement: {report['matches']}/{report['scored']} = "
        f"{rate_text} - {verdict}**",
        "",
        "## Confusion table (truth rows x free label)",
    ]
    labels = sorted({label for given in report["confusion"].values()
                     for label in given})
    if labels:
        lines += ["| truth \\ label | " + " | ".join(labels) + " |",
                  "|" + "---|" * (len(labels) + 1)]
        for truth in sorted(report["confusion"]):
            given = report["confusion"][truth]
            lines.append(f"| {truth} | "
                         + " | ".join(str(given.get(l, 0)) for l in labels)
                         + " |")
    else:
        lines.append("(no scored rows)")
    lines += ["", "## Per-class misses"]
    if report["misses"]:
        for truth in sorted(report["misses"]):
            miss = report["misses"][truth]
            lines.append(f"- {truth} (n={miss['n']}, matched {miss['matched']}):")
            for w in miss["wrong"]:
                lines.append(f"  - {w['directive']} -> {w['free_label']}")
    else:
        lines.append("none")
    lines.append("")
    if report["requested"] < DEFAULT_LIMIT or report["scored"] < DEFAULT_LIMIT:
        lines.append(f"Small-sample note: only {report['scored']} death(s) "
                     f"recorded/readable ({report['requested']} requested of "
                     f"{DEFAULT_LIMIT}); the result is under-powered and the "
                     "pass line is judged on what exists.")
        lines.append("")
    lines += ["## Rows", "", "| repo | directive | truth | free | evidence |",
              "|---|---|---|---|---|"]
    for row in report["rows"]:
        lines.append(f"| {row['repo']} | {row['directive']} | {row['truth']} "
                     f"| {row['free_label']} | {row.get('evidence') or ''} |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="agentflow_loop.free_classify_agreement",
        description="replay recorded deaths through the free lane and "
                    "measure agreement with the deterministic classifier")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    args = parser.parse_args(argv)

    from agentflow_loop import config, doctor
    from directive_queue_mcp import config as queue_config

    settings = config.load()
    lane = getattr(settings, "free", None) or {}
    death_dir = Path(queue_config.DISPATCH_LOG_DIR)
    protected = frozenset(getattr(queue_config, "PROTECTED_REPOS", ()))

    rows = load_deaths(death_dir, limit=args.limit, protected=protected)

    def _ask(prompt):
        from agentflow_free import client
        return client.ask(lane, prompt, kind="classify", settings=settings,
                          read_secret=doctor.read_secret)

    no_providers = not lane.get("providers")
    for row in rows:
        if row.get("skip"):
            row["free_label"] = row["skip"]
    if no_providers:
        for row in rows:
            if not row.get("skip"):
                row["free_label"] = "error"
                row["evidence"] = "no [free] providers configured"
        models = []
    else:
        scored = [r for r in rows if not r.get("skip")][: args.limit]
        _score_rows(scored, _ask)
        models = sorted({r["model"] for r in rows if r.get("model")})
    result = compare(rows)
    report = {"date": datetime.now().date().isoformat(), "models": models,
              "requested": args.limit, "rows": rows, **result}
    out_path = Path(__file__).resolve().parents[3] / REPORT_PATH
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render(report), encoding="utf-8")
    rate = result["rate"]
    print(f"agreement: {result['matches']}/{result['scored']} = "
          f"{'n/a' if rate is None else f'{rate:.1f}%'} "
          f"({'PASS' if rate is not None and rate >= PASS_AT else 'FAIL'}); "
          f"{result['unreadable']} skipped -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
