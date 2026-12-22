"""focus --plan phase 1: load a repo's state read-only, prefill the questionnaire.

The six direction keys come from what the repo already says: `purpose` from the
first paragraph of docs/DIRECTION.md, `done_when`/`do_not` from that file's
Definition-of-done / Do-not sections (the yaml block's own lists are the
fallback), the three choice keys carried from an existing interview. A
done_when item whose directive is already Done or Superseded in the queue is
dropped and counted - the RFDGameStudio hand-run re-listed finished work
(2026-10-11), which is exactly what this pass exists to prevent.

The run never stamps a human: the file it writes says
`answered: <date> (pre-filled)`, and `direction.answer` stays the only writer
of a human `answered:` line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from agentflow_board import direction
from agentflow_loop import focus_pack

CLOSED = ("Done", "Done (legacy)", "Superseded")

_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*$")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*\S)\s*$")


@dataclass
class State:
    """What phase 1 reads: roadmap, direction and the queue's statuses only."""
    repo_root: Path
    roadmap: object | None = None
    next_steps: list = field(default_factory=list)
    direction: object | None = None
    unanswered: list = field(default_factory=list)
    queue: list = field(default_factory=list)          # (filename, title, status)


def _seams():
    """focus_pack's own readers - the same lazy imports, tests inject fakes."""
    return focus_pack.default_seams()


def load_state(repo_root, *, seams=None) -> State:
    """One read of each source; every read is fail-soft like focus_pack's."""
    seams = seams or _seams()
    st = State(repo_root=Path(repo_root))
    try:
        st.roadmap = seams.roadmap_load(repo_root)
        if st.roadmap is not None and not st.roadmap.errors:
            st.next_steps = seams.roadmap_next_steps(st.roadmap)
    except Exception:                                                # noqa: BLE001
        st.roadmap = None
    try:
        st.direction = seams.direction_load(repo_root)
        st.unanswered = seams.direction_unanswered(st.direction)
    except Exception:                                                # noqa: BLE001
        st.unanswered = list(direction.QUESTIONS)
    for path in seams.directive_files(repo_root):
        try:
            info = seams.parse_directive(Path(repo_root).name, path)
        except Exception:                                            # noqa: BLE001
            continue
        status = getattr(info, "queue_label", None) or getattr(info, "explicit_status", None) or ""
        st.queue.append((Path(path).name,
                         getattr(info, "title", "") or Path(path).stem, status))
    return st


def summary(repo: str, st: State) -> str:
    """The state block phase 1 prints before the questionnaire."""
    lines = [f"focus --plan {repo}: state"]
    rm = st.roadmap
    if rm is None or getattr(rm, "errors", None):
        lines.append("roadmap: none" if rm is None
                     else "roadmap: " + "; ".join(rm.errors))
    else:
        active = next((m for m in rm.milestones if m.status == "active"), None)
        lines.append(f"roadmap: {len(rm.milestones)} milestone(s)"
                     + (f", active {active.id}: {active.title}" if active else ", none active"))
        lines += [f"  next {s.id}: {s.title}" for s in st.next_steps]
    left = st.unanswered
    lines.append("direction: all six answered" if not left
                 else f"direction: {6 - len(left)}/6 answered - unanswered: {', '.join(left)}")
    rows = ", ".join(f"{name}={status or 'no-queue'}" for name, _t, status in st.queue)
    lines.append("queue: " + (rows or "empty"))
    return "\n".join(lines)


def _first_paragraph(text: str) -> str:
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if block and not block.startswith(("#", "```")):
            return " ".join(block.split())
    return ""


def _section_items(text: str, *want: str) -> list[str]:
    """Bullet lines under the first heading whose text holds a `want` word."""
    items, inside = [], False
    for line in text.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            inside = any(w in m.group(1).lower() for w in want)
            continue
        if inside and (b := _BULLET_RE.match(line)):
            items.append(b.group(1).strip())
    return items


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(text).lower()).split())


def _closed(item: str, queue) -> bool:
    """A done_when line naming a directive already Done/Superseded."""
    norm = _norm(item)
    for name, title, status in queue:
        if status not in CLOSED:
            continue
        stem = _norm(re.sub(r"(?:_directive)?\.md$", "", name, flags=re.I))
        if (stem and stem in norm) or (title and _norm(title) in norm):
            return True
    return False


def prefill(st: State) -> tuple[dict, int]:
    """The six keys' prefill plus how many done_when items were dropped."""
    try:
        text = (st.repo_root / "docs" / "DIRECTION.md").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    d = st.direction
    done_when = (_section_items(text, "definition of done") or
                 _section_items(text, "next step") or (list(d.done_when) if d else []))
    dropped = sum(1 for i in done_when if _closed(i, st.queue))
    return {
        "purpose": _first_paragraph(text) or getattr(d, "purpose", ""),
        "done_when": [i for i in done_when if not _closed(i, st.queue)][:direction.MAX_LIST_ITEMS],
        "do_not": (_section_items(text, "do not")
                   or (list(d.do_not) if d else []))[:direction.MAX_LIST_ITEMS],
        "audience": getattr(d, "audience", "") or "",
        "hours_per_week": getattr(d, "hours_per_week", "") or "",
        "stakes": getattr(d, "stakes", "") or "",
    }, dropped


def questionnaire_path(repo_root, repo: str, day: str) -> Path:
    return Path(repo_root) / "docs" / "state" / f"Focus_Questionnaire_{repo}_{day}.md"


def write(repo_root, repo: str, st: State, day: str, path: Path) -> int:
    """The prefilled questionnaire file; returns the dropped-item count."""
    data, dropped = prefill(st)
    block = yaml.safe_dump(direction._ordered(dict(data, answered=f"{day} (pre-filled)")),
                           sort_keys=False, allow_unicode=True).rstrip()
    note = f"\nDropped {dropped} done_when item(s) already Done/Superseded in the queue.\n" \
        if dropped else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# Focus questionnaire: {repo}\n\n"
        f"Pre-filled {day} by `agentflow focus --plan {repo}` from the repo's own prose and\n"
        f"queue history. Edit the answers, change `answered:` to `<date> <you>`, then run\n"
        f"`agentflow focus --plan {repo} --answers <this file>`.{note}\n"
        f"```yaml direction\n{block}\n```\n\n"
        "Only a human actor answers the direction questions - this file was pre-filled by a\n"
        "machine and deliberately carries no human `answered:` stamp.\n",
        encoding="utf-8")
    return dropped


def read_answers(path) -> dict | str:
    """The filled questionnaire's `yaml direction` data, or the refusal reason.

    Only a block carrying a human `answered:` actor counts - a pre-filled or
    machine stamp exits 2, so a generated skeleton is always human-approved
    intent."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return f"could not read answers file {path}"
    data, errors = direction._load_block(text)
    if not isinstance(data, dict) or errors:
        return "; ".join(errors) or f"{path}: no `yaml direction` block"
    stamp = str(data.get("answered") or "").split()
    try:
        from directive_queue_mcp.queue_block import HUMAN_ACTORS
    except ImportError:
        return "the queue package is absent - cannot verify a human actor"
    if not stamp or stamp[-1] not in HUMAN_ACTORS:
        return (f"{path}: `answered:` names no human actor - a machine pre-fill cannot "
                "approve a roadmap; answer the questionnaire yourself")
    return data
