"""docs/ROADMAP.md milestone M7: it cannot be closed by merged code alone, and propulsion
drafts nothing twice for steps that already have a directive."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_board import roadmap
from agentflow_loop import propel

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = "docs/evidence/m7/M7.{n}.md"


@pytest.fixture(scope="module")
def m7():
    rm = roadmap.load(ROOT)
    return rm, next(m for m in rm.milestones if m.id == "M7")


def test_the_roadmap_validates():
    assert roadmap.validate((ROOT / "docs" / "ROADMAP.md").read_text(encoding="utf-8")) == []


def test_every_step_is_accepted_by_its_own_verification_record(m7):
    _rm, milestone = m7
    for step in milestone.steps:
        files = [entry["file"] for entry in step.accept if "file" in entry]
        assert files == [EVIDENCE.format(n=step.id.rsplit(".", 1)[1])], step.id
        assert any("test" in entry for entry in step.accept), step.id
        if step.status == "done":                 # propulsion flips steps; the file only has to follow
            assert (ROOT / files[0]).is_file(), f"{step.id}: done without its verification record"


def test_the_milestone_exit_needs_every_record(m7):
    _rm, milestone = m7
    wanted = {EVIDENCE.format(n=n) for n in range(1, 8)}
    assert wanted <= {entry["file"] for entry in milestone.exit if "file" in entry}


def test_merged_deliverables_and_a_green_suite_do_not_close_m7(m7, tmp_path):
    """Both deliverable files present and the suite green: still not done."""
    _rm, milestone = m7
    for entry in milestone.exit:
        if "file" in entry and "evidence" not in entry["file"]:
            target = tmp_path / entry["file"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x", encoding="utf-8")
    seams = SimpleNamespace(git=lambda *a: (0, ""), run=lambda *a: (0, "10 passed in 1s"))
    verdict, why = propel._all_hold(tmp_path, milestone.exit, seams)
    assert verdict is False and "docs/evidence/m7/M7.1.md" in why


def _fixture_roadmap(tmp_path, steps):
    """An M7-shaped roadmap with explicit statuses: M1 done, M7 active. `steps` is
    (id, status, directive, needs, size) rows. Propulsion rewrites the live file's statuses
    at any time (circuit-breaks, queues, done), so the duplicate-draft rule is pinned here."""
    lines = ["status: approved", 'approved: "2026-09-22 Robert"', 'reviewed: "2026-12-01"',
             "milestones:",
             "  - id: M1", '    title: "done"', "    status: done", "    exit: []", "    steps: []",
             "  - id: M7", '    title: "core"', "    status: active", "    exit: []", "    steps:"]
    for sid, status, directive, needs, size in steps:
        lines += [f"      - id: {sid}", '        title: "s"', "        kind: feature",
                  f"        size: {size}", "        value: 3", f"        status: {status}",
                  f'        directive: "{directive}"', '        detail: "d"']
        if needs:
            lines += ["        needs:"] + [f"          - {n}" for n in needs]
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "ROADMAP.md").write_text(
        "# Roadmap\n\n```yaml roadmap\n" + "\n".join(lines) + "\n```\n", encoding="utf-8")
    rm = roadmap.load(root)
    assert rm.errors == []
    return rm


def _offered(rm, circuit=()):
    """What propulsion actually dispatches from (propel._next_step): next_steps minus the
    steps its own state file marks circuit-broken."""
    rstate = {"steps": {sid: {"circuit": True} for sid in circuit}}
    return [s.id for s in roadmap.next_steps(rm) if not propel._is_circuit(rstate, s.id)]


def test_a_step_with_a_directive_is_not_offered_for_drafting_again(tmp_path):
    rm = _fixture_roadmap(tmp_path, [
        ("M7.1", "queued", "Core_Invariants_Watchdog_Directive.md", (), "L"),
        ("M7.2", "pending", "", ("M7.1",), "L"),            # blocked behind the open step
        ("M7.3", "pending", "", (), "M"),
        ("M7.4", "queued", "Quota_Windows_Directive.md", (), "M"),
        ("M7.5", "done", "Done_Directive.md", (), "M"),
    ])
    assert [s.id for s in roadmap.next_steps(rm)] == ["M7.3"]       # queued and done are never offered
    assert _offered(rm) == ["M7.3"]


def test_a_circuit_broken_step_is_offered_by_the_roadmap_but_never_drafted(tmp_path):
    """Circuit-break clears the step's `directive` and sets it back to `pending`
    (propel._circuit_break), so next_steps offers it again - propulsion's own state
    file is what keeps it from being redispatched (propel._next_step)."""
    rm = _fixture_roadmap(tmp_path, [
        ("M7.1", "pending", "", (), "L"),                   # circuit-broken, directive link cleared
        ("M7.2", "pending", "", ("M7.1",), "L"),
        ("M7.3", "pending", "", (), "M"),
    ])
    assert {s.id for s in roadmap.next_steps(rm)} == {"M7.1", "M7.3"}
    assert _offered(rm, circuit=["M7.1"]) == ["M7.3"]
    assert _offered(rm, circuit=["M7.1", "M7.3"]) == []


def test_the_live_roadmap_has_an_active_milestone_and_m7_steps_of_known_status(m7):
    """Only what propulsion cannot invalidate: M7 exists, every step has a valid status,
    and a step that is queued carries a directive that exists."""
    _rm, milestone = m7
    assert milestone.steps
    for step in milestone.steps:
        assert step.status in roadmap.STEP_STATUSES, step.id
        if step.status == "queued":
            assert step.directive and (ROOT / step.directive).is_file(), step.id


def test_m7_1_is_too_large_to_become_one_directive(m7):
    _rm, milestone = m7
    step = next(s for s in milestone.steps if s.id == "M7.1")
    assert step.size == "L" and not propel._creatable(step)
