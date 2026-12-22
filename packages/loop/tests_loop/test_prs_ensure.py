"""agentflow prs-ensure: fake gh and dict remote heads - no network, no git."""

import json
from types import SimpleNamespace

from agentflow_loop import merge_ready, prs_ensure

SLUG = "o/AgentFlow"
MAIN = "m" * 40
HEAD = "b" * 40
PR_HEAD = "a" * 40

BLOCK = """\
# {stem}

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | {status} |
| Branch | {branch} |
{extra}<!-- queue:end -->
"""


def directive(root, stem, status="Review", branch="directive/x", base=None):
    """A minimal directive file under root/docs/directives with a queue block."""
    d = root / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    extra = f"| Base branch | {base} |\n" if base else ""
    (d / f"{stem}.md").write_text(
        BLOCK.format(stem=stem, status=status, branch=branch, extra=extra),
        encoding="utf-8")


def fake(heads=None, prs=None, create="https://example.test/pr/1", fail_create=()):
    """gh answers pr list, pr view and pr create (create is recorded, and
    answers None for a head in fail_create); remote_head reads a dict."""
    calls = []
    heads = {"main": MAIN, **(heads or {})}

    def gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "list"):
            return json.dumps(prs or [])
        if args[:2] == ("pr", "view"):
            return json.dumps({"files": [], "comments": [], "headRefOid": PR_HEAD,
                               "isDraft": False, "baseRefName": "main"})
        if args[:2] == ("pr", "create"):
            head = args[args.index("--head") + 1]
            return None if head in fail_create else create
        return ""

    return SimpleNamespace(
        gh=gh,
        remote_head=lambda ref: heads.get(ref),
        review_hold=lambda branch, head, view: None,
        verify=lambda branch, base: SimpleNamespace(
            safe=True, head=PR_HEAD, line="safe-merge: verified " + PR_HEAD[:7], reasons=[]),
    ), calls


def creates(calls):
    return [c for c in calls if c[:2] == ("pr", "create")]


def test_a_pushed_review_branch_would_pose_dry_and_poses_on_apply(tmp_path):
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    seams, calls = fake(heads={"directive/demo": HEAD})
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(), apply=False, seams=seams)
    assert [(o.action, o.title, o.detail) for o in out] == \
        [("would pose", "Demo_Directive", "directive/demo")]
    assert creates(calls) == []

    seams, calls = fake(heads={"directive/demo": HEAD})
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(), apply=True, seams=seams)
    assert [(o.action, o.title, o.detail) for o in out] == \
        [("posed", "Demo_Directive", "directive/demo")]
    [create] = creates(calls)
    assert create[create.index("--head") + 1] == "directive/demo"
    assert create[create.index("--base") + 1] == "main"
    assert create[create.index("--title") + 1] == "Demo_Directive"
    assert "docs/directives/Demo_Directive.md" in create[create.index("--body") + 1]


def test_a_branch_with_an_open_pr_is_skipped_silently(tmp_path):
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    seams, calls = fake(heads={"directive/demo": HEAD})
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches={"directive/demo"},
                            apply=True, seams=seams)
    assert out == [] and creates(calls) == []


def test_the_open_pr_list_is_not_capped_at_fifty(tmp_path, monkeypatch):
    """open_branches decides 'already has a PR': a truncated list would pose a
    duplicate PR for an old branch."""
    seams, calls = fake()
    monkeypatch.setattr(prs_ensure.merge_ready, "default_seams", lambda repo: seams)
    args = SimpleNamespace(repo=str(tmp_path), slug=SLUG, apply=False)
    prs_ensure.main(args)
    [lst] = [c for c in calls if c[:2] == ("pr", "list")]
    assert int(lst[lst.index("--limit") + 1]) > 50


def test_a_branch_not_on_origin_is_held(tmp_path):
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    seams, calls = fake()                                   # heads has only main
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(), apply=True, seams=seams)
    assert [(o.action, o.detail) for o in out] == [("pose held", "branch not on origin")]
    assert creates(calls) == []


def test_a_branch_with_no_commits_vs_main_is_held(tmp_path):
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    seams, calls = fake(heads={"directive/demo": MAIN})
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(), apply=True, seams=seams)
    assert [(o.action, o.detail) for o in out] == [("pose held", "no commits vs main")]
    assert creates(calls) == []


def test_an_empty_or_non_directive_branch_is_held(tmp_path):
    directive(tmp_path, "No_Branch", branch="")
    directive(tmp_path, "Odd_Branch", branch="feature/not-a-directive")
    seams, calls = fake(heads={"feature/not-a-directive": HEAD})
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(), apply=True, seams=seams)
    assert [(o.title, o.action) for o in out] == \
        [("No_Branch", "pose held"), ("Odd_Branch", "pose held")]
    assert creates(calls) == []


def test_rows_not_in_review_are_never_looked_at(tmp_path):
    for i, status in enumerate(("Queued", "In progress", "Blocked")):
        directive(tmp_path, f"Row_{i}", status=status, branch=f"directive/row{i}")
    seams, calls = fake(heads={f"directive/row{i}": HEAD for i in range(3)})
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(), apply=True, seams=seams)
    assert out == [] and calls == []


