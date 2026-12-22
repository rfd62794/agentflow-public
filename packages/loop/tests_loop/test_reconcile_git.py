"""Main_Reconcile_Step_Directive: the reconcile legs against real git.

tmp_path holds two `git init --bare` remotes (origin = canonical, forkcopy =
mirror) plus a working clone that has both, and peer/other clones that write
to each remote the way the queue's writers do. Every scenario asserts the
final refs and, via an argv-recording seam plus a recorded push seam, that no
--force / +refspec / reset / checkout happened anywhere. No network: the
remotes are local paths.
"""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import pushing, reconcile

GIT_CONF = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=")


def live_git(repo, *args):
    """The seam shape collective._git uses: bytes out, decoded utf-8/replace -
    text=True alone would decode under the locale (cp1252 on Windows) and turn
    the queue block's `·`/`→` into mojibake before merge_directive sees them."""
    r = subprocess.run(["git", "-C", str(repo), *GIT_CONF, *args],
                       capture_output=True)
    return r.returncode, (r.stdout + r.stderr).decode("utf-8",
                                                      errors="replace").strip()


def must_git(repo, *args):
    code, out = live_git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out.strip()


@pytest.fixture
def repos(tmp_path):
    """bare origin + bare forkcopy, work repo with both remotes, a peer clone on
    origin and another on forkcopy (the queue writers' stand-ins)."""
    origin, forkcopy = tmp_path / "origin.git", tmp_path / "forkcopy.git"
    repo, peer, other = tmp_path / "repo", tmp_path / "peer", tmp_path / "other"
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(origin))
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(forkcopy))
    must_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "init")
    must_git(repo, "remote", "add", "origin", str(origin))
    must_git(repo, "remote", "add", "forkcopy", str(forkcopy))
    must_git(repo, "push", "-q", "-u", "origin", "main")
    must_git(repo, "push", "-q", "forkcopy", "main")
    must_git(tmp_path, "clone", "-q", str(origin), str(peer))
    must_git(tmp_path, "clone", "-q", str(forkcopy), str(other))
    return SimpleNamespace(origin=origin, forkcopy=forkcopy, repo=repo,
                           peer=peer, other=other, tmp=tmp_path)


def settings(tmp_path, **cfg):
    table = {"enabled": True, "dry_run": False, "canonical": "origin"}
    table.update(cfg)
    sd = tmp_path / "state"
    return SimpleNamespace(name="test", state_dir=sd,
                           log_file=sd / "agentflow.log",
                           reconcile=table,
                           pulse=SimpleNamespace(push_remotes=()))


def seams(calls, pushes, notes):
    def git(repo, *args):
        calls.append(args)
        return live_git(repo, *args)

    def push(repo, url, refspec, gh_user=None, **kw):
        pushes.append((url, refspec, gh_user))
        return pushing.push(repo, url, refspec, gh_user)

    return SimpleNamespace(git=git, push=push, notify=notes.append,
                           exists=lambda p: Path(p).exists())


def run_pass(repos_, st, monkeypatch, calls=None, pushes=None, notes=None, state=None):
    calls, pushes, notes = calls or [], pushes or [], notes or []
    monkeypatch.setattr(reconcile, "REPO_ROOT", repos_.repo)
    out = reconcile.run(st, state if state is not None else {},
                        seams(calls, pushes, notes))
    return out, calls, pushes, notes


def sha_of(repo, ref="main"):
    return must_git(repo, "rev-parse", ref)


def assert_no_rewrite(calls, pushes):
    argv0 = [c[0] for c in calls]
    for bad in ("reset", "checkout", "stash", "clean", "push"):
        assert bad not in argv0, f"forbidden git call ran: {bad}"
    flat = [a for call in calls for a in call]
    assert "--force" not in flat and "--force-with-lease" not in flat
    assert "--no-verify" not in flat
    for _url, refspec, _u in pushes:
        assert not refspec.startswith("+") and "--force" not in refspec


def directive(body, *log_lines):
    from directive_queue_mcp import queue_block as qb
    return body + "\n" + qb.render(qb.QueueState("Queued", "devin",
                                                 log=tuple(log_lines))) + "\n"


BODY_C = "# Demo\n\n## Scope\n\nDo the canonical thing.\n"
BODY_O = "# Demo\n\n## Scope\n\nDo the OTHER thing - diverged body.\n"


def write_commit(repo, rel, text, message):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", message)


# --- the legs, real refs --------------------------------------------------------


def test_equal_changes_nothing(repos, tmp_path, monkeypatch):
    st = settings(tmp_path)
    out, calls, pushes, notes = run_pass(repos, st, monkeypatch)
    assert out["acted"] is False
    head = sha_of(repos.repo, "HEAD")
    assert sha_of(repos.origin) == head and sha_of(repos.forkcopy) == head
    assert pushes == [] and notes == []
    assert_no_rewrite(calls, pushes)


