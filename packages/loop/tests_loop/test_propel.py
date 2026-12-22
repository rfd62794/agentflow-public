"""The propulsion engine: approved roadmaps advance, next steps become directives.

Every seam is faked: no real subprocess, no real git - "repos" are tmp_path
folders with hand-written docs/ROADMAP.md files, and the queue is a directive
file with a queue block, exactly as scanner.py would read it.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_board.model import Board
from agentflow_board import roadmap
from directive_queue_mcp import queue_block as qb

from agentflow_loop import focus_state, propel

NOW = datetime(2026, 9, 22, 10, 0)


# --------------------------------------------------------------------------- fixtures


def board_yaml(*rows, focus=None):
    """rows: (name, tier); each project gets repo: me/<name> so folders() is {name}."""
    lines = []
    if focus:
        lines.append(f"focus: {focus}")
    lines.append("projects:")
    for name, tier in rows:
        lines.append(f"  - {{name: {name}, tier: {tier}, repo: me/{name}}}")
    return "\n".join(lines) + "\n"


def step(sid, title="the step", kind="tests", status="pending", directive="",
         detail="do the step", size="M", value=None, needs=None, accept=("file: marker.txt",)):
    """One `yaml roadmap` step. accept=None writes no accept key at all."""
    lines = [f"      - id: {sid}", f'        title: "{title}"', f"        kind: {kind}"]
    if size is not None:
        lines.append(f"        size: {size}")
    if value is not None:
        lines.append(f"        value: {value}")
    if needs:
        lines.append("        needs: [" + ", ".join(needs) + "]")
    lines.append(f"        status: {status}")
    lines.append(f'        directive: "{directive}"')
    lines.append(f'        detail: "{detail}"')
    if accept:
        lines.append("        accept:")
        lines += [f"          - {a}" for a in accept]
    return "\n".join(lines) + "\n"


def milestone(mid, title="milestone", status="active", exits=(), steps=()):
    lines = [f"  - id: {mid}", f'    title: "{title}"', f"    status: {status}"]
    if exits:
        lines.append("    exit:")
        lines += [f"      - {e}" for e in exits]
    else:
        lines.append("    exit: []")
    if steps:
        lines.append("    steps:")
        lines += [s.rstrip("\n") for s in steps]
    else:
        lines.append("    steps: []")
    return "\n".join(lines) + "\n"


def rm_block(*milestones, status="approved", reviewed='"2026-09-22"'):
    out = [f"status: {status}", 'approved: "2026-09-22 Robert"']
    if reviewed is not None:
        out.append(f"reviewed: {reviewed}")
    out.append("milestones:")
    out += [m.rstrip("\n") for m in milestones]
    return "# Roadmap\n\n```yaml roadmap\n" + "\n".join(out) + "\n```\n"


def repo(tmp_path, name, roadmap_text=None, files=None):
    root = tmp_path / "ws" / name
    root.mkdir(parents=True, exist_ok=True)
    if roadmap_text is not None:
        (root / "docs").mkdir(exist_ok=True)
        (root / "docs" / "ROADMAP.md").write_text(roadmap_text, encoding="utf-8")
    for rel, text in (files or {}).items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def write_directive(root, name, status, *, log=(), assigned="devin", policy=None):
    path = root / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = tuple(log) or ("2026-09-22 09:00 · agentflow-tick · none → Queued — made",)
    state = qb.QueueState(status=status, assigned_to=assigned, policy=policy, log=entries)
    path.write_text("# directive\n\n" + qb.render(state) + "\n", encoding="utf-8")
    return path


def settings(tmp_path, propel_cfg=None, protected=frozenset(), board="projects: []\n"):
    sd = tmp_path / "state"
    board_file = tmp_path / "projects.yaml"
    board_file.write_text(board, encoding="utf-8")
    return SimpleNamespace(
        workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log",
        board_file=board_file, protected=protected,
        propel={"enabled": True} if propel_cfg is None else propel_cfg)


def seams(tmp_path, *, git=None, run=None, approve=None, notify=None, dispatch_ok=True,
          protected=frozenset()):
    """Fake seams. `git`/`run` may be a fixed (code, out) tuple or a callable;
    every call is recorded under .calls."""
    calls = {"git": [], "run": [], "approve": []}
    notes = []

    def _git(root, *args):
        calls["git"].append((root, *args))
        if callable(git):
            return git(root, *args)
        return git if isinstance(git, tuple) else (0, "")

    def _run(command, cwd, timeout):
        calls["run"].append((command, cwd, timeout))
        if callable(run):
            return run(command, cwd, timeout)
        return run if isinstance(run, tuple) else (0, "10 passed in 1s")

    def _approve(repo, file):
        calls["approve"].append((repo, file))
        if callable(approve):
            return approve(repo, file)
        return approve if isinstance(approve, dict) else {"status": "Approved"}

    def _notify(text):
        notes.append(text)
        return notify(text) if callable(notify) else "sent"

    return SimpleNamespace(
        board=lambda: Board.load(tmp_path / "projects.yaml"),
        git=_git, run=_run, approve=_approve,
        directive_state=propel.directive_state,
        notify=_notify, notes=notes, calls=calls,
        dispatch_ok=dispatch_ok, protected=protected)


def dirty_git(root, *args):
    if args[:2] == ("status", "--porcelain"):
        return 0, " M src/x.py\n"
    return 0, ""


def commits(sm):
    return [c for c in sm.calls["git"] if c[1] == "commit"]


def run_propel(st, sm, now=NOW):
    return propel.run(st, now, sm)


def state_json(st):
    return json.loads((st.state_dir / "propel.json").read_text(encoding="utf-8"))


def outcomes(st):
    path = st.state_dir / "propel_outcomes.jsonl"
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def roadmap_steps(root):
    rm = roadmap.load(root)
    return {s.id: s for m in rm.milestones for s in m.steps}


# --------------------------------------------------------------------------- gating


def test_disabled_propel_does_nothing(tmp_path):
    st = settings(tmp_path, propel_cfg={}, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", steps=[step("M1.1")])),
                {"marker.txt": "x"})
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert out["created"] == [] and out["advanced"] == []
    assert sm.calls["git"] == [] and sm.calls["run"] == []


def test_a_draft_roadmap_is_never_touched(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    repo(tmp_path, "R", rm_block(
        milestone("M1", exits=('test: "fake suite"',), steps=[step("M1.1")]),
        status="draft"), {"marker.txt": "x"})
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert out["created"] == [] and out["advanced"] == []
    assert sm.calls["git"] == [] and sm.calls["run"] == []      # not even measured
    assert any(s.startswith("R:") for s in out["skipped"])


def test_parked_and_external_repos_are_ignored_by_default(tmp_path):
    st = settings(tmp_path, board=board_yaml(
        ("P", "parked"), ("D", "external"), ("I", "infra")))
    for name in ("P", "D", "I"):
        repo(tmp_path, name, rm_block(milestone("M1", steps=[step("M1.1")])),
             {"marker.txt": "x"})
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    # only the infra repo is propelled; a directive may be created for it alone
    created = [c for c in out["created"]]
    assert all(not c.startswith(("P/", "D/")) for c in created)
    assert [c[0] for c in sm.calls["approve"] if c[0] in ("P", "D")] == []


def test_a_protected_repo_is_never_touched(tmp_path):
    st = settings(tmp_path, protected=frozenset({"R"}), board=board_yaml(("R", "active")))
    repo(tmp_path, "R", rm_block(milestone("M1", exits=('test: "fake suite"',),
                                           steps=[step("M1.1")])))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert out["created"] == [] and out["advanced"] == []
    assert sm.calls["git"] == [] and sm.calls["run"] == []


def test_a_repo_without_a_roadmap_is_skipped(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    repo(tmp_path, "R")
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert out["created"] == [] and any("R" in s for s in out["skipped"])


# --------------------------------------------------------------------------- exit checks


def test_an_exit_check_that_holds_advances_the_milestone(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(
        milestone("M1", title="first", exits=(
            'file: marker.txt', 'grep: {path: data.json, pattern: "exit"}',
            'test: "fake suite"'), steps=[step("M1.1", status="done")]),
        milestone("M2", title="second", status="pending", steps=[step("M2.1")])),
        {"marker.txt": "x", "data.json": '{"exit": true}'})
    sm = seams(tmp_path)
    out = run_propel(st, sm)

    assert len(out["advanced"]) == 1
    assert sm.notes == ["agentflow — R: milestone M1 done - first\nnext: second\nno action needed"]
    rm = roadmap.load(root)
    by_id = {m.id: m for m in rm.milestones}
    assert by_id["M1"].status == "done" and by_id["M2"].status == "active"
    assert commits(sm)                                       # ROADMAP.md was committed
    assert any("docs/ROADMAP.md" in c for c in commits(sm))


def test_a_failing_test_exit_blocks_the_advance(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(
        milestone("M1", exits=('test: "fake suite"',), steps=[step("M1.1")])))
    sm = seams(tmp_path, run=(1, "===== 8 passed, 2 failed in 3s ====="))
    out = run_propel(st, sm)
    assert out["advanced"] == [] and sm.notes == []
    assert roadmap.load(root).milestones[0].status == "active"


def test_a_zero_exit_with_failures_in_the_summary_still_blocks(tmp_path):
    """The floor is 0 failed, 0 skipped - a green exit code alone is not enough."""
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    repo(tmp_path, "R", rm_block(
        milestone("M1", exits=('test: "fake suite"',), steps=[step("M1.1")])))
    sm = seams(tmp_path, run=(0, "===== 9 passed, 1 skipped in 3s ====="))
    out = run_propel(st, sm)
    assert out["advanced"] == [] and sm.notes == []


def test_a_dirty_checkout_skips_the_test_exit(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    repo(tmp_path, "R", rm_block(
        milestone("M1", exits=('test: "fake suite"',), steps=[step("M1.1")])))
    sm = seams(tmp_path, git=dirty_git)
    out = run_propel(st, sm)
    assert out["advanced"] == []
    assert sm.calls["run"] == []                              # the suite never ran
    assert any("uncommitted" in s or "dirty" in s for s in out["skipped"])


def test_exit_checks_run_at_most_once_per_check_every_hours(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    repo(tmp_path, "R", rm_block(
        milestone("M1", exits=('test: "fake suite"',), steps=[step("M1.1")])))
    sm = seams(tmp_path, run=(1, "1 failed"))
    run_propel(st, sm, NOW)
    assert len(sm.calls["run"]) == 1
    run_propel(st, sm, NOW + timedelta(hours=2))              # inside 24h: cached
    assert len(sm.calls["run"]) == 1
    run_propel(st, sm, NOW + timedelta(hours=25))             # stale: re-check
    assert len(sm.calls["run"]) == 2


# --------------------------------------------------------------------------- queue sync


def test_a_done_directive_marks_the_step_done_when_accept_passes(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md",
             accept=("file: marker.txt",))])), {"marker.txt": "x"})
    write_directive(root, "Roadmap_M1_M1.1_Directive.md", "Done",
                    log=("2026-09-22 08:00 · agentflow-tick · none → Queued — made",
                         "2026-09-22 09:30 · robert-claude · Review → Done"))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert roadmap_steps(root)["M1.1"].status == "done"
    [line] = outcomes(st)
    assert line["result"] == "merged" and line["repo"] == "R" and line["step"] == "M1.1"
    assert line["kind"] == "tests" and line["size"] == "M" and line["agent"] == "devin"
    assert line["minutes"] == 120                             # 08:00 -> 10:00
    assert commits(sm)                                        # ROADMAP.md committed


def test_a_done_directive_whose_accept_fails_goes_back_to_pending(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md",
             accept=('test: "fake suite"',))])))
    write_directive(root, "Roadmap_M1_M1.1_Directive.md", "Done")
    sm = seams(tmp_path, run=(1, "===== 5 passed, 1 failed in 2s ====="))
    out = run_propel(st, sm)
    s = roadmap_steps(root)["M1.1"]
    assert s.status == "pending" and s.directive == ""
    [line] = outcomes(st)
    assert line["result"] == "failed-accept"
    rec = state_json(st)["repos"]["R"]["steps"]["M1.1"]
    assert "accept" in rec.get("note", "") or "fail" in rec.get("note", "")


def test_a_superseded_directive_sends_the_step_back_to_pending(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md")])))
    write_directive(root, "Roadmap_M1_M1.1_Directive.md", "Superseded")
    sm = seams(tmp_path)
    run_propel(st, sm)
    s = roadmap_steps(root)["M1.1"]
    assert s.status == "pending" and s.directive == ""
    assert outcomes(st)[-1]["result"] == "blocked"


# --------------------------------------------------------------------------- next step


def test_the_next_step_becomes_a_committed_queued_auto_approved_directive(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", title="ship it",
        exits=('file: missing.txt', 'test: "uv run pytest -q"'),
        steps=[step("M1.1", title="write the tests", kind="tests", size="S",
                    detail="cover the parser branches",
                    accept=('test: "uv run pytest -q"',))])))
    sm = seams(tmp_path)
    out = run_propel(st, sm)

    path = root / "docs" / "directives" / "Roadmap_M1_M1.1_Directive.md"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    state = qb.parse(text)
    assert state.status == "Queued" and state.assigned_to == "devin"
    assert state.policy == "roadmap-step"
    assert "agentflow-tick" in text                           # creation actor
    # the fixed template: detail, the milestone's exit checks, the standard rules
    assert "cover the parser branches" in text
    assert "uv run pytest -q" in text                         # exit check named
    assert "Rules for this run" in text                       # directive_text.RULES
    assert sm.calls["approve"] == [("R", "Roadmap_M1_M1.1_Directive.md")]
    assert out["created"] == ["R/Roadmap_M1_M1.1_Directive.md"]
    s = roadmap_steps(root)["M1.1"]
    assert s.status == "queued" and s.directive == "Roadmap_M1_M1.1_Directive.md"
    # ROADMAP.md + the directive committed with --only in that repo
    [commit] = commits(sm)
    assert "--only" in commit
    joined = " ".join(commit[1:])
    assert "docs/ROADMAP.md" in joined and "docs/directives/Roadmap_M1_M1.1_Directive.md" in joined


def test_a_feature_step_is_created_but_waits_for_robert(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", title="build the thing", kind="feature")])))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    path = root / "docs" / "directives" / "Roadmap_M1_M1.1_Directive.md"
    assert path.is_file()
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert state.status == "Queued" and state.policy is None  # no policy row: unapprovable by policy
    assert sm.calls["approve"] == []
    assert any("(feature) waits for your approval" in w for w in out["waiting"])
    assert roadmap_steps(root)["M1.1"].status == "queued"


def test_a_fix_step_directive_says_it_needs_a_claude_review(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", kind="fix", size="S")])))
    sm = seams(tmp_path)
    run_propel(st, sm)
    assert sm.calls["approve"]                                # fix is an auto kind
    text = (root / "docs" / "directives" / "Roadmap_M1_M1.1_Directive.md").read_text(
        encoding="utf-8")
    assert "review" in text.lower() and "claude" in text.lower()


def test_an_L_step_is_never_dispatched(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", title="huge thing", size="L")])))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert not (root / "docs" / "directives").exists() or not list(
        (root / "docs" / "directives").glob("Roadmap_M1*"))
    assert sm.calls["approve"] == []
    assert any("needs splitting" in w and "size L" in w for w in out["waiting"])
    assert roadmap_steps(root)["M1.1"].status == "pending"


def test_a_step_without_accept_is_never_dispatched(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", title="unverifiable", accept=None)])))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert sm.calls["approve"] == []
    assert any("needs splitting" in w and "no acceptance check" in w for w in out["waiting"])
    assert roadmap_steps(root)["M1.1"].status == "pending"


def test_one_open_step_per_repo(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md"),
        step("M1.2", title="second")])))
    write_directive(root, "Roadmap_M1_M1.1_Directive.md", "In progress")
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert out["created"] == [] and sm.calls["approve"] == []
    assert roadmap_steps(root)["M1.2"].status == "pending"


def test_the_daily_cap_stops_creation_across_repos(tmp_path):
    st = settings(tmp_path,
                  propel_cfg={"enabled": True, "max_new_per_day": 1,
                              "priority_repos": ["A", "B"]},
                  board=board_yaml(("A", "active"), ("B", "active")))
    for name in ("A", "B"):
        repo(tmp_path, name, rm_block(milestone("M1", exits=('file: missing.txt',),
                                                steps=[step("M1.1")])))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert out["created"] == ["A/Roadmap_M1_M1.1_Directive.md"]
    assert len(sm.calls["approve"]) == 1


def test_priority_repos_first_then_the_focus_project_then_board_order(tmp_path):
    st = settings(tmp_path,
                  propel_cfg={"enabled": True, "priority_repos": ["B"]},
                  board=board_yaml(("A", "active"), ("B", "active"), ("C", "active"),
                                   focus="C"))
    for name in ("A", "B", "C"):
        repo(tmp_path, name, rm_block(milestone("M1", exits=('file: missing.txt',),
                                                steps=[step("M1.1")])))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert [c.split("/")[0] for c in out["created"]] == ["B", "C", "A"]


def test_next_steps_picks_the_highest_value_ready_step(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", title="low", value=2),
        step("M1.2", title="high", value=5)])))
    sm = seams(tmp_path)
    run_propel(st, sm)
    assert sm.calls["approve"] == [("R", "Roadmap_M1_M1.2_Directive.md")]


def test_a_step_whose_needs_are_unmet_is_not_picked(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", title="blocked one", value=5, needs=["M1.9"]),
        step("M1.2", title="ready one", value=1),
        step("M1.9", title="other", status="pending")])))
    sm = seams(tmp_path)
    run_propel(st, sm)
    # M1.1's need is not done, so the ready M1.2 wins even at lower value
    assert sm.calls["approve"] == [("R", "Roadmap_M1_M1.2_Directive.md")]


def test_a_paused_dispatch_still_checks_but_creates_nothing(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", title="m",
        exits=('file: marker.txt',), steps=[step("M1.1", status="done")])),
        {"marker.txt": "x"})
    sm = seams(tmp_path, dispatch_ok=False)
    out = run_propel(st, sm)
    assert out["advanced"]                                    # exit check still ran
    assert out["created"] == [] and sm.calls["approve"] == []


# --------------------------------------------------------------------------- circuit breaker


def _blocked_directive(root, name, blocks=2):
    log = ["2026-09-22 08:00 · agentflow-tick · none → Queued — made"]
    for i in range(blocks):
        log.append(f"2026-09-22 08:3{i} · dispatcher · Approved → In progress — dispatched")
        log.append(f"2026-09-22 08:4{i} · agentflow-tick · In progress → Blocked — died")
    return write_directive(root, name, "Blocked", log=log)


def test_a_step_blocked_twice_is_circuit_broken(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md")])))
    _blocked_directive(root, "Roadmap_M1_M1.1_Directive.md")
    sm = seams(tmp_path)
    run_propel(st, sm)
    s = roadmap_steps(root)["M1.1"]
    assert s.status == "pending" and s.directive == ""
    rec = state_json(st)["repos"]["R"]["steps"]["M1.1"]
    assert rec.get("circuit") is True and rec.get("note")
    assert outcomes(st)[-1]["result"] == "circuit-broken"


def test_a_step_queued_more_than_three_days_is_circuit_broken(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md")])))
    write_directive(root, "Roadmap_M1_M1.1_Directive.md", "Queued",
                    log=("2026-09-18 09:00 · agentflow-tick · none → Queued — made",))
    sm = seams(tmp_path)
    run_propel(st, sm)
    s = roadmap_steps(root)["M1.1"]
    assert s.status == "pending" and s.directive == ""
    assert outcomes(st)[-1]["result"] == "circuit-broken"


def test_a_circuit_broken_step_is_never_redispatched(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md")])))
    _blocked_directive(root, "Roadmap_M1_M1.1_Directive.md")
    sm = seams(tmp_path)
    run_propel(st, sm)
    run_propel(st, sm, NOW + timedelta(hours=1))
    new_files = [p.name for p in (root / "docs" / "directives").glob("Roadmap_M1*")]
    assert new_files == ["Roadmap_M1_M1.1_Directive.md"]      # no retry directive


def test_two_circuit_broken_steps_block_the_milestone(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", title="fragile",
        exits=('file: missing.txt',), steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md"),
        step("M1.2", status="queued", directive="Roadmap_M1_M1.2_Directive.md")])))
    _blocked_directive(root, "Roadmap_M1_M1.1_Directive.md")
    _blocked_directive(root, "Roadmap_M1_M1.2_Directive.md")
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert {m.id: m.status for m in roadmap.load(root).milestones}["M1"] == "blocked"
    assert any("blocked" in w for w in out["waiting"])
    assert any("blocked" in n for n in sm.notes)


# --------------------------------------------------------------------------- re-plan


def test_a_stale_roadmap_gets_one_replan_directive(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(
        milestone("M1", exits=('file: missing.txt',), steps=[step("M1.1")]),
        reviewed='"2026-08-01"'))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    path = root / "docs" / "directives" / "Roadmap_Replan_2026-09-22_Directive.md"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    state = qb.parse(text)
    assert state.status == "Queued" and state.assigned_to == "devin"
    assert state.policy is None                               # never auto-approved
    assert sm.calls["approve"] == []
    assert "status: draft" in text and "reviewed" in text and "stop_if" in text
    assert any("re-plan" in w or "replan" in w for w in out["waiting"])
    run_propel(st, sm, NOW + timedelta(hours=1))              # same day: still one
    assert len(list((root / "docs" / "directives").glob("Roadmap_Replan_*"))) == 1


def test_a_milestone_with_no_dispatchable_step_gets_a_replan(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=('file: missing.txt',), steps=[
        step("M1.1", size="L")])))
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert (root / "docs" / "directives" / "Roadmap_Replan_2026-09-22_Directive.md").is_file()
    assert any("needs splitting" in w for w in out["waiting"])


# --------------------------------------------------------------------------- outcome ledger


def test_one_outcome_line_per_finished_step(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md"),
        step("M1.2", status="queued", directive="Roadmap_M1_M1.2_Directive.md", kind="fix"),
        step("M1.3", status="queued", directive="Roadmap_M1_M1.3_Directive.md")])),
        {"marker.txt": "x"})
    write_directive(root, "Roadmap_M1_M1.1_Directive.md", "Done")       # accept passes -> merged
    write_directive(root, "Roadmap_M1_M1.2_Directive.md", "Done")       # accept fails -> failed-accept
    _blocked_directive(root, "Roadmap_M1_M1.3_Directive.md")            # -> circuit-broken

    def run_router(command, cwd, timeout):
        return (1, "2 failed") if "fake" in command else (0, "10 passed")
    # M1.2's accept is a failing test; M1.1's accept is a file that exists
    root2 = root  # keep name clear
    sm = seams(tmp_path, run=(1, "===== 4 passed, 2 failed in 1s ====="))
    # give M1.2 a failing test accept by rewriting the roadmap
    (root2 / "docs" / "ROADMAP.md").write_text(rm_block(milestone("M1", steps=[
        step("M1.1", status="queued", directive="Roadmap_M1_M1.1_Directive.md"),
        step("M1.2", status="queued", directive="Roadmap_M1_M1.2_Directive.md",
             kind="fix", accept=('test: "fake suite"',)),
        step("M1.3", status="queued", directive="Roadmap_M1_M1.3_Directive.md")])),
        encoding="utf-8")
    run_propel(st, sm)
    results = [o["result"] for o in outcomes(st)]
    assert sorted(results) == ["circuit-broken", "failed-accept", "merged"]
    for line in outcomes(st):
        assert set(line) >= {"repo", "step", "kind", "size", "agent", "result", "minutes"}


def test_stats_reports_success_rates_by_kind_and_agent(tmp_path):
    st = settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    lines = [
        {"repo": "R", "step": "M1.1", "kind": "tests", "size": "S", "agent": "devin",
         "result": "merged", "minutes": 30},
        {"repo": "R", "step": "M1.2", "kind": "tests", "size": "S", "agent": "devin",
         "result": "failed-accept", "minutes": 40},
        {"repo": "R", "step": "M1.3", "kind": "fix", "size": "M", "agent": "claude",
         "result": "circuit-broken", "minutes": 90},
    ]
    (st.state_dir / "propel_outcomes.jsonl").write_text(
        "\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")
    text = propel.stats_text(st.state_dir)
    assert "tests" in text and "1/2" in text and "50%" in text
    assert "fix" in text and "0/1" in text
    assert "devin" in text and "claude" in text


# --------------------------------------------------------------------------- hyper-focus cadence


def checked_at(st, name):
    return state_json(st)["repos"][name].get("checked_at")


def stamp(t):
    return t.isoformat(timespec="seconds")


def test_the_default_focus_cadence_is_four_hours(tmp_path):
    st = settings(tmp_path)
    cfg = propel._cfg(st)
    assert cfg["check_hours"] == 24.0 and cfg["focus_check_hours"] == 4.0


def test_a_hyper_family_repo_rechecks_on_the_fast_cadence(tmp_path):
    """hyper + in-family -> focus_check_hours; the same-milestone sibling repo
    outside the family keeps check_every_hours (spec §2.4)."""
    st = settings(tmp_path, board=board_yaml(
        ("R", "active"), ("O", "active"), focus="R"))
    for name in ("R", "O"):
        repo(tmp_path, name, rm_block(milestone(
            "M1", exits=('file: missing.txt',), steps=[step("M1.1")])))
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    sm = seams(tmp_path)
    run_propel(st, sm, NOW)
    assert checked_at(st, "R") == stamp(NOW) == checked_at(st, "O")
    run_propel(st, sm, NOW + timedelta(hours=3))               # inside both gates
    assert checked_at(st, "R") == stamp(NOW)
    run_propel(st, sm, NOW + timedelta(hours=5))               # R's 4h gate opened
    assert checked_at(st, "R") == stamp(NOW + timedelta(hours=5))
    assert checked_at(st, "O") == stamp(NOW)                   # O waits for 24h
    run_propel(st, sm, NOW + timedelta(hours=25))
    assert checked_at(st, "O") == stamp(NOW + timedelta(hours=25))


def test_the_fast_cadence_is_configurable(tmp_path):
    st = settings(tmp_path,
                  propel_cfg={"enabled": True, "focus_check_hours": 1},
                  board=board_yaml(("R", "active"), focus="R"))
    repo(tmp_path, "R", rm_block(milestone(
        "M1", exits=('file: missing.txt',), steps=[step("M1.1")])))
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    sm = seams(tmp_path)
    run_propel(st, sm, NOW)
    run_propel(st, sm, NOW + timedelta(hours=2))
    assert checked_at(st, "R") == stamp(NOW + timedelta(hours=2))


def test_a_hard_focus_keeps_the_normal_cadence(tmp_path):
    """Below hyper nothing speeds up: hard holds admission but checks stay on
    check_every_hours."""
    st = settings(tmp_path, board=board_yaml(("R", "active"), focus="R"))
    repo(tmp_path, "R", rm_block(milestone(
        "M1", exits=('file: missing.txt',), steps=[step("M1.1")])))
    focus_state.set_level(st, "hard", set_by="test", now=NOW)
    sm = seams(tmp_path)
    run_propel(st, sm, NOW)
    run_propel(st, sm, NOW + timedelta(hours=5))
    assert checked_at(st, "R") == stamp(NOW)
    run_propel(st, sm, NOW + timedelta(hours=25))
    assert checked_at(st, "R") == stamp(NOW + timedelta(hours=25))


def test_sync_has_no_cadence_gate_of_its_own(tmp_path):
    """_sync runs on every pass: a directive going Done is merged on the very
    next tick even while the exit-check cadence still has the milestone cached."""
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone(
        "M1", exits=('file: missing.txt',),
        steps=[step("M1.1", status="queued",
                    directive="Roadmap_M1_M1.1_Directive.md",
                    accept=("file: marker.txt",))])),
        {"marker.txt": "x"})
    write_directive(root, "Roadmap_M1_M1.1_Directive.md", "In progress")
    sm = seams(tmp_path)
    run_propel(st, sm, NOW)
    assert checked_at(st, "R") == stamp(NOW)                   # the check ran once
    write_directive(root, "Roadmap_M1_M1.1_Directive.md", "Done")
    run_propel(st, sm, NOW + timedelta(minutes=1))             # inside the 24h gate
    assert checked_at(st, "R") == stamp(NOW)                   # exit check: still cached
    assert outcomes(st)[-1]["result"] == "merged"              # _sync ran anyway


# --------------------------------------------------------------------------- drop to soft


def test_closing_the_focused_projects_roadmap_drops_hyper_to_soft(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active"), focus="R"))
    repo(tmp_path, "R", rm_block(milestone(
        "M1", exits=('file: marker.txt',), steps=[step("M1.1", status="done")])),
        {"marker.txt": "x"})
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    sm = seams(tmp_path)
    out = run_propel(st, sm, NOW)
    assert out["advanced"]                                     # the last milestone closed
    assert focus_state.current(st, NOW) == "soft"
    assert not (st.state_dir / "focus.json").exists()


def test_a_non_family_repos_roadmap_closing_keeps_the_level(tmp_path):
    """Only the focused project's finish drops the level; another repo's last
    milestone is just its own roadmap ending."""
    st = settings(tmp_path, board=board_yaml(
        ("F", "active"), ("O", "active"), focus="F"))
    repo(tmp_path, "O", rm_block(milestone(
        "M1", exits=('file: marker.txt',), steps=[step("M1.1")])),
        {"marker.txt": "x"})
    repo(tmp_path, "F", rm_block(milestone(
        "M1", exits=('file: missing.txt',), steps=[step("M1.1")])))
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    sm = seams(tmp_path)
    run_propel(st, sm, NOW)
    assert focus_state.current(st, NOW) == "hyper"


def test_a_drop_to_soft_failure_never_breaks_the_exit_check(tmp_path, monkeypatch):
    st = settings(tmp_path, board=board_yaml(("R", "active"), focus="R"))
    root = repo(tmp_path, "R", rm_block(milestone(
        "M1", exits=('file: marker.txt',), steps=[step("M1.1", status="done")])),
        {"marker.txt": "x"})
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    monkeypatch.setattr(focus_state, "drop_to_soft",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    sm = seams(tmp_path)
    out = run_propel(st, sm, NOW)
    assert out["advanced"]                                     # milestone still closed
    assert roadmap.load(root).milestones[0].status == "done"
    assert (st.state_dir / "focus.json").exists()              # the record survived


def test_drop_to_soft_fires_once_on_the_closing_pass_only(tmp_path, monkeypatch):
    st = settings(tmp_path, board=board_yaml(("R", "active"), focus="R"))
    repo(tmp_path, "R", rm_block(milestone(
        "M1", exits=('file: marker.txt',), steps=[step("M1.1", status="done")])),
        {"marker.txt": "x"})
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    calls = []
    real = focus_state.drop_to_soft
    monkeypatch.setattr(focus_state, "drop_to_soft",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    sm = seams(tmp_path)
    run_propel(st, sm, NOW)
    run_propel(st, sm, NOW + timedelta(hours=1))
    run_propel(st, sm, NOW + timedelta(hours=25))              # even past the check gate
    assert calls == [1]                                        # the close, never again


def test_a_missing_focus_state_module_keeps_the_normal_cadence(tmp_path, monkeypatch):
    """Fail-soft on an absent sibling directive: ImportError on the lazy import
    means every repo keeps check_every_hours - the pass still runs."""
    import sys
    import agentflow_loop
    st = settings(tmp_path, board=board_yaml(("R", "active"), focus="R"))
    repo(tmp_path, "R", rm_block(milestone(
        "M1", exits=('file: missing.txt',), steps=[step("M1.1")])))
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    monkeypatch.delattr(agentflow_loop, "focus_state")         # package attr first...
    monkeypatch.setitem(sys.modules, "agentflow_loop.focus_state", None)  # ...then the import
                                                         # sentinel -> ImportError
    sm = seams(tmp_path)
    run_propel(st, sm, NOW)
    run_propel(st, sm, NOW + timedelta(hours=5))               # hyper is invisible -> 24h
    assert checked_at(st, "R") == stamp(NOW)


# ---------------------------------------------------------------------- children
#
# A declared child (docs/children.json, spec C1-C6) is its own propelled unit:
# addressed `Repo/child-id`, its own ROADMAP.md under the child's path (or
# docs_path), one open step per child, the family's open steps capped by
# `[propel] max_open_per_repo`. The board's `children` module (M6.1) is merged,
# so propel reads the real docs/children.json - sorted by id, so `coral` runs
# its pass ahead of `shoal` regardless of declaration order.

SHOAL_JSON = ('[{"id": "shoal", "path": "games/shoal", "label": "Shoal demo"}]')
TWO_KID_JSON = ('[{"id": "shoal", "path": "games/shoal", "label": "Shoal demo"},'
                ' {"id": "coral", "path": "games/coral", "label": "Coral demo"}]')


def child_rm(title="the step"):
    """A one-milestone approved roadmap whose exit never holds - the active
    milestone stays active and its next step dispatches."""
    return rm_block(milestone("M1", exits=('file: missing.txt',),
                              steps=[step("M1.1", title=title)]))


def test_an_approved_child_roadmap_dispatches_a_repo_child_step(tmp_path):
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", child_rm(),
                {"docs/children.json": SHOAL_JSON,
                 "games/shoal/ROADMAP.md": child_rm("shoal step")})
    sm = seams(tmp_path)
    out = run_propel(st, sm)

    assert out["created"] == ["R/Roadmap_M1_M1.1_Directive.md",
                              "R/shoal/Roadmap_shoal_M1_M1.1_Directive.md"]
    path = root / "docs" / "directives" / "Roadmap_shoal_M1_M1.1_Directive.md"
    assert "# R/shoal: shoal step" in path.read_text(encoding="utf-8")
    # approve addresses the file by its repo folder - the Repo/child address is
    # carried by the filename and the step record.
    assert sm.calls["approve"] == [("R", "Roadmap_M1_M1.1_Directive.md"),
                                   ("R", "Roadmap_shoal_M1_M1.1_Directive.md")]
    child_state = state_json(st)["repos"]["R/shoal"]
    assert child_state["steps"]["M1.1"]["milestone"] == "M1"
    text = (root / "games" / "shoal" / "ROADMAP.md").read_text(encoding="utf-8")
    assert "status: queued" in text and "Roadmap_shoal_M1_M1.1_Directive.md" in text
    assert any("games/shoal/ROADMAP.md" in c for c in sm.calls["git"])


def test_the_open_step_ceiling_caps_the_repo_family(tmp_path):
    """max_open_per_repo bounds the whole family - repo plus children - at 2 by
    default, so a repo of children cannot fill the queue."""
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    repo(tmp_path, "R", child_rm(),
         {"docs/children.json": TWO_KID_JSON,
          "games/shoal/ROADMAP.md": child_rm(),
          "games/coral/ROADMAP.md": child_rm()})
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    # children.load sorts by id: coral's pass runs before shoal's and takes the
    # family's second open slot.
    assert out["created"] == ["R/Roadmap_M1_M1.1_Directive.md",
                              "R/coral/Roadmap_coral_M1_M1.1_Directive.md"]
    assert any("R/shoal" in s and "ceiling" in s for s in out["skipped"])


def test_max_open_per_repo_is_configurable(tmp_path):
    st = settings(tmp_path, propel_cfg={"enabled": True, "max_open_per_repo": 3},
                  board=board_yaml(("R", "active")))
    repo(tmp_path, "R", child_rm(),
         {"docs/children.json": TWO_KID_JSON,
          "games/shoal/ROADMAP.md": child_rm(),
          "games/coral/ROADMAP.md": child_rm()})
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert len(out["created"]) == 3


def test_a_zero_hour_child_is_skipped(tmp_path):
    """Caps multiply down (C4): the child's effective direction says 0 h/week -
    the parent's answer here, inherited until M6.2's merge lands."""
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    repo(tmp_path, "R", child_rm(),
         {"docs/children.json": SHOAL_JSON,
          "docs/DIRECTION.md": "# Direction\n\n```yaml direction\n"
                               'version: 1\nhours_per_week: "0"\n```\n',
          "games/shoal/ROADMAP.md": child_rm()})
    sm = seams(tmp_path)
    out = run_propel(st, sm)
    assert any("R/shoal: direction allows 0 h/week" in s for s in out["skipped"])
    assert not any("shoal" in c for c in out["created"])
    assert out["created"] == ["R/Roadmap_M1_M1.1_Directive.md"]


def test_a_high_stakes_child_is_never_auto_approved(tmp_path):
    """stakes: high caps the child down (C4): its step still becomes a Queued
    directive but carries no Policy row and is never policy-approved."""
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", child_rm(),
                {"docs/children.json": SHOAL_JSON,
                 "docs/DIRECTION.md": "# Direction\n\n```yaml direction\n"
                                      "version: 1\nstakes: high\n```\n",
                 "games/shoal/ROADMAP.md": child_rm()})
    sm = seams(tmp_path)
    out = run_propel(st, sm)

    assert "R/shoal/Roadmap_shoal_M1_M1.1_Directive.md" in out["created"]
    path = root / "docs" / "directives" / "Roadmap_shoal_M1_M1.1_Directive.md"
    assert qb.parse(path.read_text(encoding="utf-8")).policy is None
    assert sm.calls["approve"] == [("R", "Roadmap_M1_M1.1_Directive.md")]
    assert any("R/shoal" in s for s in out["waiting"])


def test_child_exit_checks_run_against_the_child_path(tmp_path):
    """A child's `file:` exit is measured in its own root - marker.txt inside
    games/shoal, never the repo root (C5: the child path scopes the work)."""
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    child = rm_block(
        milestone("M1", exits=('file: marker.txt',), steps=[]),
        milestone("M2", status="pending", exits=('file: missing.txt',),
                  steps=[step("M2.1")]))
    root = repo(tmp_path, "R", child_rm(),
                {"docs/children.json": SHOAL_JSON,
                 "games/shoal/ROADMAP.md": child,
                 "games/shoal/marker.txt": "x"})
    sm = seams(tmp_path)
    out = run_propel(st, sm)

    assert any(a.startswith("R/shoal: milestone M1 done") for a in out["advanced"])
    text = (root / "games" / "shoal" / "ROADMAP.md").read_text(encoding="utf-8")
    data, _ = roadmap._load_block(text)
    by_id = {m["id"]: m for m in data["milestones"]}
    assert by_id["M1"]["status"] == "done" and by_id["M2"]["status"] == "active"
    assert any("games/shoal/ROADMAP.md" in c for c in commits(sm))


def test_a_child_docs_path_holds_its_roadmap(tmp_path):
    """docs_path is where the child's docs live (C2): the roadmap is read and
    written there while the directive still lands in the repo's docs."""
    kids = ('[{"id": "shoal", "path": "games/shoal", "label": "Shoal demo",'
            ' "docs_path": "docs/demos/shoal"}]')
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", child_rm(),
                {"docs/children.json": kids,
                 "docs/demos/shoal/ROADMAP.md": child_rm()})
    sm = seams(tmp_path)
    out = run_propel(st, sm)

    assert "R/shoal/Roadmap_shoal_M1_M1.1_Directive.md" in out["created"]
    assert any("docs/demos/shoal/ROADMAP.md" in c for c in sm.calls["git"])
    assert (root / "docs" / "directives" / "Roadmap_shoal_M1_M1.1_Directive.md").is_file()


def test_create_false_is_the_sync_half_only(tmp_path):
    """Flow_Tail_Guarantee: run(create=False) syncs and checks exits but never
    creates, approves or re-plans; the default (create=True) is unchanged."""
    st = settings(tmp_path, board=board_yaml(("R", "active")))
    root = repo(tmp_path, "R", rm_block(milestone("M1", exits=("file: missing.txt",), steps=[
        step("M1.1", title="write the tests", kind="tests", size="S",
             accept=('test: "uv run pytest -q"',))])))
    sm = seams(tmp_path)
    out = propel.run(st, NOW, sm, create=False)
    assert out["created"] == [] and sm.calls["approve"] == []
    assert not (root / "docs" / "directives" / "Roadmap_M1_M1.1_Directive.md").exists()
    out = propel.run(st, NOW, sm)
    assert out["created"] == ["R/Roadmap_M1_M1.1_Directive.md"]
