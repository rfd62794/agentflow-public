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

The pure pieces (SubtaskItem, Subtasks, parse, check_off, declared_item and
their helpers) live in agentflow_core.domain.subtasks since Core_Extract
(layered migration step 1) and are re-exported here; only materialize, which
does the I/O, is defined in this module.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from agentflow_core.domain.subtasks import (  # noqa: F401
    _AFTER_RE, _BULLET_RE, _HEADING_RE, _ITEM_RE, _SECTION_END_RE, _SPAWNED_RE, SubtaskItem, Subtasks,
    _child_body, _ending, _slugify, check_off, declared_item, parse,
)
from directive_queue_mcp import config, service, store
from directive_queue_mcp.scanner import discover_directive_files


def materialize(repo: str, parent: str, item: SubtaskItem, *, actor=None, body: str | None = None,
                agent_type: str | None = None, persona: str | None = None) -> dict[str, Any]:
    """Spawn the child one checklist item declares, then tick its line off.

    service.create owns every refusal (caps, dead parent, bad name), so a
    refused item returns that error unchanged and the line stays `- [ ]`.
    On success the parent's checklist line is rewritten `- [x] <title> →
    <child>` — an ordinary file edit by the running agent, never a
    queue-block write. A child that spawned but whose line could not be
    rewritten returns the create result plus a `note`; the child file is the
    record, the tick is bookkeeping.
    """
    if item.checked:
        suffix = f" as {item.spawned}" if item.spawned else ""
        return {"error": f"already materialized{suffix}"}
    result = service.create(repo, _slugify(item.title), parent=parent, status="Queued",
                            title=item.title, body=body or _child_body(item, parent),
                            assigned_to=item.assignee, actor=actor,
                            agent_type=agent_type, persona=persona, kind=item.kind,
                            depends_on=item.after)
    if "error" in result:
        return result
    child = result["file"]
    # `parent` may be a queue-relative name ('rebuild/Foo.md') or a unique
    # basename resolving to a subdirectory file - _find is the queue's own
    # resolver, so ambiguous names fall through to the OSError note unchanged.
    info = service._find(repo, parent)
    path = info.path if info is not None else (
        Path(config.WORKSPACE_ROOT) / repo / "docs" / "directives" / parent)
    try:
        text = path.read_bytes().decode("utf-8")
    except OSError as exc:
        return {**result, "note": f"child spawned; could not tick the checklist line: {exc}"}
    new_text = check_off(text, item, child)
    if new_text is None:
        return {**result, "note": "child spawned; the checklist line was not found to tick"}
    try:
        path.write_bytes(new_text.encode("utf-8"))
    except OSError as exc:
        return {**result, "note": f"child spawned; could not tick the checklist line: {exc}"}
    return {**result, "ticked": item.line_no}


# ---- the splitter: one call fans a whole checklist out ------------------------------------


def _children(repo: str, parent: str) -> list[Path]:
    """`parent`'s existing children — the same derived Parent-row scan
    service.create's children cap reads (ADR-001: never stored anywhere).
    `parent` may be a queue-relative name or a bare basename; a child names
    its parent by either form."""
    names = {parent.lower(), Path(parent).name.lower()}
    out: list[Path] = []
    for path in discover_directive_files(Path(config.WORKSPACE_ROOT) / repo):
        try:
            state = store.read_state(path)
        except (OSError, store.StoreError):
            continue
        if (state.parent or "").lower() in names:
            out.append(path)
    return out


def _matching_child(item: SubtaskItem, children: list[Path]) -> Path | None:
    """The already-spawned child this checklist line maps to, or None.

    A run that spawned through create_directive left the line unchecked (the
    `- [x] →` rewrite is a separate edit); without this match a later expansion
    would spawn the same line a second time. The match uses the two signals
    declared_item does — the filename slug and the child's `# title` heading —
    so either side recognising the link is enough.
    """
    slug = _slugify(item.title)
    norm = " ".join(item.title.split()).lower()
    child_re = re.compile(r"^.+__\d+_(.+)_Directive\.md$", re.IGNORECASE)
    for path in children:
        match = child_re.match(path.name)
        if match and match.group(1).lower() == slug:
            return path
        try:
            for line in path.read_bytes().decode("utf-8").splitlines():
                if line.startswith("# "):
                    if " ".join(line[2:].split()).lower() == norm:
                        return path
                    break
        except OSError:
            continue
    return None


