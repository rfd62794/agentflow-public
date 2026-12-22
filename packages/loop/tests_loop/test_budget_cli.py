"""`agentflow budget --help` prints help and exits 0 (a literal `%` in the
words help string made argparse's % interpolation raise
`ValueError: unsupported format character ','` before it could print;
Beat_Executes_Known_Decisions_Directive item 3.4)."""

import pytest

from agentflow_loop import cli


def test_budget_help_prints_and_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["budget", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "usage: agentflow budget" in out
    assert "live quota %" in out           # the literal percent survives
