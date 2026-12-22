import subprocess
from pathlib import Path

import pytest

from agentflow_board import model

BOARD = """# Portfolio index - hand edited.
# tiers: active, parked ...

wip_limit: 4
stale_days: 14
scan_roots: [C:/GitHub]
github_owners: [rfd62794]

ignore_folders:
  docs: screenshots   # kept on purpose

projects:
  # ---- active
  - name: Alpha
    tier: active
    path: C:/GitHub/Alpha
    repo: rfd62794/Alpha
    what: The first one
    next: Ship it
    waiting:
      - DNS record
  - name: Beta
    tier: parked
    path: C:/GitHub/Beta
  - {name: Gamma, tier: done, repo: rfd62794/Gamma}
"""


def write(tmp_path: Path, text: str = BOARD) -> Path:
    p = tmp_path / "projects.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def test_load_reads_projects_and_settings(tmp_path):
    b = model.Board.load(write(tmp_path))
    names = [p.name for p in b.projects()]
    assert names == ["Alpha", "Beta", "Gamma"]
    alpha = b.project("Alpha")
    assert alpha.tier == "active" and alpha.waiting == ["DNS record"] and alpha.next == "Ship it"
    assert b.setting("stale_days", 0) == 14
    assert b.github_owners() == ["rfd62794"]
    assert b.focus is None


def test_github_owner_singular_still_works(tmp_path):
    b = model.Board.load(write(tmp_path, BOARD.replace("github_owners: [rfd62794]", "github_owner: rfd62794")))
    assert b.github_owners() == ["rfd62794"]


def test_folders_cover_path_repo_and_repos(tmp_path):
    text = BOARD.replace("  - name: Beta\n", "  - name: Beta\n    repos: [BetaTools]\n")
    b = model.Board.load(write(tmp_path, text))
    assert b.project("Alpha").folders() == {"Alpha"}
    assert b.project("Beta").folders() == {"Beta", "BetaTools"}
    assert b.project("Gamma").folders() == {"Gamma"}


def test_edits_keep_every_comment_and_the_flow_style(tmp_path):
    p = write(tmp_path)
    b = model.Board.load(p)
    b.add_project("Delta", path="C:/GitHub/Delta")
    b.drop_path("Beta")
    b.set_tier("Alpha", "parked")
    b.focus = "Alpha"
    b.save()
    text = p.read_text(encoding="utf-8")
    for keep in ("# Portfolio index - hand edited.", "# kept on purpose", "# ---- active",
                 "- {name: Gamma, tier: done, repo: rfd62794/Gamma}"):
        assert keep in text
    again = model.Board.load(p)
    assert again.project("Delta").tier == "untriaged"
    assert again.project("Beta").path is None
    assert again.project("Alpha").tier == "parked"
    assert again.focus == "Alpha"


def test_focus_can_be_cleared(tmp_path):
    p = write(tmp_path)
    b = model.Board.load(p)
    b.focus = "Alpha"
    b.save()
    b = model.Board.load(p)
    b.focus = None
    b.save()
    assert model.Board.load(p).focus is None
    assert "focus" not in p.read_text(encoding="utf-8")


def test_unknown_tier_and_duplicate_names_are_refused(tmp_path):
    b = model.Board.load(write(tmp_path))
    with pytest.raises(ValueError):
        b.set_tier("Alpha", "someday")
    with pytest.raises(ValueError):
        b.add_project("Alpha", path="C:/x")
    with pytest.raises(KeyError):
        b.project("Nope")


def test_ignore_and_housekeeping_are_appended(tmp_path):
    p = write(tmp_path)
    b = model.Board.load(p)
    b.add_ignore("junk", "stray folder, kept out by Robert")
    b.add_housekeeping("Move the Gamma clone to cold storage")
    b.save()
    again = model.Board.load(p)
    assert "junk" in again.setting("ignore_folders", {})
    assert again.setting("housekeeping", []) == ["Move the Gamma clone to cold storage"]


def test_commit_edit_commits_only_the_board(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    p = write(repo)
    (repo / "other.txt").write_text("x", encoding="utf-8")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    (repo / "other.txt").write_text("changed", encoding="utf-8")
    b = model.Board.load(p)
    b.add_project("Delta", path="C:/GitHub/Delta")
    b.save()
    assert model.commit_edit(p, "board: add Delta (untriaged)") is True
    log = subprocess.run([*git, "log", "-1", "--name-only", "--format=%s"], capture_output=True, text=True).stdout
    assert "board: add Delta" in log and "projects.yaml" in log and "other.txt" not in log
    assert model.commit_edit(p, "nothing changed") is False


def test_an_unedited_save_is_byte_identical_including_crlf(tmp_path):
    p = tmp_path / "projects.yaml"
    p.write_bytes(BOARD.replace("\n", "\r\n").encode("utf-8"))
    before = p.read_bytes()
    model.Board.load(p).save()
    assert p.read_bytes() == before