def test_local_behind_fast_forwards(repos, tmp_path, monkeypatch):
    write_commit(repos.peer, "new.txt", "v2\n", "upstream work")
    must_git(repos.peer, "push", "-q", "origin", "main")
    upstream = sha_of(repos.origin)
    before = sha_of(repos.repo, "HEAD")
    assert upstream != before

    st = settings(tmp_path)
    out, calls, pushes, notes = run_pass(repos, st, monkeypatch)
    assert out["acted"] is True
    assert sha_of(repos.repo, "HEAD") == upstream          # ff happened
    # the mirror leg ran on the pre-ff facts: forkcopy stays behind this pass
    assert sha_of(repos.forkcopy) == before
    assert pushes == [] and notes == []
    assert_no_rewrite(calls, pushes)


def test_mirror_behind_gets_the_canonical_sha(repos, tmp_path, monkeypatch):
    write_commit(repos.repo, "docs/directives/X.md",
                 directive(BODY_C, "2026-10-06 10:00 · t · none → Queued"),
                 "Queue: X.md none -> Queued")
    must_git(repos.repo, "push", "-q", "origin", "main")   # canonical only
    tip = sha_of(repos.repo, "HEAD")
    assert sha_of(repos.forkcopy) != tip                    # forkcopy behind

    st = settings(tmp_path)
    out, calls, pushes, notes = run_pass(repos, st, monkeypatch)
    assert pushes == [("forkcopy", f"{tip}:refs/heads/main", None)]
    assert sha_of(repos.forkcopy) == tip
    assert notes == []
    assert_no_rewrite(calls, pushes)


def test_queue_only_divergence_on_the_mirror_merges_under_the_rule(
        repos, tmp_path, monkeypatch):
    """The 2026-10-04 shape: the same directive file added on both sides with
    different hashes and a differing body - canonical's body wins, the status
    log is the union."""
    shared = "2026-10-06 10:00 · t · none → Queued"
    write_commit(repos.repo, "docs/directives/X.md",
                 directive(BODY_C, shared, "2026-10-06 10:30 · t · Queued → Approved"),
                 "Queue: X.md queued")
    must_git(repos.repo, "push", "-q", "origin", "main")   # canonical side only
    write_commit(repos.other, "docs/directives/X.md",
                 directive(BODY_O, shared, "2026-10-06 10:15 · t · Queued → Blocked"),
                 "Queue: X.md blocked")
    must_git(repos.other, "push", "-q", "origin", "main")  # other's origin = forkcopy
    assert sha_of(repos.repo, "HEAD") != sha_of(repos.forkcopy)

    st = settings(tmp_path)
    out, calls, pushes, notes = run_pass(repos, st, monkeypatch)

    merged = sha_of(repos.repo, "HEAD")
    assert sha_of(repos.origin) == merged                  # canonical got the merge
    assert sha_of(repos.forkcopy) == merged                 # mirror got canonical's sha
    text = (repos.repo / "docs" / "directives" / "X.md").read_text(encoding="utf-8")
    assert "canonical thing" in text and "OTHER thing" not in text
    assert "Queued → Approved" in text and "Queued → Blocked" in text
    assert notes == []
    assert_no_rewrite(calls, pushes)

    # a second pass on the converged state is a pure no-op
    pushes2, calls2 = [], []
    out2, calls2, pushes2, notes2 = run_pass(repos, st, monkeypatch,
                                             calls=calls2, pushes=pushes2)
    assert out2["acted"] is False and pushes2 == [] and notes2 == []


def test_a_real_commit_on_the_mirror_reports_and_pushes_nothing(
        repos, tmp_path, monkeypatch):
    write_commit(repos.other, "packages/x.py", "x = 1\n", "real work")
    must_git(repos.other, "push", "-q", "origin", "main")  # forkcopy ahead with code
    mirror_tip = sha_of(repos.forkcopy)
    base = sha_of(repos.repo, "HEAD")

    st = settings(tmp_path)
    out, calls, pushes, notes = run_pass(repos, st, monkeypatch)
    assert pushes == []
    assert len(notes) == 1 and "reconcile" in notes[0]
    assert sha_of(repos.origin) == base                    # nothing moved anywhere
    assert sha_of(repos.repo, "HEAD") == base
    assert sha_of(repos.forkcopy) == mirror_tip             # report, never fix
    assert_no_rewrite(calls, pushes)


def test_dry_run_logs_the_plan_and_changes_nothing(repos, tmp_path, monkeypatch):
    write_commit(repos.other, "docs/directives/Y.md",
                 directive(BODY_O, "2026-10-06 11:00 · t · none → Queued"),
                 "Queue: Y.md queued")
    must_git(repos.other, "push", "-q", "origin", "main")  # forkcopy ahead
    mirror_tip, base = sha_of(repos.forkcopy), sha_of(repos.repo, "HEAD")

    st = settings(tmp_path, dry_run=True)
    out, calls, pushes, notes = run_pass(repos, st, monkeypatch)
    assert sha_of(repos.repo, "HEAD") == base and sha_of(repos.forkcopy) == mirror_tip
    assert pushes == [] and notes == []
    log = (tmp_path / "state" / "agentflow.log").read_text(encoding="utf-8")
    assert "reconcile: would merge_remote forkcopy" in log
    # dry-run never ran a mutating command; fetch is the only writer-shaped read
    argv0 = [c[0] for c in calls]
    for bad in ("merge", "rebase", "add", "commit", "push", "reset"):
        assert bad not in argv0
