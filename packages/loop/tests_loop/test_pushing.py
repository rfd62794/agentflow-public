"""pushing.push: a git push that can carry a gh account's credentials (spec C3).

The seam is `run(argv, env=None) -> (code, output)`; tests drive it with a fake or
with real git against bare repos under tmp_path - never a network remote.
"""

import os
import subprocess
from types import SimpleNamespace

from agentflow_loop import pushing


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def must(repo, *args):
    code, out = git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out


def make_repo(tmp_path):
    bare, repo = tmp_path / "remote.git", tmp_path / "repo"
    must(tmp_path, "init", "-q", "-b", "main", "--bare", str(bare))
    must(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    must(repo, "add", ".")
    must(repo, "commit", "-q", "-m", "init")
    return repo, bare


def test_a_plain_push_uses_plain_git(tmp_path):
    repo, bare = make_repo(tmp_path)
    calls = []

    def run(argv, env=None):
        calls.append(list(argv))
        return subprocess.run(argv, capture_output=True, text=True).returncode, "out"

    ok, _ = pushing.push(repo, str(bare), "refs/heads/main:refs/heads/main",
                         seams=SimpleNamespace(run=run))
    assert ok
    [argv] = calls
    assert argv[:2] == ["git", "-C"] and argv[-3:] == ["push", str(bare), "refs/heads/main:refs/heads/main"]
    assert "credential.helper=!gh auth git-credential" not in argv
    assert must(bare, "rev-parse", "main") == must(repo, "rev-parse", "main")


def test_a_gh_user_push_sets_gh_token_and_the_credential_helper(tmp_path):
    calls = []

    def run(argv, env=None):
        calls.append((list(argv), env))
        if argv[:3] == ["gh", "auth", "token"]:
            return 0, "tok-abc\n"
        return 0, "pushed"

    ok, detail = pushing.push(tmp_path, "https://example.com/org/repo.git", "HEAD:main",
                              "other-user", seams=SimpleNamespace(run=run))
    assert ok and detail == "pushed"
    assert calls[0] == (["gh", "auth", "token", "-u", "other-user"], None)
    argv, env = calls[1]
    assert env["GH_TOKEN"] == "tok-abc"
    assert "credential.helper=" in argv
    assert "credential.helper=!gh auth git-credential" in argv
    assert argv[-2:] == ["https://example.com/org/repo.git", "HEAD:main"]
    assert "--force" not in argv


def test_a_gh_token_failure_never_reaches_the_push(tmp_path):
    calls = []

    def run(argv, env=None):
        calls.append(list(argv))
        return 1, "not logged in"

    ok, detail = pushing.push(tmp_path, "https://x", "HEAD:main", "u",
                              seams=SimpleNamespace(run=run))
    assert not ok and "not logged in" in detail
    assert calls == [["gh", "auth", "token", "-u", "u"]]     # the push was never attempted


def test_a_failing_push_reports_the_detail(tmp_path):
    repo, _ = make_repo(tmp_path)
    ok, detail = pushing.push(repo, str(tmp_path / "missing.git"), "HEAD:main")
    assert not ok and detail


def test_the_push_env_is_scrubbed_of_the_callers_venv(tmp_path, monkeypatch):
    """A push fires the remote's (and a hook-enabled target's) checks; under
    `uv run agentflow` the install's .venv must not leak into them - the
    2026-10-12 Svc_Dashboard pre-push abort."""
    foreign = tmp_path / "lane" / ".venv"
    scripts = foreign / ("Scripts" if os.name == "nt" else "bin")
    monkeypatch.setenv("VIRTUAL_ENV", str(foreign))
    monkeypatch.setenv("PATH", os.pathsep.join([str(scripts), os.environ["PATH"]]))
    envs = []

    def run(argv, env=None):
        envs.append(env)
        return 0, "ok"

    ok, _ = pushing.push(tmp_path, "https://x", "HEAD:main",
                         seams=SimpleNamespace(run=run))
    assert ok
    [env] = envs
    assert env is not None                      # never ambient inheritance
    assert "VIRTUAL_ENV" not in env
    assert str(scripts) not in env["PATH"].split(os.pathsep)
