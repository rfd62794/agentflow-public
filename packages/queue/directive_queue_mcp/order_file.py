"""
The machine-managed order block inside a `docs/orders/<slug>.md` file.

Pure text in, text out — the Order twin of queue_block.py, deliberately a
separate format: its own `<!-- order:start -->`/`<!-- order:end -->` markers so
nothing that scans for the queue block ever matches an order file by accident
(and vice versa). The Order itself is agentflow_core.domain.order.Order; the
slug is the filename's stem — the block carries no copy of it, the same way a
queue block never repeats the directive's filename.

Same read/write asymmetry as queue_block: parse_order never fails on read (a
malformed cell is kept verbatim — a bogus Status stays a string, an unparseable
`Opened at` stays raw text in opened_at, a `**Decisions**` line that is not a
decision row becomes {"raw": line}); the write path goes through check_order,
which refuses them, so a malformed file scans fine but cannot be rewritten until
fixed by hand — exactly how a bad `Depth` row behaves on a directive.
"""

from __future__ import annotations

import re
from datetime import datetime

from agentflow_core.domain.order import STATUSES, Order
from directive_queue_mcp import queue_block

START = "<!-- order:start -->"
END = "<!-- order:end -->"

#: The engagement levels a `Level` row may name (spec §3); unset renders `-`.
LEVELS = ("floor", "foreman", "desk")

# Anchored the same way queue_block's own markers are (block_pattern is the one
# shared helper both formats use — see its docstring for the prose-marker bug
# this guards against): a marker only matches alone on its own line, never one
# quoted mid-line in an order's prose.
_BLOCK_RE = queue_block.block_pattern(START, END)
_ROW_RE = re.compile(
    r"^\|\s*(Promise|Acceptance|Delivery|Status|Level|Children|Opened at)\s*\|\s*(.*?)\s*\|\s*$",
    re.MULTILINE,
)
# A decision row: `- <question> · default: <default> · asked <ts>` plus an
# optional ` · answered <ts>: <answer>`. asked/answered take ISO-8601 stamps;
# `answered_at` is lazy so the first ": " after it is the separator (an ISO
# stamp itself contains no ": ").
_DECISION_RE = re.compile(
    r"^(.*?) · default: (.*?) · asked (.*?)(?: · answered (.*?): (.*))?$"
)
#: A `Children` entry names a directive file in the same repo's docs/directives/.
_CHILD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.md$")
#: Nothing inside a block cell or a decision field may close the comment markers
#: or break the row/line it renders on.
_UNSAFE_RE = re.compile(r"\||\n|\r|<!--|-->")


class OrderFileError(ValueError):
    """A block field is malformed; the file needs a hand edit before any write."""


def _parse_decision(line: str) -> dict:
    match = _DECISION_RE.match(line)
    if not match:
        return {"raw": line}
    question, default, asked, answered_at, answer = match.groups()
    out = {"question": question,
           "default": None if default == "-" else default,
           "asked_at": None if asked == "-" else asked}
    if answer is not None:
        out["answer"] = answer
        out["answered_at"] = None if answered_at == "-" else answered_at
    return out


def _render_decision(decision: dict) -> str:
    line = (f"{decision['question']} · default: {decision.get('default') or '-'}"
            f" · asked {decision.get('asked_at') or '-'}")
    if decision.get("answer") is not None:
        line += f" · answered {decision.get('answered_at') or '-'}: {decision['answer']}"
    return line


