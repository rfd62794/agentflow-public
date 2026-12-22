"""focus --plan's CLI seam and the measurable gate (Focus_Command_Directive §5):
every pre-existing `agentflow focus` invocation parses and dispatches exactly
as before, and one `--answers` pass over a fixture repo reproduces the
RFDGameStudio template - draft roadmap block, chained Draft directives,
Sandbox needs, runway line - with nothing Approved or Queued."""

import argparse
import io
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import focus_plan, harness_freeze
from agentflow_loop.cli_commands import board, focus
from directive_queue_mcp import config as qconfig
from directive_queue_mcp import queue_block as qb


def _parser():
    ap = argparse.ArgumentParser(prog="agentflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    focus.add_parser(sub)
    return ap


def test_existing_focus_invocations_unchanged(monkeypatch):
    sent = []
    monkeypatch.setattr(board, "dispatch", lambda args: sent.append(args) or 0)
    ap = _parser()
    for argv in (["focus"], ["focus", "DemoRepo"], ["focus", "--clear"],
                 ["focus", "DemoRepo", "--level", "hard"],
                 ["focus", "DemoRepo", "--level", "hyper"],
                 ["focus", "--for", "30m"], ["focus", "--for", "1h30m"]):
        args = ap.parse_args(argv)
        assert args.plan is None
        assert focus.dispatch(args) == 0
    assert len(sent) == 7
    assert sent[2].clear is True
    assert sent[3].level == "hard" and sent[3].name == "DemoRepo"
    assert sent[5].for_ == "30m"


_ROADMAP = """# Roadmap: RFDish

```yaml roadmap
status: draft
approved: ""
milestones:
  - id: M1
    title: The arcade boots
    status: done
    exit:
      - file: docs/ROADMAP.md
    steps:
      - id: M1.1
        title: Boot screen lands
        kind: feature
        size: S
        status: done
        directive: ""
        detail: done
        accept:
          - file: docs/ROADMAP.md
  - id: M2
    title: Three demos ship
    status: active
    exit:
      - file: docs/demos/index.md
    steps:
      - id: M2.1
        title: Demo one ships
        kind: feature
        size: M
        status: pending
        directive: ""
        detail: the first demo
        accept:
          - file: docs/demos/index.md
      - id: M2.2
        title: Demo two ships
        kind: feature
        size: M
        status: pending
        directive: ""
        detail: the second demo
        accept:
          - file: docs/demos/index.md
  - id: M3
    title: The arcade grows
    status: pending
    exit:
      - file: docs/ROADMAP.md
    steps:
      - id: M3.1
        title: Demo three ships
        kind: feature
        size: S
        status: pending
        directive: ""
        detail: the third demo
        accept:
          - file: docs/ROADMAP.md
```
"""

_ANSWERS = """# Focus questionnaire: RFDish

```yaml direction
version: 1
answered: "2026-10-11 robert-claude"
purpose: The arcade repo ships playable demos.
done_when:
  - Every demo has a launcher.
  - The demo index lists them all.
do_not:
  - break the launcher
audience: players
hours_per_week: 1-3
stakes: low
```
"""


def test_reproduces_rfdgamestudio_structure_on_fixture_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(qconfig, "model_slugs",
                        lambda env=None: frozenset({"swe-2-high", "swe-2"}))
    monkeypatch.setattr(harness_freeze, "current", lambda: None)
    ws = tmp_path / "ws"
    repo = ws / "RFDish"
    (repo / "docs" / "directives").mkdir(parents=True)
    (repo / "docs" / "ROADMAP.md").write_text(_ROADMAP, encoding="utf-8")
    answers = repo / "docs" / "state" / "answers.md"
    answers.parent.mkdir(parents=True)
    answers.write_text(_ANSWERS, encoding="utf-8")
    settings = SimpleNamespace(workspace=ws, protected=set(),
                               state_dir=ws / "state")
    out = io.StringIO()
    assert focus_plan.plan("RFDish", settings, answers=answers,
                           dry_run=False, out=out) == 0
    text = (repo / "docs" / "ROADMAP.md").read_text(encoding="utf-8")
    assert "status: draft" in text
    # The existing three milestones keep their titles; the skeleton appended more.
    for title in ("The arcade boots", "Three demos ship", "The arcade grows"):
        assert title in text
    assert "Every demo has a launcher." in text
    written = sorted((repo / "docs" / "directives").glob("*_Directive.md"))
    assert len(written) >= 2
    states = [qb.parse(p.read_text(encoding="utf-8")) for p in written]
    assert all(s.status == "Draft" for s in states)
    chained = [s.depends_on for s in states if s.depends_on]
    assert chained                                        # at least one link
    for s in states:
        for dep in s.depends_on:
            assert (repo / "docs" / "directives" / dep).is_file()
    bodies = [p.read_text(encoding="utf-8") for p in written]
    assert any("**Depends on:**" in b for b in bodies)
    assert all("## Sandbox needs" in b for b in bodies)
    report = out.getvalue()
    assert "generated directives: " in report
    assert ", lint errors: 0" in report
    assert "Approved/Queued directives written: 0" in report
    assert "runway: " in report
