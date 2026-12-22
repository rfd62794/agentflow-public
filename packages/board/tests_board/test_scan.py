import subprocess
import sys
from pathlib import Path

from agentflow_board import model, scan


def git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    g = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@e"]
    subprocess.run([*g, "init", "-q", "-b", "main"], check=True)
    (path / "f.txt").write_text("x", encoding="utf-8")
    subprocess.run([*g, "add", "."], check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], check=True)
    return path


def board(tmp_path: Path, projects: str) -> model.Board:
    root = tmp_path / "ws"
    root.mkdir(exist_ok=True)
    p = tmp_path / "projects.yaml"
    p.write_text(f"stale_days: 14\nscan_roots: [{root.as_posix()}]\ngithub_owners: [me]\n"
                 f"ignore_folders:\n  docs: kept\nprojects:\n{projects}", encoding="utf-8")
    return model.Board.load(p)


def test_strays_are_split_into_git_repos_and_plain_folders(tmp_path):
    git_repo(tmp_path / "ws" / "Listed")
    git_repo(tmp_path / "ws" / "NewRepo")
    (tmp_path / "ws" / "loose-folder").mkdir(parents=True)
    (tmp_path / "ws" / "docs").mkdir()
    b = board(tmp_path, f"  - name: Listed\n    tier: active\n    path: {(tmp_path / 'ws' / 'Listed').as_posix()}\n")
    result = scan.scan(b, offline=True)
    assert [p.name for p in result.stray_repos] == ["NewRepo"]
    assert [p.name for p in result.stray_folders] == ["loose-folder"]


def test_scratch_dirs_never_surface_as_strays(tmp_path):
    """The shapes directive_queue_mcp/scanner.py::is_scratch filters must not
    reach the board either - every leaked verify/merge clone used to become a
    'new project' proposal forever."""
    git_repo(tmp_path / "ws" / "NewRepo")
    git_repo(tmp_path / "ws" / "rfd-merge-clone")          # scratch holding .git
    (tmp_path / "ws" / "loose-folder").mkdir(parents=True)
    for name in ("agentflow-verify-x", "agentflow-verify-tmp-x", "rfd-merge-y",
                 "verify-pr1", "agentflow-eval-1", "agentflow-eval-run-1",
                 "agentflow-eval-review-1", "agentflow-lint-dispatch-1",
                 "agentflow-signprobe-1", "agentflow-ids-1", "agentflow-inbox-1",
                 "dq-inbox-1", "devin-acp-probe-1", "_scratch", ".hidden",
                 "AgentFlow-Verify-Upper"):
        (tmp_path / "ws" / name).mkdir(parents=True)
    b = board(tmp_path, "  - {name: Elsewhere, tier: parked}\n")
    result = scan.scan(b, offline=True)
    assert [p.name for p in result.stray_repos] == ["NewRepo"]
    assert [p.name for p in result.stray_folders] == ["loose-folder"]


def test_ignore_folders_glob_entries_hide_matching_dirs(tmp_path):
    """A `*`/`?` pattern in ignore_folders matches by fnmatch - the only way an
    install can declare a family of names like `agentflow-side*`."""
    root = tmp_path / "ws"
    git_repo(root / "agentflow-sidecar")                   # repo, glob-hidden
    (root / "agentflow-notes").mkdir(parents=True)         # folder, glob-hidden
    (root / "kept").mkdir()
    p = tmp_path / "projects.yaml"
    p.write_text("stale_days: 14\n"
                 f"scan_roots: [{root.as_posix()}]\n"
                 "github_owners: [me]\n"
                 "ignore_folders:\n  'agentflow-*': scratch\n"
                 "projects: []\n", encoding="utf-8")
    result = scan.scan(model.Board.load(p), offline=True)
    assert result.stray_repos == []
    assert [p.name for p in result.stray_folders] == ["kept"]


def test_ignore_folders_exact_match_is_still_exact(tmp_path):
    """Regression: a plain ignore_folders entry hides only its exact name -
    `docs` must not start matching `docs2` like a prefix or glob would."""
    (tmp_path / "ws" / "docs").mkdir(parents=True)         # exact-ignored by helper
    (tmp_path / "ws" / "docs2").mkdir(parents=True)
    b = board(tmp_path, "  - {name: Elsewhere, tier: parked}\n")
    result = scan.scan(b, offline=True)
    assert [p.name for p in result.stray_folders] == ["docs2"]


