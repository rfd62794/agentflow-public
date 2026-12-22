"""The agent-type scorecard: what each kind of agent costs and how often its work lands.

docs/directives/Agent_Type_Scorecard_Directive.md (agent-types spec, 2026-09-24): reusable types
pay off only if you can see which type-and-lane pair earns its cost. Per agent type:

  runs          dispatches of that type (runs.jsonl; the `type` field since #131, else the
                assignee's default - claude/devin runs were builders)
  directives    distinct directives those runs worked on
  retries       runs - directives
  merged        directives, last run of this type, now Done
  first pass    merged ones that got there in one run without bouncing back out of Review
                (a Review -> In progress / Blocked entry in the status log is a bounce)
  est. $/merge  the merged directives' est. USD (rollup, incl. child directives) / how many
                had a price - always labeled "est.", "n/a" when nothing was priced
  ctx/merge     context tokens per accepted (merged) directive - context.tokens_by_work,
                joined through the spawn records' work_id, "n/a" when the ledger
                has no context records for it

`week_anomalies` compares the last 7 days with the 7 before: a type whose first-pass
rate's Wilson 95% interval sits entirely below last week's, or whose est. $/merge
doubled, is one attention line for the overseer brief (anomalies.fresh: once while the
condition holds). The rate alert needs `min_n` merged in both weeks (default LOW_N =
15; a smaller window leaves a quiet "insufficient sample" note instead of alerting);
the cost alert still needs MIN_MERGED priced merges.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import lineage
from .anomalies import Anomaly
from .interval import LOW_N, low_n, rate_text, wilson

WEEK = timedelta(days=7)
MIN_MERGED = 3
COST_FACTOR = 2.0
_BOUNCE = re.compile(r"Review\s*→\s*(In progress|Blocked)")


def run_type(run: dict) -> str:
    kind = str(run.get("type") or "")
    if kind:
        return kind
    agent = str(run.get("agent") or "")
    if agent.startswith(("claude", "devin")):
        return "builder"
    return "specialist" if agent == "tobor" else (agent or "?")


@dataclass
class Card:
    type: str
    runs: int = 0
    directives: int = 0
    merged: int = 0
    first_pass: int = 0
    usd: float = 0.0
    priced: int = 0
    ctx_tokens: int = 0
    ctx_count: int = 0

    @property
    def retries(self) -> int:
        return self.runs - self.directives

    @property
    def pass_rate(self) -> float | None:
        return self.first_pass / self.merged if self.merged else None

    @property
    def usd_per_merge(self) -> float | None:
        return self.usd / self.priced if self.priced else None

    @property
    def tokens_per_merge(self) -> int | None:
        return self.ctx_tokens // self.ctx_count if self.ctx_count else None


def _started(run: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(run.get("started"))).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def cards(runs: list[dict], status: dict[str, str], logs: dict[tuple[str, str], list[str]],
          cost, *, tokens=None, since: datetime | None = None,
          until: datetime | None = None) -> dict[str, Card]:
    """{type: Card} over the runs started in [since, until). `cost(slug)` is a directive's
    est. USD incl. children, or None when nothing about it was priced; `tokens(slug)` is
    its context tokens (tokens_by_work incl. children), or None when the ledger has none."""
    picked = []
    for r in runs:
        t = _started(r)
        if (since and (t is None or t < since)) or (until and (t is None or t >= until)):
            continue
        if r.get("repo") and r.get("file"):
            picked.append(r)
    out: dict[str, Card] = {}
    per_directive: dict[tuple[str, str], list[dict]] = {}
    for r in picked:
        card = out.setdefault(run_type(r), Card(run_type(r)))
        card.runs += 1
        per_directive.setdefault((str(r["repo"]), str(r["file"])), []).append(r)
    for (repo, file), rs in per_directive.items():
        for kind in {run_type(r) for r in rs}:
            out[kind].directives += 1
        last = max(rs, key=lambda r: str(r.get("started") or ""))
        card = out[run_type(last)]
        slug = lineage.directive_slug(repo, file)
        if status.get(slug) != "Done":
            continue
        card.merged += 1
        log = logs.get((repo, file)) or logs.get((repo.lower(), file.lower())) or []
        if len(rs) == 1 and not any(_BOUNCE.search(str(e)) for e in log):
            card.first_pass += 1
        usd = cost(slug)
        if usd is not None:
            card.usd += usd
            card.priced += 1
        if tokens is not None:
            tok = tokens(slug)
            if tok is not None:
                card.ctx_tokens += int(tok)
                card.ctx_count += 1
    return out


def lines(found: dict[str, Card]) -> list[str]:
    from . import context as _context
    any_ctx = any(c.ctx_count for c in found.values())
    out = []
    for kind in sorted(found, key=lambda k: (-found[k].runs, k)):
        c = found[kind]
        rate = rate_text(c.first_pass, c.merged)
        if c.merged and low_n(c.merged):
            rate += " low n"
        usd = "est. n/a" if c.usd_per_merge is None else f"est. ${c.usd_per_merge:,.2f}"
        toks = ""
        if any_ctx:
            toks = ("; ctx n/a" if c.tokens_per_merge is None
                    else f"; {_context.fmt_tokens(c.tokens_per_merge)} ctx per merged")
        out.append(f"{kind}: {c.runs} run{'s' if c.runs != 1 else ''}, {c.directives} "
                   f"directive{'s' if c.directives != 1 else ''}, {c.retries} "
                   f"retr{'ies' if c.retries != 1 else 'y'}; {c.merged} merged, first pass "
                   f"{rate}; {usd} per merged directive{toks}")
    return out


def _rate_ci(k: int, n: int) -> str:
    """`40% (8/20, 95% CI 22-61%)` - the rate cell an anomaly line prints."""
    lo, hi = wilson(k, n)
    return f"{k / n:.0%} ({k}/{n}, 95% CI {lo * 100:.0f}-{hi * 100:.0f}%)"


def week_anomalies(runs, status, logs, cost, now: datetime, min_n: int = LOW_N,
                   quiet: list[str] | None = None) -> list[Anomaly]:
    now = now.replace(tzinfo=None)
    this = cards(runs, status, logs, cost, since=now - WEEK, until=now + timedelta(seconds=1))
    last = cards(runs, status, logs, cost, since=now - 2 * WEEK, until=now - WEEK)
    out = []
    for kind, c in sorted(this.items()):
        before = last.get(kind)
        if before is None:
            continue
        if c.merged >= min_n and before.merged >= min_n:
            now_ci = wilson(c.first_pass, c.merged)
            was_ci = wilson(before.first_pass, before.merged)
            if now_ci[1] < was_ci[0]:            # disjoint intervals: a drop, not noise
                out.append(Anomaly(f"scorecard:{kind}:pass", "scorecard",
                                   f"agent type {kind}: first-pass rate fell to "
                                   f"{_rate_ci(c.first_pass, c.merged)} this week from "
                                   f"{_rate_ci(before.first_pass, before.merged)}"))
        elif quiet is not None:
            quiet.append(f"agent type {kind}: first-pass {c.first_pass}/{c.merged} vs "
                         f"{before.first_pass}/{before.merged}: insufficient sample "
                         f"(n < {min_n}), no alert")
        if c.merged >= MIN_MERGED and before.merged >= MIN_MERGED \
                and c.priced >= MIN_MERGED and before.priced >= MIN_MERGED \
                and before.usd_per_merge \
                and c.usd_per_merge >= COST_FACTOR * before.usd_per_merge:
            out.append(Anomaly(f"scorecard:{kind}:cost", "scorecard",
                               f"agent type {kind}: est. ${c.usd_per_merge:,.2f} per merged "
                               f"directive this week, {c.usd_per_merge / before.usd_per_merge:.1f}x "
                               f"last week's est. ${before.usd_per_merge:,.2f}"))
    return out
