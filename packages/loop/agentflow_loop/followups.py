"""The follow-up inbox: one tracked line for each small finding that is not a
directive yet.

The problem (Followup_Inbox_Directive.md, 2026-09-25): a working day collects a
dozen small findings - a guard too coarse, a path that ignores the protected
list, a test that is not hermetic. Each lived only in a chat status update or a
mailbox message until someone wrote a directive for it; a session ending lost
them. `agentflow backlog` cannot help - it only turns finder results into
directives.

The shape: a follow-up is one line in docs/FOLLOWUPS.md (tracked, so both
installs share it through git), cheap to add from any agent or from Robert,
surfaced in the decisions digest, and promotable into a Draft directive once a
handful of related ones exist. Closed items stay in the file for the record.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MAX_TEXT = 300

HEADER = """# Follow-ups

One line each. Add with `agentflow followup add "..."`; promote related ones into a Draft
directive with `agentflow followup promote`. Closed items stay for the record.
"""

# - [ ] F12 · 2026-09-25 12:31 · robert-claude-laptop · text (source: mail #238)
# - [x] F11 · 2026-09-25 12:02 · robert-claude-tower · text -> Small_Fixes_2_Directive.md
_ITEM_RE = re.compile(
    r"^- \[([ xX])\] F(\d+) · (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) · (\S[^·]*?) · (.+?)\s*$")
_WHERE_RE = re.compile(r"^(.*\S) -> (\S.*)$")

STAMP = "%Y-%m-%d %H:%M"


class FollowupError(Exception):
    """A refused follow-up write: nothing was changed."""


@dataclass(frozen=True)
class Item:
    n: int                              # the F<n> id; monotonic, never reused
    when: datetime
    actor: str
    text: str                           # includes any trailing "(source: ...)"
    closed: bool = False
    where: str | None = None            # a closed item's " -> <where it went>"


def _parse(line: str) -> Item | None:
    match = _ITEM_RE.match(line)
    if not match:
        return None
    mark, n, stamp, actor, text = match.groups()
    try:
        when = datetime.strptime(stamp, STAMP)
    except ValueError:
        return None
    closed = mark.lower() == "x"
    where = None
    if closed:
        tail = _WHERE_RE.match(text)
        if not tail:
            return None                        # a closed item must name where it went
        text, where = tail.groups()
    return Item(int(n), when, actor.strip(), text, closed, where)


def load(path: Path) -> list[Item]:
    """Every parseable item, file order (oldest first). Tolerant: a line that does
    not parse is skipped, and a missing file is an empty inbox - never a raise."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [item for line in lines if (item := _parse(line)) is not None]


def render_line(item: Item) -> str:
    line = f"- [{'x' if item.closed else ' '}] F{item.n} · " \
           f"{item.when.strftime(STAMP)} · {item.actor} · {item.text}"
    return f"{line} -> {item.where}" if item.closed else line


def _write(path: Path, lines: list[str]) -> None:
    """Replace the file atomically: the temp file lands beside it, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".fu-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(("\n".join(lines) + "\n").encode("utf-8"))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise FollowupError(f"could not write {path.name}: {exc}") from exc


def _lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _repo_root(path: Path) -> Path:
    """docs/FOLLOWUPS.md -> the repo checkout two levels up."""
    return path.parent.parent


def _commit(path: Path, message: str) -> None:
    """Commit the file under commit_status's rules; a failure is a stderr line, never
    an exception - the write already happened and must not be blocked by it."""
    from directive_queue_mcp import store
    store.commit_file(_repo_root(path), path, message)


def _check_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise FollowupError("follow-up text is empty")
    if "\n" in text or "\r" in text:
        raise FollowupError("a follow-up is one line; text must not contain a newline")
    if len(text) > MAX_TEXT:
        raise FollowupError(f"follow-up text is {len(text)} chars; the limit is {MAX_TEXT}")
    return text


def add(path: Path, text: str, actor: str, now: datetime, source: str | None = None) -> Item:
    """Append one open item and return it. The id is max(existing ids) + 1, so a
    close never frees a number for reuse."""
    text = _check_text(text)
    if source:
        source = " ".join(str(source).split())
        text = f"{text} (source: {source})"
    items = load(path)
    item = Item(max((i.n for i in items), default=0) + 1, now, actor, text)
    lines = _lines(path)
    if not lines:
        lines = HEADER.rstrip("\n").splitlines() + [""]
    lines.append(render_line(item))
    _write(path, lines)
    _commit(path, f"Followup: add F{item.n} ({actor})")
    return item


def _pick(items: dict[int, Item], ids: list[int]) -> list[Item]:
    picked = []
    for n in ids:
        item = items.get(n)
        if item is None:
            raise FollowupError(f"no follow-up F{n}")
        if item.closed:
            raise FollowupError(f"F{n} is already closed -> {item.where}")
        picked.append(item)
    return picked


def _close_lines(path: Path, picked: list[Item], where: str) -> None:
    ids = {i.n for i in picked}
    lines = _lines(path)
    for i, line in enumerate(lines):
        item = _parse(line)
        if item is not None and item.n in ids:
            lines[i] = render_line(Item(item.n, item.when, item.actor, item.text,
                                        closed=True, where=where))
    _write(path, lines)


def close(path: Path, ids: list[int], where: str, now: datetime,
          actor: str = "agentflow") -> list[Item]:
    """Mark each id [x] with ` -> <where>` appended. An unknown or already-closed
    id refuses the whole call, naming the id."""
    picked = _pick({i.n: i for i in load(path)}, ids)
    _close_lines(path, picked, where)
    _commit(path, f"Followup: close {','.join(f'F{n}' for n in ids)} ({actor})")
    return picked


def promote(path: Path, ids: list[int], directive_path: Path, title: str,
            actor: str, now: datetime) -> Path:
    """Write a Draft directive carrying the items verbatim, then close them with
    ` -> <directive filename>`. Refuses to overwrite an existing file."""
    picked = _pick({i.n: i for i in load(path)}, ids)
    if not picked:
        raise FollowupError("promote needs at least one open follow-up")
    if directive_path.exists():
        raise FollowupError(f"{directive_path.name} already exists")

    title = " ".join(str(title or "").split()) or f"Follow-ups {','.join(f'F{i.n}' for i in picked)}"
    from directive_queue_mcp import queue_block as qb
    block = qb.render(qb.QueueState(
        status="Draft",
        log=(f"{now.strftime(STAMP)} · {actor} · none → Draft — promoted from "
             f"follow-ups {','.join(f'F{i.n}' for i in picked)}",),
    ))
    sections = "\n\nTODO\n\n## ".join(
        ["Why this exists", "Scope", "The work"])
    tail = "\n\nTODO\n\n## ".join(
        ["What NOT to do", "Verification", "Rules for this run",
         "Completion criteria", "Report"])
    included = "\n".join(render_line(i) for i in picked)
    text = (f"# {title}\n\n## {sections}\n\nTODO\n\n"
            f"## Follow-ups included\n\n{included}\n\n## {tail}\n\nTODO\n\n{block}\n")
    from directive_queue_mcp import store
    store.create_file(directive_path, _repo_root(path), text, "Draft", actor)
    _close_lines(path, picked, directive_path.name)
    _commit(path, f"Followup: promote {','.join(f'F{i.n}' for i in picked)} "
                  f"-> {directive_path.name} ({actor})")
    return directive_path
