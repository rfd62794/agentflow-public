"""`agentflow queue waves`: the wave planner and its read-only CLI. Fixture
texts and rows are built inline in the same seams-injection style as
test_overlap_hold - no real queue, git or filesystem.
"""

from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import queue_waves
from agentflow_loop.cli_commands import queue as queue_cli

TICK = "packages/loop/agentflow_loop/tick.py"
SVC = "packages/queue/directive_queue_mcp/service.py"
JAN = "packages/loop/agentflow_loop/janitor.py"
FOO = "packages/loop/agentflow_loop/foo.py"
BAR = "packages/loop/agentflow_loop/bar.py"


def _row(name, status, *cited):
    """A plan() row: (name, status, cited_files)."""
    return (name, status, frozenset(cited))


def _names(waves):
    return [[r[0] for r in wave] for wave in waves]


def test_two_rows_sharing_a_hot_file_land_in_different_waves():
    rows = [_row("A_Directive.md", "Queued", TICK, FOO),
            _row("B_Directive.md", "Queued", TICK, BAR)]
    waves, conflicts = queue_waves.plan(rows)
    assert _names(waves) == [["A_Directive.md"], ["B_Directive.md"]]
    assert conflicts["B_Directive.md"] == (TICK, "A_Directive.md")


def test_disjoint_rows_share_wave_one():
    rows = [_row("A_Directive.md", "Queued", TICK),
            _row("B_Directive.md", "Approved", FOO),
            _row("C_Directive.md", "Queued", BAR)]
    waves, conflicts = queue_waves.plan(rows)
    # queue order: Approved first, then Queued by name
    assert _names(waves) == [["B_Directive.md", "A_Directive.md",
                            "C_Directive.md"]]
    assert conflicts == {}


def test_overlap_chain_gives_three_waves_in_a_stable_order():
    # A-B share TICK, B-C share SVC, C-A share JAN - a chain that forces each
    # row into its own wave.
    rows = [_row("A_Directive.md", "Queued", TICK, JAN),
            _row("B_Directive.md", "Queued", TICK, SVC),
            _row("C_Directive.md", "Queued", SVC, JAN)]
    waves, conflicts = queue_waves.plan(rows)
    assert _names(waves) == [["A_Directive.md"], ["B_Directive.md"],
                           ["C_Directive.md"]]
    assert conflicts == {"B_Directive.md": (TICK, "A_Directive.md"),
                         "C_Directive.md": (JAN, "A_Directive.md")}


def test_any_mode_splits_rows_hot_mode_keeps_together():
    rows = [_row("A_Directive.md", "Queued", FOO),
            _row("B_Directive.md", "Queued", FOO)]
    waves, _ = queue_waves.plan(rows)                    # FOO is not hot
    assert _names(waves) == [["A_Directive.md", "B_Directive.md"]]
    waves, conflicts = queue_waves.plan(rows, mode="any")
    assert _names(waves) == [["A_Directive.md"], ["B_Directive.md"]]
    assert conflicts["B_Directive.md"] == (FOO, "A_Directive.md")


def test_review_and_done_rows_are_not_planned():
    rows = [_row("A_Directive.md", "Review", TICK),
            _row("B_Directive.md", "Done", TICK),
            _row("C_Directive.md", "In progress", TICK),
            _row("D_Directive.md", "Queued", TICK)]
    waves, _ = queue_waves.plan(rows)
    assert _names(waves) == [["D_Directive.md"]]


def test_cli_output_lines_match_the_stated_format(monkeypatch, capsys):
    settings = SimpleNamespace(
        workspace=Path("C:/ws"),
        dispatch={"overlap": {"mode": "hot", "hot_files": [TICK, SVC, JAN]}})
    monkeypatch.setattr(queue_cli, "load_settings", lambda: settings)
    rows = [_row("A_Directive.md", "Queued", TICK, JAN),
            _row("B_Directive.md", "Queued", TICK, SVC),
            _row("C_Directive.md", "Queued", SVC, JAN)]
    monkeypatch.setattr(queue_waves, "collect_rows", lambda repo, root: rows)
    args = SimpleNamespace(queue_cmd="waves", repo="AgentFlow",
                           any_mode=False, json=False)
    assert queue_cli.dispatch(args) == 0
    assert capsys.readouterr().out.splitlines() == [
        "wave 1: A_Directive.md",
        "wave 2: B_Directive.md",
        f"  B_Directive.md shares {TICK} with A_Directive.md",
        "wave 3: C_Directive.md",
        f"  C_Directive.md shares {JAN} with A_Directive.md"]


def test_cli_protected_repo_prints_nothing(monkeypatch, capsys):
    def boom(repo, root):
        raise AssertionError("protected rows must not be read")
    settings = SimpleNamespace(workspace=Path("C:/ws"), dispatch={})
    monkeypatch.setattr(queue_cli, "load_settings", lambda: settings)
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS",
                        {"ProtectedApp"})
    monkeypatch.setattr(queue_waves, "collect_rows", boom)
    args = SimpleNamespace(queue_cmd="waves", repo="ProtectedApp",
                           any_mode=False, json=False)
    assert queue_cli.dispatch(args) == 0
    assert capsys.readouterr().out == ""
