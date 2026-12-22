"""The Order: a customer-shaped row for one outcome the Overseer wants.

Spec: docs/superpowers/specs/2026-09-24-user-as-overseer-orders.md §2. Pure
domain - no I/O, no imports beyond stdlib. The `docs/orders/<slug>.md` file
format and workspace scanning live in directive_queue_mcp.order_file /
order_scanner; the `agentflow order` verbs in agentflow_loop.orders.

`accept`/`return` are deferred to the delivery loop's phase: `accepted` and
`returned` are statuses a human assigns, never ones derive_status computes.
`reopen` is the pure half of `return` - it produces the reopened Order and
the caller decides what the note becomes (a child directive is the
materializer's job, not this module's).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

# Directive-queue statuses derive_status reads off the children. Spelled out
# rather than imported from queue_block: core is the bottom of the layering
# and imports nothing (docs/architecture/allowed-edges.toml).
DONE = "Done"
BLOCKED = "Blocked"
IN_PROGRESS = "In progress"
REVIEW = "Review"

#: Statuses a human assigns through the (deferred) delivery verbs - derive_status
#: returns them unchanged, never computes them.
HUMAN_STATUSES = ("accepted", "returned")

#: The Monday supersede pass's terminal mark (work-prioritization spec §8):
#: set by tick.order_supersede_pass alone, never derived and never human-set.
#: An Order-domain status only - queue_block's own `Superseded` for directives
#: is a separate vocabulary and unchanged.
SUPERSEDED = "superseded"

#: Statuses derive_status must return unchanged - the human pair plus the
#: supersede pass's terminal mark.
HELD_STATUSES = HUMAN_STATUSES + (SUPERSEDED,)

STATUSES = ("open", "planned", "working", "deciding", "shipped") + HELD_STATUSES


@dataclass(frozen=True)
class Order:
    slug: str
    promise: str                    # the Overseer's own words, never rewritten
    acceptance: str | None = None   # one testable line; None until confirmed
    delivery: str | None = None     # "pr:<url>" | "url:<url>" | "build:<...>" | "doc:<...>" | "report:<...>"
    status: str = "open"            # open | planned | working | deciding | shipped | accepted | returned | superseded
    level: str | None = None        # per-order override; None = use the Overseer's set level
    children: tuple[str, ...] = ()  # directive filenames (docs/directives/<name>.md), Parent-linked
    decisions: tuple[dict, ...] = ()  # log rows: {"question", "default", "asked_at", "answer"?, "answered_at"?}
    # ISO-8601 in the file's `Opened at` row. Order is the single source for it -
    # is_unplanned reads the field rather than a separate parameter.
    opened_at: datetime | None = None


def derive_status(current: str, child_statuses: Sequence[str]) -> str:
    """Spec §2's status rules, from the child directives' queue statuses.

    No children -> open; all Done -> shipped; any Blocked (on a human question)
    -> deciding; else working when any child is In progress/Review, planned
    otherwise. `accepted`/`returned` are a human's decision and `superseded`
    the Monday pass's terminal mark, not derivations: once set they hold
    until a verb moves the order.
    """
    if current in HELD_STATUSES:
        return current
    statuses = list(child_statuses)
    if not statuses:
        return "open"
    if all(s == DONE for s in statuses):
        return "shipped"
    if any(s == BLOCKED for s in statuses):
        return "deciding"
    if any(s in (IN_PROGRESS, REVIEW) for s in statuses):
        return "working"
    return "planned"


def reopen(order: Order, note: str) -> Order:
    """`returned` reopens with a note (spec §2): status back to `open` and the
    note appended to the decisions log as an unanswered row."""
    entry = {"question": note, "default": None, "asked_at": None}
    return replace(order, status="open", decisions=order.decisions + (entry,))


def is_unplanned(order: Order, now: datetime, open_hours: float = 24.0) -> bool:
    """No children and opened more than `open_hours` ago (spec §2: unplanned
    work the Foreman surfaces). An order whose `opened_at` is missing or raw
    text (a hand-edit parse kept verbatim) cannot be measured, so it is not
    flagged. A naive/aware mix between the file's timestamp and `now` compares
    wall-clock to wall-clock."""
    if order.children:
        return False
    opened = order.opened_at
    if not isinstance(opened, datetime):
        return False
    if (opened.tzinfo is None) != (now.tzinfo is None):
        opened = opened.replace(tzinfo=None)
        now = now.replace(tzinfo=None)
    return now - opened > timedelta(hours=open_hours)