def test_health_and_flags_for_a_dirty_repo(tmp_path):
    repo = git_repo(tmp_path / "ws" / "Listed")
    (repo / "g.txt").write_text("new", encoding="utf-8")
    b = board(tmp_path, f"  - name: Listed\n    tier: active\n    path: {repo.as_posix()}\n")
    [row] = scan.scan(b, offline=True).rows
    assert row.health.exists and row.health.dirty == 1 and row.health.days == 0
    assert ("warn", "1 uncommitted file") in row.flags
    assert row.name == "Listed" and row.tier == "active"


def test_missing_folder_is_critical(tmp_path):
    b = board(tmp_path, f"  - name: Gone\n    tier: active\n    path: {(tmp_path / 'ws' / 'Gone').as_posix()}\n")
    [row] = scan.scan(b, offline=True).rows
    assert row.flags == [("crit", f"folder missing: {(tmp_path / 'ws' / 'Gone').as_posix()}")]


def test_remote_listing_finds_unlisted_live_repos_only(tmp_path):
    b = board(tmp_path, "  - {name: Known, tier: done, repo: me/Known}\n")
    listing = [scan.RemoteRepo("me/Known"), scan.RemoteRepo("me/Fresh"), scan.RemoteRepo("me/Old", archived=True),
               scan.RemoteRepo("me/docs")]
    result = scan.scan(b, list_repos=lambda owner: listing)
    assert [r.name_with_owner for r in result.remote_unlisted] == ["me/Fresh"]
    assert result.remote["me/old"].archived and result.github_ok


def test_a_failed_listing_is_reported_not_raised(tmp_path):
    b = board(tmp_path, "  - {name: Known, tier: done, repo: me/Known}\n")
    result = scan.scan(b, list_repos=lambda owner: None)
    assert result.github_ok is False and result.remote_unlisted == []


def test_behind_upstream_is_flagged_by_tier():
    """A behind-upstream checkout is the state that made the queue misreport a Done
    directive (2026-09-21). Warn on active tiers, info on minor ones - same as ahead."""
    for tier, severity in (("active", "warn"), ("parked", "info")):
        row = scan.Row(model.Project("P", tier, "x"),
                       scan.Health(exists=True, branch="main", ahead=0, behind=2))
        scan.evaluate(row, 14)
        assert (severity, "2 commits behind upstream") in row.flags


CHILD_ROADMAP_MD = """# Roadmap

```yaml roadmap
status: approved
approved: "2026-09-22 Robert"
reviewed: "2026-09-22"
milestones:
  - id: M1
    title: "first"
    status: active
    exit: []
    steps:
      - id: M1.1
        title: "wire the fish"
        kind: fix
        size: S
        value: 3
        needs: []
        status: pending
        directive: ""
        detail: ""
        accept:
          - file: marker.txt
questions:
  - id: Q1
    status: open
    prompt: "which engine?"
```
"""


def test_project_children_reads_each_childs_next_step_and_questions(tmp_path):
    root = git_repo(tmp_path / "ws" / "Studio")
    (root / "docs").mkdir()
    (root / "docs" / "children.json").write_text(
        '[{"id": "shoal", "path": "games/shoal", "label": "Shoal demo"}]',
        encoding="utf-8")
    docs = root / "games" / "shoal"
    docs.mkdir(parents=True)
    (docs / "ROADMAP.md").write_text(CHILD_ROADMAP_MD, encoding="utf-8")

    kids = scan.project_children(root)
    assert kids == [{"id": "shoal", "label": "Shoal demo",
                     "next": "wire the fish", "questions": 1}]


def test_project_children_is_empty_without_the_module(tmp_path, monkeypatch):
    """An install without `agentflow_board.children` (a stale board package)
    simply reports no children - the ImportError guard holds."""
    import agentflow_board
    monkeypatch.delattr(agentflow_board, "children", raising=False)
    monkeypatch.setitem(sys.modules, "agentflow_board.children", None)
    assert scan.project_children(tmp_path) == []
