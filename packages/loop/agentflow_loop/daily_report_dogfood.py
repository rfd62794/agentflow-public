"""daily_report's dog-food loop and its tiny state file (split under the
600-line architecture ratchet, 2026-10-11): Steps A and B - file a followup
for each top recurring dispatch-failure cause, and promote causes no
directive already tracks into Draft directive stubs.

The shared constants (ACTOR, EXAMPLE_ROWS, FOLLOWUP_TOP, PROMOTE_COUNT) and
the Report dataclass live in daily_report and are read through call-time
imports so the two modules never import each other at load time -
daily_report calls `_load_state`, `_save_state` and `_dogfood` from here.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from agentflow_loop import followups, scorecard

if TYPE_CHECKING:
    from agentflow_loop.daily_report import Report


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def _save_state(path: Path, state: dict) -> None:
    """Same tempfile.mkstemp + os.replace atomic write levels._save/followups._write use."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dr-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _directive_tracks(repo_root: Path, cause: str) -> bool:
    """True when some docs/directives/*.md plausibly names this cause already - a loose
    substring scan, same posture as directive_lint's citation check: a miss just means a
    followup a human can still re-point by hand."""
    folder = repo_root / "docs" / "directives"
    try:
        files = list(folder.glob("*.md"))
    except OSError:
        return False
    needle = cause.lower().replace("_", " ")
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if needle in text or cause.lower() in text:
            return True
    return False


def _followup_text(cause: str, count: int, report: Report) -> str:
    from agentflow_loop import daily_report
    examples = "; ".join(
        report.cause_examples.get(cause, [])[:daily_report.EXAMPLE_ROWS])
    text = (f'"{cause}" is a recurring dispatch failure cause ({count}x in 7d)'
            + (f": {examples}" if examples else ""))
    return text[:followups.MAX_TEXT]


def _file_for(repo_root: Path, cause: str, count: int, report: Report,
              now: datetime, seams, open_items: list) -> str | None:
    """Step A's single filing, shared with Step B's "no open item yet" case."""
    from agentflow_loop import daily_report
    fu_path = repo_root / "docs" / "FOLLOWUPS.md"
    item = seams.add_followup(fu_path, _followup_text(cause, count, report),
                              daily_report.ACTOR,
                              now, source=f"daily report {report.date}")
    open_items.append(item)
    return f"filed F{item.n}: \"{cause}\" ({count}x in 7d)"


def _dogfood(repo_root: Path, report: Report, settings, state: dict,
             now: datetime, seams) -> list[str]:
    """Steps A and B. Step A: the top-2 *recurring* causes (count >= report_promote_count -
    "a cause seen N times"), no open mention -> one followup each. Step B: any cause at
    that count, untracked -> promote its open followup(s) into a Draft stub. Both dedup:
    filing skips causes an open item or a docs/directives file already names; promoting
    skips causes daily_report.json already promoted."""
    from agentflow_loop import daily_report
    promoted = state.setdefault("promoted", {})
    threshold = daily_report.PROMOTE_COUNT
    if settings is not None:
        try:
            threshold = int((getattr(settings, "report", None) or {}).get(
                "report_promote_count", daily_report.PROMOTE_COUNT))
        except (TypeError, ValueError):
            threshold = daily_report.PROMOTE_COUNT
    if threshold <= 0:
        threshold = daily_report.PROMOTE_COUNT

    fu_path = repo_root / "docs" / "FOLLOWUPS.md"
    open_items = [i for i in seams.load_followups(fu_path) if not i.closed]
    # Only the named scorecard.CAUSES buckets are actionable: "requeued" is an
    # outcome, not a cause, and "other" names nothing a Draft could fix.
    names = {name for name, _ in scorecard.CAUSES}
    ranked = [(c, n) for c, n in report.causes_7d
              if c in names and n >= threshold]
    tracked = {c: _directive_tracks(repo_root, c) for c, _ in ranked}
    actions: list[str] = []

    def mentions(cause: str) -> list:
        needle = cause.lower()
        return [i for i in open_items if needle in i.text.lower()]

    # Step A - the top 1-2 recurring causes with no open fix (no open followup naming
    # them and no directive already tracking them).
    for cause, count in ranked[:daily_report.FOLLOWUP_TOP]:
        if tracked[cause] or mentions(cause):
            continue
        try:
            actions.append(_file_for(repo_root, cause, count, report,
                                     now, seams, open_items))
        except Exception as exc:                                        # noqa: BLE001
            actions.append(f"could not file a followup for \"{cause}\": {exc}")

    # Step B - promotion: any recurring cause with no directive tracking it. Its ids are
    # whichever open followups name it (this run's or an earlier one's); when none does,
    # one is filed first - promote() needs at least one open item to carry.
    for cause, count in ranked:
        if tracked[cause] or cause in promoted:
            continue
        ids = [i.n for i in mentions(cause)]
        try:
            if not ids:
                actions.append(_file_for(repo_root, cause, count, report,
                                         now, seams, open_items))
                ids = [i.n for i in mentions(cause)]
            title = f'Daily report: reduce "{cause}" dispatch failures'
            slug = re.sub(r"[^A-Za-z0-9]+", "_", cause).strip("_").title()
            filename = f"Daily_Report_{slug}_Directive.md"
            out = seams.promote_followups(fu_path, ids,
                                          repo_root / "docs" / "directives" / filename,
                                          title, daily_report.ACTOR, now)
            promoted[cause] = Path(out).name
            actions.append(f"promoted {', '.join(f'F{i}' for i in ids)} "
                           f"-> {Path(out).name} (Draft)")
            open_items = [i for i in open_items if i.n not in ids]
        except Exception as exc:                                        # noqa: BLE001
            actions.append(f"promotion of \"{cause}\" refused: {exc}")
    return actions
