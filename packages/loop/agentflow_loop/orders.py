"""`agentflow order`: the Overseer's orders — give one, list them, show one.

Slice A of docs/superpowers/specs/2026-09-24-user-as-overseer-orders.md: the
Order domain (agentflow_core.domain.order), the docs/orders/<slug>.md file
(directive_queue_mcp.order_file) discovered across the workspace
(order_scanner). `accept`/`return` stay deferred — no delivery-loop semantics
exist to back them yet (spec §6, directive §7 phase D).

The materializer and batch verbs (2026-09-27 work-prioritization spec §3/§7):
`order new --repo` opens the order in a named workspace repo,
`order materialize` turns an order's `## Next steps` checklist into Draft
child directives, and `order approve-batch` runs service.approve over every
Queued child the order's `Children` row names.
"""

from __future__ import annotations

import re
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from agentflow_core.domain.order import Order
from directive_queue_mcp import queue_block as qb, store, subtasks
from directive_queue_mcp.order_file import OrderFileError, parse_order, splice_order
from directive_queue_mcp.order_scanner import OrderInfo, scan_orders
from directive_queue_mcp.scanner import discover_repos
from directive_queue_mcp.worktree import slugify

#: The order body's declarative checklist (work-prioritization spec §3): the
#: same four-column line grammar as a directive's `## Sub-tasks`, read through
#: subtasks.parse with this heading substituted for its own — shared parser,
#: not a duplicate.
_NEXT_STEPS_RE = re.compile(r"^##\s+next\s+steps\s*$", re.IGNORECASE)


def _orders_dir() -> Path:
    """This checkout's docs/orders/ — the install's own repo is where `new` lands."""
    from agentflow_loop import config
    return Path(config.REPO_ROOT) / "docs" / "orders"


def _repo_orders_dir(settings, repo: str) -> Path | None:
    """The named workspace repo's docs/orders/, or None when no repo matches —
    the same case-insensitive name match service._find_repo uses."""
    for path in discover_repos(Path(settings.workspace)):
        if path.name.lower() == repo.lower():
            return path / "docs" / "orders"
    return None


def _new(settings, args) -> int:
    slug = slugify(args.promise)
    if not slug:
        print(f"order new: {args.promise!r} has no sluggable characters", file=sys.stderr)
        return 2
    if getattr(args, "repo", None):
        orders_dir = _repo_orders_dir(settings, args.repo)
        if orders_dir is None:
            print(f"order new: no repo {args.repo!r} under {settings.workspace}",
                  file=sys.stderr)
            return 2
    else:
        orders_dir = _orders_dir()
    path = orders_dir / f"{slug}.md"
    if path.exists():
        print(f"order new: {path.name} already exists — an order is never overwritten; "
              f"`agentflow order show {slug}` prints it", file=sys.stderr)
        return 2
    order = Order(slug=slug, promise=args.promise, status="open",
                  opened_at=datetime.now().astimezone())
    try:
        text = splice_order(f"# {args.promise}\n", order)
    except OrderFileError as exc:
        print(f"order new: {exc}", file=sys.stderr)
        return 2
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(f"opened order {slug}: {path}")
    return 0


def _newest_first(info: OrderInfo) -> tuple:
    opened = info.opened_at.timestamp() if info.opened_at is not None else float("-inf")
    return (opened, info.last_modified, info.slug)


def _list(settings) -> int:
    infos = scan_orders(Path(settings.workspace))
    if not infos:
        print("no orders in the workspace")
        return 0
    for info in sorted(infos, key=_newest_first, reverse=True):
        promise = " ".join((info.promise or "").split())
        promise = promise[:57] + "..." if len(promise) > 60 else promise
        print(f"{info.repo}:{info.slug}  {info.status or '-':<9}  {promise}")
    return 0


def _resolve_order(settings, slug: str, repo: str | None = None) -> OrderInfo | None:
    """The order `slug` scans to — in repo `repo` when given (the same
    case-insensitive repo match _repo_orders_dir uses), else the first match
    across the workspace, like _show."""
    for info in scan_orders(Path(settings.workspace)):
        if info.slug == slug and (repo is None or info.repo.lower() == repo.lower()):
            return info
    return None


