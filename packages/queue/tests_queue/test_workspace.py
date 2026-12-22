"""Tests for directive_queue_mcp.workspace - the excluded-shape lane, the
enrollment assessment/plan, and the existing-work sweep."""

from __future__ import annotations

import json

from directive_queue_mcp import workspace


def _mk_repo(root, name, *, pyproject=False, agents=None, tests=False,
             git_config=None):
    d = root / name
    d.mkdir()
    (d / ".git").mkdir()
    if pyproject:
        (d / "pyproject.toml").write_text("[project]\nname='x'\n")
    if agents is not None:
        (d / "AGENTS.md").write_text(agents)
    if tests:
        (d / "tests").mkdir()
    if git_config is not None:
        (d / ".git" / "config").write_text(git_config)
    return d


def test_repo_excluded_inventory_classifies(tmp_path):
    repo = _mk_repo(tmp_path, "RealRepo", pyproject=True)
    # linked worktree: .git file pointing into the real repo's worktrees dir
    wt = tmp_path / "RealRepo-feat"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {repo}/.git/worktrees/RealRepo-feat\n")
    clone = tmp_path / "agentflow-verify-abc123"
    clone.mkdir()
    (clone / ".git").mkdir()
    (tmp_path / "agentflow-verify-abc123.janitor.json").write_text(
        json.dumps({"repo": "RealRepo"}))
    scratch = tmp_path / "_scratch"
    scratch.mkdir()
    infra = tmp_path / ".worktrees"
    infra.mkdir()
    plain = tmp_path / "loose-docs"
    plain.mkdir()

    git_calls = []

    def fake_git(path, *args):
        git_calls.append((path, args))
        return (0, " M file\n") if "status" in args else (0, "")

    rows = workspace.excluded_inventory(tmp_path, git=fake_git, ignore=())
    by_name = {r.name: r for r in rows}
    assert by_name["RealRepo-feat"].kind == "linked-worktree"
    assert by_name["RealRepo-feat"].owner == "RealRepo"
    assert by_name["agentflow-verify-abc123"].kind == "verify-clone"
    assert by_name["agentflow-verify-abc123"].owner == "RealRepo"
    assert by_name["_scratch"].kind == "scratch"
    assert by_name[".worktrees"].kind == "infra"
    assert by_name["loose-docs"].kind == "non-repo"
    assert "RealRepo" not in by_name                    # discovered, not excluded
    assert by_name["agentflow-verify-abc123"].dirty is True
    assert by_name["_scratch"].dirty is None            # no .git, nothing to probe


def test_repo_excluded_line_counts_kinds(tmp_path):
    _mk_repo(tmp_path, "RealRepo", pyproject=True)
    (tmp_path / "agentflow-verify-x").mkdir()
    (tmp_path / "agentflow-verify-x" / ".git").mkdir()
    (tmp_path / "_scratch").mkdir()
    assert workspace.excluded_line(tmp_path) == (
        "workspace-excluded-dirs: 2 dirs (1 scratch, 1 verify-clone)")
    empty = tmp_path / "clean"
    empty.mkdir()
    _mk_repo(empty, "OnlyRepo", pyproject=True)
    assert workspace.excluded_line(empty) is None


def test_repo_assess_reads_files_only(tmp_path):
    agents = "# Repo\n\nVerify command: uv run pytest -q tests\n"
    repo = _mk_repo(tmp_path, "Assessed", pyproject=True, agents=agents,
                    tests=True)
    (repo / ".env").write_text("SECRET=x")
    (repo / "credentials").mkdir()

    def fake_git(path, *args):
        if args[0] == "log":
            return 0, "2026-11-19T10:00:00+00:00\n"
        return 0, ""

    a = workspace.assess_repo(repo, git=fake_git)
    assert a["name"] == "Assessed"
    assert a["language"] == "python"
    assert a["has_tests"] and a["has_agents_md"]
    assert a["verify_command"] == "uv run pytest -q tests"
    assert a["verify_source"] == "AGENTS.md Verify command"
    assert set(a["secrets_signals"]) == {".env", "credentials"}
    assert a["last_commit"] == "2026-11-19T10:00:00+00:00"