def test_a_failed_create_is_an_error_and_the_pass_moves_on(tmp_path):
    directive(tmp_path, "A_Directive", branch="directive/a")
    directive(tmp_path, "B_Directive", branch="directive/b")
    seams, calls = fake(heads={"directive/a": HEAD, "directive/b": HEAD},
                        fail_create=("directive/a",))
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(), apply=True, seams=seams)
    assert [(o.title, o.action, o.detail) for o in out] == [
        ("A_Directive", "pose error", "gh pr create failed"),
        ("B_Directive", "posed", "directive/b"),
    ]
    assert len(creates(calls)) == 2


def test_sweep_poses_missing_review_prs_before_verifying(tmp_path):
    """Step 0 of merge-ready: a Review row whose branch is absent from the
    open-PR list emits its 'would pose' line ahead of the verify outcomes."""
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    prs = [{"number": 1, "title": "PR 1", "headRefName": "other",
            "headRefOid": PR_HEAD, "baseRefName": "main", "isDraft": False}]
    seams, calls = fake(heads={"directive/demo": HEAD}, prs=prs)
    out = merge_ready.sweep(tmp_path, slug=SLUG, seams=seams)
    assert [(o.number, o.action) for o in out] == [(0, "would pose"), (1, "would merge")]
    assert out[0].title == "Demo_Directive" and out[0].detail == "directive/demo"
    assert creates(calls) == []                             # dry run poses nothing
    rendered = merge_ready.render(out, False)
    assert rendered.index("would pose") < rendered.index("would merge")


def test_sweep_apply_poses_then_verifies_the_new_pr(tmp_path):
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    seams, calls = fake(heads={"directive/demo": HEAD})
    out = merge_ready.sweep(tmp_path, slug=SLUG, apply=True, seams=seams)
    assert [(o.action, o.title) for o in out] == [("posed", "Demo_Directive")]
    assert creates(calls) and creates(calls)[0][creates(calls)[0].index("--head") + 1] \
        == "directive/demo"


def test_no_directives_dir_is_a_no_op(tmp_path):
    seams, calls = fake()
    assert prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(),
                             apply=True, seams=seams) == []
    assert calls == []


def test_a_row_base_branch_wins_over_the_repo_default(tmp_path):
    """A queue row carrying | Base branch | poses against that branch, even
    when the repo default would answer something else."""
    directive(tmp_path, "Demo_Directive", branch="directive/demo", base="develop")
    seams, calls = fake(heads={"directive/demo": HEAD, "develop": "d" * 40})
    seams.default_branch = lambda root: "master"
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(),
                            apply=True, seams=seams)
    assert [(o.action,) for o in out] == [("posed",)]
    [create] = creates(calls)
    assert create[create.index("--base") + 1] == "develop"


def test_the_repo_default_is_the_base(tmp_path):
    """No | Base branch | on the row: the seams' default_branch(repo_root)
    answers - a master-default repo poses against master."""
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    seams, calls = fake(heads={"directive/demo": HEAD, "master": "e" * 40})
    seams.default_branch = lambda root: "master"
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(),
                            apply=True, seams=seams)
    assert [(o.action,) for o in out] == [("posed",)]
    [create] = creates(calls)
    assert create[create.index("--base") + 1] == "master"


def test_an_older_zero_arg_default_branch_still_answers(tmp_path):
    """merge_ready.default_seams' zero-argument default_branch (the sweep's own
    seams) resolves the same way the new one-argument form does."""
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    seams, calls = fake(heads={"directive/demo": HEAD, "master": "e" * 40})
    seams.default_branch = lambda: "master"
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(),
                            apply=True, seams=seams)
    [create] = creates(calls)
    assert create[create.index("--base") + 1] == "master"


def test_the_hold_names_the_real_base(tmp_path):
    """'no commits vs' names the base it actually compared, not a literal main."""
    directive(tmp_path, "Demo_Directive", branch="directive/demo")
    seams, calls = fake(heads={"directive/demo": HEAD, "master": HEAD})
    seams.default_branch = lambda root: "master"
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(),
                            apply=True, seams=seams)
    assert [(o.action, o.detail) for o in out] == \
        [("pose held", "no commits vs master")]
    assert creates(calls) == []


def test_a_forced_base_overrides_row_and_default(tmp_path):
    """base= pins every row: the row's | Base branch | and the repo default
    are both ignored."""
    directive(tmp_path, "Demo_Directive", branch="directive/demo", base="develop")
    seams, calls = fake(heads={"directive/demo": HEAD, "release/1": "f" * 40})
    seams.default_branch = lambda root: "master"
    out = prs_ensure.ensure(tmp_path, slug=SLUG, open_branches=set(),
                            apply=True, seams=seams, base="release/1")
    [create] = creates(calls)
    assert create[create.index("--base") + 1] == "release/1"
