"""
The deterministic decomposer — computed `## Sub-tasks` for enumerable parents.

Same discipline as subtasks.py/queue_block.py/sandbox.py: parse and compute are
pure text-and-data in, structured data out; every file read and write lives in
the callers. The repo's file set is seam-injected — `files` is a list of
repo-relative paths the caller fills from `git ls-files`, exactly the way
directive_lint/precheck take seam callables.

The contract:

- a parent opts in with a `## Decompose` section naming a rule (`by:`);
- `partition` turns the rule plus the parent's own text into a list of Items,
  or declines into `ambiguous` reasons — there is no fuzzy split anywhere;
- `emit_lines`/`emit_rows` render fanout's exact checklist line, and `splice`
  inserts or replaces the `## Sub-tasks` section — an ordinary body edit,
  never a queue-block write;
- any ambiguity renders the all-marked escalation draft: every line `- [?]`
  (a mark `subtasks._ITEM_RE` does not match, so nothing can spawn) with the
  reasons named — all-or-nothing by construction, since a partial split can
  collide with an unresolved line's files.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import NamedTuple

from directive_queue_mcp import criteria as _criteria
from directive_queue_mcp import subtasks as _subtasks

#: The `## Decompose` marker section — same heading/section-end convention as
#: subtasks._HEADING_RE/_SECTION_END_RE and sandbox.parse_needs.
_HEADING_RE = re.compile(r"^##\s+decompose\s*$", re.IGNORECASE)
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
#: `key: value` lines inside the marker, an optional leading bullet allowed.
_KEYVAL_RE = re.compile(r"^\s*(?:[-*+]\s*)?([A-Za-z]+)\s*:\s*(.*?)\s*$")
#: A `## Deliverables`/`## Phases`-style heading — the enumerated list the
#: `by: deliverable` rule reads. Loose like criteria._HEADING_RE: numbered
#: sections and plural/singular spellings all count.
_DELIVERABLE_HEADING_RE = re.compile(
    r"^#{1,6}\s+.*?\b(?:deliverables?|phases?)\b", re.IGNORECASE)
#: A bullet or numbered entry, same shape as criteria._ITEM_RE.
_ENTRY_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(\S.*)$")
#: A machine block's opening anchor — `<!-- queue:start -->`, `<!-- order:start
#: -->`. A fresh section is spliced in ahead of it so the block stays last.
_BLOCK_START_RE = re.compile(r"^<!--\s*\w+:start\s*-->\s*$")
#: The `<!-- test: <node id> -->` tag criteria lines may pin (criteria._TEST_RE).
_TEST_TAG_RE = re.compile(r"<!--\s*test:\s*(.+?)\s*-->")
#: The spawn-progress marks a pre-existing section may carry: a checked box or
#: the `→ <file>` a materialised line gains.
_CHECKED_RE = re.compile(r"^\s*-\s*\[[xX]\]")
_SPAWNED_ARROW = "→"

#: The rules `by:` may name.
RULES = ("package", "module", "criteria", "deliverable")

#: Thresholds shared with the lint nudge (directive_lint_checks' decompose-
#: candidate check imports both — one constant each, never a copy): a resolved
#: scope spanning more than PACKAGES_WARN top-level groups, or more than
#: CRITERIA_WARN completion criteria, is what "oversized" means.
PACKAGES_WARN = 3
CRITERIA_WARN = 8

#: The provenance ledger's filename under settings.state_dir (§d of the
#: directive): one JSON line per applied split or escalation draft. Written by
#: the callers, never here.
LEDGER = "decompositions.jsonl"


class DecomposeMarker(NamedTuple):
    """What a `## Decompose` section declared. `malformed` carries one human
    reason per bad line — a non-empty list makes the whole marker ambiguous,
    never a guessed rule."""
    by: str | None           # one of RULES, or None when absent/malformed
    max: int | None          # the child cap this split uses; None = caller's default
    kind: str | None         # stamped on every emitted line; None for "-"/absent
    malformed: tuple[str, ...] = ()


class Item(NamedTuple):
    """One computed child: title/kind/assignee/scope are the checklist line's
    columns, scope_globs the verified file claim, `after` the optional fifth
    field's sibling slug, `matched` the files the globs claim (the verb's
    dry-run table reports the count)."""
    title: str
    kind: str | None
    assignee: str | None
    scope: str
    scope_globs: tuple[str, ...]
    after: str | None = None
    matched: tuple[str, ...] = ()


class Partition(NamedTuple):
    """The split: `items` plus `ambiguous` (one human reason each). Items are
    still returned when ambiguous — the escalation draft renders them all
    marked `- [?]` so a human sees the attempted split."""
    rule: str
    items: list[Item]
    ambiguous: list[str]


def parse_marker(text: str) -> DecomposeMarker | None:
    """The `## Decompose` section's declaration, or None when there is none.

    The heading is `## Decompose` exactly (case-insensitive), the section ends
    at the next h1/h2 — subtasks'/sandbox's convention. `by:` is required and
    must name a RULES entry; `max:` is an optional positive int; `kind:` is an
    optional stamp (`-`/absent leaves the kind column `-`). Anything else that
    looks like a `key: value` line, or a `by`/`max` that does not parse, lands
    in `malformed` — ambiguous, never guessed.
    """
    lines = (text or "").splitlines()
    start = next((i for i, line in enumerate(lines)
                  if _HEADING_RE.match(line.strip())), None)
    if start is None:
        return None
    by: str | None = None
    max_children: int | None = None
    kind: str | None = None
    malformed: list[str] = []
    seen: set[str] = set()
    for line in lines[start + 1:]:
        if _SECTION_END_RE.match(line):
            break
        if not line.strip():
            continue
        match = _KEYVAL_RE.match(line)
        if match is None:
            continue                    # prose inside the marker says nothing
        key, value = match.group(1).lower(), match.group(2)
        if key in seen:
            malformed.append(f"duplicate key `{key}:` in ## Decompose")
            continue
        seen.add(key)
        if key == "by":
            if value in RULES:
                by = value
            else:
                malformed.append(
                    f"by: {value or '<empty>'} is not one of {RULES}")
        elif key == "max":
            try:
                max_children = int(value)
                if max_children <= 0:
                    raise ValueError
            except ValueError:
                malformed.append(f"max: {value or '<empty>'} is not a positive int")
        elif key == "kind":
            kind = None if value in ("", "-") else value
        else:
            malformed.append(f"unknown key `{key}:` in ## Decompose")
    if by is None and not any("by:" in reason for reason in malformed):
        malformed.append("by: is required — name one of " + ", ".join(RULES))
    return DecomposeMarker(by=by, max=max_children, kind=kind,
                           malformed=tuple(malformed))


# --- scope resolution ----------------------------------------------------------
#
# `by: package`/`by: module` both ask "which repo files is this parent about?"
# The answer comes from the directive's own declared scope: the `<!-- scope:
# -->` marker's globs when present (precheck's exact semantics — never a
# reimplemented glob), else the repo-relative paths named in the completion
# criteria and their `<!-- test: -->` tags.


def _scope_globs(text: str) -> list[str] | None:
    """precheck.scope_paths — lazy import: agentflow_loop sits above this
    package, and the edge is the existing directive_queue_mcp → agentflow_loop
    one (service._lint_error imports the same way)."""
    from agentflow_loop import precheck
    return precheck.scope_paths(text)


def _in_scope(path: str, globs: list[str]) -> bool:
    """precheck._in_scope — the same matcher the review gate uses."""
    from agentflow_loop import precheck
    return precheck._in_scope(path, globs)


def _mentions(text: str) -> list[str]:
    """The repo-relative paths the criteria/verification text names — path
    citations from each criterion line (the linter's own file-mention parser)
    plus each `<!-- test: <node id> -->` tag's file part. Never a new parser."""
    # directive_lint re-exports _path_tokens; importing it here (rather than
    # directive_lint_checks) keeps the checks module's circular bootstrap on
    # its own order — lint first, checks second.
    from agentflow_loop import directive_lint
    out: list[str] = []
    for line in _criteria.criteria_items(text):
        out.extend(token for _n, token, _c in directive_lint._path_tokens(line))
    for node_id in _criteria.criteria_tests(text):
        out.append(node_id.split("::", 1)[0].strip())
    return list(dict.fromkeys(out))


def resolve_scope(text: str, files: list[str]) -> tuple[list[str], list[str]]:
    """(resolved paths, reasons) — the parent's scope as real repo files.

    Scope-marker globs expand via precheck's matcher; absent a marker, the
    criteria-named paths stand in. A criteria mention naming no repo file is a
    reason, not silently dropped — the rule cannot tell a typo from an
    aspirational path, so it declines.
    """
    fileset = set(files)
    globs = _scope_globs(text)
    if globs is not None:
        return sorted(f for f in files if _in_scope(f, globs)), []
    resolved, missing = [], []
    for mention in _mentions(text):
        if mention in fileset:
            resolved.append(mention)
        else:
            missing.append(mention)
    return sorted(set(resolved)), \
        [f"scope mention {m} names no file in the repo" for m in missing]


def _common_prefix(paths: list[str]) -> list[str]:
    """The leading path segments every resolved path shares."""
    if not paths:
        return []
    prefix = paths[0].split("/")
    for path in paths[1:]:
        parts = path.split("/")
        i = 0
        while i < len(prefix) and i < len(parts) and prefix[i] == parts[i]:
            i += 1
        prefix = prefix[:i]
    return prefix


def group_paths(paths: list[str]) -> dict[str, list[str]]:
    """Group resolved paths one directory level below their longest shared
    prefix — the "top-level group" of the `by: package` rule. A directive
    scoped `packages/queue/**; packages/loop/**` groups per package; a scope
    spanning `src/` and `docs/` groups per tree. The group key is a path
    prefix (or a whole file path when the group is a lone file at the prefix
    level), which is exactly what the child's `<group>/**` glob renders from.
    """
    prefix = _common_prefix(paths)
    depth = len(prefix)
    groups: dict[str, list[str]] = {}
    for path in paths:
        parts = path.split("/")
        key = "/".join(parts[:depth + 1]) if len(parts) > depth else path
        groups.setdefault(key, []).append(path)
    return groups


# --- the rules -------------------------------------------------------------------


def _by_package(text: str, files: list[str], marker: DecomposeMarker
                ) -> tuple[list[Item], list[str], list[str]]:
    resolved, reasons = resolve_scope(text, files)
    if not resolved and not reasons:
        reasons.append("the parent's scope resolves to no repo files")
    items = [
        Item(title=group, kind=marker.kind, assignee=None,
             scope=(f"{group}/**" if len(members) > 1 or members[0] != group else group),
             scope_globs=((f"{group}/**",)
                          if len(members) > 1 or members[0] != group else (group,)))
        for group, members in sorted(group_paths(resolved).items())
    ]
    return items, resolved, reasons


def _by_module(text: str, files: list[str], marker: DecomposeMarker
               ) -> tuple[list[Item], list[str], list[str]]:
    resolved, reasons = resolve_scope(text, files)
    if not resolved and not reasons:
        reasons.append("the parent's scope resolves to no repo files")
    dirs = {path.rsplit("/", 1)[0] for path in resolved if "/" in path}
    dirs |= {"" for path in resolved if "/" not in path}
    if len(dirs) > 1:
        reasons.append(
            f"the resolved files span {len(dirs)} directories, not one sibling "
            f"set: {', '.join(sorted(dirs)[:6])}")
        return [], resolved, reasons
    stem = lambda p: p.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    items = [Item(title=stem(path), kind=marker.kind, assignee=None,
                  scope=path, scope_globs=(path,))
             for path in resolved]
    return items, resolved, reasons


def _clean_entry(line: str) -> str:
    """A criterion/deliverable line's text, minus its bullet, checkbox and
    test tag."""
    match = _ENTRY_RE.match(line)
    text = match.group(1) if match else line
    text = re.sub(r"^\[.\]\s+", "", text)         # a `- [ ]` checklist mark
    return " ".join(_TEST_TAG_RE.sub("", text).split())


def _entry_globs(lines: list[str]) -> tuple[str, ...]:
    """The file claims one child's lines make: `<!-- test: -->` tag file parts
    plus cited paths. An entry claiming nothing still emits — the disjointness
    check names it rather than dropping it."""
    from agentflow_loop import directive_lint
    globs: list[str] = []
    for line in lines:
        for match in _TEST_TAG_RE.finditer(line):
            globs.append(match.group(1).split("::", 1)[0].strip())
        globs.extend(token for _n, token, _c in directive_lint._path_tokens(line))
    return tuple(dict.fromkeys(globs))


def _by_criteria(text: str, files: list[str], marker: DecomposeMarker,
                 max_children: int) -> tuple[list[Item], list[str], list[str]]:
    items_text = _criteria.criteria_items(text)
    if not items_text:
        return [], [], ["no completion criteria to split on"]
    count = min(len(items_text), max(1, max_children))
    chunk = -(-len(items_text) // count)       # adjacent runs, <= max children
    items = []
    for i in range(0, len(items_text), chunk):
        run = items_text[i:i + chunk]
        items.append(Item(
            title=_clean_entry(run[0]), kind=marker.kind, assignee=None,
            scope="; ".join(_clean_entry(line) for line in run),
            scope_globs=_entry_globs(run)))
    return items, [], []


def _by_deliverable(text: str, files: list[str], marker: DecomposeMarker
                    ) -> tuple[list[Item], list[str], list[str]]:
    lines = (text or "").splitlines()
    start = next((i for i, line in enumerate(lines)
                  if _DELIVERABLE_HEADING_RE.match(line.strip())), None)
    if start is None:
        return [], [], ["no ## Deliverables/## Phases section to split on"]
    entries = []
    for line in lines[start + 1:]:
        if _SECTION_END_RE.match(line):
            break
        if _ENTRY_RE.match(line):
            entries.append(line)
    items = [
        Item(title=_clean_entry(line), kind=marker.kind, assignee=None,
             scope=_clean_entry(line), scope_globs=_entry_globs([line]))
        for line in entries
    ]
    return items, [], []


# --- the partition ---------------------------------------------------------------


def _disjoint(items: list[Item], files: list[str], mentions: list[str]
              ) -> list[str]:
    """The verified, not asserted, disjointness check — one reason per
    collision: a file matching two children, a resolved scope mention no
    child's globs cover, or a child whose globs match zero files."""
    reasons: list[str] = []
    claimed: dict[str, list[str]] = {}
    out: list[Item] = []
    for item in items:
        matched = tuple(f for f in files if _in_scope(f, list(item.scope_globs)))
        out.append(item._replace(matched=matched))
        for f in matched:
            claimed.setdefault(f, []).append(item.title)
    items[:] = out
    for f, titles in sorted(claimed.items()):
        if len(titles) > 1:
            reasons.append(f"{f} matches {len(titles)} children ({', '.join(titles)})")
    for item in items:
        if not item.matched:
            reasons.append(f"{item.title}: scope globs {list(item.scope_globs) or '[]'} "
                           "match no files in the repo")
    for mention in mentions:
        if not any(_in_scope(mention, list(item.scope_globs)) for item in items):
            reasons.append(f"scope mention {mention} is covered by no child")
    return reasons


def partition(text: str, files: list[str], marker: DecomposeMarker, *,
              max_children: int, max_depth: int, parent_depth: int) -> Partition:
    """Compute the split a `## Decompose` marker asks for.

    Returns the Items plus `ambiguous` reasons — never a partial pass. A
    malformed marker is ambiguous before any rule runs ("never a guessed
    rule"); the bounds are ambiguous, not clamped: <2 children (nothing to
    split), >`max` (over the spawn cap), or a parent already at the depth cap
    all decline with the numbers named.
    """
    if marker.malformed:
        return Partition(rule=marker.by or "decompose", items=[],
                         ambiguous=list(marker.malformed))
    cap = marker.max if marker.max is not None else max_children
    if marker.by == "package":
        items, mentions, reasons = _by_package(text, files, marker)
    elif marker.by == "module":
        items, mentions, reasons = _by_module(text, files, marker)
    elif marker.by == "criteria":
        items, mentions, reasons = _by_criteria(text, files, marker, cap)
    elif marker.by == "deliverable":
        items, mentions, reasons = _by_deliverable(text, files, marker)
    else:
        return Partition(rule=str(marker.by), items=[],
                         ambiguous=[f"by: {marker.by} is not one of {RULES}"])
    reasons += _disjoint(items, files, mentions)
    if len(items) < 2:
        reasons.append(f"{len(items)} children — nothing to split (need 2+)")
    elif len(items) > cap:
        reasons.append(f"{len(items)} children over the spawn cap {cap} — "
                       "group or escalate, never silently drop")
    if not isinstance(parent_depth, int) or isinstance(parent_depth, bool):
        reasons.append("the parent's Depth row is unreadable — never a "
                       "guessed split")
    elif parent_depth >= max_depth:
        reasons.append(f"parent depth {parent_depth} is at the max_depth "
                       f"{max_depth} — children could never spawn")
    return Partition(rule=marker.by or "decompose", items=items,
                     ambiguous=reasons)


# --- the render -------------------------------------------------------------------


def _field(value: str | None) -> str:
    """One checklist column, `|`/newline-safe (a `|` would split the line)."""
    return " ".join(str(value or "-").replace("|", ";").split()) or "-"


def _line(title: str, kind: str | None, assignee: str | None, scope: str,
          after: str | None) -> str:
    line = (f"- [ ] {_field(title)} | {_field(kind)} | {_field(assignee)} | "
            f"{_field(scope) or '-'}")
    if after:
        line += f" | after {after}"
    return line


def emit_lines(partition: Partition) -> list[str]:
    """The checklist lines fanout's exact contract consumes:
    `- [ ] title | kind | assignee | one-line scope`, plus the optional fifth
    field `after <slug>` when the item orders behind a sibling. Kind/assignee
    `-` means inherit the parent's — service.create's own fallbacks."""
    return [_line(item.title, item.kind, item.assignee, item.scope, item.after)
            for item in partition.items]


def emit_rows(rows) -> list[str]:
    """The sourced-mode seam: a generator that already enumerated its rows
    deterministically — `(title, kind, assignee, scope)` tuples, an optional
    fifth `after` element — gets the same line render the partition path uses.
    Rewiring backlog.py/propel.py onto this seam is a named follow-up."""
    out = []
    for row in rows:
        title, kind, assignee, scope = row[0], row[1], row[2], row[3]
        after = row[4] if len(row) > 4 else None
        out.append(_line(title, kind, assignee, scope, after))
    return out


def partition_hash(partition: Partition) -> str:
    """A stable sha over the sorted (rule, title, sorted(scope_globs)) triples —
    the ledger key and the sweep's re-run detector: same doc, same hash."""
    triples = sorted(
        (partition.rule, item.title, sorted(item.scope_globs))
        for item in partition.items)
    return hashlib.sha256(
        json.dumps(triples, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _section_heading_re(section: str) -> re.Pattern:
    """The heading regex for a splice target. `## Sub-tasks` keeps subtasks'
    own `sub-?tasks` spelling tolerance; any other section matches its literal
    heading text."""
    if section.strip().lower() in ("## sub-tasks", "## subtasks"):
        return _subtasks._HEADING_RE
    body = re.escape(section.strip().lstrip("#").strip())
    return re.compile(r"^##\s+" + body.replace(r"\ ", r"\s+") + r"\s*$",
                      re.IGNORECASE)


def has_spawned(text: str, section: str = "## Sub-tasks") -> bool:
    """Does the named checklist section carry progress — a checked line or a
    `→ <file>` spawn marker? Such a section is never overwritten by a splice
    (the caller refuses unless forced)."""
    if section.strip().lower() in ("## sub-tasks", "## subtasks"):
        return any(item.checked or item.spawned
                   for item in _subtasks.parse(text).items)
    heading_re = _section_heading_re(section)
    in_section = False
    for line in (text or "").splitlines():
        if not in_section:
            if heading_re.match(line.strip()):
                in_section = True
            continue
        if _SECTION_END_RE.match(line):
            break
        if _CHECKED_RE.match(line) or _SPAWNED_ARROW in line:
            return True
    return False


def splice(text: str, lines: list[str], *, ambiguous=None, rule: str | None = None,
           section: str = "## Sub-tasks") -> str:
    """Insert or replace the named checklist section in the body text.

    A clean partition renders the `- [ ]` lines as given. Any `ambiguous`
    reason renders the escalation draft instead: a `> decompose: <rule> — N of
    M items ambiguous` blockquote, then every line `- [?]` — a mark
    subtasks._ITEM_RE does not match, so `subtasks.parse` lands the whole
    section in `malformed` and nothing can spawn — each line suffixed
    ` — AMBIGUOUS: <reason>`. All-or-nothing by construction.

    The splice is a plain body edit: a fresh section lands ahead of the
    `<!-- …:start -->` machine block (or at EOF), a replaced one keeps its
    seat. Overwriting progress is the caller's refusal, not this function's —
    see has_spawned.
    """
    raw = (text or "").splitlines()
    body: list[str] = []
    if ambiguous:
        reasons = [str(r) for r in ambiguous]
        if lines:
            body.append(f"> decompose: {rule or '?'} — {len(reasons)} of "
                        f"{len(lines)} items ambiguous")
        else:
            body.append(f"> decompose: {rule or '?'} — {len(reasons)} items "
                        "ambiguous")
        body.append("")
        joined = "; ".join(reasons)
        if lines:
            for line in lines:
                marked = re.sub(r"^(\s*-\s*)\[ \]", r"\1[?]", line, count=1)
                body.append(f"{marked} — AMBIGUOUS: {joined}")
        else:
            body += [f"- [?] — AMBIGUOUS: {reason}" for reason in reasons]
    else:
        body = list(lines)

    heading_re = _section_heading_re(section)
    start = next((i for i, line in enumerate(raw) if heading_re.match(line.strip())),
                 None)
    if start is not None:
        end = next((i for i in range(start + 1, len(raw))
                    if _SECTION_END_RE.match(raw[i])), len(raw))
        out = raw[:start + 1] + ["", *body, ""] + raw[end:]
        return "\n".join(out) + ("\n" if (text or "").endswith("\n") else "")
    anchor = next((i for i, line in enumerate(raw) if _BLOCK_START_RE.match(line)),
                  len(raw))
    head = raw[:anchor]
    while head and not head[-1].strip():
        head.pop()
    out = head + ["", section, "", *body, "", *raw[anchor:]]
    return "\n".join(out) + ("\n" if (text or "").endswith("\n") else "")
