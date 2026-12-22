"""The pipeline runner: the real `directive` pipeline driven through a real queue repo (children
spawned by service.create), with the command step's shell faked."""

import dataclasses
import subprocess

import pytest

from agentflow_loop import decisions, pipeline_runner as pr
from directive_queue_mcp import config as qconfig
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import scanner, store


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e.invalid",
                    *args], check=True, capture_output=True, text=True)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    for name in ("AGENTFLOW_CONFIG", "DQ_ACTOR", "AGENTFLOW_DISPATCHED"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "ws" / "DemoRepo"
    (root / "docs" / "directives").mkdir(parents=True)
    git(tmp_path, "init", "-q", "-b", "main", str(root))
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(root, "remote", "add", "origin", str(bare))
    git(root, "push", "-q", "-u", "origin", "main")
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", root.parent)
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset())
    return root


def parent(ws, pipeline="directive", status="In progress", name="Ship_Thing_Directive.md"):
    path = ws / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    st = qb.QueueState(status, "claude", log=("2026-09-24 20:00 · robert-claude · Approved → "
                                              "In progress — go",), pipeline=pipeline)
    path.write_text("# Ship the thing\n\nBuild it.\n\n" + qb.render(st) + "\n", encoding="utf-8")
    git(ws, "add", ".")
    git(ws, "commit", "-q", "-m", "parent")
    git(ws, "push", "-q")
    return path


class Shell:
    def __init__(self, *results):
        self.results, self.ran = list(results), []

    def __call__(self, cmd, cwd):
        self.ran.append(cmd)
        return self.results.pop(0)


def seams(shell=None):
    s = pr.default_seams()
    s.run = shell or Shell()
    return s


def set_child(ws, name, status, branch=None):
    """Move a child as its own run and Robert would (hand-written here: no dispatch)."""
    path = ws / "docs" / "directives" / name
    text = path.read_text(encoding="utf-8")
    st = qb.parse(text)
    st = dataclasses.replace(st, status=status, branch=branch or st.branch)
    path.write_text(qb.splice(text, st), encoding="utf-8")


def children(ws, parent_name):
    return sorted(p.name for p in scanner.discover_directive_files(ws)
                  if store.read_state(p).parent == parent_name)


def test_the_directive_pipeline_runs_step_by_step_through_the_queue(ws):
    p = parent(ws)
    shell = Shell((1, "NOT SAFE: 1 failed"), (0, "safe-merge: verified abc123 - 10 passed"))
    s = seams(shell)
    out = pr.beat(s)
    assert "build: spawned" in out[0] and "approve it to start" in out[0]
    [build] = children(ws, p.name)
    child = store.read_state(ws / "docs" / "directives" / build)
    assert (child.status, child.agent_type, child.assigned_to, child.parent) == \
        ("Queued", "builder", "claude", p.name)
    assert child.policy == "subtask:build"            # a declared child, the queue's own stamp
    assert f"→ {build}" in p.read_text(encoding="utf-8")   # its checklist line ticked off
    assert pr.beat(s) == []                           # a Queued child: nothing to do yet

    set_child(ws, build, "Review", "directive/ship-thing")
    assert "build done" in pr.beat(s)[0]              # the check step takes branch_pushed
    out = pr.beat(s)
    assert shell.ran == ["uv run agentflow verify directive/ship-thing"]
    assert "back to build (1/1)" in out[0]            # builder loop.retries = 1
    out = pr.beat(s)
    assert "build: spawned" in out[0]
    rebuild = [c for c in children(ws, p.name) if c != build][0]
    assert "round 2" in store.read_state(ws / "docs" / "directives" / rebuild).log[0] or \
        "round_2" in rebuild
    set_child(ws, rebuild, "Review", "directive/ship-thing-2")
    pr.beat(s)
    assert "check passed: safe-merge" in pr.beat(s)[0]
    assert shell.ran[-1] == "uv run agentflow verify directive/ship-thing-2"

    out = pr.beat(s)                                  # review: a reviewer child
    review = [c for c in children(ws, p.name) if c not in (build, rebuild)][0]
    review_st = store.read_state(ws / "docs" / "directives" / review)
    assert review_st.agent_type == "reviewer"
    assert review_st.assigned_to == "devin"           # read-only roles run devin-first
    set_child(ws, review, "Done")
    assert "review done" in pr.beat(s)[0]

    assert "merge waits on a person" in pr.beat(s)[0]
    info = scanner.parse_directive("DemoRepo", p)
    rows = decisions.pending([info])
    assert rows and rows[0]["waiting_on"] == ("you: pipeline step merge",)
    text = decisions.render([decisions.Decision(1, "DemoRepo", p.name, "Ship the thing",
                                                "In progress", None, rows[0]["waiting_on"])])
    assert f"agentflow pipeline done {p.name} merge" in text
    assert pr.beat(s) == []                           # waiting says so once
    assert "recorded done" in pr.mark_done(p.name, "merge", "robert-claude", s)
    assert pr.beat(s)[0].endswith("complete")
    assert pr.beat(s) == [] and pr.waiting_step(store.read_state(p).log) is None
    assert "complete" in pr.status_lines(s)[0]


