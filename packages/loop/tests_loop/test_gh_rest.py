"""gh_rest: GraphQL refusal replays the merge path's gh calls over REST."""
import json

import pytest

from agentflow_loop import gh_rest

H = "a" * 40
REFUSAL = "HTTP 403: GitHub GraphQL is not available from Claude Code sessions; use the REST API"
PULL = {"number": 7, "title": "t", "html_url": "https://x/7", "body": "b", "state": "open",
        "draft": False, "head": {"sha": H, "ref": "feat"}, "base": {"ref": "main"},
        "user": {"login": "bob"}, "labels": [{"name": "x"}], "mergeable": True,
        "mergeable_state": "clean", "merged_at": None}


def fake(routes, refuse=True):
    calls = []

    def run(args, timeout=60.0):
        calls.append(tuple(args))
        if args[0] != "api":
            return (1, "", REFUSAL) if refuse else (0, "porcelain", "")
        for key, out in routes.items():
            if key in " ".join(args):
                return (0, out if isinstance(out, str) else json.dumps(out), "")
        return 1, "", "HTTP 404"
    return run, calls


def test_porcelain_success_is_untouched():
    run, calls = fake({}, refuse=False)
    assert gh_rest.gh("pr", "view", "7", "--json", "state", runner=run) == "porcelain"
    assert calls == [("pr", "view", "7", "--json", "state")]


def test_other_failure_does_not_fall_back():
    def run(args, timeout=60.0):
        return 1, "", "HTTP 404: Not Found"
    assert gh_rest.gh("pr", "view", "7", "--json", "state", runner=run) is None


def test_refusal_detection():
    assert gh_rest.refused(REFUSAL)
    assert gh_rest.refused(REFUSAL + " (gh api repos/{owner}/{repo}/...). To open a pull request")
    assert not gh_rest.refused("HTTP 403: rate limit")
    assert not gh_rest.refused("")


@pytest.mark.parametrize("text", [
    "GraphQL: Resource not accessible by integration (repository.pullRequest) HTTP 403",
    "HTTP 403: Resource not accessible by personal access token (https://api.github.com/graphql)",
    "HTTP 403: Although you appear to have the correct authorization credentials, the org "
    "has enabled SAML SSO (https://api.github.com/graphql)",
    "HTTP 403: graphql rate limit exceeded",
])
def test_genuine_graphql_403_is_not_the_refusal(text):
    assert not gh_rest.refused(text)


def test_genuine_graphql_403_surfaces_as_error_without_rest():
    calls = []

    def run(args, timeout=60.0):
        calls.append(tuple(args))
        return 1, "", "GraphQL: Resource not accessible by integration (repository) HTTP 403"
    assert gh_rest.gh("pr", "merge", "7", "--repo", "o/r", "--merge",
                      "--match-head-commit", H, runner=run) is None
    assert calls == [("pr", "merge", "7", "--repo", "o/r", "--merge", "--match-head-commit", H)]


def test_view_maps_fields():
    run, calls = fake({"pulls/7/files": [{"filename": "a.py", "additions": 1, "deletions": 2}],
                       "issues/7/comments": [{"body": "hi", "user": {"login": "u"},
                                              "created_at": "T"}],
                       "pulls/7": PULL})
    out = json.loads(gh_rest.gh(
        "pr", "view", "7", "--repo", "o/r", "--json",
        "headRefOid,headRefName,baseRefName,state,mergeable,mergeStateStatus,isDraft,author,"
        "labels,files,comments,mergeCommit", runner=run))
    assert out["headRefOid"] == H and out["headRefName"] == "feat" and out["baseRefName"] == "main"
    assert out["state"] == "OPEN" and out["mergeable"] == "MERGEABLE"
    assert out["mergeStateStatus"] == "CLEAN" and out["isDraft"] is False
    assert out["author"] == {"login": "bob"} and out["labels"] == [{"name": "x"}]
    assert out["files"][0]["path"] == "a.py"
    assert out["comments"] == [{"body": "hi", "author": {"login": "u"}, "createdAt": "T"}]
    assert out["mergeCommit"] is None
    assert any("repos/o/r/pulls/7" in " ".join(c) for c in calls)


def test_view_only_requested_fields_and_merged_state():
    merged = dict(PULL, state="closed", merged_at="T", merge_commit_sha="c" * 40, mergeable=None,
                  mergeable_state="unknown")
    run, _ = fake({"pulls/7": merged})
    out = json.loads(gh_rest.gh("pr", "view", "7", "--repo", "o/r", "--json",
                                "state,mergeCommit,mergeable", runner=run))
    assert out == {"state": "MERGED", "mergeCommit": {"oid": "c" * 40}, "mergeable": "UNKNOWN"}


def test_view_missing_pr_is_none():
    run, _ = fake({})
    assert gh_rest.gh("pr", "view", "9", "--repo", "o/r", "--json", "state", runner=run) is None


def test_list_open_paginates():
    page1 = [dict(PULL, number=i) for i in range(100)]
    page2 = [dict(PULL, number=100)]
    run, calls = fake({"&page=1": page1, "&page=2": page2})
    out = json.loads(gh_rest.gh("pr", "list", "--repo", "o/r", "--state", "open", "--json",
                                "number,headRefOid,isDraft", "--limit", "500", runner=run))
    assert len(out) == 101 and out[0] == {"number": 0, "headRefOid": H, "isDraft": False}
    assert any("state=open" in " ".join(c) for c in calls)


