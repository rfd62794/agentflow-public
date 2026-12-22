"""The docs/orders/<slug>.md block: parse/render/splice.

Mirrors test_queue_block.py's contract — parse never fails on read (malformed
rows are kept verbatim) while the write path (render_order/splice_order through
check_order) refuses them.
"""

from dataclasses import replace
from datetime import datetime

import pytest

from agentflow_core.domain.order import Order
from directive_queue_mcp import order_file

SAMPLE = Order(
    slug="bigger-fans",
    promise="make the fans bigger",
    acceptance="fan diameter >= 20cm in the render",
    delivery="pr:https://example.test/pr/1",
    status="working",
    level="foreman",
    children=("Fans_A_Directive.md", "Fans_B_Directive.md"),
    decisions=(
        {"question": "which colour?", "default": "black",
         "asked_at": "2026-09-25T10:00:00-04:00",
         "answer": "black", "answered_at": "2026-09-25T11:00:00-04:00"},
        {"question": "ceiling or desk?", "default": "desk",
         "asked_at": "2026-09-25T10:00:00-04:00"},
    ),
    opened_at=datetime(2026, 9, 25, 9, 0, 0),
)


def test_render_parse_round_trip():
    text = "# make the fans bigger\n\n" + order_file.render_order(SAMPLE) + "\n"
    # the slug lives in the filename, not the block - the caller hands it back
    assert order_file.parse_order(text, slug=SAMPLE.slug) == SAMPLE


def test_a_prose_mention_of_the_order_marker_does_not_corrupt_parse_or_splice():
    """Same bug class as queue_block's (2026-09-27): an unanchored regex would start
    matching at a prose mention of the marker (e.g. quoted in backticks) instead of the
    real one, and a splice would delete everything in between. order_file shares
    queue_block's anchored block_pattern, so this must never happen here either."""
    prose = (
        "# Bigger fans\n\n"
        "## Notes\n\n"
        "The order block starts with a `<!-- order:start -->` marker.\n\n"
        "## Keep\n\nThis paragraph must survive a splice untouched.\n\n"
    )
    text = prose + order_file.render_order(SAMPLE) + "\n"

    assert order_file.parse_order(text, slug=SAMPLE.slug) == SAMPLE

    updated = replace(SAMPLE, status="shipped")
    out = order_file.splice_order(text, updated)
    assert out.startswith(prose)                      # every prose line survives
    assert order_file.parse_order(out, slug=SAMPLE.slug) == updated
    # `prose` itself quotes the start marker once (that's the bug being tested); the
    # real block is still exactly one block, i.e. exactly one END marker.
    assert out.count(order_file.END) == 1


def test_render_matches_the_spec_layout():
    text = order_file.render_order(Order(slug="x", promise="p"))
    assert text.startswith(order_file.START + "\n## Order\n")
    assert text.endswith(order_file.END)
    assert "| Status | open |" in text and "| Opened at | - |" in text
    assert "**Decisions**" in text


def test_parse_returns_none_without_a_block():
    assert order_file.parse_order("# just prose\n") is None


def test_splice_rewrites_only_the_block():
    text = "# head\n\n" + order_file.render_order(SAMPLE) + "\n\ntail prose\n"
    out = order_file.splice_order(text, replace(SAMPLE, status="shipped"))
    assert out.startswith("# head\n") and out.endswith("tail prose\n")
    assert order_file.parse_order(out, slug="x").status == "shipped"
    assert out.count(order_file.START) == 1


def test_splice_appends_a_block_to_blockless_text():
    out = order_file.splice_order("# promise prose\n",
                                  Order(slug="x", promise="p",
                                        opened_at=datetime(2026, 9, 26)))
    assert out.startswith("# promise prose\n")
    parsed = order_file.parse_order(out, slug="x")
    assert parsed.promise == "p" and parsed.opened_at == datetime(2026, 9, 26)


def test_a_decision_row_renders_and_parses():
    order = Order(slug="x", promise="p", decisions=(
        {"question": "ship to staging?", "default": "yes",
         "asked_at": "2026-09-26T09:00:00"},))
    line = order_file.render_order(order).splitlines()[-2]
    assert line == "- ship to staging? · default: yes · asked 2026-09-26T09:00:00"


MALFORMED = """\
<!-- order:start -->
## Order

| Field | Value |
|---|---|
| Promise | p |
| Acceptance | - |
| Delivery | - |
| Status | sideways |
| Level | penthouse |
| Children | not a filename |
| Opened at | last tuesday |

**Decisions**
- this line is not a decision row
<!-- order:end -->
"""


def test_malformed_rows_parse_verbatim():
    order = order_file.parse_order(MALFORMED, slug="odd")
    assert order.status == "sideways"                 # kept verbatim; scanning survives
    assert order.level == "penthouse"
    assert order.children == ("not a filename",)
    assert order.opened_at == "last tuesday"
    assert order.decisions == ({"raw": "this line is not a decision row"},)


@pytest.mark.parametrize("bad", [
    replace(SAMPLE, status="sideways"),
    replace(SAMPLE, level="penthouse"),
    replace(SAMPLE, opened_at="last tuesday"),
    replace(SAMPLE, children=("not a filename",)),
    replace(SAMPLE, decisions=({"raw": "not a row"},)),
    replace(SAMPLE, promise="has | a pipe"),
    replace(SAMPLE, promise=""),
])
def test_malformed_fields_are_rejected_on_write(bad):
    with pytest.raises(order_file.OrderFileError):
        order_file.render_order(bad)


def test_the_markers_never_match_a_queue_block():
    """Distinct markers are the whole point: a directive file must not parse as
    an order, and an order file must not parse as a directive."""
    from directive_queue_mcp import queue_block as qb
    directive_text = "# d\n\n" + qb.render(qb.QueueState("Queued")) + "\n"
    order_text = "# o\n\n" + order_file.render_order(SAMPLE) + "\n"
    assert order_file.parse_order(directive_text) is None
    assert qb.parse(order_text) is None