def _show(settings, slug: str) -> int:
    info = _resolve_order(settings, slug)
    if info is None:
        print(f"order show: no order {slug!r} in the workspace", file=sys.stderr)
        return 2
    print(info.path.read_text(encoding="utf-8"), end="")
    return 0


def _order_child_body(item: subtasks.SubtaskItem, order_slug: str) -> str:
    """The materialized child's body — subtasks._child_body's skeleton with
    the order named where the directive parent would be."""
    kind = f" ({item.kind})" if item.kind else ""
    scope = item.scope or item.title
    return f"""## 1. Why this exists

Child of order `{order_slug}`{kind}: the `{item.title}` line of its
`## Next steps` checklist. The order's scope owns this work; this directive
is the bounded piece of it.

## 2. Scope

{scope}

## 3. Rules

- child of order {order_slug}: your scope is the subset named above; never widen it.

## 4. Completion criteria

- [ ] The scope in §2 is done and verified by the repo's own tests.
- [ ] Nothing outside the scope named above changed.
"""


def materialize(settings, slug: str, *, repo: str | None = None) -> list[str]:
    """Turn a `## Next steps` checklist on docs/orders/<slug>.md into Draft
    child directives (work-prioritization spec §3). Returns the created
    filenames; raises LookupError when no such order exists.

    store.create_file is the write path, not service.create: create requires
    a live *directive* parent, and an order is never one. The order's slug
    fills the child's `Parent` row instead — the deliberate Parent overload
    every queue reader already resolves — at Depth 0, the order being the
    conceptual root. `n` is the lowest unused index among the order's own
    `Children` (the same scan-and-increment approach service.create runs,
    service.py:3372-3376). Only unchecked lines spawn; each created child
    ticks its source line `- [x] <title> → <child>` and lands on `Children`,
    so a rerun is idempotent — a line whose child file already exists is
    matched and ticked to it, never respawned.
    """
    from directive_queue_mcp import service
    info = _resolve_order(settings, slug, repo)
    if info is None:
        where = f" in repo {repo!r}" if repo else " in the workspace"
        raise LookupError(f"no order {slug!r}{where}")
    repo_root = Path(settings.workspace) / info.repo
    text = info.path.read_text(encoding="utf-8", errors="replace")
    original = text
    order = parse_order(text, slug=info.slug)
    if order is None:
        raise OrderFileError(f"{info.path.name} has no order block")
    parsed = subtasks.parse(text, heading_re=_NEXT_STEPS_RE)
    for bad in parsed.malformed:
        print(f"order materialize: {info.slug}: malformed next-steps line skipped: {bad}",
              file=sys.stderr)
    index_re = re.compile(re.escape(info.slug) + r"__(\d+)_", re.IGNORECASE)
    used = {int(m.group(1)) for name in order.children if (m := index_re.match(name))}
    children = list(order.children)
    created: list[str] = []
    for item in parsed.items:
        if item.checked:
            continue
        step_slug = slugify(item.title, limit=40)
        step_re = re.compile(re.escape(info.slug) + r"__\d+_" + re.escape(step_slug)
                             + r"_Directive\.md$", re.IGNORECASE)
        existing = next((name for name in children if step_re.match(name)), None)
        index = 1
        while index in used:
            index += 1
        child_name = f"{info.slug}__{index}_{step_slug}_Directive.md"
        child_path = repo_root / "docs" / "directives" / child_name
        if existing is None and child_path.exists():
            # A run that died between create_file and the Children-row write:
            # the file on disk is this line's child — adopt it, never respawn.
            existing = child_name
            used.add(index)
            children.append(child_name)
        if existing is not None:
            ticked = subtasks.check_off(text, item, existing)
            if ticked is None:
                print(f"order materialize: the checklist line for {item.title!r} "
                      "was not found to tick", file=sys.stderr)
            else:
                text = ticked
            continue
        # create()'s own pre-write checks: a kind with table characters breaks
        # the block row, and an unknown assignee stalls the row at approve.
        kind = " ".join(str(item.kind or "").split()) or None
        if kind is not None and ("|" in kind or "<!--" in kind):
            print(f"order materialize: {item.title}: kind {kind!r} must not "
                  "contain table or comment characters", file=sys.stderr)
            continue
        if item.assignee is not None and item.assignee not in qb.ASSIGNEES:
            print(f"order materialize: {item.title}: assignee {item.assignee!r} "
                  f"must be one of {qb.ASSIGNEES}", file=sys.stderr)
            continue
        title = " ".join(item.title.split())
        actor = service.cli_actor()
        block = qb.render(qb.QueueState(
            status="Draft",
            # create()'s own fallback is the parent's assignee; an order has
            # none, so a '-' column leaves the row unset for Robert to fill.
            assigned_to=item.assignee,
            parent=info.slug,
            depth=0,                    # the order is the conceptual root
            kind=kind,
            log=(f"{store.now_stamp()} · {actor} · none → Draft — "
                 f"materialized from order {info.slug}",)))
        child_text = f"# {title}\n\n{_order_child_body(item, info.slug)}\n{block}\n"
        try:
            store.create_file(child_path, repo_root, child_text, "Draft", actor)
        except store.StoreError as exc:
            print(f"order materialize: {child_name}: {exc}", file=sys.stderr)
            continue
        used.add(index)
        ticked = subtasks.check_off(text, item, child_name)
        if ticked is None:
            print(f"order materialize: {child_name} written; the checklist line "
                  "was not found to tick", file=sys.stderr)
        else:
            text = ticked
        children.append(child_name)
        created.append(child_name)
    if children != list(order.children) or text != original:
        text = splice_order(text, replace(order, children=tuple(children)),
                            source=str(info.path))
        info.path.write_text(text, encoding="utf-8")
    return created


