import sys
from pathlib import Path

from devin_cli_mcp import verify


def test_finds_the_check_marker():
    text = "# D\n\nstuff\n\n<!-- check: python -m pytest -q -->\n"
    assert verify.check_command(text) == "python -m pytest -q"


def test_no_marker_returns_none():
    assert verify.check_command("# D\n\nno marker here\n") is None


def test_the_first_marker_wins_and_is_stripped():
    text = "<!-- check:   python -m pytest -q   -->\n<!-- check: echo second -->"
    assert verify.check_command(text) == "python -m pytest -q"


def test_finds_the_outputs_marker():
    text = "# D\n\n<!-- outputs: docs/report.md; scripts/out.txt -->\n"
    assert verify.output_paths(text) == ["docs/report.md", "scripts/out.txt"]


def test_no_outputs_marker_returns_empty():
    assert verify.output_paths("# D\n\nno marker here\n") == []


def test_run_check_records_a_pass(tmp_path):
    result = verify.run_check(f'"{sys.executable}" -c "print(42)"', tmp_path)
    assert result.exit_code == 0
    assert "42" in result.output_tail
    assert result.timed_out is False


def test_run_check_records_a_failure(tmp_path):
    result = verify.run_check(f'"{sys.executable}" -c "raise SystemExit(5)"', tmp_path)
    assert result.exit_code == 5


def test_verify_directive_without_a_marker_returns_none_rather_than_guessing(tmp_path):
    directive = tmp_path / "d.md"
    directive.write_text("# D\n\nno marker\n", encoding="utf-8")
    assert verify.verify_directive(directive, tmp_path) is None


def test_verify_directive_runs_the_marker_command(tmp_path):
    directive = tmp_path / "d.md"
    directive.write_text(
        f'# D\n\n<!-- check: "{sys.executable}" -c "print(99)" -->\n', encoding="utf-8"
    )
    result = verify.verify_directive(directive, tmp_path)
    assert result.exit_code == 0
    assert "99" in result.output_tail


def test_output_tail_is_bounded(tmp_path):
    result = verify.run_check(
        f'"{sys.executable}" -c "print(\'x\' * 50000)"', tmp_path
    )
    assert len(result.output_tail) <= verify.TAIL_CHARS
