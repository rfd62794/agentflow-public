"""The I/O seams behind `agentflow report improvement` - fail-soft readers.

Every function here returns None (or the best partial structure) rather than
raising, so the report still prints when a ledger, a checkout, `git` or `gh`
is missing. Nothing writes - the same read-only posture as scorecard.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import statistics
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

from agentflow_loop import scorecard

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: The branch a merge subject or gh headRefName names: directive/<slug>.
_BRANCH_RE = re.compile(r"directive/([A-Za-z0-9._-]+)")

#: Dated main-red markers - the shapes the bounded source search looked for:
#: `git grep -n "main_red|main-red|red on main|base_failures" -- packages` finds
#: only in-memory strings (verify.Report.base_failures exists inside a one-off
#: verify report; precheck_recheck reasons say "red on <base>"), and
#: merge_log.jsonl's result vocabulary (verified/merged/refused/deferred/error/
#: published/stopped - safe_merge.LOG_NAME's own docstring) records no dated
#: main-red incident. So today this never matches and the seam returns None =
#: "not instrumented". If a future ledger writes dated incidents, this counts
#: them per window day.
_MAIN_RED_RE = re.compile(r"main[-_ ]red|red on main|base_failures", re.I)

#: What decisions._stale_claim_note writes on a stale interactive claim (the
#: queue-log note carries the phrase, so this works without death_events.jsonl).
_STALE_CLAIM_RE = re.compile(r"stale claim|stale interactive claim|lease expired", re.I)

DEATH_CLASSES = ("refused command", "stale claim", "stalled idle", "other")


def _day(value) -> str:
    """ISO YYYY-MM-DD from a date/datetime or a string."""
    return value.isoformat()[:10] if hasattr(value, "isoformat") else str(value)[:10]


def _days_in(window) -> int:
    """Inclusive calendar-day span of a (start, end) window."""
    return (date.fromisoformat(_day(window[1])) - date.fromisoformat(_day(window[0]))).days + 1


def default_runner(argv) -> str | None:
    """The real `runner(argv) -> str|None` seam: stdout on exit 0, None on any
    failure - never raises, so a missing git/gh degrades instead of breaking."""
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, timeout=120,
                              creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _slug_of_directive(filename: str) -> str:
    """A directive file name -> its branch slug: lowercased, `_` to `-`, .md
    dropped, and a queue name's '/' flattened to '-' ('rebuild/Foo.md' ->
    'rebuild-foo', the slug its dispatch branch carries)."""
    name = str(filename).lower()
    if name.endswith(".md"):
        name = name[:-3]
    return name.replace("/", "-").replace("\\", "-").replace("_", "-")


def _slug_of_branch(text: str) -> str | None:
    match = _BRANCH_RE.search(text or "")
    return match.group(1).lower() if match else None


def _install_map(attempts) -> dict:
    """directive slug -> the install of that directive's MOST RECENT attempt."""
    out = {}
    for a in sorted(attempts, key=lambda x: x.started):
        if a.directive:
            out[_slug_of_directive(a.directive)] = a.install
    return out


def _install_for_slug(inst_map: dict, slug: str) -> str | None:
    """Look a merge branch's slug up in the install map. Dispatch branches are
    `directive/<slugify(repo)>-<file slug>` (worktree.branch_name - the repo
    name rides along as a prefix), so a slug matches a file slug exactly or as
    the suffix after that prefix."""
    if slug in inst_map:
        return inst_map[slug]
    for key in sorted(inst_map, key=len, reverse=True):
        if slug.endswith("-" + key):
            return inst_map[key]
    return None


def _merged_via_gh(runner, window) -> list[tuple[str, str]] | None:
    """[(date, headRefName)] from `gh pr list`, or None = fall back to git log."""
    if not shutil.which("gh"):
        return None
    out = runner(["gh", "pr", "list", "--state", "merged", "--json",
                  "number,headRefName,mergedAt", "--limit", "200"])
    if out is None:
        return None
    try:
        rows = json.loads(out)
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    if not rows:
        return []                                    # gh answered: no merged PRs at all
    start, end = _day(window[0]), _day(window[1])
    # `--limit 200` paginates nothing: if gh answered but no row lands in the
    # window, or the listing saturated the limit while its oldest row is
    # still newer than the window start, the newest-200 slice never reached
    # the window and the count would silently undercount - return None and
    # let the caller fall back to the unbounded git log.
    pairs = [(str(pr.get("mergedAt") or "")[:10], str(pr.get("headRefName") or ""))
             for pr in rows if isinstance(pr, dict)]
    in_window = [p for p in pairs if start <= p[0] <= end]
    if not in_window or (len(rows) >= 200 and min(d for d, _ in pairs) > start):
        return None
    return in_window


def _merged_via_git(repo_root, window, runner) -> list[tuple[str, str]] | None:
    """[(date, subject)] from `git log --merges --first-parent origin/main`.
    --until is exclusive of the end day, so it gets +1 day; %cs still filters."""
    start, end = _day(window[0]), _day(window[1])
    until = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    out = runner(["git", "-C", str(repo_root), "log", "--merges", "--first-parent",
                  f"--since={start}", f"--until={until}",
                  "--format=%H%x09%cs%x09%s", "origin/main"])
    if out is None:
        return None
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and start <= parts[1].strip() <= end:
            rows.append((parts[1].strip(), parts[2].strip()))
    return rows


