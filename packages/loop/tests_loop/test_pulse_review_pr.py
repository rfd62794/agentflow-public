"""pulse_steps.review_pr: a Review row's PR is posed on the flow pulse, with a
fake gh/remote_head/default_branch and a tmp workspace - no network, no git."""

import json
from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import merge_ready
from agentflow_loop.pulse_steps import review_pr

NOW = datetime(2026, 10, 10, 19, 0)
MAIN = "m" * 40
HEAD = "b" * 40

BLOCK = """\
# {stem}

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Review |
| Branch | {branch} |
<!-- queue:end -->
"""


def repo(workspace, name, stem="Row", branch="directive/row"):
    """A workspace repo with one Review directive; its scanner-shaped infos."""
    d = workspace / name / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{stem}.md"
    path.write_text(BLOCK.format(stem=stem, branch=branch), encoding="utf-8")
    return [SimpleNamespace(repo=name, path=path, queue_label="Review")]


def deps(*groups):
    return SimpleNamespace(
        directives=lambda: [info for group in groups for info in group])


def settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(state_dir=sd, log_file=sd / "tick.log")


def fake(heads=None, open_branches=(), fail_create=(), fail_list=False,
         default="main"):
    """gh answers pr list and pr create (create is recorded); remote_head and
    the repo-root default_branch read dicts."""
    calls = []
    heads = {"main": MAIN, **(heads or {})}

    def gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "list"):
            return None if fail_list else json.dumps(
                [{"headRefName": b} for b in open_branches])
        if args[:2] == ("pr", "create"):
            head = args[args.index("--head") + 1]
            return None if head in fail_create else "https://example.test/pr/9"
        return ""

    return SimpleNamespace(gh=gh, remote_head=lambda ref: heads.get(ref),
                           default_branch=lambda root: default), calls


def creates(calls):
    return [c for c in calls if c[:2] == ("pr", "create")]


def test_a_pushed_review_branch_poses_and_a_protected_repo_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    monkeypatch.setattr(merge_ready, "PROTECTED", {"ProtectedApp"})
    infos = repo(tmp_path, "RepoOne")
    prot = repo(tmp_path, "ProtectedApp", stem="Prot", branch="directive/prot")
    seams, calls = fake(heads={"directive/row": HEAD, "directive/prot": HEAD})
    notes = []
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos, prot), NOW,
                                   notes.append, seams=seams)
    assert out["posed"] == ["RepoOne/Row: posed directive/row"]
    assert out["held"] == [] and out["errors"] == []
    assert len(creates(calls)) == 1
    assert not any("ProtectedApp" in str(c) for c in calls)
    assert notes == ["review-pr: posed 1 PR(s): RepoOne/Row"]
    log = (tmp_path / "state" / "tick.log").read_text(encoding="utf-8")
    assert "review-pr: posed RepoOne/Row -> https://example.test/pr/9" in log


def test_a_gh_failure_is_an_errors_entry_and_the_tick_continues(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = repo(tmp_path, "RepoOne")
    seams, calls = fake(heads={"directive/row": HEAD}, fail_create=("directive/row",))
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                                   lambda text: None, seams=seams)
    assert out["errors"] == ["RepoOne/Row: pose error gh pr create failed"]
    assert out["posed"] == [] and out["held"] == []


def test_a_failed_pr_list_is_an_errors_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = repo(tmp_path, "RepoOne")
    seams, calls = fake(heads={"directive/row": HEAD}, fail_list=True)
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                                   lambda text: None, seams=seams)
    assert out["errors"] == ["RepoOne: gh pr list failed"]
    assert creates(calls) == []


def test_a_row_with_an_open_pr_is_silent(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = repo(tmp_path, "RepoOne")
    seams, calls = fake(heads={"directive/row": HEAD},
                        open_branches={"directive/row"})
    notes = []
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                                   notes.append, seams=seams)
    assert out == {"posed": [], "held": [], "errors": []}
    assert notes == [] and creates(calls) == []


def test_the_open_pr_list_is_not_capped_at_fifty(tmp_path, monkeypatch):
    """open_branches decides 'already has a PR': a truncated list would pose a
    duplicate PR for an old branch."""
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = repo(tmp_path, "RepoOne")
    seams, calls = fake(heads={"directive/row": HEAD})
    review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                             lambda text: None, seams=seams)
    lst = [c for c in calls if c[:2] == ("pr", "list")][0]
    assert int(lst[lst.index("--limit") + 1]) > 50


def test_a_held_row_is_named_against_its_real_base(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = repo(tmp_path, "RepoOne")
    seams, calls = fake(heads={"directive/row": HEAD, "master": HEAD}, default="master")
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                                   lambda text: None, seams=seams)
    assert out["held"] == ["RepoOne/Row: pose held no commits vs master"]


def test_a_master_default_repo_poses_against_master(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = repo(tmp_path, "PhantomArbiter")
    seams, calls = fake(heads={"directive/row": HEAD, "master": "e" * 40},
                        default="master")
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                                   lambda text: None, seams=seams)
    [create] = creates(calls)
    assert create[create.index("--base") + 1] == "master"
    assert out["posed"] == ["PhantomArbiter/Row: posed directive/row"]


def test_the_pass_returns_the_posed_held_errors_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    seams, calls = fake()
    out = review_pr.review_pr_pass(settings(tmp_path), deps(), NOW,
                                   lambda text: None, seams=seams)
    assert out == {"posed": [], "held": [], "errors": []}
    assert calls == []


# --- Flow_Budget_Squeeze: the cooperative deadline ----------------------------

def _two_repos(tmp_path):
    return (repo(tmp_path, "RepoA", stem="RowA", branch="directive/a")
            + repo(tmp_path, "RepoB", stem="RowB", branch="directive/b"))


def test_a_deadline_between_two_repos_leaves_the_second_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = _two_repos(tmp_path)
    seams, calls = fake(heads={"directive/a": HEAD, "directive/b": HEAD})
    now = {"t": 0.0}
    inner = seams.gh

    def slow_gh(*args):
        out = inner(*args)
        now["t"] += 31.0                      # every gh call 'takes' 31 s
        return out

    seams.gh = slow_gh
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                                   lambda text: None, seams=seams,
                                   deadline_s=30.0, clock=lambda: now["t"])
    assert out["bounded"] == ["review_pr: bounded"]
    assert out["errors"] == []                       # never overloaded onto errors
    assert not any("directive/b" in str(c) or "RepoB" in str(c) for c in calls)


def test_no_deadline_is_todays_behaviour_and_has_no_bounded_key(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = _two_repos(tmp_path)
    seams, calls = fake(heads={"directive/a": HEAD, "directive/b": HEAD})
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                                   lambda text: None, seams=seams)
    assert set(out) == {"posed", "held", "errors"}
    assert len(creates(calls)) == 2


def test_a_deadline_not_yet_reached_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "slug_of", lambda root: f"o/{root.name}")
    infos = _two_repos(tmp_path)
    seams, calls = fake(heads={"directive/a": HEAD, "directive/b": HEAD})
    out = review_pr.review_pr_pass(settings(tmp_path), deps(infos), NOW,
                                   lambda text: None, seams=seams,
                                   deadline_s=30.0, clock=lambda: 0.0)
    assert set(out) == {"posed", "held", "errors"} and len(creates(calls)) == 2
