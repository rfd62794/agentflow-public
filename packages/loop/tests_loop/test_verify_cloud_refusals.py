"""PR #1391 review: a cloud result is refused when the base moved, and any
non-Linux red verdict for the same (repo, sha) wins over a cloud green. Missing
facts refuse."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import (evidence, merge_defer, review_step, safe_merge,
                            verify_cloud_evidence, verify_reports)
from tests_loop.test_merge_defer import _cloud_setup, _ledger
from tests_loop.test_verify_cloud_evidence import (BASE, GOOD_COUNTS, HEAD,
                                                   _accept, _settings)

MOVED = "c" * 40
RED_COUNTS = {"passed": 99, "failed": 1, "error": 0, "skipped": 0}


def _win(**over):
    d = {"type": "result", "id": "vr-w", "install": "tower", "repo": "AgentFlow",
         "sha": HEAD, "platform": "win32", "outcome": "not_safe", "safe": False,
         "counts": dict(RED_COUNTS)}
    d.update(over)
    return d


@pytest.mark.parametrize("tip", [MOVED, "", None, "main"])
def test_accept_refuses_a_moved_or_unknown_base(tmp_path, tip):
    ok, why = _accept(tmp_path, base_tip=tip)
    assert not ok and "base moved" in why


@pytest.mark.parametrize("record", [
    _win(),
    _win(platform=""),                                  # unstated is not Linux
    _win(counts={}),                                    # not_safe with no counts
    _win(outcome="conflict", counts={}),
    _win(outcome="surprise", counts={}),                # unknown outcome
    _win(outcome="inconclusive"),                       # killed, but a test had failed
    _win(outcome="moved", requested_sha="d" * 40),      # failures ran on THIS head
    _win(sha=HEAD[:12]),
])
def test_accept_refuses_when_a_non_linux_red_exists(tmp_path, record):
    ok, why = _accept(tmp_path, ledger=_ledger([record]))
    assert not ok and "red" in why


@pytest.mark.parametrize("record", [
    _win(repo="Other"),
    _win(sha=MOVED),
    _win(platform="linux"),
    _win(outcome="safe", safe=True, counts=dict(GOOD_COUNTS)),
    *[_win(outcome=o, counts={}) for o in (
        "moved", "expired", "died", "cloud-lost", "queue-timeout",
        "resource-kill", "verify-error", "inconclusive")],
])
def test_accept_ignores_records_that_are_not_a_non_linux_red(tmp_path, record):
    assert _accept(tmp_path, ledger=_ledger([record])) == (True, "")


def test_accept_refuses_without_a_readable_ledger(tmp_path):
    def boom():
        raise OSError("relay down")

    for ledger in (None, SimpleNamespace(read=boom)):
        ok, why = _accept(tmp_path, ledger=ledger)
        assert not ok and "ledger" in why


def _local_evidence(st, failed):
    evidence.write(st.state_dir, evidence.Evidence(
        repo="AgentFlow", branch="feat/clean", head=HEAD, base=BASE,
        merged_tree="t" * 40, suite={"passed": 10, "failed": failed, "skipped": 0},
        lint=None, scope=[], at="2026-12-09T10:00:00+00:00", by="tower"))


def test_accept_refuses_over_a_local_red_record(tmp_path):
    st = _settings(tmp_path)
    _local_evidence(st, failed=0)
    assert _accept(tmp_path, settings=st) == (True, "")
    _local_evidence(st, failed=1)
    ok, why = _accept(tmp_path, settings=st)
    assert not ok and "red" in why


def test_accept_refuses_over_a_red_lane_report_from_any_branch(tmp_path):
    st = _settings(tmp_path)
    verify_reports.save_report(Path(st.state_dir), "AgentFlow", "other/name", HEAD,
                               {"outcome": "not_safe", "safe": False})
    ok, why = _accept(tmp_path, settings=st)
    assert not ok and "red" in why


@pytest.mark.parametrize("kind", ["evidence", "report"])
def test_accept_refuses_an_unreadable_local_record(tmp_path, kind):
    st = _settings(tmp_path)
    path = evidence.path_for(st.state_dir, "AgentFlow", HEAD) if kind == "evidence" \
        else verify_reports.report_path(Path(st.state_dir), "AgentFlow", "b", HEAD)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{torn", encoding="utf-8")
    ok, why = _accept(tmp_path, settings=st)
    assert not ok and "unreadable" in why


def test_earlier_windows_red_beats_a_later_cloud_green(tmp_path):
    st, records, git, head, _base = _cloud_setup(tmp_path)
    red = [{"type": "request", "id": "vr-w", "repo": "AgentFlow", "sha": head,
            "requester": "devin-gh"}, _win()]
    sm = SimpleNamespace(git=git, ledger=_ledger(red + records))
    assert merge_defer._ledger_evidence(
        st, sm, "AgentFlow", "feat/clean", head, author="devin-gh",
        files=["packages/loop/agentflow_loop/clean_mod.py"], diff="+x = 1\n",
        builder="devin", repo_root=tmp_path, base="main") is None


def _merge_rep(tmp_path, *, live, base_sha=BASE, remote="origin"):
    st, records, git_cloud, head, _base = _cloud_setup(tmp_path)

    def git(repo, *a):
        if a[:1] == ("ls-remote",):
            return (1, "") if live is None else (0, f"{live}\trefs/heads/main\n")
        return git_cloud(repo, *a)

    facts = SimpleNamespace(
        report={"tier": "ledger-cloud"}, builder="devin",
        files=["packages/loop/agentflow_loop/clean_mod.py"], diff="+x = 1\n")
    return verify_cloud_evidence.merge_rep(
        st, SimpleNamespace(git=git, ledger=_ledger(records)), "AgentFlow",
        tmp_path, head=head, base_sha=base_sha, facts=facts,
        view={"author": {"login": "devin-gh"}}, branch="feat/clean",
        remote=remote, base="main")


def test_merge_rep_requires_the_live_base_to_be_the_tested_base(tmp_path):
    assert _merge_rep(tmp_path, live=BASE) is not None
    assert _merge_rep(tmp_path, live=MOVED) is None          # stale tracking ref
    assert _merge_rep(tmp_path, live=None) is None           # remote cannot answer
    assert _merge_rep(tmp_path, live="") is None
    assert _merge_rep(tmp_path, live=MOVED, base_sha=MOVED) is None   # base moved
    assert _merge_rep(tmp_path, live=BASE, remote="") is None


def _run_merge(tmp_path, *, live_base):
    st, records, git_cloud, head, base_sha = _cloud_setup(tmp_path)
    repo_root = tmp_path / "AgentFlow"
    repo_root.mkdir()
    review_step.save_verdict(Path(st.reviews), "AgentFlow", "feat/clean", head,
                             {"verdict": "MERGE", "removed_tests": [], "findings": []})
    view = {"number": 12, "title": "Clean PR", "headRefName": "feat/clean",
            "headRefOid": head, "baseRefName": "main", "isDraft": False,
            "mergeable": "MERGEABLE", "author": {"login": "devin-gh"},
            "body": "", "comments": [],
            "files": [{"path": "packages/loop/agentflow_loop/clean_mod.py"}]}
    verified, comments = [], []

    def git(repo, *a):
        if a[:2] == ("remote", "-v"):
            return 0, "origin\thttps://github.com/o/AgentFlow.git (fetch)\n"
        if a[:1] == ("remote",):
            return 0, "origin\n"
        if a[:1] == ("ls-remote",):
            sha = live_base if a[-1] == "refs/heads/main" else head
            return 0, f"{sha}\t{a[-1]}\n"
        if a[:3] == ("rev-parse", "--verify", "-q"):
            return 0, base_sha + "\n"
        return git_cloud(repo, *a)

    def gh(*a):
        if a[:2] == ("pr", "view"):
            return json.dumps(view)
        if a[:2] == ("pr", "comment"):
            comments.append(a[-1])
        return ""

    def verify(branch, base, remote="origin"):
        verified.append(branch)
        return SimpleNamespace(safe=False, head=head, base_sha=base_sha,
                               reasons=["red"], line="", merged_tree="")

    sm = SimpleNamespace(
        gh=gh, git=git, verify=verify, mirror=lambda *a: (0, ""),
        diff=lambda n, slug=None: "+x = 1\n", directive_status=lambda b: None,
        canonical_remote=lambda: "origin", ledger=_ledger(records),
        mail=lambda *a: None)
    outs = safe_merge.merge(repo_root, ["12"], base="main", apply=True,
                            slug="o/AgentFlow", settings=st, seams=sm,
                            actor="devin-overseer")
    return outs, verified, comments


def test_merge_runs_the_suite_when_the_remote_base_moved(tmp_path):
    outs, verified, comments = _run_merge(tmp_path, live_base=MOVED)
    assert verified == ["feat/clean"]
    assert [o.action for o in outs] == ["not safe"] and not comments


def test_merge_comment_says_the_evidence_was_a_cloud_run(tmp_path):
    _outs, _verified, comments = _run_merge(tmp_path, live_base=BASE)
    assert len(comments) == 1
    assert "linux cloud run" in comments[0]
    assert "(merged-tree run" not in comments[0]
