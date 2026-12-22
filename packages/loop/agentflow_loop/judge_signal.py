"""What Robert saw when he decided a Review: the branch diff stat, the verify
evidence and the review findings - the judge's real signal.

The first calibration scored kappa 0.07 because the prompt carried the run's
own closing narration, not the evidence the Review was decided on. `gather`
rebuilds that evidence for one labelled item:

- branch/head come from the directive's queue block, but a reused dispatch
  branch's head_commit is the LAST Review's tip - so the attempt's head is
  the evidence record (for this repo and branch) whose `at` is nearest
  before the attempt's end, and head_commit is the fallback only for the
  directive's latest attempt;
- verify text is rendered from the sha-keyed evidence record plus the
  stored lane report when one exists (sparse - optional);
- review text is the stored verdict JSON's findings (cap 10), else the
  per-directive markdown note's first NOTE_CHARS characters;
- diff stat is one read-only `git diff --stat base...head` through the
  injected `git` seam, capped at DIFF_STAT_LIMIT lines, falling back to the
  evidence record's scope list when git cannot answer (gc'd sha, gone
  branch) - never a guess.

Never raises: every missing source is an empty string and `empty` is True
when none was found -> the item skips as "no-signal", never judged on the
log tail alone.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

DIFF_STAT_LIMIT = 40
NOTE_CHARS = 1500
FINDINGS_LIMIT = 10

# The pulse runs under pythonw: every child process starts hidden or a window
# flashes each pass (test_no_popups guards this).
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# Only a pure hex sha may become a `git diff` argument or the `@{sha}` part of
# a sha-keyed filename - base/head are queue-block text and evidence fields,
# and anything else (a dash-leading option, a `..` segment) must never reach
# the git seam or a path join. A non-hex value reads as "unresolvable".
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")


@dataclass(frozen=True)
class Signal:
    diff_stat: str = ""
    verify: str = ""
    review: str = ""
    branch: str = ""
    head: str = ""
    sources: tuple = field(default_factory=tuple)
    empty: bool = True


def _git(repo_dir, *args) -> tuple[int, str]:
    """The default git seam: one read-only `git -C <repo_dir> ...` call."""
    try:
        proc = subprocess.run(["git", "-C", str(repo_dir), *args],
                              capture_output=True, text=True, timeout=30,
                              creationflags=_NO_WINDOW)
        return proc.returncode, proc.stdout or ""
    except Exception:                                            # noqa: BLE001
        return 1, ""


def _sha(value) -> str:
    """`value` when it is a hex sha, else "" - the gate every git/sha-keyed
    lookup passes through, so queue text can never smuggle a git option or a
    path segment."""
    text = str(value or "").strip()
    return text if _SHA_RE.fullmatch(text) else ""


def _as_dt(stamp):
    """A naive datetime for nearest-before comparisons; tz dropped so a
    queue-log '2026-10-10 08:01' and an evidence iso-with-offset compare."""
    try:
        return datetime.fromisoformat(str(stamp).strip()).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _queue_state(path: Path):
    try:
        from directive_queue_mcp import store
        return store.read_state(path)
    except Exception:                                            # noqa: BLE001
        return None


def _is_latest_attempt(item: dict, state) -> bool:
    """True when this item is the directive's last dispatch attempt - the
    only case where the queue block's head_commit still names its tip."""
    from agentflow_loop import scorecard
    try:
        atts = scorecard.attempts(
            str(item.get("repo") or ""), str(item.get("directive") or ""),
            state.log, model=state.model, agent_type=state.agent_type,
            assigned_to=state.assigned_to)
    except Exception:                                            # noqa: BLE001
        return False
    return bool(atts) and atts[-1].started == item.get("started")


def _evidence_for(repo: str, branch: str, cutoff, state_dir):
    """The evidence record for (repo, branch) whose `at` is nearest before
    `cutoff` (None cutoff = newest), or None. Records live at
    <state_dir>/evidence/<repo>__<head12>.json."""
    from agentflow_loop import evidence
    try:
        prefix = evidence.ref(repo, "")            # "<repo>__" - the file stem
        best, best_at = None, None
        for f in evidence.dir_for(state_dir).glob(prefix + "*.json"):
            ev = evidence.read(repo, f.name[len(prefix):-len(".json")], state_dir)
            if ev is None or ev.branch != branch:
                continue
            at = _as_dt(ev.at)
            if at is None or (cutoff is not None and at > cutoff):
                continue
            if best_at is None or at > best_at:
                best, best_at = ev, at
        return best
    except Exception:                                            # noqa: BLE001
        return None


def _lane_report(state_dir, repo: str, branch: str, head: str) -> dict | None:
    if not (state_dir and branch and head):
        return None
    try:
        from agentflow_loop import verify_reports
        return verify_reports.stored_report(Path(state_dir), repo, branch, head)
    except Exception:                                            # noqa: BLE001
        return None


