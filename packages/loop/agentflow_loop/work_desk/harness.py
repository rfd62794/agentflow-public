"""The harness section: Review-pile counts, live runs, budget lines and autopilot status.

Every read is a probe callable (so tests pass fakes) and every probe failure becomes a
finding, never a crash. Nothing here runs a verify or calls gh: the Review pile comes from
the queue rows the collector already scanned plus, when present, the stored triage
snapshot `<state_dir>/review-triage.json` (the list `agentflow review-triage --json` prints)."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from .model import Finding, Harness, RepoEntry

TRIAGE_FILE = "review-triage.json"
BUDGET_LINES = 14


NO_BUDGET = "budget: no cached reading"


def cached_budget_text(settings, spend=None, render=None) -> str:
    """The budget report from the saved picture only. `spend.cached` is a read; `refresh`
    (what `spend.text` / `spend.current` fall back to) polls the Devin quota seam and rewrites
    budget.json, budget-status.json and devin-usage.jsonl, so it is never called here."""
    if spend is None:
        from agentflow_loop import spend
    picture = spend.cached(settings)
    if picture is None:
        return NO_BUDGET
    if render is None:
        from agentflow_budget import report
        render = report.render_text
    text = render(picture)
    remaining = (picture.get("rollup") or {}).get("remaining") or []
    return "\n".join([text, "remaining budgets:", *remaining]) if remaining else text


def default_probes(settings) -> SimpleNamespace:
    def live_runs() -> dict:
        from agentflow_loop import run_alive
        from directive_queue_mcp import runner
        recs = runner.last_runs()
        alive = [k for k, rec in recs.items()
                 if run_alive.run_alive(rec, pid_check=runner.pid_alive)]
        return {"live": len(alive), "rows": sorted("/".join(k) for k in alive)[:12]}

    def autopilot() -> str:
        from agentflow_loop import autopilot as ap
        return ap.status_line()

    return SimpleNamespace(live_runs=live_runs, autopilot=autopilot,
                           budget_text=lambda: cached_budget_text(settings))


def review_pile(repos: list[RepoEntry], state_dir, read_text) -> tuple[dict, list[Finding]]:
    findings: list[Finding] = []
    per_repo = {r.name: r.queue.counts.get("Review", 0) for r in repos
                if r.queue and r.queue.counts.get("Review")}
    oldest = sorted((dict(row, repo=r.name) for r in repos if r.queue
                     for row in r.queue.oldest_review), key=lambda x: -x["days"])[:5]
    pile = {"rows": sum(per_repo.values()),
            "by_repo": dict(sorted(per_repo.items(), key=lambda kv: (-kv[1], kv[0]))[:10]),
            "oldest": oldest, "triage": None}
    text = read_text(Path(state_dir) / TRIAGE_FILE) if state_dir else None
    if text is None:
        findings.append(Finding("harness", "info",
                                f"no stored review triage ({TRIAGE_FILE}); run `agentflow "
                                "review-triage --json` to label the pile"))
        return pile, findings
    try:
        rows = json.loads(text)
        counts = Counter(str(r.get("label")) for r in rows if isinstance(r, dict))
        pile["triage"] = dict(sorted(counts.items()))
    except (ValueError, AttributeError):
        findings.append(Finding("harness", "warn", f"{TRIAGE_FILE} is not a JSON list of rows"))
    return pile, findings


def build(settings, repos: list[RepoEntry], read_text, probes=None) -> Harness:
    probes = probes or default_probes(settings)
    h = Harness()
    h.review_pile, h.findings = review_pile(repos, getattr(settings, "state_dir", None),
                                            read_text)
    for attr, apply in (
            ("live_runs", lambda v: setattr(h, "live_runs", v)),
            ("budget_text", lambda v: setattr(h, "budget_lines",
                                              [x.rstrip() for x in str(v).splitlines()
                                               if x.strip()][:BUDGET_LINES])),
            ("autopilot", lambda v: setattr(h, "autopilot", str(v)))):
        try:
            apply(getattr(probes, attr)())
        except Exception as exc:                                     # noqa: BLE001
            h.findings.append(Finding("harness", "warn",
                                      f"{attr} unavailable ({type(exc).__name__}: {exc})"[:200]))
    return h
