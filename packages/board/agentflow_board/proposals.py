"""Judgment calls the agents put to Robert. Answering edits the board file and nothing else."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from agentflow_board.model import TIERS, Board
from agentflow_board.scan import ScanResult

DECLINE_DAYS = 30
TRIAGE_PARK_DAYS = 90
_REPLY = re.compile(r"^\s*(yes|no|tier)\s+p(\d+)(?:\s+([a-z]+))?\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Proposal:
    """One judgment call put to Robert, identified by its stable key."""

    key: str            # stable identity, e.g. "park:Alpha"; also what a "no" remembers
    kind: str           # park | triage | cold | stray | wip
    project: str        # project name, or the folder path for a stray
    text: str
    suggestion: str = ""


def find(board: Board, result: ScanResult, *, declined: set[str]) -> list[Proposal]:
    """Build the proposals for the board and scan result, leaving out declined keys.

    Proposals cover active projects with no commit for more than stale_days (default 14),
    untriaged projects (archived on GitHub, last commit over 90 days, or plain), archived
    projects with a local path, stray folders, and a wip proposal when active projects
    exceed wip_limit (default 4).
    """
    stale = int(board.setting("stale_days", 14) or 14)
    out: list[Proposal] = []
    for row in result.rows:
        p, h = row.project, row.health
        days = h.days if h is not None else None
        if p.tier == "active" and days is not None and days > stale:
            out.append(Proposal(f"park:{p.name}", "park", p.name,
                                f"park {p.name}? no commit for {days} days"))
        elif p.tier == "untriaged":
            remote = result.remote.get((p.repo or "").lower())
            if remote is not None and remote.archived:
                out.append(Proposal(f"triage:{p.name}", "triage", p.name,
                                    f"{p.name} is archived on GitHub - file it as archived?", "archived"))
            elif days is not None and days > TRIAGE_PARK_DAYS:
                out.append(Proposal(f"triage:{p.name}", "triage", p.name,
                                    f"{p.name}: last commit {days} days ago - file it as parked?", "parked"))
            else:
                out.append(Proposal(f"triage:{p.name}", "triage", p.name,
                                    f"new project {p.name}: parked or active? (reply tier P<n> parked|active)"))
        elif p.tier == "archived" and p.path:
            out.append(Proposal(f"cold:{p.name}", "cold", p.name,
                                f"{p.name} is archived: move its local clone to cold storage?"))
    for folder in result.stray_folders:
        out.append(Proposal(f"stray:{folder.name}", "stray", folder.as_posix(),
                            f"{folder.as_posix()} is not a git repo - add it to ignore_folders?"))
    active = [p for p in board.projects() if p.tier == "active"]
    limit = int(board.setting("wip_limit", 4) or 4)
    if len(active) > limit:
        names = ", ".join(p.name for p in active)
        out.append(Proposal("wip", "wip", "",
                            f"{len(active)} active projects, limit {limit}: which to park? ({names})"))
    return [p for p in out if p.key not in declined]


def number(found: list[Proposal], state_file: Path) -> list[tuple[str, Proposal]]:
    """Assign P<n> labels to proposals, reusing numbers saved in state_file.

    Keys already saved keep their number; new keys get the lowest free number from 1.
    The mapping is written back to state_file. Unreadable state counts as empty.
    Returns (label, proposal) pairs sorted by number.
    """
    try:
        saved = json.loads(Path(state_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    keys = {p.key: p for p in found}
    assigned = {k: int(n) for n, k in saved.items() if k in keys}
    taken = set(assigned.values())
    out = []
    for key, p in keys.items():
        if key not in assigned:
            n = next(i for i in range(1, 1000) if i not in taken)
            taken.add(n)
            assigned[key] = n
        out.append((f"P{assigned[key]}", p))
    Path(state_file).parent.mkdir(parents=True, exist_ok=True)
    Path(state_file).write_text(json.dumps({str(v): k for k, v in assigned.items()}, indent=1), encoding="utf-8")
    return sorted(out, key=lambda lp: int(lp[0][1:]))


def parse(text: str) -> tuple[str, str, str | None] | None:
    """Parse a reply such as "yes P3", "no P3" or "tier P3 parked".

    Returns (verb, label, arg) with the verb and arg lowercased and the label like "P3",
    or None if the text does not match.
    """
    m = _REPLY.match(text or "")
    if not m:
        return None
    return m.group(1).lower(), f"P{int(m.group(2))}", (m.group(3) or "").lower() or None


def load_declined(path: Path, today: date) -> set[str]:
    """Return the keys whose ISO decline date is today or later.

    A missing or unreadable file gives an empty set.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {k for k, until in data.items() if date.fromisoformat(until) >= today}


def _decline(path: Path, key: str, today: date) -> None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data[key] = (today + timedelta(days=DECLINE_DAYS)).isoformat()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=1), encoding="utf-8")


def answer(board: Board, labelled, verb: str, label: str, arg: str | None,
           declined_file: Path, today: date) -> str:
    """Apply a reply to the proposal labelled label and return a status message.

    verb "no" records a decline in declined_file for DECLINE_DAYS days. Other verbs act on
    the proposal kind: park/yes sets the project parked; triage sets a tier (arg for "tier",
    otherwise the suggestion); cold/yes only adds a housekeeping item; stray/yes adds the
    folder to ignore_folders. Replies that do not apply return a message saying so.
    """
    p = dict(labelled).get(label)
    if p is None:
        return f"{label}: no such proposal (it may already be resolved)"
    if verb == "no":
        _decline(declined_file, p.key, today)
        return f"{label}: ok, won't ask again for {DECLINE_DAYS} days"
    if p.kind == "park" and verb == "yes":
        board.set_tier(p.project, "parked")
        return f"{label}: {p.project} parked"
    if p.kind == "triage":
        tier = arg if verb == "tier" else p.suggestion
        if not tier:
            return f"{label}: which tier? reply tier {label} parked|active|infra|done|archived"
        if tier not in TIERS or tier == "untriaged":
            return f"{label}: unknown tier {tier!r}"
        board.set_tier(p.project, tier)
        return f"{label}: {p.project} filed as {tier}"
    if p.kind == "cold" and verb == "yes":
        board.add_housekeeping(f"Move the {p.project} clone to cold storage (it is archived on GitHub)")
        return f"{label}: added to housekeeping for you; nothing was moved"
    if p.kind == "stray" and verb == "yes":
        folder = Path(p.project).name
        board.add_ignore(folder, f"kept out of the board by Robert on {today.isoformat()}")
        return f"{label}: {folder} added to ignore_folders"
    if p.kind == "wip" and verb == "tier" and arg:
        return f"{label}: name the project instead, e.g. yes P<n> on its park proposal"
    return f"{label}: '{verb}' does not apply to this proposal"
