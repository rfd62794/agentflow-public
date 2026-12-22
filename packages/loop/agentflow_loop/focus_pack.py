"""The per-repo focus pack (Focus_Pack_Context_Directive; spec §2.3 of
docs/superpowers/specs/2026-09-25-hyper-focus.md).

At `hyper` focus a dispatch - and the Companion - gets deep context on the
focused repo, not just the directive text. `pack_for(repo, workspace_root)`
renders one capped block from what the repo already keeps on disk, no new
dependency:

- Roadmap:        docs/ROADMAP.md's active milestone title and its ready
                  next_steps, one line per step (id, title, size)
- Direction:      docs/DIRECTION.md's six answers, or the next unanswered
                  question when fewer than six are set
- Knowledge:      docs/KNOWLEDGE.md verbatim - a free-text convention this
                  module introduces (pitfalls and standing facts about the
                  repo, maintained by hand or by a directive; absent is fine)
- Recently landed: the repo's last five Done directives, titles only, newest
                  first
- Lessons:        agentflow_loop.lessons's own render - that module is
                  Lessons_In_Prompt_Directive's deliverable and lands on its
                  own schedule, so its absence is normal, not an error

Every source is fail-soft: an absent or unreadable file contributes nothing
and never raises. The render drops whole sections lowest-priority first to
stay under `max_chars` - lessons, then recently landed, then knowledge, then
direction; the roadmap ("what is the active step") is the single most
load-bearing fact a dispatched run needs, so it is kept longest.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

MAX_CHARS = 2500                     # the same figure the Companion snapshot uses
RECENT_DONE = 5
_DONE_LABELS = ("Done", "Done (legacy)")


def _lessons_for(repo: str, workspace_root: Path) -> str:
    """agentflow_loop.lessons.lessons_for's own render, or "" - the module is a
    sibling directive's deliverable, so it is imported fail-soft and its
    absence contributes nothing."""
    try:
        from agentflow_loop import lessons
    except ImportError:
        return ""
    try:
        return lessons.lessons_for(repo, "", workspace_root) or ""
    except Exception:                                                    # noqa: BLE001
        return ""


def default_seams() -> SimpleNamespace:
    """The real readers; tests inject fakes. Both packages import lazily so an
    agentflow_loop on an install without the queue or the board still loads."""
    from agentflow_board import direction, roadmap
    from directive_queue_mcp import scanner
    return SimpleNamespace(
        roadmap_load=roadmap.load,
        roadmap_next_steps=roadmap.next_steps,
        direction_load=direction.load,
        direction_render=direction.render,
        direction_unanswered=direction.unanswered,
        direction_next_question=direction.next_question,
        directive_files=scanner.discover_directive_files,
        parse_directive=scanner.parse_directive,
        lessons_for=_lessons_for,
    )


def _roadmap_section(repo_root: Path, seams) -> str:
    rm = seams.roadmap_load(repo_root)
    if rm is None:
        return ""
    active = next((m for m in rm.milestones if m.status == "active"), None)
    if active is None:
        return ""
    lines = [f"Roadmap (active milestone {active.id}: {active.title}):"]
    steps = seams.roadmap_next_steps(rm)
    if steps:
        lines += [f"- {s.id}: {s.title} ({s.size or '?'})" for s in steps]
    else:
        lines.append("- no pending step is ready")
    return "\n".join(lines)


def _direction_section(repo_root: Path, seams) -> str:
    d = seams.direction_load(repo_root)
    if d is None:
        return ""
    left = seams.direction_unanswered(d)
    if not left:
        return "Direction:\n" + seams.direction_render(d)
    key, prompt, _options = seams.direction_next_question(d)
    return (f"Direction ({6 - len(left)}/6 answered; next unanswered is "
            f"{key!r}): {prompt}")


def _knowledge_section(repo_root: Path, seams) -> str:
    try:
        text = (repo_root / "docs" / "KNOWLEDGE.md").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return f"Knowledge:\n{text}" if text else ""


def _recent_section(repo_root: Path, seams) -> str:
    done = []
    for path in seams.directive_files(repo_root):
        try:
            info = seams.parse_directive(repo_root.name, path)
        except Exception:                                                # noqa: BLE001
            continue
        if getattr(info, "queue_label", None) in _DONE_LABELS:
            done.append(info)
    done.sort(key=lambda i: getattr(i, "last_modified", 0), reverse=True)
    lines = [f"- {getattr(i, 'title', '') or i.path.stem}" for i in done[:RECENT_DONE]]
    return "Recently landed:\n" + "\n".join(lines) if lines else ""


def _lessons_section(repo: str, workspace_root: Path, seams) -> str:
    text = seams.lessons_for(repo, workspace_root) or ""
    return f"Lessons:\n{text}" if text.strip() else ""


def _clip(text: str, cap: int) -> str:
    """The one survivor is still over cap: cut at a line boundary, else a word
    boundary - never mid-word."""
    cut = text.rfind("\n", 0, cap)
    if cut <= 0:
        cut = text.rfind(" ", 0, cap)
    if cut <= 0:
        cut = cap
    return text[:cut].rstrip()


def pack_for(repo: str, workspace_root: Path, *, max_chars: int = MAX_CHARS,
             seams=None) -> str:
    """The rendered pack for `repo`, or "" when nothing is available.

    Sections are built in priority order and dropped whole, tail first, until
    the pack fits `max_chars` - so the lessons section is the first to go and
    the roadmap the last.
    """
    seams = seams or default_seams()
    repo_root = Path(workspace_root) / repo
    builders = (
        lambda: _roadmap_section(repo_root, seams),
        lambda: _direction_section(repo_root, seams),
        lambda: _knowledge_section(repo_root, seams),
        lambda: _recent_section(repo_root, seams),
        lambda: _lessons_section(repo, workspace_root, seams),
    )
    sections: list[str] = []
    for build in builders:
        try:
            text = build()
        except Exception:                                                # noqa: BLE001
            text = ""
        if text:
            sections.append(text)
    while len(sections) > 1 and len("\n\n".join(sections)) > max_chars:
        sections.pop()
    text = "\n\n".join(sections)
    if len(text) > max_chars:
        text = _clip(text, max_chars)
    return text
