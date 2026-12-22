"""agentflow merge-unblock: fake gh and fake ledger - no network, no real gh."""

import argparse
import json
from types import SimpleNamespace

import pytest

from agentflow_loop import merge_unblock, review_step, verify_reports
from agentflow_loop.cli_commands import merge_unblock as cli_verb

SLUG = "o/AgentFlow"
H = "a" * 40


class Ledger:
    def __init__(self, records=()):
        self.records = list(records)

    def read(self):
        return list(self.records)

    def refresh(self):
        return self.read()

    def append(self, rec, message=""):
        self.records.append(rec)

    def requests(self):
        return [r for r in self.records if r["type"] == "request"]


@pytest.fixture
def box(tmp_path):
    repo = tmp_path / "AgentFlow"
    repo.mkdir()
    settings = SimpleNamespace(state_dir=tmp_path / "state", reviews=tmp_path / "reviews",
                               accounts={}, protected=[])
    return SimpleNamespace(repo=repo, settings=settings)


def pr(n, **over):
    row = {"number": n, "title": f"PR {n}", "headRefName": f"b{n}", "headRefOid": H,
           "baseRefName": "main", "isDraft": False}
    row.update(over)
    return row


def seams_for(prs, views=None, ledger=None):
    calls, views = [], views or {}

    def gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "list"):
            return json.dumps(prs)
        assert args[:2] == ("pr", "view"), f"merge-unblock must only read: {args}"
        n = int(args[2])
        row = next(p for p in prs if p["number"] == n)
        view = {"files": [{"path": "packages/loop/agentflow_loop/x.py"}], "comments": [],
                "headRefOid": row["headRefOid"], "isDraft": row["isDraft"],
                "baseRefName": row["baseRefName"], "mergeable": "MERGEABLE",
                "author": {"login": "someone"}, "body": ""}
        view.update(views.get(n, {}))
        return None if view.get("fail") else json.dumps(view)

    seams = SimpleNamespace(gh=gh, diff=lambda n, slug=None: "", directive_status=lambda b: None,
                            default_branch=lambda: "main",
                            ledger=Ledger() if ledger is None else ledger)
    return seams, calls


def reviewed(box, n, verdict="MERGE", head=H):
    review_step.save_verdict(box.settings.reviews, "AgentFlow", f"b{n}", head, {
        "verdict": verdict, "sha": head, "repo": "AgentFlow", "branch": f"b{n}", "pr": n,
        "reviewer": "subagent-sonnet", "recorded_by": "overseer",
        "source": "review-record", "reviewed_at": "2026-01-01T00:00:00+00:00"})


def verified(box, n, safe=True, outcome=None):
    verify_reports.save_report(box.settings.state_dir, "AgentFlow", f"b{n}", H, {
        "repo": "AgentFlow", "branch": f"b{n}", "sha": H, "safe": safe, "tier": "full",
        "outcome": outcome or ("safe" if safe else "not_safe")})


def run(box, seams, **kw):
    return merge_unblock.sweep(box.repo, settings=box.settings, slug=SLUG, seams=seams, **kw)


def buckets(result):
    return {i.number: i.bucket for i in result["items"]}


def test_each_open_pr_lands_in_exactly_one_bucket(box):
    prs = [pr(1), pr(2), pr(3), pr(4), pr(5, isDraft=True), pr(6, baseRefName="b1"),
           pr(7), pr(8), pr(9)]
    views = {7: {"mergeable": "CONFLICTING"},
             8: {"comments": [{"body": "needs-robert: buy the plan?"}], "isDraft": True},
             9: {"fail": True}}
    reviewed(box, 1)
    verified(box, 1)
    reviewed(box, 3)                       # reviewed, never verified
    reviewed(box, 4, "NEEDS_CHANGES")
    seams, _ = seams_for(prs, views)
    result = run(box, seams)
    assert [i.number for i in result["items"]] == list(range(1, 10))
    assert buckets(result) == {1: "mergeable", 2: "review", 3: "verify", 4: "changes",
                               5: "draft", 6: "stacked", 7: "conflicted", 8: "owner",
                               9: "unread"}


