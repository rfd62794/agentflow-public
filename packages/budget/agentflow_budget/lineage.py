"""Usage-row lineage: who spawned a row's agent, and what work it served.

Agent totals, build step 1 (spec docs/superpowers/specs/2026-09-23-agent-totals-lineage.md,
decisions T1-T4; Agent_Totals_Lineage_Directive.md). Every reader here is deterministic -
no model, no guessing: a parent that cannot be shown is left "" and the row still counts
toward its source total as top-level.

- source            the reader that wrote the row ("claude" | "devin" | "openclaw")
- parent_id         the spawning agent/session; "" = top-level
- work_id           the chargeback key (T4): a directive slug for dispatched work,
                    "session:<id>" for interactive, "loop:<install>:<task>" for wakes
- parent_confidence "linked" (proven by layout/records) | "inferred" (time overlap) | ""
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class Lineage:
    parent_id: str = ""
    work_id: str = ""
    source: str = ""
    parent_confidence: str = ""


# ---- directive slugs ---------------------------------------------------------------------

def _slugify(value: str, limit: int | None = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:limit].strip("-") if limit is not None else slug


def directive_slug(repo: str, filename: str) -> str:
    """The queue's branch name minus "directive/" (mirrors
    directive_queue_mcp.worktree.branch_name; a test pins the two together).
    `filename` may be a queue-relative name ('rebuild/Foo.md') - the
    separator flattens to '-' exactly as branch_name's does."""
    stem = Path(str(filename).replace("/", "-").replace("\\", "-")).stem
    stem_slug = _slugify(stem, limit=None)
    if len(stem_slug) <= 40:
        return f"{_slugify(repo, 20)}-{stem_slug}"
    digest = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:6]
    return f"{_slugify(repo, 20)}-{stem_slug[:33]}-{digest}"


# Claude names a project directory after its cwd with every non-alphanumeric turned
# into "-". A dispatch worktree is <workspace>/.worktrees/<Repo>--<slug>, so its project
# dir ends "...-worktrees-<Repo>--<slug>".
_WORKTREE_PROJECT_RE = re.compile(r"worktrees-(?P<repo>.+?)--(?P<slug>[a-z0-9-]+)$")


def dispatched_slug(project: str) -> str:
    """The directive slug a dispatch worktree's project dir encodes, else ""."""
    m = _WORKTREE_PROJECT_RE.search(project or "")
    return m.group("slug").strip("-") if m else ""


# ---- Claude (T3: verified transcript layout) ---------------------------------------------

def claude_layout(path: Path, root: Path) -> tuple[str, str]:
    """(project, parent_session) for a transcript under a projects root.

    <root>/<project>/<session>.jsonl                          -> (project, "")
    <root>/<project>/agent-<id>.jsonl          (legacy, flat) -> (project, "")
    <root>/<project>/<parent>/subagents/agent-<id>.jsonl      -> (project, parent)
    """
    try:
        parts = Path(path).relative_to(root).parts
    except ValueError:
        return Path(path).parent.name, ""
    project = parts[0] if len(parts) > 1 else Path(path).parent.name
    if len(parts) >= 4 and parts[-2] == "subagents" and parts[-1].startswith("agent-"):
        return project, parts[-3]
    return project, ""


def claude_work_id(kind: str, session_id: str, project: str, task: str = "",
                   install: str = "", parent_session: str = "") -> str:
    """T4 buckets. A subagent charges to its spawner's work."""
    slug = dispatched_slug(project)
    if kind == "loop":
        return f"loop:{install}:{task or session_id}"
    if slug and kind in ("dispatched", "subagent"):
        return slug
    if kind == "subagent" and parent_session:
        return f"session:{parent_session}"
    return f"session:{session_id}"


def claude(path: Path, root: Path, session_id: str, kind: str, task: str = "",
           install: str = "") -> Lineage:
    project, parent = claude_layout(path, root)
    return Lineage(parent_id=parent,
                   work_id=claude_work_id(kind, session_id, project, task, install, parent),
                   source="claude", parent_confidence="linked" if parent else "")


# Legacy flat agent-*.jsonl: a subagent row is linked to the one session in the same
# project that was active around it. Generous, because a wrong link moves attribution
# while a missed one only leaves the row top-level.
INFER_WINDOW = timedelta(minutes=10)


def infer_flat_parents(rows: list[dict], window: timedelta = INFER_WINDOW) -> int:
    """Fill parent_id for flat-layout subagent rows (kind "subagent", no parent) from the
    single non-subagent session in the same project whose span, widened by `window`,
    covers the row. Zero or several candidates -> left "" (never guessed). Mutates rows
    in place; returns how many were linked."""
    spans: dict[tuple[str, str], list[datetime]] = {}
    for r in rows:
        if r.get("kind") == "subagent" or not r.get("session_id"):
            continue
        ts = datetime.fromisoformat(r["ts"])
        span = spans.setdefault((r.get("project", ""), r["session_id"]), [ts, ts])
        span[0], span[1] = min(span[0], ts), max(span[1], ts)
    linked = 0
    for r in rows:
        if r.get("kind") != "subagent" or r.get("parent_id"):
            continue
        ts = datetime.fromisoformat(r["ts"])
        hits = [sid for (proj, sid), (lo, hi) in spans.items()
                if proj == r.get("project", "") and lo - window <= ts <= hi + window]
        if len(hits) == 1:
            r["parent_id"], r["parent_confidence"] = hits[0], "inferred"
            if not dispatched_slug(r.get("project", "")):
                r["work_id"] = f"session:{hits[0]}"
            linked += 1
    return linked


# ---- Devin (dispatch record + the directive's own status log) ----------------------------

_LOG_RE = re.compile(r"^-?\s*(?P<when>\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*·\s*(?P<actor>[^·]+?)\s*·"
                     r"\s*(?P<frm>[^→·]*?)\s*→\s*(?P<to>[A-Za-z ]+?)\s*(?:—|$)")


def approver(status_log: list[str], before: datetime | None = None) -> str:
    """The actor of the latest "-> Approved" entry at or before `before`, "" if none.
    "(delegated)" is stripped: the delegate is the one that approved."""
    found = ""
    for line in status_log:
        m = _LOG_RE.match(line.strip())
        if not m or m.group("to").strip() != "Approved":
            continue
        if before is not None:
            try:
                when = datetime.strptime(m.group("when"), "%Y-%m-%d %H:%M")
            except ValueError:
                continue
            if when > before.replace(tzinfo=None):
                continue
        found = m.group("actor").replace("(delegated)", "").strip()
    return found


def devin(record: dict, status_log: list[str]) -> Lineage:
    """A dispatched Devin run: parent = the approving actor, work = the directive slug."""
    repo, file = str(record.get("repo") or ""), str(record.get("file") or "")
    try:
        started = datetime.fromisoformat(str(record.get("started")))
    except (TypeError, ValueError):
        started = None
    parent = approver(status_log, started)
    return Lineage(parent_id=parent,
                   work_id=directive_slug(repo, file) if repo and file else "",
                   source="devin", parent_confidence="linked" if parent else "")


# ---- OpenClaw specialists ----------------------------------------------------------------

def openclaw(job_id: str = "", tobor_session: str = "", requester_work_id: str = "") -> Lineage:
    """A specialist call: parent is always tobor; work is the requester's when passed
    through, else the triggering job, else the tobor session."""
    work = requester_work_id or (f"job:{job_id}" if job_id else
                                 f"session:{tobor_session}" if tobor_session else "")
    return Lineage(parent_id="tobor", work_id=work, source="openclaw",
                   parent_confidence="linked")
