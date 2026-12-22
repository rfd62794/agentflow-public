"""claims.claim / claims.done: the In-flight table as commands (spec C5).

Real git, temp repos only: a work `repo` on main plus a bare `origin`. Pushes are
faked except where a bare remote can take them.
"""

import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import claims, config

NOW = datetime(2026, 9, 21, 12, 0)
STATUS_MD = """# Build status

## In flight

| What | Who | Branch | Notes |
|---|---|---|---|
| Existing work | Tower Claude | feature/x | claimed 2026-09-20 |

## Safe to do

- things
"""


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def must(repo, *args):
    code, out = git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out


def make_repo(tmp_path):
    bare, repo = tmp_path / "origin.git", tmp_path / "repo"
    must(tmp_path, "init", "-q", "-b", "main", "--bare", str(bare))
    must(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "STATUS.md").write_text(STATUS_MD, encoding="utf-8")
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    must(repo, "add", ".")
    must(repo, "commit", "-q", "-m", "init")
    must(repo, "remote", "add", "origin", str(bare))
    must(repo, "push", "-q", "-u", "origin", "main")
    return repo, bare


def s(**kw):
    base = dict(name="personal-laptop", collective={"label": "Laptop"},
                pulse=config.Pulse(push_remotes=({"url": "https://mirror.example/AgentFlow.git",
                                                  "gh_user": "someone"},)))
    base.update(kw)
    return SimpleNamespace(**base)


def seams(**kw):
    calls = []
    base = dict(git=git, push=lambda repo, url, refspec, gh_user=None:
                calls.append((url, refspec, gh_user)) or (True, ""))
    base.update(kw)
    ns = SimpleNamespace(**base)
    ns.pushes = calls
    return ns


def inflight_table(repo):
    lines = (repo / "STATUS.md").read_text(encoding="utf-8").splitlines()
    return [l for l in lines if l.startswith("|") and "What" not in l and "---" not in l]


def test_claim_adds_one_row_commits_only_status_md_and_pushes(tmp_path, monkeypatch):
    repo, bare = make_repo(tmp_path)
    monkeypatch.setattr(claims, "REPO_ROOT", repo)
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")   # unrelated local edit
    sm = seams()

    out = claims.claim(s(), "My new work", "feature/mine", NOW, sm)

    rows = inflight_table(repo)
    assert rows[0] == "| My new work | Laptop | feature/mine | claimed 2026-09-21 |"
    assert rows[1].startswith("| Existing work")          # inserted after the separator, on top
    assert must(repo, "log", "-1", "--format=%s") == "In flight: My new work (Laptop)"
    assert must(repo, "show", "--name-only", "--format=", "HEAD") == "STATUS.md"
    assert "README.md" in must(repo, "status", "--porcelain")   # the dirty file stays uncommitted
    assert sm.pushes == [("origin", "HEAD:main", None),
                         ("https://mirror.example/AgentFlow.git", "HEAD:main", "someone")]
    assert "claimed" in out and "My new work" in out


def test_claim_without_a_branch_writes_a_dash(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path)
    monkeypatch.setattr(claims, "REPO_ROOT", repo)
    claims.claim(s(), "Quick thing", None, NOW, seams())
    assert "| Quick thing | Laptop | - | claimed 2026-09-21 |" == inflight_table(repo)[0]


def test_a_duplicate_claim_is_refused_and_nothing_moves(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path)
    monkeypatch.setattr(claims, "REPO_ROOT", repo)
    sm = seams()
    claims.claim(s(), "My new work", None, NOW, sm)
    head = must(repo, "rev-parse", "HEAD")
    with pytest.raises(claims.ClaimError, match="already in flight"):
        claims.claim(s(), "My new work", None, NOW, sm)
    assert must(repo, "rev-parse", "HEAD") == head and len(sm.pushes) == 2  # only the first pushed


def test_done_removes_the_row_and_commits(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path)
    monkeypatch.setattr(claims, "REPO_ROOT", repo)
    sm = seams()
    claims.claim(s(), "My new work", None, NOW, sm)
    out = claims.done(s(), "My new work", NOW, sm)
    rows = inflight_table(repo)
    assert rows == ["| Existing work | Tower Claude | feature/x | claimed 2026-09-20 |"]
    assert must(repo, "log", "-1", "--format=%s") == "In flight done: My new work (Laptop)"
    assert "done" in out.lower()


def test_done_on_a_missing_row_is_refused(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path)
    monkeypatch.setattr(claims, "REPO_ROOT", repo)
    with pytest.raises(claims.ClaimError, match="nothing in flight"):
        claims.done(s(), "Never claimed", NOW, seams())


def test_claim_and_done_refuse_off_main(tmp_path, monkeypatch):
    repo, _ = make_repo(tmp_path)
    monkeypatch.setattr(claims, "REPO_ROOT", repo)

    def off_main(repo_, *args):
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return 0, "directive/something"
        return git(repo_, *args)

    sm = seams(git=off_main)
    with pytest.raises(claims.ClaimError, match="main"):
        claims.claim(s(), "X", None, NOW, sm)
    with pytest.raises(claims.ClaimError, match="main"):
        claims.done(s(), "Existing work", NOW, sm)
    assert must(repo, "status", "--porcelain") == ""      # STATUS.md untouched


def test_cli_prints_the_result_and_the_refusal(tmp_path, monkeypatch, capsys):
    from agentflow_loop import cli
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setattr(claims, "claim", lambda st, what, branch=None, **k: f"claimed {what}")
    monkeypatch.setattr(claims, "done",
                        lambda st, what, **k: (_ for _ in ()).throw(claims.ClaimError("not on main")))
    assert cli.main(["claim", "the thing", "--branch", "b"]) == 0
    assert "claimed the thing" in capsys.readouterr().out
    assert cli.main(["done", "the thing"]) == 1
    assert "not on main" in capsys.readouterr().err
