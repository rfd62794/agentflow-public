import base64
import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_board import summary

NOW = datetime(2026, 9, 21, 7, 30)


def rows():
    p = SimpleNamespace(name="Service", tier="active", next="fix export", waiting=["a", "b"],
                        path="C:/secret/path", repo="Org/Service", what="internal notes")
    return [SimpleNamespace(project=p, flags=[("warn", "1 commit not pushed"), ("info", "1 stash")])]


def test_summary_contains_only_the_allowed_fields():
    data = summary.build(rows(), install="tower-b", focus="Service", now=NOW)
    assert set(data) == summary.ALLOWED_KEYS
    [p] = data["projects"]
    assert set(p) == summary.PROJECT_KEYS
    assert p == {"name": "Service", "tier": "active", "next": "fix export", "waiting_count": 2,
                 "flags": [["warn", "1 commit not pushed"]]}
    assert "secret" not in json.dumps(data) and "internal notes" not in json.dumps(data)


def test_publish_commits_only_to_the_summary_branch(tmp_path):
    repo = tmp_path / "Agents"
    repo.mkdir()
    g = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e"]
    subprocess.run([*g, "init", "-q", "-b", "main"], check=True)
    (repo / "README.md").write_text("x", encoding="utf-8")
    subprocess.run([*g, "add", "."], check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], check=True)
    data = summary.build(rows(), install="tower-b", focus=None, now=NOW)
    msg = summary.publish(repo, data, push=False)
    assert "board-summary" in msg
    show = subprocess.run([*g, "show", "board-summary:board-summary.json"], capture_output=True, text=True).stdout
    assert json.loads(show)["install"] == "tower-b"
    assert subprocess.run([*g, "branch", "--show-current"], capture_output=True, text=True).stdout.strip() == "main"
    assert subprocess.run([*g, "status", "--porcelain"], capture_output=True, text=True).stdout == ""
    files = subprocess.run([*g, "ls-tree", "--name-only", "board-summary"], capture_output=True, text=True).stdout.split()
    assert files == ["board-summary.json"]
    summary.publish(repo, data, push=False)          # a second run stacks on the first
    count = subprocess.run([*g, "rev-list", "--count", "board-summary"], capture_output=True, text=True).stdout.strip()
    assert count == "2"


def test_read_remote_decodes_and_never_raises():
    payload = {"install": "tower-b", "generated_at": "x", "focus": None, "projects": []}
    content = base64.b64encode(json.dumps(payload).encode()).decode()
    spec = {"label": "Work", "repo": "Org/Agents", "ref": "board-summary", "path": "board-summary.json", "gh_user": "u"}
    data, err = summary.read_remote(spec, fetch=lambda s: json.dumps({"content": content}))
    assert data == payload and err == ""
    data, err = summary.read_remote(spec, fetch=lambda s: None)
    assert data is None and err
    data, err = summary.read_remote(spec, fetch=lambda s: "not json")
    assert data is None and err
