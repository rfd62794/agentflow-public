"""review_clone: a cross-account read-only clone for reviewing another install's work.

No network, ever: every clone runs real git against a local bare-repo fixture in
tmp_path (seams.remote_url points at it). The only fake is `gh auth token`, the
same seams.run indirection test_pushing.py/test_peers.py fake.
"""

import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import cli, review_clone

NOW = datetime(2026, 9, 27, 12, 0, 0)
TOKEN = "tok-fake-review-clone"


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def must(repo, *args):
    code, out = git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out


class FakeSeams:
    """seams.run: `gh auth token` answers a fixed fake token; every git call runs
    for real against the fixture (remote_url is the bare repo's path, not github)."""

    def __init__(self, remote_url, token=TOKEN, gh_code=0):
        self.remote_url = str(remote_url)
        self.token, self.gh_code = token, gh_code
        self.calls = []                    # (argv, GH_TOKEN-or-None) per call

    def run(self, argv, env=None):
        argv = list(argv)
        self.calls.append((argv, (env or {}).get("GH_TOKEN")))
        if argv[:2] == ["gh", "auth"]:
            if self.gh_code != 0:
                return self.gh_code, "not logged in"
            return 0, f"{self.token}\n"
        r = subprocess.run(argv, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=env)
        return r.returncode, (r.stdout + r.stderr).strip()


def make_remote(tmp_path, *, default="main"):
    """A bare 'remote.git' whose default branch is `main` (c1 <- c2) and whose
    `reviewed` branch still points at c1 - so reviewed's tip IS the merge-base."""
    bare, work = tmp_path / "remote.git", tmp_path / "work"
    must(tmp_path, "init", "-q", "-b", default, "--bare", str(bare))
    must(tmp_path, "init", "-q", "-b", default, str(work))
    (work / "f.txt").write_text("one\n", encoding="utf-8")
    must(work, "add", ".")
    must(work, "commit", "-q", "-m", "c1")
    c1 = must(work, "rev-parse", "HEAD")
    must(work, "branch", "reviewed")
    (work / "f.txt").write_text("two\n", encoding="utf-8")
    must(work, "commit", "-q", "-am", "c2")
    must(work, "push", "-q", str(bare), f"{default}:refs/heads/{default}",
         "reviewed:refs/heads/reviewed")
    must(bare, "symbolic-ref", "HEAD", f"refs/heads/{default}")
    return bare, work, c1


def settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state")


def write_config(tmp_path, monkeypatch):
    """A minimal agentflow.toml, same shape test_cli.py uses, for the CLI tests."""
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
[budget]
claude_roots = []
devin_sessions_db = "{(tmp_path / 'no-such-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-such-modelcatalog.db').as_posix()}"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return tmp_path / "state"


def test_clone_resolves_sha_default_branch_and_merge_base(tmp_path):
    bare, _work, c1 = make_remote(tmp_path)
    seams = FakeSeams(bare)
    out = review_clone.clone(settings(tmp_path), "other-account/repo", "reviewed",
                             account="tower-gh", seams=seams, now=NOW)
    assert "error" not in out, out
    dest = Path(out["path"])
    assert dest.name == f"repo-{c1[:12]}-{NOW.strftime('%Y%m%d_%H%M%S')}"
    assert dest.parent == tmp_path / "state" / "review-clones"
    assert out["sha"] == c1
    assert out["default_branch"] == "main"
    assert out["base_sha"] == c1          # reviewed's tip sits inside main's history
    assert (dest / "f.txt").read_text(encoding="utf-8") == "one\n"   # checked out at c1
    assert seams.calls[0][0] == ["gh", "auth", "token", "--user", "tower-gh"]
    # GH_TOKEN rode the fetch/ls-remote child env, never the remote URL or argv.
    authed = [tok for argv, tok in seams.calls if "fetch" in argv or "ls-remote" in argv]
    assert authed and all(tok == TOKEN for tok in authed)
    assert all(TOKEN not in " ".join(argv) for argv, _tok in seams.calls)


def test_clone_without_account_uses_ghs_default_user(tmp_path):
    bare, _work, _c1 = make_remote(tmp_path)
    seams = FakeSeams(bare)
    out = review_clone.clone(settings(tmp_path), "o/r", "main", seams=seams, now=NOW)
    assert "error" not in out, out
    assert seams.calls[0][0] == ["gh", "auth", "token"]     # no --user flag
    assert len(out["sha"]) == 40 and out["base_sha"] == out["sha"]


def test_the_readme_lands_with_the_verbatim_warning(tmp_path):
    bare, _work, _c1 = make_remote(tmp_path)
    out = review_clone.clone(settings(tmp_path), "other-account/repo", "reviewed",
                             seams=FakeSeams(bare), now=NOW)
    readme = (Path(out["path"]) / "REVIEW_CLONE_README.md").read_text(encoding="utf-8")
    assert "third-party code: do not copy into personal memory, notes or repos" in readme
    assert "other-account/repo" in readme and "reviewed" in readme and out["path"] in readme


def test_an_orphan_ref_reports_no_common_history(tmp_path):
    bare, work, _c1 = make_remote(tmp_path)
    must(work, "checkout", "-q", "--orphan", "orphan")
    must(work, "commit", "-q", "-m", "unrelated root")
    must(work, "push", "-q", str(bare), "orphan:refs/heads/orphan")
    out = review_clone.clone(settings(tmp_path), "o/r", "orphan",
                             seams=FakeSeams(bare), now=NOW)
    assert "error" not in out, out
    assert out["default_branch"] == "main" and out["base_sha"] is None