def _merge(pull, polls=None):
    """Run a pinned REST merge against `pull` (or a sequence of reads); (result, calls)."""
    reads = list(polls) if polls is not None else [pull]
    calls = []

    def run(args, timeout=60.0):
        calls.append(tuple(args))
        if args[0] != "api":
            return 1, "", REFUSAL
        if "PUT" in args:
            return 0, json.dumps({"merged": True}), ""
        got = reads.pop(0) if len(reads) > 1 else reads[0]
        return (0, json.dumps(got), "") if got is not None else (1, "", "HTTP 404")
    out = gh_rest.gh("pr", "merge", "7", "--repo", "o/r", "--merge",
                     "--match-head-commit", H, runner=run)
    return out, calls


def _puts(calls):
    return [c for c in calls if c[0] == "api" and "PUT" in c]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(gh_rest, "_sleep", slept.append)
    return slept


@pytest.mark.parametrize("state", ["clean", "unstable", "has_hooks"])
def test_merge_pins_sha_and_merge_method(state):
    out, calls = _merge(dict(PULL, mergeable_state=state))
    assert out is not None
    get = [c for c in calls if c[0] == "api"][0]
    assert get == ("api", "repos/o/r/pulls/7")
    api = _puts(calls)[0]
    assert api[1:3] == ("-X", "PUT") and "repos/o/r/pulls/7/merge" in api
    assert "merge_method=merge" in api and f"sha={H}" in api


@pytest.mark.parametrize("pull,reason", [
    (dict(PULL, mergeable_state="blocked"), "mergeable_state is blocked"),
    (dict(PULL, mergeable_state="behind"), "mergeable_state is behind"),
    (dict(PULL, mergeable_state="dirty", mergeable=False), "mergeable_state is dirty"),
    (dict(PULL, mergeable_state="draft"), "mergeable_state is draft"),
    (dict(PULL, mergeable=False), "mergeable=False"),
    (dict(PULL, draft=True), "PR is a draft"),
    (dict(PULL, state="closed"), "PR is not open"),
    (dict(PULL, state="closed", merged_at="T"), "PR is not open"),
    (dict(PULL, head={"sha": "b" * 40, "ref": "feat"}), "head moved"),
    (None, "could not read the PR"),
])
def test_merge_refused_states_send_no_put(pull, reason, capsys):
    out, calls = _merge(pull)
    assert out is None and not _puts(calls)
    err = capsys.readouterr().err
    assert "refusing REST merge of #7" in err and reason in err


def test_merge_unknown_polls_then_refuses(_no_sleep, capsys):
    out, calls = _merge(dict(PULL, mergeable_state="unknown", mergeable=None))
    assert out is None and not _puts(calls)
    assert len(_no_sleep) == gh_rest._UNKNOWN_POLLS
    assert len([c for c in calls if c[0] == "api"]) == gh_rest._UNKNOWN_POLLS + 1
    assert "still unknown after polling" in capsys.readouterr().err


def test_merge_unknown_resolves_to_clean_then_merges(_no_sleep):
    pending = dict(PULL, mergeable_state="unknown", mergeable=None)
    out, calls = _merge(None, polls=[pending, pending, PULL])
    assert out is not None and len(_puts(calls)) == 1 and len(_no_sleep) == 2


def test_merge_unknown_resolves_to_blocked_refuses(_no_sleep):
    pending = dict(PULL, mergeable_state="unknown", mergeable=None)
    out, calls = _merge(None, polls=[pending, dict(PULL, mergeable_state="blocked")])
    assert out is None and not _puts(calls) and len(_no_sleep) == 1


def test_merge_never_squashes_or_rebases_or_unpinned():
    run, calls = fake({"pulls/7/merge": {}})
    for extra in (["--squash"], ["--rebase"]):
        assert gh_rest.gh("pr", "merge", "7", "--merge", "--match-head-commit", H, *extra,
                          runner=run) is None
    assert gh_rest.gh("pr", "merge", "7", "--merge", runner=run) is None
    assert gh_rest.gh("pr", "merge", "7", "--squash", "--match-head-commit", H, runner=run) is None
    assert not [c for c in calls if c[0] == "api"]


def test_merge_failure_is_none():
    run, calls = fake({"pulls/7/merge": "", "pulls/7": PULL})
    calls_put = []

    def failing_put(args, timeout=60.0):
        if "PUT" in args:
            calls_put.append(args)
            return 1, "", "HTTP 405: Pull Request is not mergeable"
        return run(args, timeout=timeout)
    assert gh_rest.gh("pr", "merge", "7", "--merge", "--match-head-commit", H,
                      runner=failing_put) is None
    assert len(calls_put) == 1


def test_comment_and_diff():
    run, calls = fake({"issues/7/comments": {"id": 1}, "pulls/7": "DIFF"})
    assert gh_rest.gh("pr", "comment", "7", "--repo", "o/r", "--body", "hello", runner=run) is not None
    assert gh_rest.gh("pr", "diff", "7", "--repo", "o/r", runner=run) == "DIFF"
    assert any("body=hello" in c for c in calls)
    assert any("application/vnd.github.diff" in " ".join(c) for c in calls)


def test_no_repo_uses_cwd_placeholders():
    run, calls = fake({"pulls/7": PULL})
    gh_rest.gh("pr", "view", "7", "--json", "mergeable", runner=run)
    assert "repos/{owner}/{repo}/pulls/7" in calls[-1]


def test_unsupported_call_is_none():
    run, _ = fake({})
    assert gh_rest.gh("pr", "close", "7", runner=run) is None
