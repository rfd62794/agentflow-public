"""`agentflow triage`: one-time inventory of parent-less, stale directives.

Spec §9 of docs/superpowers/specs/2026-09-27-work-prioritization.md. A directive
whose `Parent` row does not resolve to a live Order and whose queue log (file
mtime when the log is empty) shows no activity in TRIAGE_AGE_DAYS days is a
triage candidate. `--dry-run` prints the inventory grouped by repo then kind and
writes nothing; `--apply` moves each candidate to Blocked through
service.set_status - the same write path every other status change takes,
stamped with tick.CLI_ACTOR, the human actor `agentflow decide` already uses.

Human-run only: nothing here is wired into the tick's passes, and the 14-day
window is this tool's own - tick.TRIAGE_DAYS (7) answers a different question
(the unhandled-trigger sweep in detect.triage).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from directive_queue_mcp.queue_block import QueueState
    from directive_queue_mcp.scanner import DirectiveInfo

TRIAGE_AGE_DAYS = 14

#: Order statuses that have ended. Anything else - open/planned/working/
#: deciding, or a status the order file could not state - counts as live: a
#: directive whose Parent might name real work is never triage bait.
TERMINAL_ORDER_STATUSES = ("shipped", "accepted", "returned")


@dataclass(frozen=True)
class Row:
    """One scanned directive: its queue state plus what triage computed."""
    info: DirectiveInfo
    state: QueueState | None     # None when the block could not be re-read
    last: datetime               # newest queue-log stamp, else the file's mtime
    days: int                    # whole days since `last`
    order_linked: bool


def _log_stamp(entry) -> datetime | None:
    """The 'YYYY-MM-DD HH:MM' stamp at the front of one queue-log line - the
    same parse tick._auto_retry_cause uses."""
    stamp = str(entry).lstrip("- ").split(" · ", 1)[0].strip()
    try:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def _last_activity(info) -> datetime:
    """The newest queue-log timestamp; the file's mtime when the log is empty
    or none of it parses (the only signal a log-less directive has)."""
    stamps = [s for s in (_log_stamp(e) for e in getattr(info, "queue_log", ()) or ())
              if s is not None]
    if stamps:
        return max(stamps)
    return datetime.fromtimestamp(getattr(info, "last_modified", 0.0))


def _live_orders(workspace_root: Path) -> dict[str, set[str]]:
    """{repo: {slug}} of orders whose status is not terminal.

    Priority_Bands_Core's order-resolution helper was the intended source for
    this check, but priority.py is not merged when triage lands - this is the
    same small check over order_scanner directly, the fallback
    Triage_Tool_Directive §3.1 names for exactly that case.
    """
    from directive_queue_mcp import order_scanner
    live: dict[str, set[str]] = {}
    for order in order_scanner.scan_orders(workspace_root):
        if order.status not in TERMINAL_ORDER_STATUSES:
            live.setdefault(order.repo, set()).add(order.slug.lower())
    return live


def _order_linked(repo: str, parent: str | None, live: dict[str, set[str]]) -> bool:
    """Does `Parent` resolve to a live docs/orders/<slug>.md in this repo?

    The spec §3 overload: Parent names an order slug first and a sibling
    directive only when no such order exists - so a directive-parented
    directive is not order-linked here, and a `.md` suffix on a hand-written
    Parent still resolves.
    """
    if not parent:
        return False
    slug = parent.strip()
    if slug.lower().endswith(".md"):
        slug = slug[:-3]
    return slug.lower() in live.get(repo, set())


def scan(workspace_root: Path, protected, now: datetime) -> tuple[list[Row], list[Row]]:
    """(candidates, rest). A candidate is not order-linked AND has had no
    activity in TRIAGE_AGE_DAYS days. Protected repos reach neither list, and
    a directive whose queue block cannot be re-read (cannot prove itself
    parent-less) is never flagged."""
    from directive_queue_mcp import scanner, store
    live = _live_orders(workspace_root)
    protected = set(protected)
    candidates, rest = [], []
    cutoff = timedelta(days=TRIAGE_AGE_DAYS)
    for info in scanner.scan_workspace(workspace_root):
        if getattr(info, "repo", None) in protected:
            continue
        try:
            state = store.read_state(info.path)
        except Exception:                                   # noqa: BLE001
            state = None
        last = _last_activity(info)
        days = (now - last).days
        linked = state is not None and _order_linked(info.repo, state.parent, live)
        row = Row(info, state, last, days, linked)
        if state is not None and not linked and now - last >= cutoff:
            candidates.append(row)
        else:
            rest.append(row)
    return candidates, rest


def _name(row: Row) -> str:
    """The row's queue name - 'rebuild/Foo.md' for a subdirectory directive."""
    return getattr(row.info, "queue_name", "") or row.info.path.name


def _key(row: Row):
    kind = row.state.kind if row.state is not None else None
    return (row.info.repo, kind or "", _name(row))


def _line(row: Row, *, aged: bool) -> str:
    kind = row.state.kind if row.state is not None else None
    base = f"{row.info.repo}/{_name(row)}"
    if aged:
        return (f"{base}  last activity {row.last:%Y-%m-%d} ({row.days} days)  "
                f"kind={kind or '-'}")
    return f"{base}  kind={kind or '-'}"


def _dry_run(candidates: list[Row], rest: list[Row]) -> int:
    print("Candidates (would move to Blocked):")
    for row in sorted(candidates, key=_key):
        print(_line(row, aged=True))
    if not candidates:
        print("(none)")
    print("Everything else:")
    for row in sorted(rest, key=_key):
        print(_line(row, aged=False))
    if not rest:
        print("(none)")
    return 0


def _blocked_edge(status: str | None) -> bool:
    """Does check_transition allow <status> -> Blocked for the CLI's human actor?
    The same legality service.set_status enforces - Draft/Queued/Done/already-
    Blocked and a queue-block-less None all have no such edge."""
    from agentflow_loop import tick
    from directive_queue_mcp import queue_block as qb
    try:
        qb.check_transition(status, "Blocked", tick.CLI_ACTOR, note="triage")
    except qb.TransitionError:
        return False
    return True


def _apply(candidates: list[Row]) -> int:
    from agentflow_loop import tick
    from directive_queue_mcp import service
    for row in sorted(candidates, key=_key):
        name = f"{row.info.repo}/{_name(row)}"
        status = row.state.status if row.state is not None else None
        if not _blocked_edge(status):
            print(f"{name}: cannot triage - {status or 'none'} has no Blocked edge")
            continue
        result = service.set_status(
            row.info.repo, _name(row), "Blocked", status,
            actor=tick.CLI_ACTOR,
            note=f"triage: no Order parent, no activity in {row.days} days")
        # The write's own result, passed straight through - a refusal keeps
        # set_status's own error text rather than a triage-invented wording.
        print(f"{name}: {result.get('error', result)}")
    return 0


def main(settings, args, *, now: datetime | None = None) -> int:
    if bool(args.apply) == bool(args.dry_run):
        # argparse's required mutually-exclusive group refuses both/neither
        # first; this is the same refusal for a caller that bypassed it.
        print("usage: agentflow triage --dry-run | --apply", file=sys.stderr)
        return 2
    now = now or datetime.now()
    candidates, rest = scan(Path(settings.workspace), settings.protected, now)
    if args.apply:
        return _apply(candidates)
    return _dry_run(candidates, rest)
