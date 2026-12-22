from devin_cli_mcp import directive_status


def test_reads_the_status_row(tmp_path):
    d = tmp_path / "d.md"
    d.write_text(
        "# D\n\n<!-- queue:start -->\n| Field | Value |\n|---|---|\n"
        "| Status | In progress |\n| Assigned to | devin |\n<!-- queue:end -->\n",
        encoding="utf-8",
    )
    assert directive_status.read(d) == "In progress"


def test_a_directive_with_no_queue_block_is_unknown(tmp_path):
    d = tmp_path / "d.md"
    d.write_text("# D\n\nnothing here\n", encoding="utf-8")
    assert directive_status.read(d) == "unknown"


def test_a_missing_file_is_unknown(tmp_path):
    assert directive_status.read(tmp_path / "gone.md") == "unknown"