def _verify_text(ev, lane: dict | None, branch: str, head: str) -> str:
    """Short plain `name - value` lines: a `:` after the name is what the
    generic redaction pass eats, so paths and counts never sit after one.
    The branch/head lines only exist when real evidence does - a bare
    branch is context, not a found source."""
    lines = []
    if ev is not None or lane:
        if branch:
            lines.append(f"branch - {branch}")
        if head:
            lines.append(f"head - {head[:12]}")
    if ev is not None:
        suite = ev.suite or {}
        lines.append(
            f"suite - {suite.get('passed', 0)} passed, "
            f"{suite.get('failed', 0)} failed, {suite.get('skipped', 0)} skipped")
        if suite.get("cmd"):
            lines.append(f"suite cmd - {suite['cmd']}")
        if ev.lint:
            lines.append(f"lint - {'pass' if ev.lint.get('passed') else 'fail'}")
        else:
            lines.append("lint - not run")
        lines.append(f"merge clean - {'yes' if ev.merged_tree else 'no'}")
    if lane:
        lines.append(f"lane outcome - {lane.get('outcome') or 'unknown'}")
        if lane.get("line"):
            lines.append(f"lane line - {lane['line']}")
        new = lane.get("new_failures") or []
        lines.append("new failures - "
                     + (", ".join(str(x) for x in new[:FINDINGS_LIMIT])
                        if new else "none"))
    return "\n".join(lines)


def _review_text(reviews_dir, repo: str, directive: str, branch: str,
                 head: str) -> str:
    from agentflow_loop import act, review_step
    verdict = None
    if branch and head:
        try:
            verdict = review_step.stored_verdict(Path(reviews_dir), repo,
                                                 branch, head)
        except Exception:                                        # noqa: BLE001
            verdict = None
    if verdict:
        lines = [f"review verdict - {verdict.get('verdict')}",
                 f"merge eligible - {'yes' if verdict.get('merge_eligible') else 'no'}"]
        removed = verdict.get("removed_tests") or []
        if removed:
            lines.append("removed tests - "
                         + ", ".join(str(r) for r in removed[:FINDINGS_LIMIT]))
        for f in (verdict.get("findings") or [])[:FINDINGS_LIMIT]:
            if isinstance(f, dict):
                lines.append(f"finding - {f.get('file') or '-'}:"
                             f"{f.get('line') or '?'} - {f.get('scenario') or ''}")
        return "\n".join(lines)
    stem = act._safe(Path(directive).stem)
    notes = sorted(Path(reviews_dir).glob(f"{act._safe(repo)}--{stem}*.md"),
                   key=lambda p: p.name, reverse=True)
    for note in notes:
        try:
            text = note.read_text(encoding="utf-8", errors="replace")[:NOTE_CHARS]
        except OSError:
            continue
        if text.strip():
            return "review note -\n" + text
    return ""


def _diff_stat(repo_dir: Path, base: str, head: str, ev, git) -> str:
    base, head = _sha(base), _sha(head)
    code, out = 1, ""
    if base and head:
        code, out = git(repo_dir, "diff", "--stat", "--stat-width=120",
                        f"{base}...{head}")
    if code != 0:
        # git cannot answer (gc'd sha, gone branch): the evidence record's
        # scope list as a bare file list, never a guess
        if ev is not None and ev.scope:
            return "\n".join(str(s) for s in ev.scope[:DIFF_STAT_LIMIT])
        return ""
    text = (out or "").strip("\n")
    if not text.strip():
        return "(empty diff)"
    lines = text.splitlines()
    if len(lines) > DIFF_STAT_LIMIT:
        lines = lines[:DIFF_STAT_LIMIT] + [f"... {len(lines) - DIFF_STAT_LIMIT} more files"]
    return "\n".join(lines)


def gather(item: dict, *, workspace, state_dir, reviews_dir, git=None) -> Signal:
    """The evidence Robert saw for one labelled item. Read-only file reads
    plus one read-only git call through `git`; never raises."""
    git = git or _git
    repo = str(item.get("repo") or "")
    directive = str(item.get("directive") or "")
    workspace = Path(workspace)
    state = _queue_state(workspace / repo / "docs" / "directives" / directive)
    branch = str(getattr(state, "branch", None) or "")
    base = str(getattr(state, "base_commit", None) or "")
    head = str(getattr(state, "head_commit", None) or "")
    ev = None
    if state_dir and branch:
        cutoff = _as_dt(item.get("ended") or item.get("started") or "")
        ev = _evidence_for(repo, branch, cutoff, state_dir)
    if ev is not None:
        base, head = ev.base or base, ev.head or head
    elif state is None or not _is_latest_attempt(item, state):
        base, head = "", ""
    # the sha gate: only hex may reach git diff, stored_report's @{sha} or
    # stored_verdict's @{sha} - anything else resolves to nothing
    base, head = _sha(base), _sha(head)
    diff_stat = _diff_stat(workspace / repo, base, head, ev, git)
    verify = _verify_text(ev, _lane_report(state_dir, repo, branch, head),
                          branch, head)
    review = _review_text(Path(reviews_dir) if reviews_dir else Path("."),
                          repo, directive, branch, head)
    sources = tuple(name for name, text in (("diff", diff_stat),
                                            ("verify", verify),
                                            ("review", review)) if text)
    return Signal(diff_stat=diff_stat, verify=verify, review=review,
                  branch=branch, head=str(head or ""), sources=sources,
                  empty=not sources)


def attach_signals(items: list[dict], *, workspace, state_dir, reviews_dir,
                   git=None) -> list[dict]:
    """item["signal"] = gather(item) for every item still in play (a skipped
    item - protected, no run record - is never opened), plus item's full
    directive_text for the prompt's criteria section."""
    for item in items:
        if item.get("skip"):
            continue
        item["signal"] = gather(item, workspace=workspace, state_dir=state_dir,
                                reviews_dir=reviews_dir, git=git)
        path = (Path(workspace) / str(item.get("repo") or "") / "docs"
                / "directives" / str(item.get("directive") or ""))
        try:
            item["directive_text"] = path.read_text(encoding="utf-8",
                                                    errors="replace")
        except (OSError, TypeError):
            item["directive_text"] = ""
    return items
