"""Tests for the pure ref resolver: _ref_sha, _remotes, _remote_rank, _is_ancestor, _resolved_ref."""

from __future__ import annotations

from pathlib import Path

from agentflow_loop import directive_lint_refs as dlr

ROOT = Path("repo")
LOCAL = "feat"
ORIGIN = "refs/remotes/origin/feat"
UPSTREAM = "refs/remotes/upstream/feat"


def _git(refs, ancestors=(), calls=None, remote_code=0, remote_out="origin\nupstream\n"):
    """Fake git driven by a dict: refs maps a rev name to its sha, ancestors lists (older, newer) pairs."""
    table = {("remote",): (remote_code, remote_out)}
    for name, sha in refs.items():
        table[("rev-parse", "--verify", "--quiet", name)] = (0, sha + "\n")
    for older, newer in ancestors:
        table[("merge-base", "--is-ancestor", older, newer)] = (0, "")

    def git(repo_root, *args):
        if calls is not None:
            calls.append(args)
        return table.get(args, (1, ""))

    return git


def test_ref_sha_first_line_or_none():
    assert dlr._ref_sha(_git({LOCAL: "aaa\nbbb"}), ROOT, LOCAL) == "aaa"
    assert dlr._ref_sha(_git({}), ROOT, LOCAL) is None
    assert dlr._ref_sha(_git({LOCAL: ""}), ROOT, LOCAL) is None


def test_remotes_lists_names_and_falls_back():
    assert dlr._remotes(_git({}, remote_out="fork\norigin\n"), ROOT) == ["fork", "origin"]
    assert dlr._remotes(_git({}, remote_code=1, remote_out=""), ROOT) == ["origin", "upstream"]
    assert dlr._remotes(_git({}, remote_out="\n"), ROOT) == ["origin", "upstream"]


def test_remote_rank_origin_upstream_then_order():
    remotes = ["origin", "fork", "upstream"]
    assert dlr._remote_rank("origin", remotes) == 0
    assert dlr._remote_rank("upstream", remotes) == 1
    assert dlr._remote_rank("fork", remotes) == 3


def test_is_ancestor_only_on_exit_zero():
    yes = _git({}, ancestors=[("aaa", "bbb")])
    assert dlr._is_ancestor(yes, ROOT, "aaa", "bbb") is True
    assert dlr._is_ancestor(yes, ROOT, "bbb", "aaa") is False
    failing = lambda repo_root, *args: (128, "")
    assert dlr._is_ancestor(failing, ROOT, "aaa", "bbb") is False


def test_resolved_ref_none_resolves_anywhere():
    assert dlr._resolved_ref(_git({}), ROOT, LOCAL) is None


def test_resolved_ref_local_only_keeps_bare_name():
    assert dlr._resolved_ref(_git({LOCAL: "aaa"}), ROOT, LOCAL) == LOCAL


def test_resolved_ref_remote_newer_than_local_wins():
    git = _git({LOCAL: "aaa", ORIGIN: "bbb"}, ancestors=[("aaa", "bbb")])
    assert dlr._resolved_ref(git, ROOT, LOCAL) == "origin/feat"


def test_resolved_ref_local_ahead_of_remote_wins():
    git = _git({LOCAL: "bbb", ORIGIN: "aaa"}, ancestors=[("aaa", "bbb")])
    assert dlr._resolved_ref(git, ROOT, LOCAL) == LOCAL


def test_resolved_ref_same_sha_tie_keeps_bare_name():
    calls = []
    git = _git({LOCAL: "aaa", ORIGIN: "aaa"}, calls=calls)
    assert dlr._resolved_ref(git, ROOT, LOCAL) == LOCAL
    assert not any(args[0] == "merge-base" for args in calls)


def test_resolved_ref_diverged_prefers_origin():
    git = _git({LOCAL: "aaa", ORIGIN: "bbb", UPSTREAM: "ccc"})
    assert dlr._resolved_ref(git, ROOT, LOCAL) == "origin/feat"


def test_resolved_ref_diverged_upstream_beats_local():
    git = _git({LOCAL: "aaa", UPSTREAM: "ccc"})
    assert dlr._resolved_ref(git, ROOT, LOCAL) == "upstream/feat"


def test_resolved_ref_ff_fetches_when_remote_wins_and_local_is_ancestor():
    calls = []
    git = _git({LOCAL: "aaa", ORIGIN: "bbb"}, ancestors=[("aaa", "bbb")], calls=calls)
    assert dlr._resolved_ref(git, ROOT, LOCAL, ff=True) == "origin/feat"
    assert ("fetch", ".", "origin/feat:feat") in calls


def test_resolved_ref_no_fetch_without_ff_flag():
    calls = []
    git = _git({LOCAL: "aaa", ORIGIN: "bbb"}, ancestors=[("aaa", "bbb")], calls=calls)
    assert dlr._resolved_ref(git, ROOT, LOCAL) == "origin/feat"
    assert not any(args[0] == "fetch" for args in calls)


def test_resolved_ref_no_fetch_when_local_ahead_or_diverged_or_tied():
    cases = [
        ({LOCAL: "bbb", ORIGIN: "aaa"}, [("aaa", "bbb")]),
        ({LOCAL: "aaa", ORIGIN: "bbb"}, []),
        ({LOCAL: "aaa", ORIGIN: "aaa"}, []),
    ]
    for refs, ancestors in cases:
        calls = []
        dlr._resolved_ref(_git(refs, ancestors=ancestors, calls=calls), ROOT, LOCAL, ff=True)
        assert not any(args[0] == "fetch" for args in calls)


def test_resolved_ref_failed_fetch_is_ignored():
    git = _git({LOCAL: "aaa", ORIGIN: "bbb"}, ancestors=[("aaa", "bbb")])
    assert dlr._resolved_ref(git, ROOT, LOCAL, ff=True) == "origin/feat"