def _tick(path: Path, item: SubtaskItem, child: str) -> bool:
    """Tick `item`'s line off naming an already-existing child file. False when
    the line can no longer be found or the rewrite cannot land — the caller
    reports the line rather than forcing it."""
    try:
        text = path.read_bytes().decode("utf-8")
    except OSError:
        return False
    new_text = check_off(text, item, child)
    if new_text is None:
        return False
    try:
        path.write_bytes(new_text.encode("utf-8"))
        return True
    except OSError:
        return False


def expand(repo: str, parent: str, *, actor=None, agent_type: str | None = None,
           persona: str | None = None) -> dict[str, Any]:
    """The splitter: materialize every unchecked `## Sub-tasks` line of `parent`.

    One call fans the whole checklist out — each unchecked line goes through
    materialize, so service.create owns every refusal (caps, dead parent, bad
    name) and each success rewrites its line `- [x] <title> → <child>`. A line
    whose child already exists (spawned via create_directive without the
    tick-off) is matched and ticked to it, never respawned: the run-side and
    tick-side expansion paths cannot double a declared child. Refusals land in
    `refused` with the line's title and stay `- [ ]` for a later pass.
    """
    info = service._find(repo, parent)
    path = info.path if info is not None else (
        Path(config.WORKSPACE_ROOT) / repo / "docs" / "directives" / parent)
    try:
        text = path.read_bytes().decode("utf-8")
    except OSError as exc:
        return {"error": f"could not read {parent}: {exc}"}
    parsed = parse(text)
    out: dict[str, Any] = {"spawned": [], "matched": [], "refused": [],
                           "malformed": list(parsed.malformed)}
    unchecked = [item for item in parsed.items if not item.checked]
    if not unchecked:
        return out
    children = _children(repo, parent)
    for item in unchecked:
        child = _matching_child(item, children)
        if child is not None:
            if _tick(path, item, child.name):
                out["matched"].append(child.name)
            else:
                out["refused"].append(f"{item.title}: spawned as {child.name} "
                                      "but the checklist line could not be ticked")
            continue
        result = materialize(repo, parent, item, actor=actor,
                             agent_type=agent_type, persona=persona)
        if "error" in result:
            out["refused"].append(f"{item.title}: {result['error']}")
            if result.get("file"):
                # The child was written but the bookkeeping failed — it still
                # exists, so later lines must dedup against it.
                children.append(path.parent / result["file"])
            continue
        out["spawned"].append(result["file"])
        children.append(path.parent / result["file"])
        if result.get("note"):
            out["refused"].append(f"{item.title}: {result['note']}")
    return out


# ---- the reassembler: the fan-in verdict over one parent's children ------------------------

#: Child statuses that count as "reported back": the run ended and the row is
#: up for review (Review) or closed (Done/Superseded — the terminal set
#: mark_done's open-children gate uses). Blocked is reported too, but as the
#: failure the reassembler surfaces, never as a settle.
SETTLED = frozenset({"Review", "Done", "Superseded"})

#: The marker every reassembler write carries in the parent's log/note. A parent
#: Blocked BY the reassembler may be unblocked by it when the children settle;
#: a human's or a dead run's Blocked never is.
FANIN = "fan-in:"


def fanin(children) -> dict[str, Any]:
    """The reassembler's verdict over one parent's children — pure.

    `children` is a list of (file, status, reason) triples; the caller gathers
    the rows. "blocked" wins first (a child that landed Blocked must surface on
    the parent with its reason), then "waiting" (any child not yet settled),
    then "settled" (every child reported back)."""
    blocked = [(name, reason) for name, status, reason in children if status == "Blocked"]
    if blocked:
        return {"state": "blocked", "blocked": blocked}
    open_ = [name for name, status, _ in children if status not in SETTLED]
    if open_:
        return {"state": "waiting", "open": open_}
    return {"state": "settled"}


def blocked_note(log) -> str | None:
    """A child's Blocked reason — the note on its newest `→ Blocked` log entry,
    or None when it has never been blocked."""
    note = None
    for entry in log or ():
        if "→ Blocked" in str(entry):
            note = str(entry).split(" — ", 1)[-1].strip()
    return note


def fanin_blocked(state) -> bool:
    """Was this directive's newest move to Blocked the reassembler's own write?
    Only such a row may be moved forward by the reassembler — a human's or a
    dead run's Blocked stands regardless of what the children do."""
    moved = [entry for entry in getattr(state, "log", ()) or () if "→ Blocked" in str(entry)]
    return bool(moved) and FANIN in str(moved[-1])


def log_has(state, fragment: str) -> bool:
    """Is `fragment` already in this directive's status log — the dedup check
    that keeps a swept parent from gaining the same fan-in line every tick."""
    return any(fragment in str(entry) for entry in getattr(state, "log", ()) or ())
