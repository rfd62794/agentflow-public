"""The dirt classifier's digest surface: record, doctor and report rows.

Split out of dirt.py (the 600-line ratchet): dirt.py holds the per-repo
classification core - RepoDirt, the git probes, classify_repo, scan - while
this module owns everything that takes `settings` and renders for a human
surface. The record shape is the contract: scan_summary writes levels.json's
"dirt" entry each flow pass, and doctor_checks/beat_report replay it between
scans so neither pays the scan cost.

Surfaces:

    scan_summary(settings) the levels.json "dirt" record the flow level writes
    doctor_checks(settings) (ok, line) rows replayed from that record - doctor
                           never pays the scan, the flow level already did
    report_lines(settings) the `agentflow dirt` text
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from agentflow_loop import dirt

#: Per-repo rows one doctor pass may add; a wider workspace gets a "+N more".
ROW_CAP = 25
#: Internal wall-clock cap under the flow step's own bound (the step adds its
#: hard-stop wrapper on top).
SCAN_BUDGET_S = 45.0


def scan_summary(settings, *, now: datetime | None = None,
                 budget_s: float | None = SCAN_BUDGET_S, **seams) -> dict:
    """The levels.json "dirt" record the flow level writes each pass - the one
    the beat report and doctor read between scans. The internal budget sits
    under the step's own bound so a slow workspace yields a partial record
    instead of an abandoned worker and no record at all."""
    now = now or datetime.now()
    rows, meta = dirt.scan(settings, budget_s=budget_s, **seams)
    return {
        "at": now.isoformat(timespec="seconds"),
        "dirty": len(rows),
        **meta,
        "repos": {r.repo: {"type": r.dirt_type, "verdict": r.verdict,
                           "tags": list(r.tags), "path": str(r.path),
                           "evidence": r.evidence} for r in rows},
    }


def _record(settings) -> dict | None:
    """The last scan record off levels.json - missing/corrupt is simply no rows."""
    import json
    try:
        data = json.loads((Path(settings.state_dir) / "levels.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rec = data.get("dirt")
    return rec if isinstance(rec, dict) else None


def doctor_checks(settings) -> list[tuple[bool, str]]:
    """(ok, line) per dirty/blocked repo from the flow level's last scan.
    Only `active` reads ok - every other verdict is a finding a beat can
    surface; an absent record contributes nothing, never a fake pass. The
    scan-level rows (+N more, partial) say `dirt watch:` so doctor never
    reads their first word as a repo name."""
    rec = _record(settings)
    if not rec:
        return []
    repos = rec.get("repos")
    if not isinstance(repos, dict):
        return []
    out: list[tuple[bool, str]] = []
    names = sorted(repos)
    for name in names[:ROW_CAP]:
        row = repos.get(name)
        row = row if isinstance(row, dict) else {}
        verdict = str(row.get("verdict") or "needs-human")
        line = (f"dirt: {name} {row.get('type', 'unknown')} {verdict} "
                f"{row.get('evidence', '')}").rstrip()
        out.append((verdict == "active", line))
    if len(names) > ROW_CAP:
        out.append((False, f"dirt watch: +{len(names) - ROW_CAP} more dirty repos "
                           "(`agentflow dirt` names them all)"))
    if rec.get("partial"):
        out.append((True, "dirt watch: last scan partial "
                          f"({rec.get('checked', '?')}/{rec.get('total', '?')} repos)"))
    return out


def report_lines(settings, *, budget_s=None, git=None, repos=None,
                 pending=None, runs=None, alive=None) -> list[str]:
    """`dirt: <repo> <type> <verdict> <evidence>` per dirty or blocked
    checkout, plus one summary row - the `agentflow dirt` output. Clean repos
    produce no lines."""
    rows, meta = dirt.scan(settings, git=git, budget_s=budget_s, repos=repos,
                           pending=pending, runs=runs, alive=alive)
    lines = [f"dirt: {r.repo} {r.dirt_type} {r.verdict} {r.evidence}".rstrip()
             for r in rows]
    tail = (f"dirt: {len(rows)} of {meta['total']} repos dirty/blocked "
            f"in {meta['elapsed_s']}s")
    if meta["partial"]:
        tail += f" (partial - checked {meta['checked']}/{meta['total']})"
    lines.append(tail)
    return lines
