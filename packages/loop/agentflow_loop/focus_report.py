"""The daily report's ## Focus section: the focused family's own ledger view
(hyper-focus spec §2.6).

Kept out of daily_report.py the way eval_report.py holds the Evals section -
that file sat a few lines under the 600-line architecture ratchet before this
directive. `section()` returns render-ready lines and names one gap when the
data is unmeasurable; daily_report stores the tuple on Report.focus and renders
it verbatim.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

#: render_markdown's line when section() could not measure (the gap itself is
#: already named in report.gaps - this is the in-place "couldn't measure", the
#: same convention "## WIP limits" uses for a missing agentflow_loop.wip).
UNAVAILABLE = ("unavailable - Focus_Levels_Admission_Directive.md not yet merged "
               "(agentflow_loop.focus_state missing)",)


def section(settings, now: datetime, gaps: list[str]) -> tuple[str, ...] | None:
    """Render-ready lines for the focused family's progress, blockers and
    throughput from propel_outcomes.jsonl; None plus one named entry in `gaps`
    when unmeasurable. `off` focus renders as its own line - an off state is a
    fact, not a missing source."""
    try:
        from agentflow_loop import focus_state
    except ImportError:
        gaps.append("focus section: unavailable, "
                    "Focus_Levels_Admission_Directive.md not yet merged "
                    "(agentflow_loop.focus_state missing)")
        return None
    if settings is None:
        gaps.append("focus section: unavailable - no install settings "
                    "(state_dir/board_file needed)")
        return None
    try:
        return _lines(focus_state, settings, now)
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"focus section: agentflow_loop.focus_state failed ({exc})")
        return None


def _row_at(row: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(row.get("at") or ""))
    except ValueError:
        return None


def _in_window(at: datetime | None, since: datetime) -> bool:
    if at is None:
        return False
    try:
        return at >= since
    except TypeError:                                   # mixed naive/aware
        return at.replace(tzinfo=None) >= since.replace(tzinfo=None)


def _lines(focus_state, settings, now: datetime) -> tuple[str, ...]:
    """Every outcome row's key is `repo`, so family filtering is exact;
    non-family rows never reach a line."""
    from agentflow_loop import propel
    board = focus_state.load_board(settings)
    if board is None or not board.focus:
        return ("focus: off - nothing is focused",)
    level = focus_state.current(settings, now)
    family = focus_state.family_repos(
        board, getattr(settings, "board_focus_local", ()) or ())
    wanted = {str(r).lower() for r in family}
    try:
        rows = [json.loads(line) for line in
                (Path(settings.state_dir) / propel.OUTCOMES_FILE)
                .read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        rows = []
    rows = [r for r in rows if str(r.get("repo") or "").lower() in wanted]
    lines = [f"focus: {board.focus} (level {level})"]
    if not rows:
        lines.append("no roadmap step outcomes recorded for the family")
        return tuple(lines)
    latest: dict[str, dict] = {}
    for r in rows:                              # the ledger is append-ordered
        latest[str(r.get("repo"))] = r
    lines += [f"{repo}: latest step {r.get('step')} {r.get('result')} "
              f"({str(r.get('at'))[:10]})" for repo, r in sorted(latest.items())]
    week = [r for r in rows if _in_window(_row_at(r), now - timedelta(days=7))]
    lines += [f"blocked: {r.get('repo')} step {r.get('step')} "
              f"{r.get('result')} ({str(r.get('at'))[:10]})"
              for r in week if r.get("result") in ("blocked", "circuit-broken")]
    merged = sum(1 for r in week if r.get("result") == "merged")
    lines.append(f"throughput (7d): {len(week)} step outcome(s), {merged} merged")
    return tuple(lines)
