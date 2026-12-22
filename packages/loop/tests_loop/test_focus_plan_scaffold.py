"""focus --plan's Draft directive set (Focus_Command_Directive §3c): every
generated file carries a Draft queue block and nothing else, Depends-on chains
order the steps inside a milestone, every Verification command has a matching
Exec() grant, and --max-directives caps the run."""

from directive_queue_mcp import queue_block as qb

from agentflow_loop.focus_plan import checks, scaffold


def _milestones():
    return [
        {"id": "M1", "title": "First push", "status": "active",
         "steps": [
             {"id": "M1.1", "title": "Write the module", "status": "pending",
              "directive": "", "detail": "d1"},
             {"id": "M1.2", "title": "Wire the prompt", "status": "pending",
              "directive": "", "detail": "d2"},
         ]},
        {"id": "M2", "title": "Second push", "status": "pending",
         "steps": [
             {"id": "M2.1", "title": "Grow the docs", "status": "pending",
              "directive": "", "detail": "d3"},
         ]},
    ]


def test_scaffold_writes_draft_only():
    cands = scaffold.candidates("DemoRepo", _milestones(), [], stamp="2026-10-11 16:00")
    assert len(cands) == 3
    for cand in cands:
        state = qb.parse(cand.text)
        assert state.status == "Draft"
        assert "| Status | Draft |" in cand.text
        assert "| Status | Queued |" not in cand.text
        assert "| Status | Approved |" not in cand.text
        assert state.model == "swe-2-high"
        assert state.assigned_to == "devin"
        assert "focus-plan · none → Draft" in cand.text
        for section in ("## 1. Why this exists", "## 2. Scope", "## 3. The work",
                        "## 6. Completion criteria", "## 7. Report"):
            assert section in cand.text


def test_scaffold_chains_depends_on_in_milestone_order():
    cands = scaffold.candidates("DemoRepo", _milestones(), [])
    assert qb.parse(cands[0].text).depends_on == []
    assert "**Depends on:**" not in cands[0].text.split("\n\n", 1)[0]
    assert f"**Depends on:** {cands[0].filename}" in cands[1].text
    assert qb.parse(cands[1].text).depends_on == [cands[0].filename]
    # M2.1 starts a new milestone: its chain restarts, no Depends-on header.
    assert qb.parse(cands[2].text).depends_on == []


def test_scaffold_sandbox_needs_cover_every_verification_command():
    cands = scaffold.candidates("DemoRepo", _milestones(), [])
    for cand in cands:
        assert "## Sandbox needs" in cand.text
        assert checks.sandbox_gaps(cand.text) == []


def test_scaffold_respects_max_directives():
    cands = scaffold.candidates("DemoRepo", _milestones(), [], max_directives=2)
    assert len(cands) == 2
    assert [c.step["id"] for c in cands] == ["M1.1", "M1.2"]
    # candidates() never writes the roadmap: the kept steps' fields stay empty.
    assert all(c.step["directive"] == "" for c in cands)
