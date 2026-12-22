"""directive_lint_verification_checks tests: the `verification-paths` check
against an injected fake git — section extraction (fences included, the queue
block excluded), the candidate-token rules, base resolution, both severities,
the same-basename suggestion and the `<!-- new: -->` opt-out.

Same seam convention as test_directive_lint_checks.py: the check is called
directly with a hand-built LintContext, so no test touches a live queue or a
real repo.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

# directive_lint must be imported first (see test_directive_lint_checks.py): it
# defines check/Finding/LintContext/CHECKS, then imports the checks modules on
# its tail — importing one of them first is a circular import by design.
from agentflow_loop import directive_lint
from agentflow_loop import directive_lint_verification_checks as dlvc
from directive_queue_mcp import queue_block as qb

_P = Path("D.md")


def _seams(git=None, default_branch="main"):
    """A fake seam bundle; each entry defaults to the harmless answer."""
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: None,
            default_branch=lambda repo_root: default_branch,
            merged=lambda repo_root, branch, into: False,
        ),
        git=git or (lambda repo, *a: (0, "")),
        read_state=lambda p: None,
        read_text=lambda p: None,
        directive_files=lambda ws, protected: [],
    )


def _ctx(*, state=None, seams=None) -> directive_lint.LintContext:
    return directive_lint.LintContext(
        workspace_root=Path("ws"), repo="DemoRepo", state=state,
        seams=seams or _seams(), protected=frozenset(), max_behind=200)


def _git_at_base(*, exists=(), tree=None, resolves=("main",)):
    """A fake git: rev-parse resolves the refs in `resolves`; `cat-file -e
    <base>:<p>` answers `exists` membership; `ls-tree` lists `tree` (defaults to
    `exists`)."""
    def git(repo, *args):
        if args[0] == "rev-parse":
            return (0, f"sha-of-{args[-1]}\n") if args[-1] in resolves else (128, "")
        if args[:2] == ("cat-file", "-e"):
            token = args[-1].split(":", 1)[-1]
            return (0, "") if token in set(exists) else (128, "fatal: not a path\n")
        if args[0] == "ls-tree":
            names = tree if tree is not None else sorted(exists)
            return (0, "".join(f"{n}\n" for n in names))
        return (0, "")
    return git


def test_the_check_is_registered():
    assert dlvc._verification_paths in directive_lint.CHECKS


# --- missing paths: the error and its suggestion ------------------------------------


class TestMissingPaths:
    def test_the_queue_done_path_shape_is_an_error_with_a_suggestion(self):
        """The motivating incident: a path named only inside the Verification
        fence, missing at base, its basename living elsewhere in the tree."""
        text = ("## Scope\n\nDo the thing.\n\n"
                "## Verification\n\n```\n"
                "uv run pytest -q packages/loop/tests_loop/test_architecture.py\n"
                "```\n")
        git = _git_at_base(tree=["packages/core/tests_core/test_architecture.py"])
        ctx = _ctx(state=qb.QueueState("In progress", "devin"), seams=_seams(git=git))
        hits = dlvc._verification_paths(text, _P, ctx)
        assert len(hits) == 1
        f = hits[0]
        assert f.code == "verification-path-missing" and f.level == "error"
        assert f.line == 8
        assert "packages/loop/tests_loop/test_architecture.py" in f.message
        assert "did you mean packages/core/tests_core/test_architecture.py" in f.message

    def test_a_missing_path_with_no_same_basename_has_no_suggestion(self):
        text = "## Verification\n\nuv run pytest -q pkg/gone.py\n"
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base(tree=["other/keep.py"]))))
        assert [f.code for f in hits] == ["verification-path-missing"]
        assert "did you mean" not in hits[0].message


# --- present paths ------------------------------------------------------------------


class TestPresentPaths:
    def test_a_file_present_at_base_passes(self):
        text = "## Verification\n\n```\nuv run pytest -q pkg/a.py pkg/b.py\n```\n"
        git = _git_at_base(exists={"pkg/a.py", "pkg/b.py"})
        assert dlvc._verification_paths(text, _P, _ctx(seams=_seams(git=git))) == []

    def test_a_directory_argument_present_at_base_passes(self):
        text = "## Verification\n\nuv run pytest -q packages/queue/tests_queue\n"
        git = _git_at_base(exists={"packages/queue/tests_queue"})
        assert dlvc._verification_paths(text, _P, _ctx(seams=_seams(git=git))) == []

    def test_a_missing_directory_argument_errors(self):
        text = "## Verification\n\nuv run pytest -q packages/queue/tests_queue\n"
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-missing"]


# --- paths the run will create: warning, not error ------------------------------------


class TestNewPaths:
    def test_a_missing_path_named_in_scope_is_only_a_warning(self):
        text = ("## Scope\n\n3. New tests in `packages/loop/tests_loop/test_new.py`.\n\n"
                "## Verification\n\n```\n"
                "uv run pytest -q packages/loop/tests_loop/test_new.py\n```\n")
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-new"]
        assert hits[0].level == "warning"
        assert "meant to be new" in hits[0].message

    def test_a_new_marker_silences_the_warning(self):
        text = ("## Scope\n\n3. New tests below. <!-- new: packages/loop/tests_loop/test_new.py -->\n\n"
                "## Verification\n\n```\n"
                "uv run pytest -q packages/loop/tests_loop/test_new.py\n```\n")
        assert dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base()))) == []

    def test_a_subpath_mention_does_not_count_as_named_elsewhere(self):
        """`other/pkg/gone.py` in Scope does not name `pkg/gone.py`."""
        text = ("## Scope\n\nTouches `other/pkg/gone.py`.\n\n"
                "## Verification\n\nuv run pytest -q pkg/gone.py\n")
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-missing"]


# --- candidate token rules ------------------------------------------------------------


class TestTokenRules:
    def test_a_pytest_node_id_is_stripped_before_lookup(self):
        text = "## Verification\n\nuv run pytest -q pkg/a.py::test_thing\n"
        git = _git_at_base(exists={"pkg/a.py"})
        assert dlvc._verification_paths(text, _P, _ctx(seams=_seams(git=git))) == []

    def test_a_line_reference_suffix_is_stripped(self):
        text = "## Verification\n\nsee pkg/a.py:12 then run it\n"
        git = _git_at_base(exists={"pkg/a.py"})
        assert dlvc._verification_paths(text, _P, _ctx(seams=_seams(git=git))) == []

    def test_absolute_paths_urls_flags_and_globs_are_ignored(self):
        text = ("## Verification\n\n```\n"
                "uv run pytest -q --tb=short /abs/x.py ~/home/x.py C:/win/x.py "
                "https://example.com/a/b.py tests/**/*.py src/{a,b}.py\n```\n")
        assert dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base()))) == []

    def test_bare_command_words_are_not_paths(self):
        text = "## Verification\n\nuv run pytest -q test_foo.py\n"
        assert dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base()))) == []

    def test_git_refs_are_not_paths(self):
        # 2026-10-04 (mail #1609): `git fetch && git diff origin/main` names a
        # ref, not a path the base must contain - rev-parse answers for it
        text = ("## Verification\n\n```\n"
                "git fetch origin && git diff origin/main --name-only\n"
                "uv run pytest -q pkg/a.py\n```\n")
        git = _git_at_base(exists={"pkg/a.py"}, resolves=("main", "origin/main"))
        assert dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=git))) == []

    def test_a_rev_range_is_not_a_path(self):
        text = ("## Verification\n\n```\n"
                "git diff HEAD..origin/main --name-only\n"
                "uv run pytest -q pkg/a.py\n```\n")
        git = _git_at_base(exists={"pkg/a.py"})
        assert dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=git))) == []

    def test_an_unresolvable_ref_shaped_token_still_checks_as_a_path(self):
        # rev-parse failing says "not a ref" - the path check still applies
        text = "## Verification\n\nuv run pytest -q origin/gone.py\n"
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-missing"]

    def test_a_cd_prefix_resolves_paths_relative_to_the_subdir(self):
        # `cd ts && npx vitest run tests/x.ts` - the arg lives under ts/,
        # not at the repo root (Demo_Importer_T5 false positive, mail #1609)
        text = ("## Verification\n\n```\n"
                "cd ts && npx vitest run tests/test_x.ts tests/test_y.ts\n```\n")
        git = _git_at_base(exists={"ts/tests/test_x.ts", "ts/tests/test_y.ts"})
        assert dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=git))) == []

    def test_a_missing_path_under_a_cd_prefix_still_errors(self):
        text = ("## Verification\n\n```\n"
                "cd ts && npx vitest run tests/gone.ts\n```\n")
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-missing"]
        assert "tests/gone.ts" in hits[0].message

    def test_word_pairs_ratios_and_slugs_on_prose_lines_are_not_paths(self):
        # mail #1609 shapes: `before/after`, `passed/failed/skipped`, `563/251`,
        # and a `provider/model` slug - all on non-command lines, none a path
        text = ("## Verification\n\n"
                "| test | `before/after` identical | returns passed/failed/skipped ints |\n"
                "> Confirm `deepseek/deepseek-v4-flash-0731` is still listed.\n"
                "not the stale 563/251 from either prior document\n"
                "```\nuv run pytest -q pkg/a.py\n```\n")
        git = _git_at_base(exists={"pkg/a.py"})
        assert dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=git))) == []

    def test_an_extensioned_path_in_prose_is_still_checked(self):
        # the extension requirement keeps prose claims honest: a table cell
        # naming a file that does not exist is still a finding
        text = ("## Verification\n\n"
                "| `fixtures/wolf.png` | file exists |\n"
                "```\nuv run pytest -q pkg/a.py\n```\n")
        git = _git_at_base(exists={"pkg/a.py"})
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=git)))
        assert [f.code for f in hits] == ["verification-path-missing"]


# --- section boundaries -----------------------------------------------------------------


class TestSectionBoundary:
    def test_fenced_lines_are_examined_but_the_next_section_is_not(self):
        text = ("## Verification\n\n```\nuv run pytest -q pkg/gone.py\n```\n\n"
                "## Report\n\n```\nuv run pytest -q pkg/also_gone.py\n```\n")
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-missing"]
        assert "pkg/gone.py" in hits[0].message
        assert "also_gone" not in hits[0].message

    def test_a_fenced_comment_line_does_not_end_the_section(self):
        """A `#`-led line inside a fence is a comment, not the next h1/h2."""
        text = ("## Verification\n\n```sh\n"
                "# run the focused test first\n"
                "uv run pytest -q pkg/gone.py\n```\n")
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-missing"]

    def test_a_tests_heading_is_matched_like_verification(self):
        text = "## Tests\n\nuv run pytest -q pkg/gone.py\n"
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-missing"]

    def test_no_verification_section_is_not_this_checks_finding(self):
        text = "## Scope\n\nuv run pytest -q pkg/gone.py\n"
        assert dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base()))) == []

    def test_the_queue_block_is_never_scanned(self):
        text = ("<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
                "| Status | Queued |\n| Branch | directive/not-a-repo-path |\n"
                "<!-- queue:end -->\n\n"
                "## Verification\n\nuv run pytest -q pkg/present.py\n")
        git = _git_at_base(exists={"pkg/present.py"})
        ctx = _ctx(state=qb.QueueState("Queued", "devin", "directive/not-a-repo-path"),
                   seams=_seams(git=git))
        assert dlvc._verification_paths(text, _P, ctx) == []


# --- base resolution --------------------------------------------------------------------


class TestBaseResolution:
    def test_no_resolvable_base_produces_nothing(self):
        text = "## Verification\n\nuv run pytest -q pkg/gone.py\n"
        ctx = _ctx(state=qb.QueueState("In progress", "devin"),
                   seams=_seams(git=_git_at_base(resolves=())))
        assert dlvc._verification_paths(text, _P, ctx) == []

    def test_the_base_commit_row_is_the_base(self):
        text = "## Verification\n\nuv run pytest -q pkg/gone.py\n"
        state = qb.QueueState("In progress", "devin", "directive/x",
                              "feature/base", base_commit="deadbeef")
        hits = dlvc._verification_paths(
            text, _P, _ctx(state=state,
                           seams=_seams(git=_git_at_base(resolves=("deadbeef",)))))
        assert [f.code for f in hits] == ["verification-path-missing"]
        assert "at deadbeef" in hits[0].message

    def test_the_base_branch_row_beats_the_default_branch(self):
        text = "## Verification\n\nuv run pytest -q pkg/gone.py\n"
        state = qb.QueueState("In progress", "devin", "directive/x", "feature/base")
        hits = dlvc._verification_paths(
            text, _P, _ctx(state=state,
                           seams=_seams(git=_git_at_base(resolves=("feature/base",)))))
        assert "at feature/base" in hits[0].message

    def test_no_queue_block_uses_the_default_branch(self):
        text = "## Verification\n\nuv run pytest -q pkg/gone.py\n"
        hits = dlvc._verification_paths(
            text, _P, _ctx(state=None, seams=_seams(git=_git_at_base())))
        assert "at main" in hits[0].message


# --- dedupe and seam failures -------------------------------------------------------------


class TestEdgeCases:
    def test_a_path_is_reported_once_at_its_first_line(self):
        text = ("## Verification\n\n"
                "uv run pytest -q pkg/gone.py\n"
                "uv run pytest -q pkg/gone.py pkg/also.py\n")
        git = _git_at_base(exists={"pkg/also.py"})
        hits = dlvc._verification_paths(text, _P, _ctx(seams=_seams(git=git)))
        assert len(hits) == 1 and hits[0].line == 3
        assert "pkg/gone.py" in hits[0].message

    def test_a_seam_error_on_a_path_produces_no_finding(self):
        text = "## Verification\n\nuv run pytest -q pkg/gone.py\n"

        def git(repo, *args):
            if args[0] == "rev-parse":
                return (0, "a000\n")
            if args[:2] == ("cat-file", "-e"):
                return (-1, "")                     # the seam itself could not answer
            return (0, "")
        assert dlvc._verification_paths(text, _P, _ctx(seams=_seams(git=git))) == []

    def test_a_raising_seam_produces_no_finding(self):
        text = "## Verification\n\nuv run pytest -q pkg/gone.py\n"

        def git(repo, *args):
            if args[0] == "rev-parse":
                return (0, "a000\n")
            if args[:2] == ("cat-file", "-e"):
                raise RuntimeError("seam down")
            return (0, "")
        assert dlvc._verification_paths(text, _P, _ctx(seams=_seams(git=git))) == []

    def test_pasted_test_output_lines_carry_no_path_claim(self):
        # review #1614 / fresh-cache finding: a `FAIL <path> > <test>` line is
        # the runner's display path inside pasted output — never a claim that
        # the path exists. The file is declared new elsewhere under ts/.
        text = ("## Verification\n\n"
                "```\n"
                "FAIL  tests/test_lua_executor_deep_args.ts > LuaExecutor\n"
                "Error: false\n"
                "Test Files  1 failed (1)   Tests  1 failed (1)\n"
                "  at generate (src/x.ts:12)\n"
                "```\n"
                "cd ts && npx vitest run test_lua_executor_deep_args.ts\n"
                "```\n"
                "uv run pytest -q pkg/gone.py\n")
        hits = dlvc._verification_paths(
            text, _P, _ctx(seams=_seams(git=_git_at_base())))
        assert [f.code for f in hits] == ["verification-path-missing"]
        assert "pkg/gone.py" in hits[0].message
        assert "test_lua" not in hits[0].message
