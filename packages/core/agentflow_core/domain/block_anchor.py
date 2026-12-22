"""Anchored queue/order block matching, shared by every caller that locates one.

Split out of queue_block.py (2026-09-27) purely to keep queue_block.py under the
600-line architecture ratchet (docs/architecture/violations-baseline.txt) — the
anchoring fix that motivated this module added enough docstring and safety-net
code to push queue_block.py over the limit on its own. Nothing here is
queue-block-specific: order_file.py, sandbox.py and eval_tasks.py all use these
helpers directly, and queue_block.py re-exports them so `queue_block.block_pattern`
etc. keep working for every existing caller.
"""

from __future__ import annotations

import re


def block_pattern(start: str, end: str) -> re.Pattern[str]:
    """A `start`...`end` block regex, anchored so each marker only matches
    alone on its own line (optional leading/trailing horizontal whitespace).

    2026-09-27 (docs/directives/Stale_Directive_Audit_Directive.md): the old
    unanchored `re.escape(start) + r"(.*?)" + re.escape(end)` matched the FIRST
    occurrence of `start`'s text anywhere in the file, including one quoted in
    the directive's own prose (inside backticks, describing the marker rather
    than being it). When that happened, the match ran from the prose mention to
    the real end marker, and every rewrite replaced everything in between —
    silently deleting the directive body. Anchoring each marker to `^...$` in
    MULTILINE mode means text like `` `<!-- queue:start -->` `` sitting mid-line
    can never satisfy it — only a line that IS the marker (give or take
    surrounding spaces/tabs) does. The captured span (group 1, the body between
    the markers) is byte-identical to what the old pattern captured for any
    well-formed file, where the markers already sit alone on their own line.

    One function so every caller that locates a queue or order block — queue_block
    itself, order_file.py, and anything else that greps for the markers — shares
    the exact same anchoring instead of a second hand-rolled regex.

    The trailing class includes `\r`, not just space/tab: `Path.write_text` (no
    explicit `newline=`) translates every `\n` to `os.linesep` on write, which is
    `\r\n` on Windows, and MULTILINE's `$` only special-cases `\n` — it does not
    consume a `\r` sitting right before it. Without `\r` in the class, every
    marker line written this way (a directive fixture, a real CRLF checkout) has
    a `\r` between the marker text and `$`, so `[ \t]*$` never matches and `parse`
    silently returns None on an otherwise well-formed file (found 2026-09-27
    fixing the anchor itself: `test_create_over_cap_writes_the_child_and_holds_it`
    started failing on Windows the moment the pattern got anchored).
    """
    return re.compile(
        r"^[ \t]*" + re.escape(start) + r"[ \t\r]*$" + r"(.*?)" + r"^[ \t]*" + re.escape(end) + r"[ \t\r]*$",
        re.DOTALL | re.MULTILINE,
    )


def is_marker_line(line: str, marker: str) -> bool:
    """Is `line` the marker and nothing else, ignoring surrounding horizontal whitespace?

    The per-line twin of `block_pattern`'s anchoring, for callers that track marker
    lines one line at a time (directive_lint_checks._content_lines) instead of matching
    the whole block in one regex — marker text quoted mid-line (inside backticks, in
    prose) must fail this exactly as it fails `block_pattern`.
    """
    return line.strip() == marker


#: A well-formed block never gets close to this. The field-row table tops out
#: around 15 rows and the status log grows one line per transition; the busiest
#: real directive on record (a re-dispatched, re-blocked, requeued one) still
#: sits under 60 total lines. 200 leaves a generous multiple of headroom for
#: that to keep growing while still catching the failure mode this guards
#: against: the prose-marker bug pulls in an entire directive body between the
#: false start and the real end, which runs to several hundred lines on any
#: directive with real content (the §1-§3 sections the 2026-09-27 bug report
#: lost were part of exactly that span).
MAX_BLOCK_LINES = 200


def guard_span(match: re.Match[str], *, error_cls: type[Exception], source: str | None = None) -> None:
    """Refuse a located block whose span looks corrupted, instead of writing it back.

    Anchoring (`block_pattern`) is the primary fix — it stops a prose mention of the
    marker from ever starting the match. This is the belt-and-suspenders check for
    a rewrite: a well-formed queue or order block renders exactly one heading line
    ("## Queue" / "## Order") between its markers, and never approaches
    `MAX_BLOCK_LINES`. A match that spans more than one heading line, or more than
    `MAX_BLOCK_LINES` lines, has swallowed real document structure — the signature
    of the prose-marker bug even in a case anchoring alone didn't rule out (a
    directive that happens to carry the marker text truly alone on its own line,
    outside any code fence). Either signal is reason enough to refuse rather than
    silently delete whatever the corrupt match spans.

    `error_cls` is required (no default): callers each raise their own domain error
    (queue_block.TransitionError, order_file.OrderFileError, ...) and importing any
    one of those here to default to would recreate the circular import this module
    exists to avoid.
    """
    where = f" in {source}" if source else ""
    lines = match.group(0).splitlines()
    if len(lines) > MAX_BLOCK_LINES:
        raise error_cls(
            f"located block{where} spans {len(lines)} lines (> {MAX_BLOCK_LINES}); refusing "
            "to write — this usually means the marker text also appears in prose above "
            "the real block"
        )
    headings = [ln for ln in lines if ln.lstrip().startswith("#")]
    if len(headings) > 1:
        raise error_cls(
            f"located block{where} contains {len(headings)} heading lines; refusing to "
            "write — a well-formed block has exactly one"
        )