def _materialize(settings, args) -> int:
    try:
        created = materialize(settings, args.slug, repo=getattr(args, "repo", None))
    except (LookupError, OrderFileError) as exc:
        print(f"order materialize: {exc}", file=sys.stderr)
        return 2
    for name in created:
        print(name)
    return 0


def _approve_batch(settings, args) -> int:
    """`agentflow order approve-batch <slug>` — service.approve over every
    Queued child the order's Children row names (spec §7). Its own gates —
    model, protected repo, stale file, WIP, lint, assignment, host scope,
    peer claim — apply per child; errors print as it returns them."""
    from directive_queue_mcp import service
    info = _resolve_order(settings, args.slug)
    if info is None:
        print(f"order approve-batch: no order {args.slug!r} in the workspace",
              file=sys.stderr)
        return 2
    try:
        order = parse_order(info.path.read_text(encoding="utf-8", errors="replace"),
                            slug=info.slug)
    except OSError as exc:
        print(f"order approve-batch: could not read {info.path.name}: {exc}",
              file=sys.stderr)
        return 2
    children = order.children if order else ()
    if not children:
        print(f"{args.slug}: nothing to approve")
        return 0
    actor = service.cli_actor()
    repo_root = Path(settings.workspace) / info.repo
    for name in children:
        child_path = repo_root / "docs" / "directives" / name
        try:
            status = store.read_state(child_path).status
        except (OSError, store.StoreError) as exc:
            print(f"{name}: could not read ({exc})")
            continue
        if status != "Queued":
            print(f"{name}: {status or 'not queued'} — skipped")
            continue
        result = service.approve(info.repo, name, assigned_to=None, actor=actor)
        print(f"{name}: {result}")
    return 0


def main(settings, args) -> int:
    if args.order_cmd == "new":
        return _new(settings, args)
    if args.order_cmd == "list":
        return _list(settings)
    if args.order_cmd == "show":
        return _show(settings, args.slug)
    if args.order_cmd == "materialize":
        return _materialize(settings, args)
    if args.order_cmd == "approve-batch":
        return _approve_batch(settings, args)
    print("usage: agentflow order new [--repo <repo>] <promise> | list | show <slug> "
          "| materialize <slug> [--repo <repo>] | approve-batch <slug>", file=sys.stderr)
    return 2