def test_a_check_that_fails_past_its_retries_blocks_the_parent(ws):
    p = parent(ws)
    s = seams(Shell((1, "NOT SAFE: a"), (1, "NOT SAFE: b")))
    pr.beat(s)
    set_child(ws, children(ws, p.name)[0], "Review", "directive/a")
    pr.beat(s)
    pr.beat(s)                                        # fails -> back to build (1/1)
    pr.beat(s)
    second = [c for c in children(ws, p.name)][-1]
    set_child(ws, second, "Review", "directive/b")
    pr.beat(s)
    out = pr.beat(s)                                  # fails again: retries spent
    assert "blocked - pipeline check failed: NOT SAFE: b" in out[0]
    assert store.read_state(p).status == "Blocked"
    assert pr.beat(s) == []                           # a Blocked parent is not advanced


def test_unknown_pipelines_block_and_other_parents_are_left_alone(ws):
    bad = parent(ws, pipeline="nonesuch", name="Bad_Directive.md")
    queued = parent(ws, status="Queued", name="Later_Directive.md")
    out = pr.beat(seams())
    assert out == [f"DemoRepo/{bad.name}: blocked - pipeline 'nonesuch' is not in the catalog"]
    assert store.read_state(bad).status == "Blocked"
    assert store.read_state(queued).status == "Queued" and children(ws, queued.name) == []


def test_a_nested_pipeline_parent_is_named_by_its_queue_name(ws):
    """The rebuild/ row is a queue row like any other: the beat names it
    rebuild/Nested_Directive.md, and its block writes land on that file."""
    p = parent(ws, pipeline="nonesuch", name="rebuild/Nested_Directive.md")
    out = pr.beat(seams())
    assert out == ["DemoRepo/rebuild/Nested_Directive.md: blocked - "
                   "pipeline 'nonesuch' is not in the catalog"]
    assert store.read_state(p).status == "Blocked"


def test_mark_done_fails_closed_on_an_ambiguous_bare_parent(ws):
    parent(ws, status="In progress", name="Twin_Directive.md")
    parent(ws, status="In progress", name="rebuild/Twin_Directive.md")
    out = pr.mark_done("Twin_Directive.md", "merge", "robert-claude", seams())
    assert "ambiguous" in out and "rebuild/Twin_Directive.md" in out


def test_mark_done_addresses_a_nested_parent_by_queue_name(ws):
    parent(ws, status="In progress", name="Twin_Directive.md")
    parent(ws, status="In progress", name="rebuild/Twin_Directive.md")
    out = pr.mark_done("rebuild/Twin_Directive.md", "merge", "robert-claude", seams())
    assert "not waiting on a person" in out


def test_a_protected_repo_is_never_read(ws, monkeypatch):
    parent(ws)
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    assert pr.beat(seams()) == []


