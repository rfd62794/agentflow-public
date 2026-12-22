"""agentflow review-triage: fake seams and stored-report files - no network, no git."""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import (merge_defer, merge_ready, review_step, review_triage,
                            verify_reports)

HEAD = "a" * 40
HEAD2 = "c" * 40

BLOCK = """\
# {stem}
{scope}
<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | {status} |
| Branch | {branch} |
{extra}<!-- queue:end -->
"""


def directive(root, stem, status="Review", branch="directive/x",
              scope=None, base=None):
    d = root / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    extra = f"| Base branch | {base} |\n" if base else ""
    (d / f"{stem}.md").write_text(
        BLOCK.format(stem=stem, status=status, branch=branch, extra=extra,
                     scope=f"<!-- scope: {scope} -->" if scope else ""),
        encoding="utf-8")


def triage(**over):
    """A TriageFacts that passes steps 1-7; flip one thing per test."""
    base = dict(row="Row", repo="Repo", branch="directive/x",
                pr={"number": 1, "headRefName": "directive/x",
                    "headRefOid": HEAD, "baseRefName": "main"},
                head=HEAD, report={"sha": HEAD, "safe": True},
                scope=["src/**"], files=["src/x.py"], comments=["lgtm"],
                lookup_errors=[], merge_facts=None)
    base.update(over)
    return review_triage.TriageFacts(**base)


def merge_facts(**over):
    """A MergeFacts that defer_reason passes clean; flip one thing per test."""
    base = dict(repo="Repo", actor="devin-overseer", is_draft=False,
                base="main", expected_base="main", mergeable="MERGEABLE",
                head=HEAD, verified_sha=HEAD, files=["src/x.py"], diff="",
                comment_bodies=["lgtm"], verdict={"verdict": "MERGE"},
                report={"sha": HEAD, "safe": True, "reasons": []},
                lookup_errors=[], branch="directive/x", directive_status=None)
    base.update(over)
    return merge_defer.MergeFacts(**base)


def test_no_pr_is_needs_pr():
    assert review_triage.label(triage(pr=None)) == \
        ("needs-pr", "no open PR for directive/x")


def test_failed_lookup_is_needs_human_never_merge_ready():
    # a failed PR-list lookup is needs-human, not needs-pr
    assert review_triage.label(
        triage(pr=None, lookup_errors=["prs"]))[0] == "needs-human"
    # and a clean merge_facts never rescues any failed lookup
    for over in (dict(files=None), dict(comments=None), dict(head=None),
                 dict(lookup_errors=["view"])):
        lab, reason = review_triage.label(
            triage(merge_facts=merge_facts(), **over))
        assert lab == "needs-human" and "lookup failed:" in reason


def test_needs_robert_comment_is_needs_human():
    assert review_triage.label(
        triage(comments=["needs-robert: have a look"])) == \
        ("needs-human", "needs-robert comment")


def test_hold_path_and_protected_repo_are_needs_human(monkeypatch):
    monkeypatch.setattr(merge_ready, "PROTECTED",
                        {"ProtectedLists", "ProtectedApp"})
    lab, reason = review_triage.label(triage(files=["AGENTS.md"]))
    assert lab == "needs-human" and "AGENTS.md" in reason
    for repo in ("ProtectedLists", "ProtectedApp"):
        lab, reason = review_triage.label(triage(repo=repo))
        assert lab == "needs-human" and "protected" in reason


def test_missing_scope_marker_and_out_of_scope_file_are_needs_human():
    assert review_triage.label(triage(scope=None)) == \
        ("needs-human", "no <!-- scope: --> marker")
    lab, reason = review_triage.label(
        triage(files=["docs/a.md", "src/x.py"], scope=["docs/**"]))
    assert lab == "needs-human" and "src/x.py" in reason


def test_missing_report_or_other_head_is_needs_verify():
    assert review_triage.label(triage(report=None)) == \
        ("needs-verify", f"no stored verify report on head {HEAD[:7]}")
    lab, _ = review_triage.label(triage(report={"sha": HEAD2, "safe": True}))
    assert lab == "needs-verify"


def test_red_report_is_needs_verify():
    assert review_triage.label(
        triage(report={"sha": HEAD, "safe": False})) == \
        ("needs-verify", f"stored report on {HEAD[:7]} is not green")


def test_all_facts_pass_is_merge_ready_and_defer_reason_is_the_last_word():
    assert review_triage.label(triage(merge_facts=merge_facts())) == \
        ("merge-ready", "all facts pass")
    lab, reason = review_triage.label(
        triage(merge_facts=merge_facts(verdict=None)))
    assert lab == "needs-human" and reason == \
        "no stored review verdict for this head"


def _view(files=(), comments=(), head=HEAD, mergeable="MERGEABLE"):
    return {"files": [{"path": f} for f in files],
            "comments": [{"body": c} for c in comments],
            "headRefOid": head, "isDraft": False, "baseRefName": "main",
            "mergeable": mergeable}


