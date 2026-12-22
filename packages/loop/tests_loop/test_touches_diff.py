"""Touches_And_Size_Lint: the verify-time `## Touches` audit — rows_for
gathers the branch-diff paths the directive never declared and render emits
the `touches:` warning lines. All fakes: a tmp docs/directives tree and an
injected git seam, never a real repo or queue."""

from agentflow_loop import touches_diff

BRANCH = "directive/demorepo-my-directive"

DIRECTIVE = """# My Directive

## Touches

packages/loop/**
docs/guide.md

<!-- queue:start -->

| Field | Value |
|---|---|
| Status | Review |
| Branch | directive/demorepo-my-directive |

<!-- queue:end -->
"""


def _repo(tmp_path, text=DIRECTIVE, name="My_Directive.md"):
    directives = tmp_path / "DemoRepo" / "docs" / "directives"
    directives.mkdir(parents=True, exist_ok=True)
    (directives / name).write_text(text, encoding="utf-8")
    return tmp_path / "DemoRepo"


def _git(names, code=0):
    return lambda repo, *args: (code, "\n".join(names))


def test_outside_flags_only_the_uncovered_paths():
    declared = ["packages/loop/**", "docs/guide.md"]
    changed = ["packages/loop/a.py", "docs/guide.md", "packages/queue/x.py"]
    assert touches_diff.outside(declared, changed) == ["packages/queue/x.py"]


def test_outside_is_empty_when_nothing_is_declared():
    assert touches_diff.outside(None, ["a/b.py"]) == []
    assert touches_diff.outside(["a/**"], []) == []


def test_render_emits_the_touches_warning_lines():
    rows = ["README.md", "packages/queue/x.py"]
    assert touches_diff.render(rows) == [
        "  touches: README.md is outside the directive's ## Touches",
        "  touches: packages/queue/x.py is outside the directive's ## Touches"]
    assert touches_diff.render([]) == []


def test_rows_for_flags_the_diff_files_outside_touches(tmp_path):
    repo = _repo(tmp_path)
    git = _git(["packages/loop/a.py", "docs/guide.md", "packages/queue/x.py"])
    assert touches_diff.rows_for(repo, BRANCH, "0" * 40, "1" * 40, git) == \
        ["packages/queue/x.py"]


def test_rows_for_is_empty_without_touches_or_for_other_branches(tmp_path):
    repo = _repo(tmp_path, DIRECTIVE.replace("## Touches", "## Notes"))
    git = _git(["packages/queue/x.py"])
    assert touches_diff.rows_for(repo, BRANCH, "0" * 40, "1" * 40, git) == []
    assert touches_diff.rows_for(repo, "feature/other", "0" * 40, "1" * 40, git) == []


def test_rows_for_fails_open_when_git_or_the_directive_cannot_answer(tmp_path):
    repo = _repo(tmp_path)
    dead = _git(["x.py"], code=128)
    assert touches_diff.rows_for(repo, BRANCH, "0" * 40, "1" * 40, dead) == []
    assert touches_diff.rows_for(tmp_path / "EmptyRepo", BRANCH,
                                 "0" * 40, "1" * 40, _git(["x.py"])) == []
