"""directive_lint_checks tests: the module's own helpers and the check branches
test_directive_lint.py's end-to-end pass does not reach.

test_directive_lint.py exercises every registered check through
directive_lint.lint(); this file complements it by calling the checks and the
text scanners in directive_lint_checks directly — the queue-block/fence
filtering in _content_lines, the token rules in _path_tokens/_symbol_refs, the
ref-resolution helpers, and the fallback branches (unmeasurable rev-list,
old-git merge-tree, disk fallback citations, overlap edge cases).

Same seam convention as test_directive_lint.py: git probes, the gates seams and
workspace reads are all injected fakes, so no test touches a live queue or a
real repo.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

# directive_lint must be imported first: it defines check/Finding/LintContext/
# CHECKS, then imports directive_lint_checks on its tail — importing the checks
# module first hits a partially-initialised circular import by design.
from agentflow_loop import directive_lint
from agentflow_loop import directive_lint_checks as dlc
from agentflow_loop import directive_lint_verification_checks as dlvc
from directive_queue_mcp import queue_block as qb

_P = Path("D.md")


def _seams(git=None, states=None, texts=None, files=None, default_branch="main"):
    """A fake seam bundle; each entry defaults to the harmless answer."""
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: (states or {}).get(str(Path(p))),
            default_branch=lambda repo_root: default_branch,
            merged=lambda repo_root, branch, into: False,
        ),
        git=git or (lambda repo, *a: (0, "")),
        read_state=lambda p: (states or {}).get(str(Path(p))),
        read_text=lambda p: (texts or {}).get(str(Path(p))),
        directive_files=lambda ws, protected: list(files or []),
    )


def _ctx(*, state=None, seams=None, repo="DemoRepo", workspace=None,
         protected=frozenset(), max_behind=200) -> dlc.LintContext:
    return dlc.LintContext(
        workspace_root=Path(workspace) if workspace is not None else Path("ws"),
        repo=repo, state=state, seams=seams or _seams(),
        protected=protected, max_behind=max_behind)


def test_every_registered_check_lives_in_this_module():
    """The registry is the checks modules' — directive_lint.py itself stays an
    entry point and holds no @check of its own. (Name kept verbatim: the
    removed-tests queue guard tracks test names, not bodies.)"""
    assert directive_lint.CHECKS
    homes = {dlc.__name__, dlvc.__name__,
             "agentflow_loop.directive_lint_ratchet_checks",
             "agentflow_loop.directive_lint_revision_checks",
             "agentflow_loop.directive_lint_decompose_checks",
             "agentflow_loop.directive_lint_dispatch_checks",
             "agentflow_loop.directive_lint_sandbox_checks",
             "agentflow_loop.directive_lint_rules",
             "agentflow_loop.directive_lint_scope_size_checks",
             "agentflow_loop.directive_lint_grant_gap_checks",
             "agentflow_loop.directive_lint_broad_need_checks", "agentflow_loop.directive_lint_prose_dep_checks"}
    assert all(fn.__module__ in homes for fn in directive_lint.CHECKS)


# --- _content_lines ---------------------------------------------------------------


class TestContentLines:
    def test_queue_block_and_fence_markers_are_never_yielded(self):
        text = ("prose\n<!-- queue:start -->\n| Status | Queued |\n<!-- queue:end -->\n"
                "```\nfenced\n```\ntail\n")
        rows = dlc._content_lines(text)
        assert [line for _n, line, _f in rows] == ["prose", "fenced", "tail"]
        assert [f for _n, _l, f in rows] == [False, True, False]

    def test_empty_and_none_text_yield_nothing(self):
        assert dlc._content_lines("") == []
        assert dlc._content_lines(None) == []

    def test_a_prose_mention_of_the_marker_does_not_toggle_in_queue(self):
        """2026-09-27: `queue_block.START in line` used to fire on a line that only
        QUOTES the marker (e.g. inside backticks), flipping in_queue and hiding every
        real line after it until the next `in`-match. is_marker_line requires the whole
        line to be the marker, so quoting it in prose changes nothing."""
        text = ("prose\n"
                "See the `<!-- queue:start -->` marker in the bug report.\n"
                "kept after the mention\n"
                "<!-- queue:start -->\n| Status | Queued |\n<!-- queue:end -->\n"
                "tail\n")
        rows = dlc._content_lines(text)
        assert [line for _n, line, _f in rows] == [
            "prose",
            "See the `<!-- queue:start -->` marker in the bug report.",
            "kept after the mention",
            "tail",
        ]


# --- _row_line ---------------------------------------------------------------------


class TestRowLine:
    def test_finds_the_named_queue_row(self):
        text = "| Field | Value |\n|---|---|\n| Status | Queued |\n"
        assert dlc._row_line(text, "Status") == 3

    def test_a_missing_row_is_none(self):
        assert dlc._row_line("| Status | Queued |", "Model") is None
        assert dlc._row_line("", "Status") is None


# --- _ref_sha / _resolved_ref ---------------------------------------------------------


class TestRefHelpers:
    def test_ref_sha_returns_the_resolved_sha_or_none(self):
        git = lambda repo, *a: (0, "abc123\n") if a[-1] == "main" else (128, "")
        assert dlc._ref_sha(git, Path("r"), "main") == "abc123"
        assert dlc._ref_sha(git, Path("r"), "gone") is None

    def test_resolved_ref_falls_back_to_the_origin_twin(self):
        git = lambda repo, *a: (0, "abc\n") if "origin/x" in a[-1] else (128, "")
        assert dlc._resolved_ref(git, Path("r"), "x") == "origin/x"
        nowhere = lambda repo, *a: (128, "")
        assert dlc._resolved_ref(nowhere, Path("r"), "x") is None


# --- _path_tokens ---------------------------------------------------------------------


class TestPathTokens:
    def test_extracts_repo_relative_paths_and_strips_line_ranges(self):
        rows = dlc._path_tokens("edit `pkg/a.py` and `pkg/b.py:10-20`\n")
        assert {t for _n, t, _c in rows} == {"pkg/a.py", "pkg/b.py"}

    def test_a_bare_filename_without_a_separator_is_not_a_path(self):
        assert dlc._path_tokens("see `module.py:9` for it\n") == []

    def test_unknown_extensions_and_queue_or_fence_lines_are_skipped(self):
        text = ("`x/blob.bin` `x/y.py`\n```\n`x/fenced.py`\n```\n"
                "<!-- queue:start -->\n`x/queued.py`\n<!-- queue:end -->\n")
        assert {t for _n, t, _c in dlc._path_tokens(text)} == {"x/y.py"}

    def test_backslashes_normalise_to_forward_slashes(self):
        assert [t for _n, t, _c in dlc._path_tokens("`a\\b\\c.py`\n")] == ["a/b/c.py"]


# --- _symbol_refs ---------------------------------------------------------------------


class TestSymbolRefs:
    def test_call_shapes_and_defs_yield_the_last_component(self):
        refs = dlc._symbol_refs("call `mod.fn()` here\ndef standalone( defined\n")
        assert [s for _n, s, _c in refs] == ["fn", "standalone"]

    def test_a_bare_backticked_word_is_prose_not_a_ref(self):
        assert dlc._symbol_refs("the `word` stays prose\n") == []


# --- state-None early exits -----------------------------------------------------------


class TestEarlyExits:
    def test_queue_block_with_no_status_row_is_clean(self):
        ctx = _ctx(state=qb.QueueState(status=None, assigned_to="devin"))
        assert dlc._queue_block_wellformed("", _P, ctx) == []

    def test_no_state_means_no_assignee_check(self):
        assert dlc._assignee_known("", _P, _ctx()) == []
        ctx = _ctx(state=qb.QueueState(status="Queued"))
        assert dlc._assignee_known("", _P, ctx) == []

    def test_no_state_means_no_depends_or_model_checks(self):
        assert dlc._depends_on("", _P, _ctx()) == []
        assert dlc._model_row("", _P, _ctx()) == []


class TestDependsStatusIllegal:
    def _dep(self, status):
        key = str(Path("ws") / "DemoRepo" / "docs" / "directives" / "Dep.md")
        return _ctx(state=qb.QueueState(status="Queued", depends_on=["Dep.md"]),
                    seams=_seams(states={key: qb.QueueState(status=status)}))

    def test_a_done_word_dep_gates_open_but_is_flagged_illegal(self):
        out = dlc._depends_on("", _P, self._dep("Complete"))
        assert [(f.code, f.level) for f in out] == [("depends-status-illegal", "warning")]
        assert "not a legal status" in out[0].message

    def test_a_legal_done_dep_raises_nothing(self):
        assert dlc._depends_on("", _P, self._dep("Done")) == []


# --- _branch_staleness: the fallback branches ------------------------------------------


def _staleness_git(shas, behind=(0, "0\n"), merge=(0, ""), remotes="origin\n",
                   ancestors=(), fetch=(0, "")):
    """rev-parse resolves via `shas`; rev-list answers `behind`; merge-tree
    `merge`; `remote` lists `remotes`; `merge-base --is-ancestor A B` answers
    from `ancestors` (a pair set — A==B answers True, like git); `fetch`
    answers `fetch`. Every call's argv lands on the fake's `.calls` list."""
    calls = []

    def git(repo, *args):
        calls.append(args)
        if args[0] == "rev-parse":
            ref = args[-1]
            sha = shas.get(ref)
            # `origin/x` and `refs/remotes/origin/x` name the same ref; the
            # lookup below mirrors that so a resolved name re-probes cleanly.
            if sha is None and "/" in ref and not ref.startswith("refs/"):
                sha = shas.get(f"refs/remotes/{ref}")
            return (0, f"{sha}\n") if sha else (128, "")
        if args[0] == "remote":
            return (0, remotes)
        if args[:2] == ("merge-base", "--is-ancestor"):
            older, newer = args[2], args[3]
            return (0, "") if older == newer or (older, newer) in ancestors else (1, "")
        if args[0] == "fetch":
            return fetch
        if args[:2] == ("rev-list", "--count"):
            return behind
        if args[0] == "merge-tree":
            return merge
        return (0, "")

    git.calls = calls
    return git


_SHAS = {"directive/x": "b111", "main": "a000"}


class TestBranchStalenessEdges:
    def _run(self, git, max_behind=200):
        state = qb.QueueState("In progress", "devin", branch="directive/x")
        ctx = _ctx(state=state, seams=_seams(git=git), max_behind=max_behind)
        return dlc._branch_staleness("", _P, ctx)

    def test_an_unmeasurable_rev_list_is_a_warning(self):
        git = _staleness_git(_SHAS, behind=(1, "fatal: bad revision\n"))
        hit = [f for f in self._run(git) if f.code == "branch-behind"]
        assert hit and hit[0].level == "warning" and "could not measure" in hit[0].message

    def test_an_old_git_merge_tree_is_silently_skipped(self):
        git = _staleness_git(_SHAS, merge=(129, "usage: git merge-tree <options>\n"))
        assert [f for f in self._run(git) if f.code == "branch-conflict"] == []

    def test_a_merge_tree_failure_without_conflict_info_is_a_warning(self):
        git = _staleness_git(_SHAS, merge=(1, "fatal: ambiguous argument\n"))
        hit = [f for f in self._run(git) if f.code == "branch-conflict"]
        assert hit and hit[0].level == "warning" and "could not run" in hit[0].message

    def test_the_origin_twin_stands_in_for_a_missing_local_base(self):
        shas = {"directive/x": "b111", "refs/remotes/origin/main": "a000"}
        git = _staleness_git(shas, behind=(0, "300\n"))
        hit = [f for f in self._run(git) if f.code == "branch-behind"]
        assert hit and "origin/main" in hit[0].message


# --- _resolved_ref: newest of local / every remote-tracking ref --------------------------


class TestResolvedRefNewest:
    """§4.5's ref resolution: a stale local `refs/heads/<branch>` (an old
    dispatch worktree's leftover, laptop mail #545) must never out-rank the
    remote-tracking tip a publisher already pushed past it."""

    def _run(self, git):
        state = qb.QueueState("In progress", "devin", branch="directive/x")
        ctx = _ctx(state=state, seams=_seams(git=git))
        return dlc._branch_staleness("", _P, ctx)

    def test_a_local_branch_behind_its_origin_twin_resolves_remote(self):
        shas = {"directive/x": "b111",
                "refs/remotes/origin/directive/x": "b222",
                "main": "a000"}
        git = _staleness_git(shas, ancestors={("b111", "b222")})
        assert dlc._resolved_ref(git, Path("r"), "directive/x") == "origin/directive/x"
        self._run(git)
        rev_lists = [c for c in git.calls if c[:2] == ("rev-list", "--count")]
        assert rev_lists == [("rev-list", "--count", "origin/directive/x..main")]
        merge_trees = [c for c in git.calls if c[0] == "merge-tree"]
        assert merge_trees == [("merge-tree", "--write-tree", "main",
                                "origin/directive/x")]

    def test_a_local_branch_behind_only_its_upstream_twin_resolves_remote(self):
        # A laptop-pushed branch can exist on a Tower only as upstream/<name> —
        # the old code never looked past origin.
        shas = {"directive/x": "b111",
                "refs/remotes/upstream/directive/x": "b222",
                "main": "a000"}
        git = _staleness_git(shas, remotes="origin\nupstream\n",
                             ancestors={("b111", "b222")})
        assert dlc._resolved_ref(git, Path("r"), "directive/x") == "upstream/directive/x"

    def test_a_third_remote_carrying_the_newest_tip_is_picked(self):
        # Remote names are read from `git remote`, never hardcoded.
        shas = {"directive/x": "b111",
                "refs/remotes/origin/directive/x": "b222",
                "refs/remotes/upstream/directive/x": "b333",
                "refs/remotes/fork/directive/x": "b444",
                "main": "a000"}
        ancestors = {("b111", "b222"), ("b111", "b333"), ("b111", "b444"),
                     ("b222", "b444"), ("b333", "b444")}
        git = _staleness_git(shas, remotes="origin\nupstream\nfork\n",
                             ancestors=ancestors)
        assert dlc._resolved_ref(git, Path("r"), "directive/x") == "fork/directive/x"

    def test_a_local_branch_ahead_of_the_remotes_keeps_the_bare_name(self):
        shas = {"directive/x": "b222",
                "refs/remotes/origin/directive/x": "b111",
                "main": "a000"}
        git = _staleness_git(shas, ancestors={("b111", "b222")})
        assert dlc._resolved_ref(git, Path("r"), "directive/x", ff=True) == "directive/x"
        assert not [c for c in git.calls if c[0] == "fetch"]

    def test_a_diverged_local_loses_to_the_remote_and_is_never_fetched(self):
        shas = {"directive/x": "b111",
                "refs/remotes/origin/directive/x": "b222",
                "main": "a000"}
        git = _staleness_git(shas, ancestors=set())      # neither contains the other
        assert dlc._resolved_ref(git, Path("r"), "directive/x", ff=True) \
            == "origin/directive/x"
        assert not [c for c in git.calls if c[0] == "fetch"]

    def test_a_clean_lagging_local_is_fast_forwarded_once_never_forced(self):
        # The base ref resolves newest-of too (local main lags origin/main) —
        # and its default ff=False must never fetch: exactly one fetch, the
        # Branch ref's, in the whole _branch_staleness pass.
        shas = {"directive/x": "b111",
                "refs/remotes/origin/directive/x": "b222",
                "main": "a000",
                "refs/remotes/origin/main": "a111"}
        git = _staleness_git(shas, ancestors={("b111", "b222"), ("a000", "a111")})
        self._run(git)
        fetches = [c for c in git.calls if c[0] == "fetch"]
        assert fetches == [("fetch", ".", "origin/directive/x:directive/x")]
        rev_lists = [c for c in git.calls if c[:2] == ("rev-list", "--count")]
        assert rev_lists == [("rev-list", "--count", "origin/directive/x..origin/main")]

    def test_a_failed_fast_forward_still_measures_the_remote_ref(self):
        shas = {"directive/x": "b111",
                "refs/remotes/origin/directive/x": "b222",
                "main": "a000"}
        git = _staleness_git(shas, ancestors={("b111", "b222")},
                             fetch=(128, "fatal: refusing to fetch\n"))
        assert dlc._resolved_ref(git, Path("r"), "directive/x", ff=True) \
            == "origin/directive/x"
        # And with the default ff=False (the base-ref path) no fetch is ever made.
        git = _staleness_git(shas, ancestors={("b111", "b222")})
        assert dlc._resolved_ref(git, Path("r"), "directive/x") == "origin/directive/x"
        assert not [c for c in git.calls if c[0] == "fetch"]

    def test_a_remote_only_branch_resolves_to_the_remote_ref(self):
        shas = {"refs/remotes/origin/directive/x": "b222", "main": "a000"}
        git = _staleness_git(shas)
        assert dlc._resolved_ref(git, Path("r"), "directive/x", ff=True) \
            == "origin/directive/x"
        assert not [c for c in git.calls if c[0] == "fetch"]

    def test_nothing_resolving_anywhere_is_none_and_never_stale(self):
        git = _staleness_git({"unrelated": "z999"})
        assert dlc._resolved_ref(git, Path("r"), "directive/x") is None
        assert self._run(git) == []


# --- _citations: disk fallback and symbol binding --------------------------------------


class TestCitationsFallback:
    def _ctx_disk(self, tmp_path):
        nothing_resolves = lambda repo, *a: (128, "")
        return _ctx(state=qb.QueueState("In progress", "devin"),
                    seams=_seams(git=nothing_resolves), workspace=tmp_path)

    def _citeable(self, tmp_path, token="pkg/a.py", contents="def target():\n    pass\n"):
        target = tmp_path / "DemoRepo" / token
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")
        return target

    def test_no_resolvable_base_reads_the_checkout(self, tmp_path):
        self._citeable(tmp_path)
        ctx = self._ctx_disk(tmp_path)
        ok = dlc._citations("edits `pkg/a.py` here\n", _P, ctx)
        assert "cited-path" not in {f.code for f in ok}
        miss = dlc._citations("edits `pkg/gone.py` here\n", _P, ctx)
        hit = [f for f in miss if f.code == "cited-path"]
        assert hit and "in the checkout" in hit[0].message

    def test_a_symbol_binds_to_the_most_recent_ok_path_and_none_before_it(self, tmp_path):
        self._citeable(tmp_path)
        ctx = self._ctx_disk(tmp_path)
        text = ("`early()` precedes any path\n"
                "`pkg/a.py`\n"
                "`target()` resolves and `lost()` warns\n")
        findings = dlc._citations(text, _P, ctx)
        assert len(findings) == 1
        assert findings[0].code == "cited-symbol" and "lost" in findings[0].message


# --- _verification_section: section boundary -------------------------------------------


class TestVerificationEdges:
    def test_a_bare_pip_line_is_an_error(self):
        hit = [f for f in dlc._verification_section(
            "## Verification\n\npip install -e .\n", _P, _ctx())
            if f.code == "bare-python"]
        assert hit and hit[0].line == 3

    def test_the_section_ends_at_the_next_heading(self):
        text = "## Verification\n\nuv run pytest -q\n\n## Report\n\npython -m x\n"
        assert dlc._verification_section(text, _P, _ctx()) == []

    def test_an_h1_title_naming_tests_does_not_open_the_section(self):
        # 2026-10-02: "# test-suite speedup" opened the section, so prose
        # `pytest-xdist` mentions in the intro read as bare invocations.
        text = ("# AgentFlow: test-suite speedup\n\n"
                "**Depends on:** none — `pytest-xdist` is already a dev dep\n\n"
                "## 1. Why\n\nmore prose\n\n"
                "## Verification\n\nuv run pytest -q\n")
        assert dlc._verification_section(text, _P, _ctx()) == []

    def test_prose_mentioning_the_word_pytest_is_not_an_invocation(self):
        # 2026-10-04 (mail #1609): only a command-position word is a bare
        # invocation; mid-sentence prose mentioning the tool is not
        text = ("## Verification\n\n"
                "```\nuv run pytest -q tests/\n```\n\n"
                "Run the pytest line again if it flakes; a python failure "
                "mid-suite means rerun.\n")
        assert [f for f in dlc._verification_section(text, _P, _ctx())
                if f.code == "bare-python"] == []

    def test_a_command_inside_a_code_span_is_still_an_invocation(self):
        hit = [f for f in dlc._verification_section(
            "## Verification\n\nRun `pytest -q tests/` then check\n", _P, _ctx())
            if f.code == "bare-python"]
        assert hit and hit[0].line == 3

    def test_list_and_prompt_prefixed_commands_are_invocations(self):
        # review #1614: a bullet/numbered/prompt/quote marker before the word
        # is still command position — these must all flag
        for line in ("- python -m pytest",
                     "1. pytest -q",
                     "$ pytest -q",
                     "> python x.py",
                     "  * pytest"):
            hit = [f for f in dlc._verification_section(
                f"## Verification\n\n{line}\n", _P, _ctx())
                if f.code == "bare-python"]
            assert hit, f"{line!r} should flag"

    def test_prose_between_two_code_spans_is_not_code(self):
        # review #1614 (Wire_Rust line 514): the span check must not read the
        # prose BETWEEN two `...` spans as a span itself
        line = ("Real prototype tail: `Test Files  2 passed (2)` / `Tests  "
                "11 passed (11)` (9 new). Run the pytest line again: still "
                "`4 passed`.")
        assert [f for f in dlc._verification_section(
            f"## Verification\n\n{line}\n", _P, _ctx())
            if f.code == "bare-python"] == []

    def test_a_fenced_bare_pytest_line_still_fires(self):
        # Small_Fixes_6 (e): a fenced command line is still a command line
        hit = [f for f in dlc._verification_section(
            "## Verification\n\n```\npytest -q\n```\n", _P, _ctx())
            if f.code == "bare-python"]
        assert hit and hit[0].line == 4

    def test_a_fenced_uv_run_line_is_clean(self):
        hit = [f for f in dlc._verification_section(
            "## Verification\n\n```\nuv run pytest -q\n```\n", _P, _ctx())
            if f.code == "bare-python"]
        assert hit == []


# --- _fenced_markers: the outputs variant ------------------------------------------------


class TestFencedMarkersEdges:
    def test_an_outputs_marker_inside_a_fence_warns(self):
        text = "```text\n<!-- outputs: build/ -->\n```\n"
        hit = [f for f in dlc._fenced_markers(text, _P, _ctx())
               if f.code == "marker-in-fence"]
        assert hit and "outputs:" in hit[0].message


# --- _secrets: fence-blind by design -----------------------------------------------------


class TestSecretsEdges:
    def test_a_secret_inside_a_fence_still_errors(self):
        hit = [f for f in dlc._secrets(
                   "```sh\nAPI_KEY=abcdefghijklmnopqr\n```\n", _P, _ctx())
               if f.code == "secret"]
        assert hit and hit[0].line == 2

    def test_a_prefixed_api_key_still_errors(self):
        # the positive case the RFDGameStudio false-positive fix must keep:
        # a real token shape on a *_KEY= line is a credential
        hit = [f for f in dlc._secrets(
                   "OPENAI_API_KEY = 'sk-abc123def456ghi789jkl0'\n", _P, _ctx())
               if f.code == "secret"]
        assert hit

    def test_a_snake_case_storage_key_constant_is_clean(self):
        # 2026-10-04 (mail #1609): `*_KEY = 'snake_case'` save-slot constants in
        # pasted TypeScript are identifiers, not credentials
        text = ("export const SAVE_KEY = 'derby_sim_state_v1';\n"
                "export const RECORD_KEY = 'chimera_wilds_record';\n"
                "const TUTORIAL_SEEN_KEY = 'voiddrift_tutorial_seen';\n"
                "const PREFIX_KEY = 'voiddrift_' + runId;\n")
        assert [f for f in dlc._secrets(text, _P, _ctx())
                if f.code == "secret"] == []

    def test_credential_shaped_values_on_key_names_still_error(self):
        # review #1614: the *KEY carve-out is for identifiers — every one of
        # these values is a real credential shape and must keep flagging
        for name, value in (
                ("STORAGE_KEY", "my_secret_password_123"),
                ("API_KEY", "prod_live_token_8f3a"),
                ("API_KEY", "prod_live_token_8f3a9c2d1e7b"),
                ("API_KEY", "a1b2c3d4_e5f6a7b8c9d0e1f2a3b4c5d6")):
            hit = [f for f in dlc._secrets(f"{name}='{value}'\n", _P, _ctx())
                   if f.code == "secret"]
            assert hit, f"{name}={value} should flag"

    def test_secret_named_vars_never_get_the_carve_out(self):
        # review #1614: the save-slot carve-out is scoped to names ending in
        # KEY — a *_TOKEN/SECRET/PASSWORD name always flags a 16+-char value
        for name, value in (
                ("PASSWORD", "correct_horse_battery_staple"),
                ("SECRET", "whsec_8f3a9c2d1e7b4a6f"),
                ("TOKEN", "live_8f3a9c2d1e7b4a6f9c0d"),
                ("DB_PASSWORD", "hunter2_hunter2_hunter2")):
            hit = [f for f in dlc._secrets(f"{name}='{value}'\n", _P, _ctx())
                   if f.code == "secret"]
            assert hit, f"{name}={value} should flag"

    def test_a_mixed_case_underscored_token_still_errors(self):
        # one-case-only is the identifier carve-out: a base64url-style token
        # with underscores keeps flagging
        hit = [f for f in dlc._secrets(
                   "TOKEN = 'dGhpcyBpcyBhX3Rva2Vu'\n", _P, _ctx())
               if f.code == "secret"]
        assert hit

    def test_regex_source_describing_credential_shapes_is_clean(self):
        # Small_Fixes_6 (e): Silver_D0's lint override fired `secret` on the
        # pattern's own source — `KEY=` followed by a `|`-alternation is regex
        # describing credential shapes, never a credential itself.
        text = (r'_SECRET_RE = re.compile('
                r'r"KEY=|token|Bearer\s|ghp_|gho_|sk-", re.IGNORECASE)' + "\n")
        assert [f for f in dlc._secrets(text, _P, _ctx())
                if f.code == "secret"] == []

    def test_a_re_assignment_holding_a_pattern_is_clean(self):
        # the `*_RE =` shape alone: a regex-named variable holds a pattern,
        # not a credential — the inner `TOKEN=` fragment is credential-shaped
        # and would fire without the regex-source skip
        text = '_MYTOKEN_RE = "TOKEN=abcdefghijklmnopqr"\n'
        assert [f for f in dlc._secrets(text, _P, _ctx())
                if f.code == "secret"] == []

    def test_a_regex_fenced_block_is_clean(self):
        # a fence tagged regex is pattern source by declaration — the same
        # credential-shaped line inside a ```sh fence still errors above
        text = "```regex\nAPI_KEY=abcdefghijklmnopqr\n```\n"
        assert [f for f in dlc._secrets(text, _P, _ctx())
                if f.code == "secret"] == []

    def test_a_status_log_line_quoting_a_prior_finding_is_clean(self):
        # Small_Fixes_6 (e): the queue block's Status log quotes earlier lint
        # findings verbatim — scanning it re-flagged the quote as a real secret
        text = ("<!-- queue:start -->\n"
                "| Status | In progress |\n"
                "**Status log**\n"
                "- 2026-09-27 · lint waiver · MY_API_KEY=abcdefghijklmnopqr\n"
                "<!-- queue:end -->\n")
        assert [f for f in dlc._secrets(text, _P, _ctx())
                if f.code == "secret"] == []

    def test_a_credential_on_a_queue_field_row_still_errors(self):
        # the carve-out is Status-log lines only — the block's own field table
        # is still scanned
        text = ("<!-- queue:start -->\n"
                "| Status | In progress |\n"
                "| Note | API_KEY=abcdefghijklmnopqr |\n"
                "<!-- queue:end -->\n")
        hit = [f for f in dlc._secrets(text, _P, _ctx()) if f.code == "secret"]
        assert hit

    def test_a_real_token_in_a_table_cell_still_errors(self):
        # the alternation skip needs two prefix-adjacent `|`s — one `| ghp_...`
        # table cell is still a credential on the line
        hit = [f for f in dlc._secrets(
                   "| Key | ghp_abcdefghijklmnopqrstuvwx |\n", _P, _ctx())
               if f.code == "secret"]
        assert hit


# --- _protected_repos: prose boundary -----------------------------------------------------


class TestProtectedEdges:
    def test_a_plain_prose_mention_without_target_shape_is_clean(self):
        out = dlc._protected_repos(
            "we discussed ProtectedApp in passing\n", _P, _ctx())
        assert out == []


# --- _sections: fenced headings do not count ----------------------------------------------


class TestSectionsEdges:
    def test_a_heading_inside_a_fence_does_not_count(self):
        text = ("## 2. Scope\nx\n## Verification\nx\n## Completion criteria\nx\n"
                "## Report\nx\n```text\n## Why this exists\n```\n")
        misses = {f.message for f in dlc._sections(text, _P, _ctx())}
        assert misses == {"missing a Why section"}


# --- _in_progress_overlap: edge cases ------------------------------------------------------


class TestOverlapEdges:
    def _mine(self, tokens):
        return "edits " + " ".join(f"`{t}`" for t in tokens) + "\n"

    def test_an_unreadable_other_state_is_skipped(self, tmp_path):
        other = tmp_path / "Other.md"
        seams = _seams(files=[("DemoRepo", other)])
        def raising(p):
            raise RuntimeError("unreadable")
        seams.read_state = raising
        ctx = _ctx(state=qb.QueueState("In progress", "devin"), seams=seams)
        assert dlc._in_progress_overlap(self._mine(["pkg/a.py"]), _P, ctx) == []

    def test_more_than_eight_shared_paths_are_summarised(self, tmp_path):
        tokens = [f"d/f{i}.py" for i in range(1, 10)]
        other = tmp_path / "Other.md"
        seams = _seams(states={str(other): qb.QueueState("In progress", "devin")},
                       texts={str(other): self._mine(tokens)},
                       files=[("DemoRepo", other)])
        ctx = _ctx(state=qb.QueueState("In progress", "devin"), seams=seams)
        hit = [f for f in dlc._in_progress_overlap(self._mine(tokens), Path("Mine.md"), ctx)
               if f.code == "overlap"]
        assert hit and "(+1 more)" in hit[0].message
