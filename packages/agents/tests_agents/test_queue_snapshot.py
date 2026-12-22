"""Unit tests for queue_snapshot module.

Tests the counts() function with various directive formats, particularly
the CRLF handling that was fixed 2026-09-27.
"""

from pathlib import Path

import pytest

from agentflow_agents import queue_snapshot


def test_counts_reads_crlf_directive_with_queue_block(tmp_path):
    """Verify counts() correctly parses CRLF directives containing queue blocks.

    On Windows, Path.write_text() uses CRLF line endings by default.
    The regex pattern must include \r in the trailing character class
    to match markers on lines that end with \r\n, not just \n.
    This test writes a fixture with explicit CRLF to verify the pattern handles it.
    """
    directives_dir = tmp_path / "directives"
    directives_dir.mkdir()

    # Create a CRLF directive with a queue block containing a Review status.
    # Explicitly use \r\n line endings.
    directive_content = (
        "# Test Directive\r\n"
        "\r\n"
        "## Queue\r\n"
        "\r\n"
        "<!-- queue:start -->\r\n"
        "| Status | Review |\r\n"
        "| --- | --- |\r\n"
        "| Review | pending |\r\n"
        "<!-- queue:end -->\r\n"
        "\r\n"
        "Some body content here.\r\n"
    )

    directive_file = directives_dir / "test.md"
    # Write as bytes to preserve the \r\n exactly
    directive_file.write_bytes(directive_content.encode("utf-8"))

    # counts() should find the Review status in the queue block
    result = queue_snapshot.counts(directives_dir)
    assert result == {"Review": 1}, (
        f"Expected {{'Review': 1}}, got {result}. "
        "Pattern may not be handling CRLF line endings correctly."
    )


def test_counts_ignores_directives_without_queue_block(tmp_path):
    """Verify counts() skips directives that don't contain a queue block."""
    directives_dir = tmp_path / "directives"
    directives_dir.mkdir()

    # Create a directive without a queue block
    directive_file = directives_dir / "no_block.md"
    directive_file.write_text("# Test Directive\n\nNo queue block here.\n")

    result = queue_snapshot.counts(directives_dir)
    assert result == {}, "Directives without queue blocks should not be counted"


def test_counts_aggregates_multiple_directives(tmp_path):
    """Verify counts() aggregates status counts across multiple directives."""
    directives_dir = tmp_path / "directives"
    directives_dir.mkdir()

    # Create first directive with Review status
    d1_content = (
        "# Directive 1\r\n"
        "## Queue\r\n"
        "<!-- queue:start -->\r\n"
        "| Status | Review |\r\n"
        "| --- | --- |\r\n"
        "| Review | yes |\r\n"
        "<!-- queue:end -->\r\n"
    )
    (directives_dir / "d1.md").write_bytes(d1_content.encode("utf-8"))

    # Create second directive with different status
    d2_content = (
        "# Directive 2\r\n"
        "## Queue\r\n"
        "<!-- queue:start -->\r\n"
        "| Status | Merged |\r\n"
        "| --- | --- |\r\n"
        "| Merged | yes |\r\n"
        "<!-- queue:end -->\r\n"
    )
    (directives_dir / "d2.md").write_bytes(d2_content.encode("utf-8"))

    # Create third directive also with Review status
    d3_content = (
        "# Directive 3\r\n"
        "## Queue\r\n"
        "<!-- queue:start -->\r\n"
        "| Status | Review |\r\n"
        "| --- | --- |\r\n"
        "| Review | pending |\r\n"
        "<!-- queue:end -->\r\n"
    )
    (directives_dir / "d3.md").write_bytes(d3_content.encode("utf-8"))

    result = queue_snapshot.counts(directives_dir)
    assert result == {"Review": 2, "Merged": 1}, (
        f"Expected {{'Review': 2, 'Merged': 1}}, got {result}"
    )


def test_counts_returns_empty_dict_when_directives_dir_missing(tmp_path):
    """Verify counts() returns empty dict when the directives directory doesn't exist."""
    missing_dir = tmp_path / "does_not_exist"
    result = queue_snapshot.counts(missing_dir)
    assert result == {}, "Missing directives directory should return empty dict"


def test_counts_handles_missing_status_line(tmp_path):
    """Verify counts() assigns '?' when a block has no Status line."""
    directives_dir = tmp_path / "directives"
    directives_dir.mkdir()

    # Create a queue block without a Status line
    directive_content = (
        "# Test Directive\r\n"
        "## Queue\r\n"
        "<!-- queue:start -->\r\n"
        "| Some | Headers |\r\n"
        "| --- | --- |\r\n"
        "| no | status |\r\n"
        "<!-- queue:end -->\r\n"
    )
    (directives_dir / "test.md").write_bytes(directive_content.encode("utf-8"))

    result = queue_snapshot.counts(directives_dir)
    assert result == {"?": 1}, "Missing Status line should result in '?' status"