@pytest.mark.parametrize("safe,outcome,bucket", [
    (False, "not_safe", "changes"),
    (False, "inconclusive", "verify"),
    (False, "conflict", "conflicted"),
])
def test_a_stored_red_report_is_never_mergeable(box, safe, outcome, bucket):
    reviewed(box, 1)
    verified(box, 1, safe=safe, outcome=outcome)
    seams, _ = seams_for([pr(1)])
    assert buckets(run(box, seams)) == {1: bucket}


@pytest.mark.parametrize("path,bucket", [
    (".github/workflows/t.yml", "owner"),
    ("scripts/deploy.sh", "owner"),
    ("pyproject.toml", "gate"),
    ("packages/web/agentflow_web/pages.py", "gate"),
])
def test_reserved_paths_reach_the_owner_or_gate_only_once_ready(box, path, bucket):
    views = {1: {"files": [{"path": path}]}}
    seams, _ = seams_for([pr(1)], views)
    assert buckets(run(box, seams)) == {1: "review"}       # not the owner's yet
    reviewed(box, 1)
    verified(box, 1)
    assert buckets(run(box, seams)) == {1: bucket}


@pytest.mark.parametrize("body,bucket", [
    (f"VERDICT: CHANGES-NEEDED @ {H}", "changes"),
    (f"Review verdict: MERGE_WITH_NITS @ {H}, one nit", "comment"),
    (f"Linux verify of {H[:9]} merged onto main: one environment failure", "comment"),
])
def test_only_a_stated_rejection_is_the_builders_to_fix(box, body, bucket):
    views = {1: {"comments": [{"body": body, "author": {"login": "someone"}}]}}
    seams, _ = seams_for([pr(1)], views)
    assert buckets(run(box, seams)) == {1: bucket}


def test_the_default_screen_names_what_the_gate_holds(box):
    reviewed(box, 1)
    verified(box, 1)
    seams, _ = seams_for([pr(1)], {1: {"files": [{"path": "pyproject.toml"}]}})
    text = merge_unblock.render(run(box, seams), apply=False)
    assert "needs the owner: nothing" not in text
    assert "needs the owner: 1\n  #1 " in text and "dependencies" in text


def test_rows_past_the_screen_cap_are_still_named(box):
    prs = [pr(n) for n in range(1, merge_unblock.OWNER_N + 3)]
    views = {p["number"]: {"comments": [{"body": "needs-robert: ?"}]} for p in prs}
    seams, _ = seams_for(prs, views)
    text = merge_unblock.render(run(box, seams), apply=False)
    assert "+2 more: #11, #12" in text


@pytest.mark.parametrize("paths,diff,bucket,named", [
    (["pyproject.toml", ".github/workflows/t.yml"], "", "owner", "CI or deploy config"),
    (["pyproject.toml", "config/.env"], "", "owner", "secrets file"),
    (["pyproject.toml"], "+++ b/x\n+token = 'ghp_" + "a1B2" * 9 + "'\n", "owner",
     "secrets-looking"),
    (["pyproject.toml", "packages/web/agentflow_web/pages.py"], "", "gate", "visual"),
])
def test_a_first_hold_never_hides_a_later_one(box, paths, diff, bucket, named):
    reviewed(box, 1)
    verified(box, 1)
    seams, _ = seams_for([pr(1)], {1: {"files": [{"path": p} for p in paths]}})
    seams.diff = lambda n, slug=None: diff
    item = run(box, seams)["items"][0]
    assert item.bucket == bucket
    assert named in item.detail and "dependencies" in item.detail


def test_a_request_open_past_the_limit_is_not_offered_for_filing(box):
    heads = {n: str(n) * 40 for n in (1, 2, 3)}
    for n, head in heads.items():
        reviewed(box, n, head=head)
    old = {"type": "request", "id": "vr-old", "repo": "AgentFlow", "branch": "b3",
           "sha": heads[3]}
    seams, _ = seams_for([pr(n, headRefOid=head) for n, head in heads.items()],
                         ledger=Ledger([old]))
    items = run(box, seams, apply=True, limit=1)["items"]
    assert [r["pr"] for r in seams.ledger.requests()[1:]] == [1]
    assert items[2].action == "wait for the verify lane"
    assert "--apply files it" in items[1].action


def test_an_unknown_mergeable_is_read_again_before_sorting(box):
    seams, _ = seams_for([pr(1)])
    inner, answers = seams.gh, iter(["UNKNOWN", "CONFLICTING"])

    def gh(*args):
        out = inner(*args)
        if args[:2] == ("pr", "view"):
            out = json.dumps(dict(json.loads(out), mergeable=next(answers)))
        return out

    waits = []
    seams.gh, seams.sleep = gh, waits.append
    assert buckets(run(box, seams)) == {1: "conflicted"}
    assert waits == [5]


