"""
The `## Sub-tasks` checklist — the declarative form of the spawn verb (spec S7).

A parent directive may carry a checklist of children:

    ## Sub-tasks
    - [ ] cover the error branches | tests | devin | parser.py failure paths
    - [ ] document the verb | docs | - | one paragraph in README

Code expands it — a model writes the list; `service.create` and the caps decide
whether a child actually spawns. `materialize` builds the child body, calls the
verb, and on success rewrites the checklist line `- [x] <title> → <child file>`
— an ordinary file edit, never a queue-block write. Same discipline as
queue_block.py/sandbox.py: parse is pure text in, structured data out; the only
I/O lives in materialize.

This is the pure half (Core_Extract, layered migration step 1): everything but
`materialize`, which calls service.create and writes the parent file, and so
stays in directive_queue_mcp.subtasks (which re-exports every name here).
"""

from __future__ import annotations

import re
from typing import NamedTuple

_HEADING_RE = re.compile(r"^##\s+sub-?tasks\s*$", re.IGNORECASE)
# The section ends at the next h1/h2 heading; ### subsections stay inside it.
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
_ITEM_RE = re.compile(r"^\s*-\s*\[(?P<mark>[ xX])\]\s*(?P<body>.*?)\s*$")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+")
_SPAWNED_RE = re.compile(r"^(?P<title>.+?)\s*→\s*(?P<target>\S+)\s*$")
# The optional fifth field: `after <slug>` orders the line behind the sibling
# checklist line whose own slug it names (service.create resolves it to a
# Depends on row). Any other fifth field makes the line malformed, exactly as
# a bad four-field line does.
_AFTER_RE = re.compile(r"after\s+([A-Za-z0-9][A-Za-z0-9_-]*)")


class SubtaskItem(NamedTuple):
    """One checklist line in a `## Sub-tasks` section."""
    title: str
    kind: str | None         # the kind column; None for "-"
    assignee: str | None     # the assignee column; None for "-" (inherit the parent's)
    scope: str | None        # the one-line scope
    checked: bool
    spawned: str | None      # the child file a ticked line names (`→ <file>`)
    line_no: int             # 0-based index into the source text's lines
    raw: str                 # the line verbatim, for the tick-off rewrite
    after: str | None = None  # the optional fifth field's sibling slug


class Subtasks(NamedTuple):
    """What a `## Sub-tasks` section declared."""
    items: list[SubtaskItem]
    malformed: list[str]


def parse(text: str, *, heading_re: re.Pattern = _HEADING_RE) -> Subtasks:
    """Extract the checklist under a `## Sub-tasks` heading.

    `heading_re` selects the heading to read — an order's `## Next steps`
    checklist uses this same line grammar (orders.py materialize passes its
    own heading pattern). The heading match is case-insensitive and the
    section ends at the next h1/h2 heading — same convention as
    sandbox.parse_needs. Unchecked lines must be exactly
    `title | kind | assignee | one-line scope`; a bullet that is not a
    checkbox, or a checkbox line with the wrong field count, lands in
    `malformed` so the caller can report it rather than silently expanding
    less than the author wrote. Checked lines parse too — their `→ <file>`
    target is what makes a retried expansion idempotent.
    """
    items: list[SubtaskItem] = []
    malformed: list[str] = []
    in_section = False
    for i, line in enumerate(text.splitlines()):
        if not in_section:
            if heading_re.match(line.strip()):
                in_section = True
            continue
        if _SECTION_END_RE.match(line):
            break
        item = _ITEM_RE.match(line)
        if item is None:
            if _BULLET_RE.match(line):
                malformed.append(line.strip())
            continue
        body = item.group("body")
        if item.group("mark").lower() == "x":
            spawned = _SPAWNED_RE.match(body)
            items.append(SubtaskItem(
                title=spawned.group("title") if spawned else body,
                kind=None, assignee=None, scope=None, checked=True,
                spawned=spawned.group("target") if spawned else None,
                line_no=i, raw=line))
            continue
        fields = [field.strip() for field in body.split("|")]
        after = None
        if len(fields) == 5:
            match = _AFTER_RE.fullmatch(fields[4])
            if match is None:
                malformed.append(line.strip())
                continue
            after = match.group(1)
            fields = fields[:4]
        if len(fields) != 4 or not fields[0] or not fields[3]:
            malformed.append(line.strip())
            continue
        title, kind, assignee, scope = fields
        items.append(SubtaskItem(
            title=title,
            kind=None if kind in ("", "-") else kind,
            assignee=None if assignee in ("", "-") else assignee,
            scope=scope, checked=False, spawned=None,
            line_no=i, raw=line, after=after))
    return Subtasks(items, malformed)


def _ending(line: str) -> str:
    return "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""


def check_off(text: str, item: SubtaskItem, child: str) -> str | None:
    """The text with the item's line rewritten `- [x] <title> → <child>`.

    The tick-off is deliberately NOT a queue-block write: the checklist lives
    in the body, outside the <!-- queue --> block, so this is a plain line
    edit. Returns None when the line can no longer be found (the section was
    edited since the parse) — the caller reports that rather than rewriting
    blindly.
    """
    lines = text.splitlines(keepends=True)
    if 0 <= item.line_no < len(lines) and lines[item.line_no].rstrip("\r\n") == item.raw:
        lines[item.line_no] = f"- [x] {item.title} → {child}{_ending(lines[item.line_no])}"
        return "".join(lines)
    for i, line in enumerate(lines):
        if line.rstrip("\r\n") == item.raw:
            lines[i] = f"- [x] {item.title} → {child}{_ending(line)}"
            return "".join(lines)
    return None


def _slugify(title: str, limit: int = 40) -> str:
    """The filename slug a title maps to — `Cover the error branches!` ->
    `cover_the_error_branches` — under the child-naming convention."""
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    if len(slug) > limit:
        slug = slug[:limit].rstrip("_")
    return slug or "subtask"


def declared_item(text: str, *, title: str, slug: str) -> SubtaskItem | None:
    """The unchecked `## Sub-tasks` line a spawn call corresponds to, or None.

    The create verb learns the line two ways: `title` is taken from the line
    (whitespace/case-normalised), and the filename slug is `_slugify(title)`
    when the caller followed the naming convention. Either matching is
    enough — no match means the child was never declared, so it gets no
    policy stamp and the tick can never auto-approve it.
    """
    norm = " ".join(str(title or "").split()).lower()
    for item in parse(text).items:
        if item.checked:
            continue
        if " ".join(item.title.split()).lower() == norm:
            return item
        if slug and _slugify(item.title) == slug.lower():
            return item
    return None


def _child_body(item: SubtaskItem, parent: str) -> str:
    """The spawned child's body — the spec's skeleton: a Why line pointing at
    the parent, the scope line, the never-widen rule, completion criteria.
    (The `# title` heading comes from service.create's `title`, the queue
    block from the create write itself.)"""
    kind = f" ({item.kind})" if item.kind else ""
    scope = item.scope or item.title
    return f"""## 1. Why this exists

Child of `{parent}`{kind}: the `{item.title}` line of its `## Sub-tasks`
checklist. The parent's scope owns this work; this directive is the bounded
piece of it.

## 2. Scope

{scope}

## 3. Rules

- child of {parent}: your scope is the subset named above; never widen it.

## 4. Completion criteria

- [ ] The scope in §2 is done and verified by the repo's own tests.
- [ ] Nothing outside the scope named above changed.
"""