def parse_order(text: str, slug: str = "") -> Order | None:
    """The Order in `text`'s order block, or None when there is no block.

    `slug` is the filename stem the caller knows the file by; the block does not
    repeat it. Never raises on read — see the module docstring.
    """
    match = _BLOCK_RE.search(text)
    if not match:
        return None
    body = match.group(1)
    rows = {key.lower(): (None if value in ("", "-") else value)
            for key, value in _ROW_RE.findall(body)}
    children = rows.get("children")
    raw_opened = rows.get("opened at")
    try:
        opened = datetime.fromisoformat(raw_opened) if raw_opened is not None else None
    except ValueError:
        opened = raw_opened            # kept verbatim, like queue_block's bad Depth
    return Order(
        slug=slug,
        promise=rows.get("promise") or "",
        acceptance=rows.get("acceptance"),
        delivery=rows.get("delivery"),
        status=rows.get("status") or "open",
        level=rows.get("level"),
        children=tuple(part.strip() for part in children.split(",") if part.strip())
                 if children else (),
        decisions=tuple(_parse_decision(line[2:].strip())
                        for line in body.splitlines() if line.startswith("- ")),
        opened_at=opened,
    )


def check_order(order: Order) -> None:
    """Refuse a write whose fields are malformed.

    The malformed values check_order rejects can only arrive by hand-editing a
    file (parse keeps them verbatim so scanning still works). No write may land
    until the row is fixed — the same contract queue_block.check_fields gives
    directive files.
    """
    if not order.promise or not order.promise.strip():
        raise OrderFileError("an order needs a Promise")
    for name in ("promise", "acceptance", "delivery", "level"):
        value = getattr(order, name)
        if value is not None and _UNSAFE_RE.search(value):
            raise OrderFileError(
                f"malformed {name.title()} {value!r}; want text without |, a newline "
                "or an HTML comment marker")
    if order.status not in STATUSES:
        raise OrderFileError(f"malformed Status {order.status!r}; want one of {STATUSES}")
    if order.level is not None and order.level not in LEVELS:
        raise OrderFileError(f"malformed Level {order.level!r}; want one of {LEVELS} or -")
    if order.opened_at is not None and not isinstance(order.opened_at, datetime):
        raise OrderFileError(f"malformed Opened at {order.opened_at!r}; want ISO-8601")
    for child in order.children:
        if not _CHILD_RE.match(child):
            raise OrderFileError(
                f"malformed Children entry {child!r}; want a docs/directives/*.md filename")
    for decision in order.decisions:
        if "raw" in decision or not isinstance(decision.get("question"), str):
            raise OrderFileError(
                f"malformed decision row {decision!r}; fix the file's **Decisions** "
                "lines by hand")
        for value in decision.values():
            if value is None:
                continue
            if not isinstance(value, str) or _UNSAFE_RE.search(value) or " · " in value:
                raise OrderFileError(
                    f"malformed decision row {decision!r}; a field may not contain "
                    "|, a newline, an HTML comment marker or ' · '")


def render_order(order: Order) -> str:
    """The order block for `order`, markers included — refuses malformed fields."""
    check_order(order)

    def cell(value: str | None) -> str:
        return value or "-"

    lines = [
        START,
        "## Order",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Promise | {order.promise} |",
        f"| Acceptance | {cell(order.acceptance)} |",
        f"| Delivery | {cell(order.delivery)} |",
        f"| Status | {order.status} |",
        f"| Level | {cell(order.level)} |",
        f"| Children | {', '.join(order.children) if order.children else '-'} |",
        f"| Opened at | {cell(order.opened_at.isoformat() if order.opened_at else None)} |",
        "",
        "**Decisions**",
        *(f"- {_render_decision(decision)}" for decision in order.decisions),
        END,
    ]
    return "\n".join(lines)


def splice_order(text: str, order: Order, *, source: str | None = None) -> str:
    """`text` with `order` rendered over its first order block.

    The block-only half of an in-place rewrite: nothing outside the
    <!-- order:start -->...<!-- order:end --> markers is touched, and a text
    with no block gets one appended — same guarantee as queue_block.splice.

    `source` is a label (a path, typically) for the safety-net error message only.
    """
    block = render_order(order)
    match = _BLOCK_RE.search(text)
    if match:
        queue_block.guard_span(match, source=source, error_cls=OrderFileError)
        return text[:match.start()] + block + text[match.end():]
    return text.rstrip("\n") + "\n\n" + block + "\n"
