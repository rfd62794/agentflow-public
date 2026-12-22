import json
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

from agentflow_board import model, run, scan

NOW = datetime(2026, 9, 21, 7, 30)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", *args],
                          check=True, capture_output=True, text=True).stdout


def git_repo(path: Path, days_old: int = 0) -> Path:
    path.mkdir(parents=True)
    git(path.parent, "init", "-q", "-b", "main", str(path))
    (path / "f.txt").write_text("x", encoding="utf-8")
    git(path, "add", ".")
    when = (datetime.now() - timedelta(days=days_old)).strftime("%Y-%m-%dT%H:%M:%S")
    subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "-m", "init",
                    "--date", when], check=True, env={**__import__("os").environ, "GIT_COMMITTER_DATE": when})
    return path


def setup(tmp_path: Path):
    ws = tmp_path / "ws"
    alpha = git_repo(ws / "Alpha", days_old=40)
    git_repo(ws / "Stray")
    (ws / "loose").mkdir()
    board_repo = tmp_path / "boardrepo"
    board_repo.mkdir()
    git(tmp_path, "init", "-q", "-b", "main", str(board_repo))
    board = board_repo / "projects.yaml"
    board.write_text(
        "# my board\nstale_days: 14\nwip_limit: 4\n"
        f"scan_roots: [{ws.as_posix()}]\ngithub_owners: [me]\n"
        "projects:\n"
        f"  - name: Alpha\n    tier: active\n    path: {alpha.as_posix()}\n    next: Ship it\n    waiting: [DNS record]\n",
        encoding="utf-8")
    git(board_repo, "add", ".")
    git(board_repo, "commit", "-q", "-m", "init")
    opts = run.Options(out_dir=tmp_path / "out", state_dir=tmp_path / "state", offline=True, install="laptop",
                       queue_groups={"Review": [{"repo": "Alpha", "file": "X.md", "title": "X", "assigned": "devin", "branch": "b"}]})
    return board, opts


def test_one_pass_adds_the_stray_numbers_proposals_and_writes_the_page(tmp_path):
    board, opts = setup(tmp_path)
    out = run.run(board, opts, now=NOW)
    assert out["changes"] == ["add Stray (untriaged, local folder)"]
    texts = dict(out["proposals"])
    assert any("park Alpha?" in t for t in texts.values())
    assert any("new project Stray" in t for t in texts.values())
    assert any("loose" in t and "ignore" in t for t in texts.values())
    md = (opts.out_dir / "STATUS.md").read_text(encoding="utf-8")
    assert "## Untriaged (found by the agents) (1)" in md and "Stray" in md
    assert (opts.out_dir / "dashboard.html").exists()
    assert "board: add Stray" in git(board.parent, "log", "-1", "--format=%s")
    assert "# my board" in board.read_text(encoding="utf-8")


def test_answering_a_park_proposal_moves_the_tier_and_commits(tmp_path):
    board, opts = setup(tmp_path)
    out = run.run(board, opts, now=NOW)
    park = next(label for label, t in out["proposals"] if "park Alpha?" in t)
    assert "parked" in run.answer(board, f"yes {park}", opts.state_dir, today=date(2026, 9, 21))
    assert model.Board.load(board).project("Alpha").tier == "parked"
    assert "board: yes" in git(board.parent, "log", "-1", "--format=%s")
    assert run.answer(board, "retry 3", opts.state_dir) is None


def test_focus_leads_the_page_and_steers_repos(tmp_path):
    board, opts = setup(tmp_path)
    assert "Alpha" in run.set_focus(board, "Alpha")
    assert run.focus_repos(board) == {"Alpha"}
    run.run(board, opts, now=NOW)
    md = (opts.out_dir / "STATUS.md").read_text(encoding="utf-8")
    assert md.index("## Focus: Alpha") < md.index("## Needs attention")
    assert "- Review: Alpha / X.md" in md


def test_publish_and_remote_summaries_use_the_seams(tmp_path):
    board, opts = setup(tmp_path)
    published = {}
    opts.publish_repo = tmp_path / "Agents"
    opts.publish = lambda repo, data, push=True: published.update(data) or "summary published"
    opts.remotes = [{"label": "Work", "repo": "Org/Agents", "ref": "board-summary", "path": "board-summary.json", "gh_user": "u"}]
    opts.read_remote = lambda spec: ({"install": "tower", "generated_at": "t", "focus": None,
                                      "projects": [{"name": "Service", "tier": "active", "next": "", "waiting_count": 1, "flags": []}]}, "")
    out = run.run(board, opts, now=NOW)
    assert out["published"] == "summary published"
    assert published["install"] == "laptop" and {p["name"] for p in published["projects"]} >= {"Alpha"}
    assert "## Work (read-only, tower" in (opts.out_dir / "STATUS.md").read_text(encoding="utf-8")


def test_focus_repos_is_empty_without_a_board(tmp_path):
    assert run.focus_repos(tmp_path / "missing.yaml") == set()


def test_a_pass_writes_the_snapshot_the_website_reads(tmp_path):
    board, opts = setup(tmp_path)
    run.run(board, opts, now=NOW)
    snap = json.loads((opts.state_dir / "board-snapshot.json").read_text(encoding="utf-8"))
    assert snap["generated_at"] == "2026-09-21 07:30"
    alpha = next(r for r in snap["rows"] if r["name"] == "Alpha")
    assert alpha["days"] is not None and any("park Alpha?" in p[1] for p in snap["proposals"])


def test_a_snapshot_only_pass_never_edits_the_board_or_the_pages(tmp_path):
    board, opts = setup(tmp_path)
    before = board.read_text(encoding="utf-8")
    head = git(board.parent, "rev-parse", "HEAD")
    run.snapshot(board, opts.state_dir, now=NOW)
    snap = json.loads((opts.state_dir / "board-snapshot.json").read_text(encoding="utf-8"))
    assert snap["generated_at"] == "2026-09-21 07:30" and any(r["name"] == "Alpha" for r in snap["rows"])
    assert any("new folder not on the board" in n[1] for n in snap["notes"])
    assert board.read_text(encoding="utf-8") == before and git(board.parent, "rev-parse", "HEAD") == head
    assert not (opts.out_dir / "STATUS.md").exists()


def test_the_summary_carries_this_installs_budget_lines(tmp_path):
    board, opts = setup(tmp_path)
    published = {}
    opts.publish_repo = tmp_path / "Agents"
    opts.publish = lambda repo, data, push=True: published.update(data) or "ok"
    opts.budget = ["Claude: ~40% of this window used (est.)"]
    run.run(board, opts, now=NOW)
    assert published["budget"] == ["Claude: ~40% of this window used (est.)"]
