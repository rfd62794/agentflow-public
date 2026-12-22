"""Milestone exit on recorded evidence: step rows Done plus a green full-suite
record, never the whole suite run inline under a 900 s cap (roadmap_exit)."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_board import roadmap
from agentflow_board.model import Board
from directive_queue_mcp import queue_block as qb

from agentflow_loop import propel, roadmap_exit

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
FULL = "uv run pytest -q"


def _evidence(state, head, *, passed=14000, failed=0, at=NOW, branch="main",
              cmd="recipe:AgentFlow", run_tier="full", repo="R", **suite_extra):
    d = state / "evidence"
    d.mkdir(parents=True, exist_ok=True)
    suite = {"cmd": cmd, "run_tier": run_tier, "passed": passed, "failed": failed,
             "skipped": 3, **suite_extra}
    rec = {"repo": repo, "branch": branch, "head": head, "at": at.isoformat(), "suite": suite}
    (d / f"{repo}__{head[:12]}.json").write_text(json.dumps(rec), encoding="utf-8")


def _row(root, name, status):
    path = root / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    state = qb.QueueState(status=status, assigned_to="devin",
                          log=("2026-12-01 09:00 · agentflow-tick · none → Queued — made",))
    path.write_text("# d\n\n" + qb.render(state) + "\n", encoding="utf-8")


def _rm(steps, *, exits=(f"test: {FULL}",), status="active", second=True):
    lines = ["status: approved", 'approved: "2026-09-22 Robert"', 'reviewed: "2026-12-01"',
             "milestones:", "  - id: M1", '    title: "first"', f"    status: {status}",
             "    exit:"]
    lines += [f"      - {e}" for e in exits]
    lines.append("    steps:")
    for sid, directive, st in steps:
        lines += [f"      - id: {sid}", '        title: "s"', "        kind: feature",
                  f"        status: {st}", f'        directive: "{directive}"',
                  '        detail: "d"']
    if second:
        lines += ["  - id: M2", '    title: "second"', "    status: pending", "    exit: []",
                  "    steps: []"]
    return "# Roadmap\n\n```yaml roadmap\n" + "\n".join(lines) + "\n```\n"


def _world(tmp_path, steps, **kw):
    root = tmp_path / "ws" / "R"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "ROADMAP.md").write_text(_rm(steps, **kw), encoding="utf-8")
    (tmp_path / "projects.yaml").write_text(
        "projects:\n  - {name: R, tier: active, repo: me/R}\n", encoding="utf-8")
    st = SimpleNamespace(workspace=tmp_path / "ws", state_dir=tmp_path / "state",
                         log_file=tmp_path / "state" / "agentflow.log",
                         board_file=tmp_path / "projects.yaml", protected=frozenset(),
                         propel={"enabled": True})
    calls = {"run": [], "git": []}

    def _git(r, *a):
        calls["git"].append(a)
        return 0, ""

    def _run(*a):
        calls["run"].append(a)
        return 0, "1 passed in 1s"

    sm = SimpleNamespace(board=lambda: Board.load(tmp_path / "projects.yaml"),
                         git=_git, run=_run, approve=lambda r, f: {"status": "Approved"},
                         directive_state=propel.directive_state, notify=lambda t: "sent",
                         dispatch_ok=False, protected=frozenset())
    return root, st, sm, calls


def _milestones(root):
    return {m.id: m.status for m in roadmap.load(root).milestones}


# ------------------------------------------------------------------ is_full_suite_cmd


def test_a_bare_pytest_is_a_full_suite_and_a_scoped_one_is_not():
    for cmd in ("uv run pytest -q", "uv run pytest -q -p no:cacheprovider", "pytest",
                "python -m pytest -q", "recipe:AgentFlow"):
        assert roadmap_exit.is_full_suite_cmd(cmd), cmd
    for cmd in ("uv run pytest packages/loop/tests_loop/test_propel.py",
                "uv run pytest -q packages\\loop", "uv run pytest tests_board",
                "uv run pytest -k propel", "uv run pytest a.py::test_x",
                "fake suite", "cd ts && npx vitest run", ""):
        assert not roadmap_exit.is_full_suite_cmd(cmd), cmd


# ------------------------------------------------------------------ step status mapping


def test_a_queue_row_status_maps_to_the_roadmap_step_vocabulary():
    assert roadmap_exit.derive_status("Done") == "done"
    for live in ("Draft", "Queued", "Approved", "In progress", "Review", "Blocked"):
        assert roadmap_exit.derive_status(live) == "queued", live
    for none in ("Superseded", "", None):
        assert roadmap_exit.derive_status(none) == "pending"


def test_a_step_directive_reads_in_either_path_form(tmp_path):
    root = tmp_path
    _row(root, "X_Directive.md", "Review")
    assert propel.directive_state(root, "X_Directive.md").status == "Review"
    assert propel.directive_state(root, "docs/directives/X_Directive.md").status == "Review"
    assert propel.directive_state(root, "docs\\directives\\X_Directive.md").status == "Review"


# ------------------------------------------------------------------ the evidence reader


def test_a_fresh_green_full_record_on_main_is_green(tmp_path):
    _evidence(tmp_path, "a" * 40, at=NOW - timedelta(hours=5))
    fs = roadmap_exit.latest_full_suite(tmp_path, "R", NOW)
    assert fs.status == "green" and fs.sha == "a" * 12 and fs.passed == 14000


def test_no_record_or_a_stale_one_is_waiting_not_failed(tmp_path):
    assert roadmap_exit.latest_full_suite(tmp_path, "R", NOW).status == "missing"
    _evidence(tmp_path, "b" * 40, at=NOW - timedelta(days=13))
    fs = roadmap_exit.latest_full_suite(tmp_path, "R", NOW)
    assert fs.status == "stale" and "waiting on nightly full suite" in fs.detail
    assert roadmap_exit.full_suite_verdict(tmp_path, "R", NOW)[0] is None


def test_a_red_record_fails_and_only_the_newest_counts(tmp_path):
    _evidence(tmp_path, "c" * 40, at=NOW - timedelta(hours=30), failed=2)
    assert roadmap_exit.full_suite_verdict(tmp_path, "R", NOW)[0] is False
    _evidence(tmp_path, "d" * 40, at=NOW - timedelta(hours=2))
    assert roadmap_exit.full_suite_verdict(tmp_path, "R", NOW)[0] is True


def test_branch_scoped_and_other_repo_records_are_not_the_nightly(tmp_path):
    _evidence(tmp_path, "e" * 40, branch="feat/x")                 # a branch's own run
    _evidence(tmp_path, "f" * 40, repo="Other")                    # another repo's main
    _evidence(tmp_path, "9" * 40, run_tier="targeted",             # a scoped main run
              cmd="uv run pytest packages/loop/tests_loop/test_a.py")
    _evidence(tmp_path, "8" * 40, timed_out=True)                  # never judged the suite
    assert roadmap_exit.latest_full_suite(tmp_path, "R", NOW).status == "missing"


def test_run_tier_full_alone_does_not_make_a_scoped_run_the_full_suite(tmp_path):
    """run_tier defaults to "full" for every verify, `--suite "pytest one_file.py"` too."""
    _evidence(tmp_path, "7" * 40, cmd="uv run pytest packages/loop/tests_loop/test_a.py",
              run_tier="full", passed=12)
    assert roadmap_exit.latest_full_suite(tmp_path, "R", NOW).status == "missing"
    assert roadmap_exit.full_suite_verdict(tmp_path, "R", NOW)[0] is None


def test_a_record_with_no_cmd_is_not_the_full_suite(tmp_path):
    _evidence(tmp_path, "6" * 40, cmd="", run_tier="full")
    assert roadmap_exit.latest_full_suite(tmp_path, "R", NOW).status == "missing"
    d = tmp_path / "evidence"
    rec = json.loads((d / ("R__" + "6" * 12 + ".json")).read_text(encoding="utf-8"))
    del rec["suite"]["cmd"]
    (d / ("R__" + "6" * 12 + ".json")).write_text(json.dumps(rec), encoding="utf-8")
    assert roadmap_exit.latest_full_suite(tmp_path, "R", NOW).status == "missing"


def test_a_recipe_record_counts_and_a_scoped_newer_one_does_not_displace_it(tmp_path):
    _evidence(tmp_path, "5" * 40, cmd="recipe:AgentFlow", at=NOW - timedelta(hours=6))
    _evidence(tmp_path, "4" * 40, cmd="uv run pytest packages/x/test_one.py", passed=3,
              at=NOW - timedelta(hours=1))
    fs = roadmap_exit.latest_full_suite(tmp_path, "R", NOW)
    assert fs.status == "green" and fs.sha == "5" * 12


# ------------------------------------------------------------------ the engine's exit


def test_exit_with_all_rows_done_and_a_green_record_advances(tmp_path):
    root, st, sm, calls = _world(tmp_path, [("M1.1", "docs/directives/A_Directive.md", "pending")])
    _row(root, "A_Directive.md", "Done")
    _evidence(st.state_dir, "a" * 40, at=NOW - timedelta(hours=3))
    out = propel.run(st, NOW, sm)
    assert out["advanced"] and _milestones(root) == {"M1": "done", "M2": "active"}
    assert calls["run"] == []                       # the suite was never run inline


def test_exit_is_blocked_by_an_open_row_even_with_a_green_record(tmp_path):
    root, st, sm, _ = _world(tmp_path, [("M1.1", "A_Directive.md", "queued"),
                                        ("M1.2", "B_Directive.md", "pending")])
    _row(root, "A_Directive.md", "Review")
    _row(root, "B_Directive.md", "Superseded")
    _evidence(st.state_dir, "a" * 40, at=NOW - timedelta(hours=3))
    out = propel.run(st, NOW, sm)
    assert out["advanced"] == [] and _milestones(root)["M1"] == "active"
    assert any("step M1.1 open" in s and "row Review" in s for s in out["skipped"])
    _row(root, "A_Directive.md", "Done")            # the open row finishes
    _evidence(st.state_dir, "b" * 40, at=NOW + timedelta(days=2, hours=-1))
    out = propel.run(st, NOW + timedelta(days=2), sm)
    assert out["advanced"]                           # Superseded counts as complete


def test_exit_waits_on_a_missing_nightly_record_without_running_the_suite(tmp_path):
    root, st, sm, calls = _world(tmp_path, [("M1.1", "A_Directive.md", "pending")])
    _row(root, "A_Directive.md", "Done")
    out = propel.run(st, NOW, sm)
    assert out["advanced"] == [] and _milestones(root)["M1"] == "active"
    assert any("unmeasured" in s and "waiting on nightly full suite" in s
               for s in out["skipped"])
    assert calls["run"] == []
    _evidence(st.state_dir, "a" * 40, at=NOW + timedelta(days=1, hours=-2))
    assert propel.run(st, NOW + timedelta(days=1), sm)["advanced"]


def test_a_red_full_record_blocks_the_exit_as_not_met(tmp_path):
    root, st, sm, _ = _world(tmp_path, [("M1.1", "A_Directive.md", "pending")])
    _row(root, "A_Directive.md", "Done")
    _evidence(st.state_dir, "a" * 40, at=NOW - timedelta(hours=3), failed=1)
    out = propel.run(st, NOW, sm)
    assert out["advanced"] == [] and any("not met" in s for s in out["skipped"])


def test_a_scoped_test_exit_is_still_run_inline(tmp_path):
    root, st, sm, calls = _world(
        tmp_path, [("M1.1", "A_Directive.md", "done")],
        exits=('test: "uv run pytest packages/loop/tests_loop/test_propel.py"',))
    assert propel.run(st, NOW, sm)["advanced"]
    assert len(calls["run"]) == 1


# ------------------------------------------------------------------ the read-only status


def test_status_reports_rows_and_blockers_and_runs_nothing(tmp_path):
    root, st, sm, calls = _world(tmp_path, [("M1.1", "A_Directive.md", "pending"),
                                            ("M1.2", "B_Directive.md", "queued")])
    _row(root, "A_Directive.md", "Done")
    _row(root, "B_Directive.md", "In progress")
    assessments, active = propel.status(st, root, "R", NOW)
    assert active == "M1"
    m1 = assessments[0]
    assert [(s.id, s.row, s.derived, s.complete) for s in m1.steps] == [
        ("M1.1", "Done", "done", True), ("M1.2", "In progress", "queued", False)]
    assert m1.verdict is None
    assert any("M1.2 open" in b for b in m1.blockers)
    assert any("waiting on nightly full suite" in b for b in m1.blockers)
    text = roadmap_exit.render(assessments, active_id=active)
    assert "M1 [ACTIVE]" in text and "row=In progress" in text and "blocks:" in text
    assert calls == {"run": [], "git": []}


# ------------------------------------------------------------------ the validator is unchanged


def test_the_validator_still_rejects_what_it_rejected():
    text = _rm([("M1.1", "A_Directive.md", "pending")])
    assert roadmap.validate(text) == []
    two_active = text.replace("status: pending", "status: active")
    assert any("at most one" in e for e in roadmap.validate(two_active))
    dated = text.replace('        detail: "d"', '        detail: "d"\n        target: "2026-12-31"')
    assert any("unknown key 'target'" in e for e in roadmap.validate(dated))