def test_a_protected_repo_refuses_before_any_git_or_gh_call(tmp_path, monkeypatch):
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS",
                        {"ProtectedApp", "ProtectedLists"})
    seams = FakeSeams(tmp_path / "nowhere")
    for owner_repo in ("rfd62794/ProtectedApp", "rfd62794/ProtectedLists"):
        out = review_clone.clone(settings(tmp_path), owner_repo, "main",
                                 seams=seams, now=NOW)
        assert "error" in out and "protected" in out["error"].lower()
    assert seams.calls == []


def test_an_option_shaped_ref_or_account_refuses_before_any_git_or_gh_call(tmp_path):
    seams = FakeSeams(tmp_path / "nowhere")
    for ref, account in (("--upload-pack=calc.exe", None), ("-h", None), ("main", "--help")):
        out = review_clone.clone(settings(tmp_path), "o/r", ref, account=account,
                                 seams=seams, now=NOW)
        assert "error" in out and "starting with '-'" in out["error"], out
    assert seams.calls == []


def test_the_token_never_lands_in_git_config_or_the_remote_url(tmp_path):
    bare, _work, _c1 = make_remote(tmp_path)
    seams = FakeSeams(bare, token="tok-SECRET-1")
    out = review_clone.clone(settings(tmp_path), "o/r", "reviewed",
                             account="u", seams=seams, now=NOW)
    assert "error" not in out, out
    dest = Path(out["path"])
    cfg = (dest / ".git" / "config").read_text(encoding="utf-8")
    assert "tok-SECRET-1" not in cfg
    assert "extraheader" not in cfg.lower() and "credential.helper" not in cfg.lower()
    assert "tok-SECRET-1" not in must(dest, "remote", "-v")
    # origin carries exactly the URL clone() was given - the fixture path here,
    # the plain https://github.com/<owner_repo>.git in production - never credentialed.
    assert must(dest, "remote", "get-url", "origin") == str(bare)


def test_a_failed_gh_token_refuses_before_any_git_call(tmp_path):
    seams = FakeSeams(tmp_path, gh_code=1)
    out = review_clone.clone(settings(tmp_path), "o/r", "main", seams=seams, now=NOW)
    assert "error" in out and "gh auth token" in out["error"] and "not logged in" in out["error"]
    assert len(seams.calls) == 1          # the fetch was never attempted
    assert not (tmp_path / "state" / "review-clones").exists() or \
        not list((tmp_path / "state" / "review-clones").iterdir())


def test_gc_removes_clones_older_than_24h_and_leaves_the_rest(tmp_path):
    st = settings(tmp_path)
    root = st.state_dir / "review-clones"
    fresh = root / "repo-aaaa11112222-20260927_110000"      # 1h old at NOW
    stale = root / "repo-bbbb22223333-20260926_103000"      # 25.5h old
    odd = root / "handwritten-notes"                      # no stamp: left alone
    for d in (fresh, stale, odd):
        d.mkdir(parents=True)
    out = review_clone.gc(st, now=NOW)
    assert out == {"removed": [str(stale)], "skipped": ["handwritten-notes"]}
    assert fresh.exists() and odd.exists() and not stale.exists()


def test_gc_is_due_once_a_day(tmp_path):
    st = settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    assert review_clone.due(st, NOW) is True
    review_clone.mark_done(st, NOW)
    assert review_clone.due(st, NOW) is False               # second pass today: no-op
    assert review_clone.due(st, NOW + timedelta(days=1)) is True


def test_cli_gc_collects_a_backdated_clone_and_is_idempotent(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    root = state / "review-clones"
    fresh = root / f"repo-aaaa11112222-{datetime.now():%Y%m%d_%H%M%S}"
    stale_ts = (datetime.now() - timedelta(hours=25)).strftime("%Y%m%d_%H%M%S")
    stale = root / f"repo-bbbb22223333-{stale_ts}"
    fresh.mkdir(parents=True)
    stale.mkdir()
    assert cli.main(["review-clone", "--gc"]) == 0
    out = capsys.readouterr().out
    assert str(stale) in out and str(fresh) not in out
    assert fresh.exists() and not stale.exists()
    # the daily gate: a second --gc the same day is a no-op per due()'s marker
    assert cli.main(["review-clone", "--gc"]) == 0
    assert "nothing to collect" in capsys.readouterr().out


def test_cli_gc_on_an_empty_store(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["review-clone", "--gc"]) == 0
    assert "nothing to collect" in capsys.readouterr().out


def test_cli_clone_prints_the_path_and_diff_base(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    seen = {}

    def fake(settings_, owner_repo, ref, *, account=None, **kw):
        seen.update(owner_repo=owner_repo, ref=ref, account=account)
        return {"path": "/x/repo-abc123-1", "sha": "abc123", "default_branch": "main",
                "base_sha": "def456"}

    monkeypatch.setattr(review_clone, "clone", fake)
    assert cli.main(["review-clone", "o/r", "b1", "--account", "u2"]) == 0
    out = capsys.readouterr().out
    assert "/x/repo-abc123-1" in out and "diff base: def456 (main)" in out
    assert seen == {"owner_repo": "o/r", "ref": "b1", "account": "u2"}

    monkeypatch.setattr(review_clone, "clone",
                        lambda *a, **k: {"path": "/p", "sha": "s", "default_branch": "main",
                                         "base_sha": None})
    assert cli.main(["review-clone", "o/r", "b1"]) == 0
    assert "(no common history) (main)" in capsys.readouterr().out


def test_cli_clone_errors_go_to_stderr_and_usage_needs_both_args(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    monkeypatch.setattr(review_clone, "clone", lambda *a, **k: {"error": "is protected"})
    assert cli.main(["review-clone", "o/r", "b1"]) == 1
    assert "is protected" in capsys.readouterr().err
    assert cli.main(["review-clone", "o/r"]) == 2
    assert "usage" in capsys.readouterr().err
