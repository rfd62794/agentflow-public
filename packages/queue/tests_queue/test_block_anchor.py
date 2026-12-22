"""block_anchor.py — the anchored queue/order block matcher.

Split out of queue_block.py (2026-09-27) for the line-count ratchet; queue_block
re-exports these helpers, so until now every test reached them through that seam
(test_queue_block.py's prose-marker and guard_span cases). These tests pin the
module's own contract directly: a marker counts only when it is alone on its own
line, marker text is literal, CRLF marker lines still match, and a located block
whose span looks corrupted is refused rather than written.
"""

import pytest

from directive_queue_mcp import block_anchor

START = "<!-- queue:start -->"
END = "<!-- queue:end -->"


def _locate(text: str, start: str = START, end: str = END):
    return block_anchor.block_pattern(start, end).search(text)


# --- block_pattern ------------------------------------------------------------


def test_matches_a_well_formed_block_and_captures_the_body():
    text = "# Doc\n\n" + START + "\n## Queue\n\nbody line\n\n" + END + "\n"
    m = _locate(text)
    assert m is not None
    assert m.group(1) == "\n## Queue\n\nbody line\n\n"


def test_a_marker_quoted_mid_line_cannot_start_a_match():
    """The 2026-09-27 bug: an unanchored pattern matched a marker mentioned in
    prose (inside backticks) and the rewrite deleted everything to the real end
    marker. Anchored to `^...$`, the match starts at the real marker line."""
    prose = f"The queue block begins with a `{START}` marker.\n\n"
    text = prose + START + "\nbody\n" + END + "\n"
    m = _locate(text)
    assert m is not None
    assert m.group(1) == "\nbody\n"


def test_returns_none_when_only_prose_mentions_exist():
    text = f"mentions `{START}` and `{END}` inline, never alone\n"
    assert _locate(text) is None


def test_returns_none_without_an_end_marker():
    assert _locate("# Doc\n\n" + START + "\nbody\n") is None


def test_markers_may_carry_surrounding_horizontal_whitespace():
    text = "head\n  " + START + "\t \nbody\n\t" + END + "  \ntail\n"
    m = _locate(text)
    assert m is not None
    assert m.group(1) == "\nbody\n"


def test_crlf_marker_lines_match():
    """Path.write_text translates \\n to os.linesep on write, so a directive
    written (or checked out) on Windows carries \\r before each line end; the
    trailing class includes \\r so these marker lines still satisfy `^...$`."""
    text = "head\r\n" + START + "\r\nbody\r\n" + END + "\r\n"
    m = _locate(text)
    assert m is not None
    assert m.group(1) == "\nbody\r\n"


def test_marker_text_is_literal_not_regex():
    """Markers are re.escape'd: a `.` in the marker is a literal dot, not a
    wildcard — a line that is a near-miss of the marker must not match."""
    pat = block_anchor.block_pattern("a.b", "c.d")
    assert pat.search("a.b\nx\nc.d\n") is not None
    assert pat.search("axb\nx\ncxd\n") is None


def test_generic_markers_not_just_queue_ones():
    """order_file.py locates <!-- order:start --> blocks with the same helper;
    the pattern takes the markers as parameters, not constants."""
    pat = block_anchor.block_pattern("<!-- order:start -->", "<!-- order:end -->")
    m = pat.search("<!-- order:start -->\n## Order\n<!-- order:end -->\n")
    assert m is not None
    assert m.group(1) == "\n## Order\n"


# --- is_marker_line -----------------------------------------------------------


def test_is_marker_line_accepts_a_lone_marker_ignoring_whitespace():
    assert block_anchor.is_marker_line(START, START)
    assert block_anchor.is_marker_line("   " + START + "\t ", START)


def test_is_marker_line_rejects_a_marker_mentioned_in_prose():
    """The per-line twin of block_pattern's anchor: a line that merely contains
    the marker text (backticks, prose, trailing words) is not a marker line."""
    assert not block_anchor.is_marker_line(f"a `{START}` mention", START)
    assert not block_anchor.is_marker_line(START + " trailing text", START)
    assert not block_anchor.is_marker_line("unrelated", START)
    assert not block_anchor.is_marker_line("", START)


# --- guard_span ---------------------------------------------------------------


class _Boom(Exception):
    """guard_span raises whatever error_cls the caller passes (each caller has
    its own domain error); a local class proves the raised type is the given one."""


def test_guard_span_accepts_a_well_formed_block():
    m = _locate(START + "\n## Queue\n\n| Status | Queued |\n\n" + END + "\n")
    block_anchor.guard_span(m, error_cls=_Boom)  # one heading, few lines: no raise


def test_guard_span_refuses_a_span_over_the_line_limit():
    """A match spanning an implausible number of lines has swallowed real
    document structure — the prose-marker bug's signature — and is refused."""
    filler = "prose line, not a heading.\n" * (block_anchor.MAX_BLOCK_LINES + 10)
    m = _locate(START + "\n" + filler + END + "\n")
    with pytest.raises(_Boom, match="spans"):
        block_anchor.guard_span(m, error_cls=_Boom)


def test_guard_span_allows_a_span_at_the_line_limit():
    """The check is strict greater-than: a block of exactly MAX_BLOCK_LINES
    lines is still within bounds (filler lines only, so the heading check —
    which runs only when the length check passes — is not in play)."""
    filler = "prose line, not a heading.\n" * (block_anchor.MAX_BLOCK_LINES - 2)
    m = _locate(START + "\n" + filler + END + "\n")
    block_anchor.guard_span(m, error_cls=_Boom)


def test_guard_span_refuses_a_span_with_more_than_one_heading():
    """A well-formed block renders exactly one heading line ("## Queue" /
    "## Order"). A second heading inside the span means the match ran past the
    block into the directive's real sections."""
    text = START + "\n## Queue\n\n" + "## Findings\n\nkept prose\n\n" + END + "\n"
    m = _locate(text)
    with pytest.raises(_Boom, match="heading lines"):
        block_anchor.guard_span(m, error_cls=_Boom)


def test_guard_span_names_the_source_only_when_given():
    text = START + "\n## Queue\n\n" + "## Findings\n\nx\n\n" + END + "\n"
    m = _locate(text)
    with pytest.raises(_Boom, match=r"block in some/Directive\.md contains"):
        block_anchor.guard_span(m, error_cls=_Boom, source="some/Directive.md")
    with pytest.raises(_Boom) as exc:
        block_anchor.guard_span(m, error_cls=_Boom)
    assert " in " not in str(exc.value)
