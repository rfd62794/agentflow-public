"""The tick's child-work steps: declared `## Sub-tasks` materialisation and
approval, computed decomposition of marked Approved parents, and the Monday
order supersede that carries a stale order's open children into the new week.

Everything here fans existing work out into children or keeps child state in
step with its parent; none of it dispatches a run of its own.
"""

from __future__ import annotations

import dataclasses
import re
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import propel
from agentflow_loop.pulse_steps import _label


def _expand_subtasks(deps) -> dict:
    """The tick-side expander (sub-tasks spec S7): a `## Sub-tasks` checklist a
    Review parent's run ended without materialising fans out here, into Queued
    children through subtasks.expand (service.create's caps and the declared
    line's `subtask:<kind>` stamp apply unchanged).

    Review only, never In progress: expansion inside a live run is that run's
    own job (the dispatch prompt's create_directive-per-line contract), and the
    tick must not spawn behind a live run's back. Malformed lines are named in
    `skipped` - they never expand silently."""
    from directive_queue_mcp import scanner as qscanner
    from directive_queue_mcp import subtasks as subtasks_mod

    out = {"expanded": [], "skipped": []}
    for d in deps.directives():
        if _label(d) != "Review":
            continue
        repo = getattr(d, "repo", None)
        path = getattr(d, "path", None)
        if not repo or path is None:
            continue
        try:
            parsed = subtasks_mod.parse(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if not any(not item.checked for item in parsed.items):
            continue
        qname = qscanner.queue_name(path)
        result = subtasks_mod.expand(repo, qname, actor="agentflow-tick")
        if "error" in result:
            out["skipped"].append(f"{repo}/{qname}: {result['error']}")
            continue
        if result.get("spawned") or result.get("matched"):
            out["expanded"].append(f"{repo}/{qname}")
        out["skipped"] += [f"{repo}/{qname}: {line}" for line in result.get("refused", ())]
    return out


def subtask_pass(settings, deps, now: datetime) -> dict:
    """Approve Queued children a parent's own `## Sub-tasks` declared (sub-tasks S8).

    The spawn verb stamps such a child `| Policy | subtask:<kind> |`, so the
    stamp itself is the parent's opt-in — nothing a run writes can forge it.
    The tick approves the child iff the install's backlog_policy `subtask` row
    authorises the kind, the parent is still live (In progress or Review —
    a done/dead parent's children wait for Robert), and the day's shared
    spawn budget has room: approvals charge the same propel.json `created`
    counter roadmap propulsion spends, so recursion can never double the
    day's spawn budget. Approval authority stays delegated to the policy
    file, never to the run.

    The pass is the whole sub-task lifecycle: the fan-out expander runs first
    (the policy row gates approval, not creation - a checklist expands whether
    or not the install auto-approves any kind), then approvals as above.
    """
    from agentflow_loop import backlog
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import scanner as qscanner

    try:
        directives = deps.directives()
    except Exception as exc:
        return {"approved": [], "skipped": [f"queue unavailable: {exc}"]}

    out = {"approved": [], "skipped": []}
    try:
        expanded = _expand_subtasks(deps)
        out["expanded"] = expanded["expanded"]
        out["skipped"] += expanded["skipped"]
    except Exception as exc:
        out["expanded"] = []
        out["skipped"].append(f"subtask expander failed: {exc}")

    kinds = set(backlog.load_policy(settings.backlog_policy).subtask)
    if not kinds:
        out["skipped"].append("no subtask row in backlog_policy.yaml")
        return out

    state_path = Path(settings.state_dir) / propel.STATE_FILE
    day = propel._load(state_path)
    today = now.strftime("%Y-%m-%d")
    created = propel.created_today(day, today)
    cap = queue_config.queue_max_subtasks_per_day()
    for d in directives:
        if _label(d) != "Queued":
            continue
        repo = getattr(d, "repo", None)
        path = getattr(d, "path", None)
        if not repo or path is None:
            continue
        qname = qscanner.queue_name(path)
        try:
            qstate = deps.read_state(repo, qname)
        except Exception:
            continue
        stamped = getattr(qstate, "policy", None) or ""
        if not stamped.startswith("subtask"):
            continue
        kind = stamped.partition(":")[2]
        if kind not in kinds:
            continue                    # an unauthorised kind waits for Robert
        parent = getattr(qstate, "parent", None)
        try:
            parent_state = deps.read_state(repo, parent) if parent else None
        except Exception:
            parent_state = None
        if getattr(parent_state, "status", None) not in ("In progress", "Review"):
            continue                    # a dead parent's children wait for Robert
        if created >= cap:
            out["skipped"].append(f"daily spawn cap reached ({cap})")
            break
        result = deps.subtask_approve(repo, qname, kind)
        if "error" in result:
            out["skipped"].append(f"{repo}/{qname}: {result['error']}")
            continue
        propel.record_spawn(day, propel.SUBTASKS_KEY, today)
        created += 1
        out["approved"].append(f"{repo}/{qname}")
    if out["approved"]:
        propel._save(state_path, day)
    return out


def decompose_pass(settings, deps, now: datetime) -> dict:
    """The decomposer sweep (Directive_Decomposer): an Approved directive
    carrying `## Decompose` gets its computed `## Sub-tasks` — or the
    all-marked escalation draft — written into its own body text, one
    `decompose:` log line appended to the queue block, and one JSONL
    provenance row under state_dir.

    Approved only: a Queued directive has not been reviewed, an In progress
    parent's checklist is the live run's own job (the same rule
    _expand_subtasks keeps), and a protected repo is skipped before its text
    is ever read. Idempotent: the `decompose: <rule> <hash>` (or `decompose:
    ambiguous — …`) log line is the re-run detector — same doc, same hash,
    nothing written. The pass computes and writes; spawning stays
    _expand_subtasks'/the run's job."""
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import decompose as decomp, subtasks as subtasks_mod
    from directive_queue_mcp import scanner as qscanner
    from agentflow_loop import decompose as loop_decomp

    out = {"applied": [], "skipped": []}
    try:
        directives = deps.directives()
    except Exception as exc:
        return {"applied": [], "skipped": [f"queue unavailable: {exc}"]}
    protected = frozenset(getattr(settings, "protected", ()) or ())
    for d in directives:
        if _label(d) != "Approved":
            continue
        repo = getattr(d, "repo", None)
        path = getattr(d, "path", None)
        if not repo or path is None or repo in protected:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        marker = decomp.parse_marker(text)
        if marker is None:
            continue                    # unmarked is untouched, always
        qname = qscanner.queue_name(path)
        try:
            qstate = deps.read_state(repo, qname)
        except Exception:
            qstate = None
        depth = getattr(qstate, "depth", 0) if qstate is not None else 0
        files = loop_decomp.list_files(Path(settings.workspace) / repo)
        if files is None:
            out["skipped"].append(f"{repo}/{qname}: could not enumerate "
                                  "the repo (git ls-files) — no safe split")
            continue
        part = decomp.partition(text, files, marker,
                                max_children=queue_config.queue_max_children(),
                                max_depth=queue_config.queue_max_depth(),
                                parent_depth=depth)
        digest = decomp.partition_hash(part)
        if part.ambiguous:
            need = len(part.items) if part.items else len(part.ambiguous)
            note = f"decompose: ambiguous — {need} lines need a human"
        else:
            note = f"decompose: {part.rule} {digest}"
        if qstate is not None and subtasks_mod.log_has(qstate, note):
            continue                    # same doc, same verdict — idempotent
        if decomp.has_spawned(text):
            out["skipped"].append(f"{repo}/{qname}: ## Sub-tasks has "
                                  "checked/spawned lines — a human merges")
            continue
        new_text = decomp.splice(text, decomp.emit_lines(part),
                                 ambiguous=part.ambiguous or None,
                                 rule=part.rule)
        try:
            path.write_text(new_text, encoding="utf-8")
        except OSError as exc:
            out["skipped"].append(f"{repo}/{qname}: write failed: {exc}")
            continue
        result = deps.append_log(repo, qname, note)
        if "error" in result:
            out["skipped"].append(f"{repo}/{qname}: {result['error']}")
        loop_decomp.record(settings, {
            "at": now.isoformat(timespec="seconds"), "repo": repo,
            "parent": qname, "rule": part.rule, "partition_hash": digest,
            "children": [item.title for item in part.items],
            "ambiguous": list(part.ambiguous),
            "trigger": "tick", "actor": "agentflow-tick"})
        out["applied"].append(f"{repo}/{qname}")
    return out


def _resolve(directives, repo: str, name: str):
    """service._find's matching rules over the pass's already-scanned list:
    a bare basename matches path.name, a path form matches the repo-relative
    path with docs/directives/ optional; ambiguous or absent reads None, the
    same miss _find returns. Keeps fan-in off the per-row workspace rescan."""
    from directive_queue_mcp import config as queue_config

    wanted = str(name).replace("\\", "/").removeprefix("./").lower()
    matches = []
    for info in directives:
        if str(getattr(info, "repo", "")).lower() != str(repo).lower():
            continue
        if "/" in wanted:
            try:
                rel = info.path.relative_to(
                    queue_config.WORKSPACE_ROOT / info.repo).as_posix().lower()
            except (AttributeError, ValueError):
                continue
            if rel == wanted or rel == f"docs/directives/{wanted}":
                matches.append(info)
        elif info.path.name.lower() == wanted:
            matches.append(info)
    return matches[0] if len(matches) == 1 else None


def _fanin(deps) -> dict:
    """Fold every parent's children's status back onto the parent's row.

    For each directive some child's `Parent` row names (in the same repo):

      parent Review, a child Blocked      ->  Blocked, a `fan-in:` note naming
                                              the child and its own reason
      parent Blocked, a child Blocked     ->  the reason joins the parent's log
                                              once (never silently, never twice)
      parent Blocked by fan-in, all settled -> Review - the reassembler's unblock
      parent Review, all settled          ->  the settle joins the parent's log once
      parent In progress / anything else  ->  untouched - the live run or the
                                              dead-run path owns that row, and a
                                              human's Blocked always stands

    A `Parent` value that names no sibling directive (an order slug, a typo)
    reads no state and is skipped. A settled parent stays Review - Done is
    Robert's, and mark_done's open-children gate already holds it until every
    child is terminal.
    """
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import scanner as qscanner
    from directive_queue_mcp import subtasks as subtasks_mod

    out = {"forwarded": [], "surfaced": [], "errors": []}
    try:
        directives = deps.directives()
    except Exception as exc:
        out["errors"].append(f"queue unavailable: {exc}")
        return out
    read_of = getattr(deps, "read_state_of", None)
    children: dict[tuple[str, str], list] = {}
    for d in directives:
        repo = getattr(d, "repo", None)
        parent = getattr(d, "parent", None)
        path = getattr(d, "path", None)
        if repo and parent and path is not None:
            children.setdefault((repo, str(parent)), []).append(d)
    for (repo, parent_name), child_infos in children.items():
        if repo in getattr(queue_config, "PROTECTED_REPOS", frozenset()):
            continue                # a protected repo's rows are read-only here
        pinfo = _resolve(directives, repo, parent_name)
        try:
            parent_state = (read_of(pinfo) if read_of is not None and pinfo is not None
                            else deps.read_state(repo, parent_name))
        except Exception:
            continue
        pstatus = getattr(parent_state, "status", None)
        if pstatus not in ("In progress", "Review", "Blocked"):
            continue
        kids = []
        for child in child_infos:
            name = qscanner.queue_name(child.path)
            try:
                cstate = (read_of(child) if read_of is not None
                          else deps.read_state(repo, name))
            except Exception:
                cstate = None
            kids.append((name, getattr(cstate, "status", None),
                         subtasks_mod.blocked_note(getattr(cstate, "log", ()) or ())))
        verdict = subtasks_mod.fanin(kids)
        if verdict["state"] == "blocked":
            name, reason = verdict["blocked"][0]
            detail = f"child {name} blocked: {reason or 'no reason recorded'}"
            if len(verdict["blocked"]) > 1:
                detail += f" (+{len(verdict['blocked']) - 1} more blocked)"
            note = f"{subtasks_mod.FANIN} {detail}"
            if pstatus == "Review":
                res = deps.set_status(repo, parent_name, "Blocked", "Review", note=note)
                if "error" in res:
                    out["errors"].append(f"{repo}/{parent_name}: {res['error']}")
                else:
                    out["surfaced"].append(f"{repo}/{parent_name}: {detail}")
            elif pstatus == "Blocked" and not subtasks_mod.log_has(parent_state, note):
                res = deps.append_log(repo, parent_name, note)
                if "error" in res:
                    out["errors"].append(f"{repo}/{parent_name}: {res['error']}")
                else:
                    out["surfaced"].append(f"{repo}/{parent_name}: {detail}")
        elif verdict["state"] == "settled":
            names = ", ".join(sorted(k[0] for k in kids))
            note = f"{subtasks_mod.FANIN} all children settled ({names})"
            if pstatus == "Blocked" and subtasks_mod.fanin_blocked(parent_state):
                res = deps.set_status(repo, parent_name, "Review", "Blocked", note=note)
                if "error" in res:
                    out["errors"].append(f"{repo}/{parent_name}: {res['error']}")
                else:
                    out["forwarded"].append(f"{repo}/{parent_name}")
            elif pstatus == "Review" and not subtasks_mod.log_has(parent_state, note):
                res = deps.append_log(repo, parent_name, note)
                if "error" in res:
                    out["errors"].append(f"{repo}/{parent_name}: {res['error']}")
                else:
                    out["forwarded"].append(f"{repo}/{parent_name}")
    return out


# ---- the Monday order supersede (work-prioritization spec §8) -----------------------------

#: The order statuses a Monday sweep may supersede — the "live" set. Human-held
#: (accepted/returned), shipped and already-superseded orders never move.
_LIVE_ORDER_STATUSES = ("open", "planned", "working", "deciding")

#: A stale order is one opened more than this long ago (spec §8: > 7 days).
ORDER_SUPERSEDE_AGE = timedelta(days=7)

#: Queue children in these statuses are closed and stay on the old order; every
#: other child is still open and carries forward to the new Monday order.
_CLOSED_CHILD_STATUSES = ("Done", "Superseded")

#: The weekly-slug convention: <base>-<Monday's date>. The base strips a prior
#: week suffix so <slug>-2026-09-28 rolls to <slug>-2026-10-05, not a stack of
#: dates.
_ORDER_DATE_SUFFIX_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def _order_supersede_due(settings, now: datetime) -> bool:
    """Once per Monday: audit.due's marker shape plus the weekday gate."""
    if now.weekday() != 0:
        return False
    marker = Path(settings.state_dir) / "order-supersede-done"
    try:
        return marker.read_text(encoding="utf-8").strip() != now.strftime("%Y-%m-%d")
    except OSError:
        return True


def _order_supersede_mark_done(settings, now: datetime) -> None:
    marker = Path(settings.state_dir) / "order-supersede-done"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(now.strftime("%Y-%m-%d"), encoding="utf-8")


def order_supersede_pass(settings, deps, now: datetime) -> dict:
    """The Monday order supersede (work-prioritization spec §8).

    The one pass without an existing sibling to reuse wholesale — it needs no
    policy row: it is pure bookkeeping on data Robert already gave by opening
    the original order. Once per Monday (the `order-supersede-done` marker,
    audit.due's shape plus `now.weekday() == 0`), every live order older than
    seven days is superseded by a fresh weekly order and its still-open
    children carried forward. `deps` is the run() signature's seam; the pass
    reads order/child files directly — order_scanner knows where they live.
    """
    out = {"superseded": [], "skipped": [], "errors": []}
    if not _order_supersede_due(settings, now):
        out["skipped"].append("not a Monday or already done today")
        return out
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import order_scanner

    protected = {str(r).lower() for r in getattr(settings, "protected", ()) or ()}
    protected |= {str(r).lower() for r in getattr(queue_config, "PROTECTED_REPOS", ())}
    try:
        infos = order_scanner.scan_orders(Path(settings.workspace))
    except Exception as exc:                                        # noqa: BLE001
        out["errors"].append(f"order scan unavailable: {exc}")
        return out
    for info in infos:
        try:
            _supersede_order(settings, info, now, protected, out)
        except Exception as exc:                                    # noqa: BLE001
            out["errors"].append(f"{info.repo}/{info.slug}: {exc}")
    _order_supersede_mark_done(settings, now)
    return out


def _supersede_order(settings, info, now: datetime, protected: set, out: dict) -> None:
    """One stale live order's supersede (spec §8 steps 2-5): open the fresh
    weekly order, re-point each still-open child's Parent to it and add those
    children to its Children row, then mark the old order `superseded`.

    The Parent re-point is the deliberate, narrow exception to Parent's usual
    immutability — store.set_parent exists for this pass alone."""
    from agentflow_core.domain.order import SUPERSEDED, Order
    from directive_queue_mcp import order_file, store

    if info.repo.lower() in protected:
        return
    if (info.status or "") not in _LIVE_ORDER_STATUSES:
        return
    opened = info.opened_at
    if not isinstance(opened, datetime):
        return                                    # unmeasurable age - not flagged
    measured = now
    if (opened.tzinfo is None) != (now.tzinfo is None):
        opened = opened.replace(tzinfo=None)      # wall-clock vs wall-clock,
        measured = now.replace(tzinfo=None)       # like order.is_unplanned
    if measured - opened <= ORDER_SUPERSEDE_AGE:
        return
    repo_root = Path(settings.workspace) / info.repo
    base = _ORDER_DATE_SUFFIX_RE.sub("", info.slug)
    new_slug = f"{base}-{now:%Y-%m-%d}"
    new_path = repo_root / "docs" / "orders" / f"{new_slug}.md"
    if new_path.exists():
        out["errors"].append(f"{info.repo}/{info.slug}: {new_slug}.md already exists")
        return
    text = info.path.read_text(encoding="utf-8", errors="replace")
    order = order_file.parse_order(text, slug=info.slug)
    if order is None:
        out["errors"].append(f"{info.repo}/{info.slug}: no order block")
        return
    open_children: list[str] = []
    for name in order.children:
        try:
            status = store.read_state(
                repo_root / "docs" / "directives" / name).status
        except (OSError, store.StoreError) as exc:
            out["errors"].append(f"{info.repo}/{name}: unreadable ({exc}); "
                                 f"left on {info.slug}")
            continue
        if status in _CLOSED_CHILD_STATUSES:
            continue
        open_children.append(name)
    # Robert names the new order's real promise by hand; the placeholder only
    # says where it came from (spec §8: same promise text is not implied).
    promise = f"(superseded from {info.slug}; Robert names this week's promise)"
    new_order = Order(slug=new_slug, promise=promise, status="open", opened_at=now)
    try:
        new_path.parent.mkdir(parents=True, exist_ok=True)
        new_path.write_text(order_file.splice_order(f"# {promise}\n", new_order),
                            encoding="utf-8")
    except (OSError, order_file.OrderFileError) as exc:
        out["errors"].append(f"{info.repo}/{info.slug}: could not open {new_slug}: {exc}")
        return
    carried: list[str] = []
    for name in open_children:
        try:
            store.set_parent(repo_root / "docs" / "directives" / name, repo_root,
                             new_slug, "agentflow-tick",
                             note=f"order {info.slug} superseded by {new_slug}")
        except store.StoreError as exc:
            out["errors"].append(f"{info.repo}/{name}: {exc}")
            continue
        carried.append(name)
    if carried:
        try:
            new_path.write_text(order_file.splice_order(
                new_path.read_text(encoding="utf-8"),
                dataclasses.replace(new_order, children=tuple(carried)),
                source=str(new_path)),
                encoding="utf-8")
        except (OSError, order_file.OrderFileError) as exc:
            out["errors"].append(f"{info.repo}/{new_slug}: Children row write failed: {exc}")
    try:
        info.path.write_text(
            order_file.splice_order(text, dataclasses.replace(order, status=SUPERSEDED),
                                    source=str(info.path)),
            encoding="utf-8")
    except (OSError, order_file.OrderFileError) as exc:
        out["errors"].append(f"{info.repo}/{info.slug}: supersede write failed: {exc}")
        return
    out["superseded"].append(f"{info.repo}/{info.slug} -> {new_slug}")


def register_steps(registry) -> None:
    """Register this module's steps under the names run() has always used."""
    registry("subtask_pass", subtask_pass)
    registry("decompose_pass", decompose_pass)
    registry("order_supersede_pass", order_supersede_pass)
