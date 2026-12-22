"""head_resolve: making a row's recorded Head commit visible on this install.

The -> Review write records `Head remote` as the answering remote's
account/repo path (rfd62794/agentflow) because a local remote NAME means a
different remote on every install - the 2026-10-01 shape that made mark_done
read an org-copy ref at a main commit as "never diverged" while the real head
lived unfetched on rfd62794. The "two accounts" here are two tmp_path-local
bares; nothing ever touches a real remote.
"""

from pathlib import Path

from directive_queue_mcp import head_resolve
from directive_queue_mcp.queue_state import QueueState
from tests_queue.conftest import run_git


def _peer_bare(tmp_path: Path, name: str = "peer") -> Path:
    bare = tmp_path / f"{name}.git"
    run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    return bare


def _commit_only_on_peer(tmp_path: Path, peer_bare: Path) -> str:
    """A commit the fixture checkout cannot see: made in a scratch clone of its
    origin and pushed only to the peer bare."""
    other = tmp_path / "other"
    run_git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(other))
    (other / "work.txt").write_text("real work\n", encoding="utf-8")
    run_git(other, "add", ".")
    run_git(other, "commit", "-q", "-m", "work pushed only to the peer")
    run_git(other, "remote", "add", "peer", str(peer_bare))
    run_git(other, "push", "-q", "peer", "main")
    return run_git(other, "rev-parse", "HEAD").strip()


def test_account_path_normalizes_every_url_form_to_account_repo():
    assert head_resolve.account_path("https://github.com/RFD62794/AgentFlow.git") \
        == "rfd62794/agentflow"
    assert head_resolve.account_path("git@github.com-personal:rfd62794/agentflow") \
        == "rfd62794/agentflow"
    assert head_resolve.account_path("https://token@github.com/org/repo/") == "org/repo"


def test_remote_account_reads_the_remotes_url(repo):
    url = run_git(repo, "remote", "get-url", "origin").strip()
    assert head_resolve.remote_account(repo, "origin") == head_resolve.account_path(url)
    assert head_resolve.remote_account(repo, "nosuch-remote") is None


def test_ensure_head_is_none_when_the_commit_is_already_local(repo):
    head = run_git(repo, "rev-parse", "HEAD").strip()
    state = QueueState("Review", "devin", "directive/demo", head_commit=head)
    assert head_resolve.ensure_head(repo, state) is None


def test_ensure_head_is_none_when_no_head_commit_is_recorded(repo):
    state = QueueState("Review", "devin", "directive/demo")
    assert head_resolve.ensure_head(repo, state) is None


def test_ensure_head_fetches_the_remote_the_row_names(repo, tmp_path):
    peer = _peer_bare(tmp_path)
    sha = _commit_only_on_peer(tmp_path, peer)
    run_git(repo, "remote", "add", "peer", str(peer))
    state = QueueState("Review", "devin", "directive/demo", head_commit=sha,
                       head_remote=head_resolve.account_path(str(peer)))
    assert head_resolve.ensure_head(repo, state) is None
    assert run_git(repo, "cat-file", "-t", sha).strip() == "commit"


def test_ensure_head_refuses_when_no_local_remote_reaches_the_account(repo, tmp_path):
    peer = _peer_bare(tmp_path)
    sha = _commit_only_on_peer(tmp_path, peer)
    account = head_resolve.account_path(str(peer))
    state = QueueState("Review", "devin", "directive/demo", head_commit=sha,
                       head_remote=account)
    assert head_resolve.ensure_head(repo, state) == \
        (f"Head commit {sha} is only on {account} (no local remote reaches it); "
         "fetch it before judging this row")


def test_ensure_head_refuses_when_the_matching_remote_cannot_be_fetched(repo, tmp_path):
    peer = _peer_bare(tmp_path)
    sha = _commit_only_on_peer(tmp_path, peer)
    gone = tmp_path / "gone.git"                                # never created
    run_git(repo, "remote", "add", "gone", str(gone))
    account = head_resolve.account_path(str(gone))
    state = QueueState("Review", "devin", "directive/demo", head_commit=sha,
                       head_remote=account)
    refusal = head_resolve.ensure_head(repo, state)
    assert f"only on {account}" in refusal and "fetch it" in refusal


def test_ensure_head_asks_every_checked_remote_when_no_remote_is_recorded(
        repo, tmp_path, monkeypatch):
    """A row written before Head remote existed fetches every remotes_to_check
    remote - origin plus every configured publish remote."""
    peer = _peer_bare(tmp_path)
    sha = _commit_only_on_peer(tmp_path, peer)
    run_git(repo, "remote", "add", "peer", str(peer))
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[collective]\npublish_remotes = ["'
                   + str(peer).replace("\\", "/") + '"]\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    state = QueueState("Review", "devin", "directive/demo", head_commit=sha)
    assert head_resolve.ensure_head(repo, state) is None
    assert run_git(repo, "cat-file", "-t", sha).strip() == "commit"


def test_ensure_head_refuses_when_no_checked_remote_carries_it(repo, tmp_path):
    peer = _peer_bare(tmp_path)
    sha = _commit_only_on_peer(tmp_path, peer)
    state = QueueState("Review", "devin", "directive/demo", head_commit=sha)
    refusal = head_resolve.ensure_head(repo, state)
    assert "only on a remote this checkout does not carry" in refusal
    assert "fetch it" in refusal


def test_ref_at_base_names_a_ref_holding_only_the_base(repo):
    """The org-copy shape: the remote twin sits exactly at Base commit while
    the real head is elsewhere - the ref's tip must not speak for the head."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "branch", "directive/demo", base)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    assert head_resolve.ref_at_base(repo, "directive/demo", base) == base
    # A ref with work of its own is not the stale-pointer shape.
    run_git(repo, "checkout", "-q", "directive/demo")
    (repo / "w.txt").write_text("x\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "w")
    run_git(repo, "push", "-q", "origin", "directive/demo", "-f")
    run_git(repo, "checkout", "-q", "main")
    assert head_resolve.ref_at_base(repo, "directive/demo", base) is None


def test_ref_at_base_is_none_without_a_ref_or_a_base(repo):
    base = run_git(repo, "rev-parse", "main").strip()
    assert head_resolve.ref_at_base(repo, "directive/absent", base) is None
    assert head_resolve.ref_at_base(repo, "directive/demo", None) is None