def test_repo_assess_resolves_check_then_default(tmp_path):
    cfg = "[core]\n\tbare = false\n[agentflow]\n\tcheck = npm test\n"
    repo = _mk_repo(tmp_path, "Checked", git_config=cfg)
    assert workspace.assess_repo(repo)["verify_source"] == "agentflow.check"
    plain = _mk_repo(tmp_path, "Plain", pyproject=True)
    a = workspace.assess_repo(plain)
    assert a["verify_command"] == "uv run pytest -q"
    assert a["verify_source"] == "pyproject/pytest.ini default"
    bare = _mk_repo(tmp_path, "Bare")
    assert workspace.assess_repo(bare)["verify_resolvable"] is False


def test_repo_enrollment_plan_proposes_missing_contract(tmp_path):
    repo = _mk_repo(tmp_path, "NewRepo")
    plan = workspace.enrollment_plan(repo, registered=False,
                                     suite="node --check a.js")
    assert plan["enrolled"] is False
    assert "registration" in plan["gaps"]
    assert "agents_md" in plan["gaps"]
    assert plan["proposed"]["verify_line"] == "Verify command: node --check a.js"
    assert plan["proposed"]["repoman_grant"]["actions"] == ["draft", "queue"]


def test_repo_enrollment_is_idempotent(tmp_path):
    agents = "# Repo\n\nVerify command: uv run pytest -q\n"
    repo = _mk_repo(tmp_path, "Enrolled", agents=agents)
    plan = workspace.enrollment_plan(repo, registered=True)
    assert plan["enrolled"] is True
    assert "registration" not in plan["gaps"]
    assert "agents_md" not in plan["gaps"]
    # verify resolves via the AGENTS.md line - nothing to pin: a second
    # enrollment run proposes no repo-side artifact (no-op diff).
    assert "verify_line" not in plan["proposed"]
    assert "recipe" not in plan["proposed"]


def test_repo_enrollment_pins_default_only_resolution(tmp_path):
    # A repo whose verify resolves only through the pyproject default gets the
    # pin proposal (AGENTS line + recipe) so the floor cannot regress.
    repo = _mk_repo(tmp_path, "DefaultOnly", pyproject=True, agents="# x\n")
    plan = workspace.enrollment_plan(repo, registered=True)
    assert plan["proposed"]["verify_line"] == "Verify command: uv run pytest -q"
    assert "[verify.recipes.DefaultOnly]" in plan["proposed"]["recipe"]


def test_repo_sweep_reports_existing_work(tmp_path):
    _mk_repo(tmp_path, "RepoA")
    _mk_repo(tmp_path, "RepoB")

    def fake_git(path, *args):
        if path.name == "RepoA":
            if args[0] == "status":
                return 0, " M dirty.py\n"
            if args[0] == "branch":
                return 0, "directive/agentflow-old\n"
            if args[0] == "rev-list":
                return 0, "3\n"
            if args[0] == "worktree":
                return 0, ("worktree /r/RepoA\nworktree "
                           "/r/.worktrees/RepoA--old\n")
            return 0, ""
        if args[0] == "status":
            return 0, ""
        if args[0] == "branch":
            return 0, "directive/merged\n"
        if args[0] == "rev-list":
            return 0, "0\n"
        if args[0] == "worktree":
            return 0, "worktree /r/RepoB\n"
        return 0, ""

    rows = {r.repo: r for r in workspace.workspace_sweep(
        tmp_path, git=fake_git, prs=lambda p: ["#12"], ignore=())}
    a, b = rows["RepoA"], rows["RepoB"]
    assert a.dirty is True
    assert a.unmerged_directive_branches == ["directive/agentflow-old"]
    assert a.worktrees == ["/r/.worktrees/RepoA--old"]
    assert a.open_prs == ["#12"]
    assert b.dirty is False
    assert b.unmerged_directive_branches == []
    assert b.worktrees == []


def test_repo_sweep_render(tmp_path):
    _mk_repo(tmp_path, "RepoA")

    def fake_git(path, *args):
        return 0, ""

    rows = workspace.workspace_sweep(tmp_path, git=fake_git, ignore=())
    text = workspace.render_sweep(rows)
    assert "| `RepoA` | no |" in text


