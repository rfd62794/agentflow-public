"""Eval phase 5: the weekly transcript review.

docs/superpowers/specs/2026-09-24-eval-framework.md, "Phase 5": "A weekly
transcript review: 5 sampled failures, each read by a Claude, with findings
filed as directives." Anthropic's guidance is explicit that the numbers alone
miss what a transcript shows - so once a week this writes a review packet: 5
failed dispatch attempts sampled from the last 7 days, each with its
transcript path and the questions the reviewing Claude answers. Findings file
as ordinary directives; this command never writes the queue itself.

- **Deterministic per ISO week.** The sample is seeded by the week label, so
  re-running inside a week yields the same five failures, and an existing
  packet for the week ends the run early - the `skip_if` a scheduled
  [specialists.jobs] entry can match. That is the scheduling mechanism: the
  install registers a daily specialists job whose command is
  `uv run agentflow eval transcript-review` with `skip_if` on the sentinel
  below; the packet's sentinel is the same string every week.
- **Readable transcripts only.** A failure whose run log is on another
  install or deleted is skipped before sampling - the packet never asks a
  reviewer to read a file that is not there. A protected repo's failure is
  never sampled and its log is never opened.
- **State, not the repo.** The packet lands under
  <state_dir>/evals/transcript-review/<YYYY-Www>.md; runtime state never
  enters the checkout.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import eval_judge, scorecard

SAMPLE_N = 5
LOOKBACK_DAYS = 7
SENTINEL_PREFIX = "transcript review"
REVIEW_QUESTIONS = (
    "what did the run actually do (read the transcript, not the note)",
    "where did it go wrong: the directive, the sandbox, the harness or the agent",
    "one concrete fix worth filing as a directive - or 'none, noise'",
)


def week_of(day: datetime | None = None) -> str:
    """The ISO week label a packet is named for: '2026-W41'."""
    day = day or datetime.now()
    iso = day.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def pool(attempts, *, since: datetime, log_dir: Path,
         protected=frozenset()) -> list[dict]:
    """Failed attempts (blocked/killed) started at or after `since` whose run
    log is readable - the candidates the week's sample draws from. Newest
    first; the log join is eval_judge's runs.jsonl one."""
    runs = eval_judge._runs_by_key(Path(log_dir))
    out = []
    for a in attempts:
        if a.outcome not in ("blocked", "killed") or a.repo in protected:
            continue
        try:
            started = datetime.strptime(a.started[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if started < since:
            continue
        records = runs.get((a.repo.lower(), a.directive.lower()), [])
        rec = eval_judge._nearest(records, a.started)
        tail = eval_judge._tail_of((rec or {}).get("log"))
        if not tail:
            continue
        out.append({"repo": a.repo, "directive": a.directive, "agent": a.agent,
                    "install": a.install, "started": a.started,
                    "outcome": a.outcome, "cause": a.cause, "note": a.note,
                    "log": str((rec or {}).get("log") or "")})
    out.sort(key=lambda r: r["started"], reverse=True)
    return out


def sample(candidates: list[dict], n: int, week: str) -> list[dict]:
    """Up to `n` of the candidates, drawn by the week's seed - deterministic,
    so the packet and every re-run name the same failures."""
    if len(candidates) <= n:
        return list(candidates)
    return random.Random(week).sample(candidates, n)


def packet_text(week: str, items: list[dict], pool_size: int) -> str:
    lines = [
        f"# Transcript review {week}",
        "",
        f"{len(items)} of {pool_size} failed attempts in the last "
        f"{LOOKBACK_DAYS} days, sampled deterministically (seed {week!r}). "
        "Each item is read by a Claude; findings file as ordinary directives "
        "- this packet never writes the queue.",
        "",
        "Per item answer:",
    ]
    lines += [f"- {q}" for q in REVIEW_QUESTIONS]
    lines.append("")
    for i, item in enumerate(items, 1):
        lines += [
            f"## {i}. {item['repo']}/{item['directive']}",
            "",
            f"- attempt: {item['agent']} on {item['install']}, "
            f"started {item['started']}",
            f"- outcome: {item['outcome']} ({item['cause'] or 'other'})",
            f"- note: {' '.join(str(item['note']).split())[:200] or '-'}",
            f"- transcript: {item['log']}",
            "",
        ]
    lines += ["## Findings", "",
              "<!-- one bullet per finding the reviewing Claude files as a "
              "directive -->", ""]
    return "\n".join(lines)


def main(args) -> int:
    from agentflow_loop import eval_run
    from directive_queue_mcp import config as qconfig
    settings = eval_run._settings()
    week = getattr(args, "week", None) or week_of()
    out_dir = (Path(args.out) if getattr(args, "out", None)
               else eval_run._state_dir() / "evals" / "transcript-review")
    packet = out_dir / f"{week}.md"
    if packet.exists() and not getattr(args, "force", False):
        print(f"{SENTINEL_PREFIX} {week}: already written ({packet})")
        return 0
    workspace = scorecard.workspace(getattr(args, "workspace", None))
    protected = frozenset(getattr(qconfig, "PROTECTED_REPOS", ()))
    log_dir = getattr(qconfig, "DISPATCH_LOG_DIR", None) or (
        Path(settings.state_dir) / "dispatch_logs" if settings else Path("."))
    attempts = scorecard.collect(workspace, protected)
    candidates = pool(attempts,
                      since=datetime.now() - timedelta(days=LOOKBACK_DAYS),
                      log_dir=log_dir, protected=protected)
    n = int(getattr(args, "n", None) or SAMPLE_N)
    items = sample(candidates, n, week)
    out_dir.mkdir(parents=True, exist_ok=True)
    packet.write_text(packet_text(week, items, len(candidates)),
                      encoding="utf-8")
    print(f"{SENTINEL_PREFIX} {week}: {len(items)} of {len(candidates)} "
          f"failures sampled -> {packet}")
    return 0
