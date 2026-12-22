import subprocess
from pathlib import Path

from agentflow_board import facts, model, scan


def git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    g = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@e"]
    subprocess.run([*g, "init", "-q", "-b", "main"], check=True)
    (path / "f.txt").write_text("x", encoding="utf-8")
    subprocess.run([*g, "add", "."], check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], check=True)
    return path


def make(tmp_path: Path, projects: str) -> model.Board:
    root = tmp_path / "ws"
    root.mkdir(exist_ok=True)
    p = tmp_path / "projects.yaml"
    p.write_text(f"scan_roots: [{root.as_posix()}]\ngithub_owners: [me]\nprojects:\n{projects}", encoding="utf-8")
    return model.Board.load(p)


def test_a_stray_git_repo_is_added_untriaged(tmp_path):
    git_repo(tmp_path / "ws" / "NewRepo")
    b = make(tmp_path, "  - {name: Known, tier: done, repo: me/Known}\n")
    changes = facts.apply(b, scan.scan(b, offline=True))
    assert b.project("NewRepo").tier == "untriaged"
    assert b.project("NewRepo").path == (tmp_path / "ws" / "NewRepo").as_posix()
    assert changes == ["add NewRepo (untriaged, local folder)"]


def test_a_stray_folder_matching_a_remote_only_project_gets_its_path_back(tmp_path):
    git_repo(tmp_path / "ws" / "Known")
    b = make(tmp_path, "  - {name: Known, tier: done, repo: me/Known}\n")
    changes = facts.apply(b, scan.scan(b, offline=True))
    assert b.project("Known").path == (tmp_path / "ws" / "Known").as_posix()
    assert [p.name for p in b.projects()] == ["Known"]
    assert changes == ["Known: local folder found again"]


def test_a_plain_folder_is_never_added(tmp_path):
    (tmp_path / "ws" / "loose").mkdir(parents=True)
    b = make(tmp_path, "  - {name: Known, tier: done, repo: me/Known}\n")
    assert facts.apply(b, scan.scan(b, offline=True)) == []
    assert [p.name for p in b.projects()] == ["Known"]


def test_an_unlisted_remote_repo_is_added_untriaged(tmp_path):
    b = make(tmp_path, "  - {name: Known, tier: done, repo: me/Known}\n")
    result = scan.scan(b, list_repos=lambda owner: [scan.RemoteRepo("me/Known"), scan.RemoteRepo("me/Fresh")])
    assert facts.apply(b, result) == ["add Fresh (untriaged, me/Fresh)"]
    assert b.project("Fresh").repo == "me/Fresh" and b.project("Fresh").tier == "untriaged"


def test_a_missing_folder_loses_its_path(tmp_path):
    gone = (tmp_path / "ws" / "Gone").as_posix()
    b = make(tmp_path, f"  - name: Gone\n    tier: parked\n    path: {gone}\n    repo: me/Gone\n")
    assert facts.apply(b, scan.scan(b, offline=True)) == ["Gone: local folder gone, now remote only"]
    assert b.project("Gone").path is None


def test_a_name_clash_is_skipped_not_raised(tmp_path):
    git_repo(tmp_path / "ws" / "Twin")
    b = make(tmp_path, "  - {name: Twin, tier: done, repo: someone-else/Other}\n")
    assert facts.apply(b, scan.scan(b, offline=True)) == ["skipped Twin: a project with that name already exists"]