def test_dry_run_writes_nothing(box):
    reviewed(box, 1)
    seams, _ = seams_for([pr(1), pr(2)])
    result = run(box, seams)
    assert seams.ledger.records == []
    assert result["requests"] == ["#1 would file a verify request"]
    assert result["review_list"] == ""
    assert not (box.settings.state_dir / "merge-unblock").exists()


def test_apply_files_one_request_once_and_writes_the_review_list(box):
    reviewed(box, 1)
    seams, calls = seams_for([pr(1), pr(2)])
    first = run(box, seams, apply=True)
    second = run(box, seams, apply=True)
    filed = seams.ledger.requests()
    assert [(r["pr"], r["sha"], r["branch"]) for r in filed] == [(1, H, "b1")]
    assert first["requests"][0].startswith("#1 filed vr-")
    assert second["requests"] == []
    assert "a verify request is open" in second["items"][0].detail
    with open(second["review_list"], encoding="utf-8") as fh:
        assert fh.read().startswith(f"#2\tAgentFlow\t{H}\tb2\t")
    assert {c[:2] for c in calls} == {("pr", "list"), ("pr", "view")}


@pytest.mark.parametrize("extra,files_again", [
    ([], False),                                   # claimed or open: still running
    ([{"type": "result", "id": "vr-1"}], False),   # answered
    ([{"type": "unclaimed", "id": "vr-1"}], True),  # expired unserved
])
def test_no_second_request_beside_an_open_or_answered_one(box, extra, files_again):
    reviewed(box, 1)
    old = {"type": "request", "id": "vr-1", "repo": "AgentFlow", "branch": "b1",
           "sha": H[:12]}
    seams, _ = seams_for([pr(1)], ledger=Ledger([old, *extra]))
    run(box, seams, apply=True)
    assert len(seams.ledger.requests()) == (2 if files_again else 1)


def test_the_limit_caps_new_requests(box):
    heads = {n: str(n) * 40 for n in (1, 2, 3)}       # one request per head, not per PR
    for n, head in heads.items():
        reviewed(box, n, head=head)
    seams, _ = seams_for([pr(n, headRefOid=head) for n, head in heads.items()])
    run(box, seams, apply=True, limit=2)
    assert [r["pr"] for r in seams.ledger.requests()] == [1, 2]


def test_an_unreadable_ledger_files_nothing(box):
    class Broken(Ledger):
        def refresh(self):
            raise OSError("relay down")

    reviewed(box, 1)
    seams, _ = seams_for([pr(1)], ledger=Broken())
    result = run(box, seams, apply=True)
    assert seams.ledger.records == [] and "not filed" in result["requests"][0]


def test_a_protected_repo_is_refused_before_any_gh_call(box):
    box.settings.protected = ["AgentFlow"]
    seams, calls = seams_for([pr(1)])
    result = run(box, seams, apply=True)
    assert "protected" in result["error"] and calls == [] and result["items"] == []


def test_summary_names_only_the_owner_items_as_the_owners(box):
    views = {2: {"comments": [{"body": "needs-robert: publish this?"}]}}
    seams, _ = seams_for([pr(1), pr(2), pr(3, isDraft=True)], views)
    text = merge_unblock.render(run(box, seams), apply=False)
    owner = text.split("needs the owner: ")[1].split("review list")[0]
    assert owner.startswith("1\n") and "#2 " in owner
    assert "#1 " not in owner and "#3 " not in owner
    assert "3 open" in text and len(text.splitlines()) < 30


def test_apply_is_refused_for_a_dispatched_run(box, monkeypatch, capsys):
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    args = argparse.Namespace(apply=True, repo=None, slug=None, limit=3, json=False,
                              all=False)
    assert merge_unblock.main(args, settings=box.settings) == 3
    assert "dispatched" in capsys.readouterr().out.lower()


def test_the_verb_defaults_to_a_dry_run():
    parser = argparse.ArgumentParser()
    cli_verb.add_parser(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["merge-unblock", "--repo", "a", "--repo", "b"])
    assert args.apply is False and args.limit == 3 and args.repo == ["a", "b"]
