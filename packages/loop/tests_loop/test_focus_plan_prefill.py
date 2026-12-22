"""focus --plan's prefill phase (Focus_Command_Directive §3a): done_when items
already closed in the queue are dropped, the written questionnaire never
carries a human `answered:` stamp, and a file without one refuses generation
before anything is built."""

import io
from pathlib import Path
from types import SimpleNamespace

from agentflow_board import direction
from agentflow_loop import focus_plan
from agentflow_loop.focus_plan import prefill
from directive_queue_mcp import queue_block as qb


def _repo(ws: Path, name: str = "DemoRepo") -> Path:
    path = ws / name
    (path / "docs" / "directives").mkdir(parents=True)
    return path


def _directive(repo: Path, name: str, title: str, status: str = "Done") -> Path:
    path = repo / "docs" / "directives" / name
    path.write_text(f"# {title}\n\n" + qb.render(qb.QueueState(status, "devin")) + "\n",
                    encoding="utf-8")
    return path


_DIRECTION = """# Direction

The repo builds a small thing for its owner.

## Definition of done
- First_Landing_Directive.md merged
- Second superseded
- Ship the new feature

## Do not
- break the suite
"""


def _fixture(ws: Path) -> Path:
    repo = _repo(ws)
    (repo / "docs" / "DIRECTION.md").write_text(_DIRECTION, encoding="utf-8")
    _directive(repo, "First_Landing_Directive.md", "The first landing", "Done")
    _directive(repo, "Second_Directive.md", "Second superseded", "Superseded")
    _directive(repo, "Live_Directive.md", "Ship the new feature soon", "Draft")
    return repo


def test_prefill_drops_done_and_superseded_items(tmp_path):
    ws = tmp_path / "ws"
    repo = _fixture(ws)
    st = prefill.load_state(repo)
    data, dropped = prefill.prefill(st)
    assert dropped == 2
    assert data["done_when"] == ["Ship the new feature"]
    assert data["purpose"] == "The repo builds a small thing for its owner."
    assert data["do_not"] == ["break the suite"]


def test_prefill_never_writes_a_human_answer(tmp_path):
    ws = tmp_path / "ws"
    repo = _fixture(ws)
    st = prefill.load_state(repo)
    path = repo / "docs" / "state" / "Focus_Questionnaire_DemoRepo_2026-10-11.md"
    prefill.write(repo, "DemoRepo", st, "2026-10-11", path)
    text = path.read_text(encoding="utf-8")
    data, errors = direction._load_block(text)
    assert errors == []
    assert "(pre-filled)" in data["answered"]
    assert data["answered"].split()[-1] not in qb.HUMAN_ACTORS
    assert "Only a human actor answers" in text


def test_plan_without_human_answers_exits_2(tmp_path):
    ws = tmp_path / "ws"
    repo = _fixture(ws)
    st = prefill.load_state(repo)
    path = repo / "docs" / "state" / "Focus_Questionnaire_DemoRepo_2026-10-11.md"
    prefill.write(repo, "DemoRepo", st, "2026-10-11", path)
    settings = SimpleNamespace(workspace=ws, protected=set(), state_dir=ws / "state")
    out = io.StringIO()
    assert focus_plan.plan("DemoRepo", settings, answers=path, out=out) == 2
    assert not (repo / "docs" / "ROADMAP.md").exists()
    assert {p.name for p in (repo / "docs" / "directives").glob("*.md")} == {
        "First_Landing_Directive.md", "Live_Directive.md", "Second_Directive.md"}