def merged_prs_per_day(repo_root, window, runner, attempts=()) -> dict | None:
    """Merged-PR throughput in the window, per install and in total.

    gh is OPTIONAL: when `gh pr list` answers it supplies the branch names
    (headRefName); on any failure the git-log path runs silently and the
    report prints `source: git log --merges`. A merge whose `directive/<slug>`
    names no collected directive is `unattributed`; a `-` install shows as
    `unknown`. None when neither source produced rows."""
    rows = _merged_via_gh(runner, window)
    source = "gh"
    if rows is None:
        rows = _merged_via_git(repo_root, window, runner)
        source = "git log --merges"
    if rows is None:
        return None
    days = max(1, _days_in(window))
    installs = _install_map(attempts)
    by_install: dict[str, int] = {}
    by_day: dict[str, int] = {}
    for day, ref in rows:
        install = _install_for_slug(installs, _slug_of_branch(ref) or "")
        key = "unattributed" if install is None else ("unknown" if install == "-" else install)
        by_install[key] = by_install.get(key, 0) + 1
        by_day[day] = by_day.get(day, 0) + 1
    return {"source": source, "count": len(rows), "days": days,
            "per_day": round(len(rows) / days, 2),
            "by_install": {k: {"count": c, "per_day": round(c / days, 2)}
                           for k, c in sorted(by_install.items())},
            "by_day": dict(sorted(by_day.items()))}


def main_red_incidents(state_dir, window) -> dict | None:
    """Dated main-red incidents in <state_dir>/merge_log.jsonl, per window day.

    The bounded search (the _MAIN_RED_RE note above) found no ledger that
    records dated main-red incidents, so this returns None - "not
    instrumented" - rather than a proxy."""
    try:
        text = (Path(state_dir) / "merge_log.jsonl").read_text(encoding="utf-8")
    except (OSError, TypeError):
        return None
    start, end = _day(window[0]), _day(window[1])
    hits = 0
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        stamp = str(row.get("timestamp") or row.get("at") or "")[:10]
        if not (start <= stamp <= end):
            continue
        if _MAIN_RED_RE.search(f"{row.get('result', '')} {row.get('detail', '')}"):
            hits += 1
    if not hits:
        return None
    days = max(1, _days_in(window))
    return {"count": hits, "days": days, "per_day": round(hits / days, 2)}


def _last_review_stamp(log) -> datetime | None:
    """The stamp of the last `-> Review` line in a queue log (scorecard's own
    line parser and stamp reader)."""
    stamp = None
    for raw in log or ():
        m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
        if m is not None and m.group("new").strip() == "Review":
            stamp = scorecard._when(m.group("at")) or stamp
    return stamp


def review_pile(workspace, now, protected=None) -> dict | None:
    """Per repo: directives whose queue status is `Review` NOW - count, median
    age and the oldest one's name. Current state, not windowed; a repo whose
    paths raise OSError is skipped and protected repos are never read."""
    try:
        from directive_queue_mcp import config as qconfig
        from directive_queue_mcp import scanner, store
        skip = frozenset(protected if protected is not None else qconfig.PROTECTED_REPOS)
        pile: dict[str, list[tuple[str, float]]] = {}
        for repo in scanner.discover_repos(Path(workspace)):
            if repo.name in skip:
                continue                                     # never read
            for path in scanner.discover_directive_files(repo):
                try:
                    st = store.read_state(path)
                except OSError:
                    continue
                if st is None or st.status != "Review":
                    continue
                stamp = _last_review_stamp(st.log)
                if stamp is None:
                    continue
                age_h = max(0.0, (now - stamp).total_seconds() / 3600)
                pile.setdefault(repo.name, []).append((scanner.queue_name(path), age_h))
        return {repo: {"count": len(rows),
                       "median_age_h": round(statistics.median(a for _, a in rows), 1),
                       "oldest": {"directive": max(rows, key=lambda r: r[1])[0],
                                  "age_h": round(max(rows, key=lambda r: r[1])[1], 1)}}
                for repo, rows in sorted(pile.items())}
    except Exception:                                                    # noqa: BLE001
        return None


def death_class_counts(attempts) -> dict:
    """Over blocked/killed attempts: refused command (cause refused), stale
    claim (the note phrase decisions._stale_claim_note writes), stalled idle
    (cause stalled), other - from the queue-log note, no death_events needed."""
    out = {name: 0 for name in DEATH_CLASSES}
    for a in attempts:
        if a.outcome not in ("blocked", "killed"):
            continue
        if a.cause == "refused":
            out["refused command"] += 1
        elif _STALE_CLAIM_RE.search(a.note or ""):
            out["stale claim"] += 1
        elif a.cause == "stalled":
            out["stalled idle"] += 1
        else:
            out["other"] += 1
    return out


def readiness_summary() -> dict:
    """The fine-tune readiness gauge, once, fleet-level, current state - the
    exported silver/evals files through readiness.readiness(*default_paths()),
    or {"unavailable": <reason>} on a raise or a missing export."""
    try:
        from agentflow_loop import readiness as rd
        silver, evals = rd.default_paths()
        missing = [p.name for p in (Path(silver), Path(evals)) if not p.is_file()]
        if missing:
            return {"unavailable": f"missing exports ({', '.join(missing)})"}
        r = rd.readiness(silver, evals)
        return {"ready": r.ready, "trajectories": r.trajectories,
                "eval_health": r.eval_health, "skill_share": r.skill_share}
    except Exception as exc:                                             # noqa: BLE001
        return {"unavailable": str(exc)}


def repo_root() -> Path:
    """The AgentFlow checkout root, derived from this file's path."""
    return Path(__file__).resolve().parents[3]