def test_log_lines_replay_into_state():
    steps = [type("S", (), {"id": i})() for i in ("build", "check", "review")]
    log = ["t · pipeline-runner · pipeline build: spawned A_Directive.md",
           "t · pipeline-runner · pipeline build: done directive/x",
           "t · pipeline-runner · pipeline check: failed - NOT SAFE: 2 failed",
           "t · pipeline-runner · pipeline build: retry - check failed: NOT SAFE",
           "t · pipeline-runner · pipeline build: spawned B_Directive.md"]
    run = pr.replay(log, steps)
    assert run.retries == {"build": 1} and run.child == {"build": "B_Directive.md"}
    assert run.state == {"build": ("spawned", "B_Directive.md", "")}
    run = pr.replay(log[:3], steps)
    assert run.state["check"] == ("failed", "", "NOT SAFE: 2 failed")
    run = pr.replay(log[:3] + ["t · robert-claude · Blocked → Queued — retry"], steps)
    assert "check" not in run.state                   # unblocked: the failed step runs again
    assert pr.waiting_step(["t · x · pipeline merge: waiting - on a person"]) == "merge"
    assert pr.waiting_step(["t · x · pipeline merge: waiting - on a person",
                            "t · x · pipeline merge: done - by robert-claude"]) is None


def test_approving_a_pipeline_parent_launches_nothing_and_the_runner_takes_it(ws, monkeypatch):
    from directive_queue_mcp import service
    monkeypatch.setattr(service, "admission", type("A", (), {"hold": staticmethod(lambda a: None)}))
    # The lint gate is not what this test is about: the parent() fixture's body is
    # deliberately minimal, so the gate is stubbed exactly as tests_queue's
    # conftest stubs it for its own minimal fixtures.
    monkeypatch.setattr(service, "_lint_error", lambda info, state: None)
    p = parent(ws, status="Queued", name="Piped_Directive.md")
    out = service.approve("DemoRepo", p.name, actor="robert-claude")
    assert out.get("pipeline") == "directive", out
    st = store.read_state(p)
    assert st.status == "In progress" and st.branch is None      # no worktree, no run
    assert "the pipeline runner drives it" in st.log[-1]
    assert "build: spawned" in pr.beat(seams())[0]


def test_the_pulse_level_spawns_the_beat_and_is_opt_in():
    from datetime import datetime
    from types import SimpleNamespace

    from agentflow_loop import config, levels
    spawned = []
    out = levels.pipelines(None, {}, datetime(2026, 9, 24),
                           SimpleNamespace(spawn_pipelines=lambda: spawned.append(1)))
    assert out == {"spawned": True} and spawned == [1]
    assert "pipelines" in levels.LEVELS and "pipelines" in config.PULSE_LEVELS
    assert "pipelines" not in config.Pulse().levels and config.Pulse().pipelines_minutes == (5, 5)


def test_the_pipeline_row_round_trips_and_survives_status_writes(ws):
    p = parent(ws, status="Queued", name="Row_Directive.md")
    assert "| Pipeline | directive |" in p.read_text(encoding="utf-8")
    st = store.read_state(p)
    assert st.pipeline == "directive"
    text = qb.apply(p.read_text(encoding="utf-8"), "Approved", "robert-claude", "2026-09-24 20:30")
    assert qb.parse(text).pipeline == "directive"


def test_add_checklist_line_ignores_a_prose_mention_of_the_marker(tmp_path):
    """2026-09-27: _add_checklist_line's own `text.find(qb.START)` was a plain substring
    search, the same bug class the queue_block/order_file anchoring fix covers elsewhere -
    a prose mention of the marker (e.g. quoted in backticks) matched before the real block,
    and the new '## Sub-tasks' section landed at that prose position instead of directly
    ahead of the real queue block. Fixed by searching with qb.block_pattern() instead."""
    path = tmp_path / "Ship_Thing_Directive.md"
    prose = (
        "# Ship the thing\n\n"
        "## Notes\n\nThe queue block is delimited by `<!-- queue:start -->`/"
        "`<!-- queue:end -->`.\n\n"
        "## Scope\n\nBuild it and keep this sentence.\n\n"
    )
    block = qb.render(qb.QueueState("In progress", "claude"))
    path.write_text(prose + block + "\n", encoding="utf-8")

    pr._add_checklist_line(path, "- [ ] build | claude |")

    out = path.read_text(encoding="utf-8")
    assert out == prose + "## Sub-tasks\n\n- [ ] build | claude |\n\n" + block + "\n"
    assert qb.parse(out).status == "In progress"          # the real block, untouched
