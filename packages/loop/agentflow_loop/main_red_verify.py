"""The fixes-main-red verify rule (Main_Red_Fast_Lane directive, item 3).

When - and only when - a candidate's directive carries a well-formed
`fixes-main-red:` flag AND the detector reads the base branch red, the lane
verifies the PR head's own tree instead of the red main it would merge onto:
the base ref passed to verify() is the branch itself, so the merged tree IS
the head tree and the existing baseline mechanism (Report.base_failures)
still runs unchanged.

The report is then re-marked: safe only when the head's own suite reads
0 failed, 0 errors and 0 skipped. The strict mark is load-bearing - with
base == head every failure is trivially "also on base", so the baseline
exemption would otherwise green a red run. Every other gate (conflicts,
integrity, timeout, the moved-head pin) is untouched.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop import main_red, main_red_flag


def flag_of(candidate) -> main_red_flag.Flag:
    """The marker parsed from the candidate's directive file; an unreadable
    file is no flag at all."""
    try:
        return main_red_flag.flag(
            Path(candidate.path).read_text(encoding="utf-8", errors="replace"))
    except (OSError, AttributeError):
        return main_red_flag.Flag()


def _base_head(candidate, settings, seams) -> str:
    """The base branch's resolved remote tip, "" when nothing can answer."""
    git = getattr(seams, "git", None)
    workspace = getattr(settings, "workspace", None) if settings is not None else None
    if git is None or not workspace:
        return ""
    from agentflow_loop import verify_reports
    repo_root = Path(workspace) / candidate.repo
    try:
        remote = verify_reports._remote(repo_root, candidate.repo)
        code, out = git(repo_root, "rev-parse", "--verify", "-q",
                        f"{remote}/{candidate.base_branch or 'main'}")
        return out.strip().splitlines()[0] if code == 0 and out.strip() else ""
    except Exception:                                                    # noqa: BLE001
        return ""


def base_for(state_dir, candidate, settings=None, seams=None) -> tuple[str, bool]:
    """(base, on_head) for the lane's verify call: a flagged candidate on a
    detector-red base gets (candidate.branch, True) - the head's own tree -
    else (the row's base branch, False) exactly as an unflagged candidate."""
    base = candidate.base_branch or "main"
    flg = flag_of(candidate)
    if not flg.present or flg.malformed:
        return base, False
    head = _base_head(candidate, settings, seams)
    status = main_red.detect(state_dir, candidate.repo, base,
                             head_sha=head or None, settings=settings)
    if status.get("status") != "red":
        return base, False
    return candidate.branch, True


def marked(rep, on_head: bool):
    """Re-mark a head-tree run: `rep.safe` stands only when the head suite
    read 0 failed, 0 errors, 0 skipped - the baseline exemption can never
    green a flagged run. The outcome line discloses the mode either way."""
    if not on_head:
        return rep
    rep.main_red = True                     # disclosure: this ran head-tree
    counts = rep.counts or {}
    fails = _count(counts, "failed") + _count(counts, "error")
    skipped = _count(counts, "skipped")
    if fails or skipped:
        rep.safe = False
        rep.reasons.append(
            "fixes-main-red: the head's own suite must read 0 failed, "
            f"0 errors, 0 skipped - it read {fails} failed/errors, "
            f"{skipped} skipped")
    elif rep.safe:
        rep.line += " [head tree: fixes-main-red]"
    return rep


def _count(counts: dict, key: str) -> int:
    try:
        return int(counts.get(key) or 0)
    except (TypeError, ValueError):
        return 0