def _seams(prs, views):
    def gh(*args):
        if args[:2] == ("pr", "list"):
            return json.dumps(prs)
        if args[:2] == ("pr", "view"):
            view = views.get(int(args[2]))
            return None if view is None else json.dumps(view)
        return ""
    return SimpleNamespace(
        gh=gh, diff=lambda n: "", default_branch=lambda: "main",
        remote_head=lambda ref: None, directive_status=lambda branch: None,
        sleep=lambda s: None)   # settle() backoff: 21 s per UNKNOWN PR otherwise


def _stored(state_dir, reviews, repo, branch, head, *, safe=True):
    """The verify report (and a MERGE verdict) the lane would have written."""
    rp = verify_reports.report_path(state_dir, repo, branch, head)
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text(json.dumps({"sha": head, "safe": safe, "reasons": [],
                              "line": f"safe-merge: verified {head[:7]}"}))
    vp = review_step.verdict_path(reviews, repo, branch, head)
    vp.parent.mkdir(parents=True, exist_ok=True)
    vp.write_text(json.dumps({"verdict": "MERGE"}))


def test_the_command_writes_nothing(tmp_path, capsys, monkeypatch):
    """Nine Review rows covering every label; rows()/main() change nothing."""
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    monkeypatch.delenv("AGENTFLOW_DISPATCHED", raising=False)
    repo = tmp_path.name
    settings = SimpleNamespace(state_dir=tmp_path / "state",
                               reviews=tmp_path / "reviews")
    directive(tmp_path, "No_PR", branch="directive/no-pr")
    directive(tmp_path, "View_Fail", branch="directive/view-fail", scope="src/**")
    directive(tmp_path, "Hold_Comment", branch="directive/hold-comment", scope="src/**")
    directive(tmp_path, "Hold_Path", branch="directive/hold-path", scope="src/**")
    directive(tmp_path, "No_Scope", branch="directive/no-scope")
    directive(tmp_path, "Out_Scope", branch="directive/out-scope", scope="docs/**")
    directive(tmp_path, "No_Report", branch="directive/no-report", scope="src/**")
    directive(tmp_path, "Red_Report", branch="directive/red-report", scope="src/**")
    directive(tmp_path, "Green", branch="directive/green", scope="src/**")
    prs = [{"number": n, "title": b, "headRefName": b, "headRefOid": HEAD,
            "baseRefName": "main", "isDraft": False}
           for n, b in enumerate((
               "directive/view-fail", "directive/hold-comment",
               "directive/hold-path", "directive/no-scope",
               "directive/out-scope", "directive/no-report",
               "directive/red-report", "directive/green"), start=1)]
    views = {1: None,
             2: _view(files=["src/x.py"], comments=["needs-robert: look"]),
             3: _view(files=["AGENTS.md"]),
             4: _view(files=["src/x.py"]),
             5: _view(files=["docs/ok.md", "src/x.py"]),
             6: _view(files=["src/x.py"]),
             7: _view(files=["src/x.py"]),
             8: _view(files=["src/x.py"])}
    _stored(settings.state_dir, settings.reviews, repo,
            "directive/red-report", HEAD, safe=False)
    _stored(settings.state_dir, settings.reviews, repo, "directive/green", HEAD)
    before = sorted(p.relative_to(tmp_path).as_posix()
                    for p in tmp_path.rglob("*"))
    got = {t.row: review_triage.label(t)[0]
           for t in review_triage.rows(tmp_path, "o/x", settings, _seams(prs, views))}
    assert got == {"No_PR": "needs-pr", "View_Fail": "needs-human",
                   "Hold_Comment": "needs-human", "Hold_Path": "needs-human",
                   "No_Scope": "needs-human", "Out_Scope": "needs-human",
                   "No_Report": "needs-verify", "Red_Report": "needs-verify",
                   "Green": "merge-ready"}
    rc = review_triage.main(
        SimpleNamespace(repo=str(tmp_path), slug="o/x", json=False),
        settings=settings, seams=_seams(prs, views))
    assert rc == 0
    table = capsys.readouterr().out
    assert table.index("merge-ready") < table.index("needs-verify")
    assert "merge-ready 1, needs-verify 2, needs-pr 1, needs-human 5" in table
    after = sorted(p.relative_to(tmp_path).as_posix()
                   for p in tmp_path.rglob("*"))
    assert after == before


def test_the_verb_is_registered_on_the_cli(capsys):
    """`agentflow review-triage --help` through cli.main - the same parser
    registration the command line hits (the raw uv-run help call is outside
    the sandbox allowlist)."""
    from agentflow_loop import cli
    with pytest.raises(SystemExit) as exc:
        cli.main(["review-triage", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "agentflow review-triage" in out and "--json" in out
