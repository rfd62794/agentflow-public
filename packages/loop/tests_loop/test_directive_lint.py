"""directive_lint tests: one tripping and one non-tripping fixture per check in
§4.2-4.13, asserting the stable code and level each emits.

Same seam convention as test_gates.py: git/merge-tree probes, the gates seams
and workspace reads are all injected fakes, so no test touches a live queue or
a real repo.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import directive_lint
from directive_queue_mcp import queue_block as qb


# --- fixtures ------------------------------------------------------------------

_CLEAN_BODY = """# Demo Directive

## Why this exists

Because the demo needs doing.

## Scope

1. A small thing.

## Verification

uv run pytest -q

## Completion criteria

- [ ] the small thing is done

## Report

What happened.
"""


def _queued(**kw) -> str:
    return qb.render(qb.QueueState("Queued", "claude", **kw))


def _write(ws: Path, text: str, *, repo: str = "DemoRepo", name: str = "Demo_Directive.md") -> Path:
    target = ws / repo / "docs" / "directives" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _seams(git=None, states=None, texts=None, files=None, merged=None):
    """A fake seam bundle; each entry defaults to the harmless answer."""
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: (states or {}).get(str(Path(p))),
            default_branch=lambda repo_root: "main",
            merged=merged or (lambda repo_root, branch, into: False),
        ),
        git=git or (lambda repo, *a: (0, "")),
        read_state=lambda p: (states or {}).get(str(Path(p))),
        read_text=lambda p: (texts or {}).get(str(Path(p))),
        directive_files=lambda ws, protected: list(files or []),
    )


def _lint(tmp_path, text, *, seams=None, repo="DemoRepo", name="Demo_Directive.md",
          protected=frozenset(), max_behind=None, monkeypatch=None):
    ws = tmp_path / "ws"
    path = _write(ws, text, repo=repo, name=name)
    if max_behind is not None and monkeypatch is not None:
        monkeypatch.setattr(directive_lint, "_max_behind", lambda: max_behind)
    return directive_lint.lint(path, workspace_root=ws, repo=repo,
                               seams=seams or _seams(), protected=protected)


def _codes(result) -> set[str]:
    return {f.code for f in result.findings}


def _errors(result) -> list:
    return [f for f in result.findings if f.level == "error"]


def _warnings(result) -> list:
    return [f for f in result.findings if f.level == "warning"]


# --- shape ----------------------------------------------------------------------


def test_finding_renders_like_specs(tmp_path):
    f = directive_lint.Finding(Path("x/D.md"), 12, "queue-status", "bad status", "error")
    assert str(f) == "x/D.md:12: error: [queue-status] bad status" \
        or str(f) == "x\\D.md:12: error: [queue-status] bad status"
    assert str(f).endswith(":12: error: [queue-status] bad status")
    bare = directive_lint.Finding(Path("x/D.md"), None, "queue-block", "no block")
    assert bare.line is None and str(bare).endswith(": error: [queue-block] no block")


def test_every_check_registers_once():
    assert len(directive_lint.CHECKS) == len(set(directive_lint.CHECKS)) >= 12


def test_lint_result_ok_means_no_errors(tmp_path):
    clean = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
    assert clean.ok
    assert clean.errors == []


def test_an_unreadable_file_is_an_error_finding(tmp_path):
    result = directive_lint.lint(tmp_path / "ws" / "R" / "docs" / "directives" / "Gone.md",
                               workspace_root=tmp_path / "ws", repo="R", seams=_seams())
    assert not result.ok
    assert result.errors[0].code == "read"


# --- §4.2 queue block well-formedness -------------------------------------------


class TestQueueBlock:
    def test_no_block_is_an_error(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY)
        assert "queue-block" in _codes(result)
        assert result.errors[0].code == "queue-block"

    def test_an_unknown_status_is_an_error(self, tmp_path):
        text = (_CLEAN_BODY + "\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
                "| Status | Draft (Robert reviews before approval) |\n| Assigned to | claude |\n"
                "<!-- queue:end -->\n")
        result = _lint(tmp_path, text)
        hit = [f for f in result.errors if f.code == "queue-status"]
        assert hit
        assert "Draft (Robert reviews before approval)" in hit[0].message
        assert hit[0].line is not None

    def test_a_known_status_is_clean(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "queue-block" not in _codes(result)
        assert "queue-status" not in _codes(result)

    def test_a_quoted_queue_marker_hides_nothing_after_it(self, tmp_path):
        # Small_Fixes_6 (a): a marker is real only as a whole line. The old
        # substring check flipped in_queue on a fenced or mid-sentence quote
        # and silently hid every section after it — including the bare `pytest`
        # line that must still be reported here.
        text = ("# Demo Directive\n\n"
                "## Why this exists\n\n"
                "The `<!-- queue:start -->` marker opens the machine block.\n\n"
                "```text\n"
                "a marker pair is <!-- queue:start --> ... <!-- queue:end -->\n"
                "```\n\n"
                "## Scope\n\n1. A small thing.\n\n"
                "## Verification\n\npytest -q\n\n"
                "## Completion criteria\n\n- [ ] done\n\n"
                "## Report\n\nwhat happened\n\n" + _queued())
        result = _lint(tmp_path, text)
        hit = [f for f in result.errors if f.code == "bare-python"]
        assert hit and hit[0].line is not None
        assert "verification-missing" not in _codes(result)
        assert "queue-block" not in _codes(result)


# --- §4.3 assignee ----------------------------------------------------------------


class TestAssignee:
    def test_an_unknown_assignee_is_an_error(self, tmp_path):
        text = (_CLEAN_BODY + "\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
                "| Status | Queued |\n| Assigned to | nobody-real |\n<!-- queue:end -->\n")
        result = _lint(tmp_path, text)
        hit = [f for f in result.errors if f.code == "assignee"]
        assert hit and "nobody-real" in hit[0].message

    def test_a_known_assignee_is_clean(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "assignee" not in _codes(result)


# --- §4.4 depends-on -----------------------------------------------------------------


class TestDependsOn:
    def test_an_unmet_dependency_is_a_warning(self, tmp_path, monkeypatch):
        import directive_queue_mcp.gates as gates
        monkeypatch.setattr(gates, "unmet",
                            lambda *a, **k: ["Parent_Directive.md is In progress"])
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        hit = [f for f in result.findings if f.code == "depends-unmet"]
        assert hit and hit[0].level == "warning"
        assert hit[0].message == "Parent_Directive.md is In progress"

    def test_a_dep_cycle_is_an_error(self, tmp_path, monkeypatch):
        import directive_queue_mcp.gates as gates
        monkeypatch.setattr(gates, "unmet",
                            lambda *a, **k: ["dep cycle: A.md -> B.md -> A.md"])
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        hit = [f for f in result.errors if f.code == "dep-cycle"]
        assert hit

    def test_met_dependencies_emit_nothing(self, tmp_path, monkeypatch):
        import directive_queue_mcp.gates as gates
        monkeypatch.setattr(gates, "unmet", lambda *a, **k: [])
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "depends-unmet" not in _codes(result)
        assert "dep-cycle" not in _codes(result)


# --- §4.5 branch staleness ----------------------------------------------------------


def _git_shas(branch_sha="b111", main_sha="a000", behind="3", merge_rc=0, merge_out=""):
    """A fake git seam: rev-parse resolves directive/x -> branch_sha, main -> main_sha."""
    def git(repo, *args):
        if args[0] == "rev-parse":
            ref = args[-1]
            if "directive/x" in ref:
                return (0, f"{branch_sha}\n")
            if ref in ("main", "refs/remotes/origin/main", "origin/main"):
                return (0, f"{main_sha}\n")
            return (128, "")
        if args[:2] == ("rev-list", "--count"):
            return (0, f"{behind}\n")
        if args[0] == "merge-tree":
            return (merge_rc, merge_out)
        return (0, "")
    return git


class TestBranchStaleness:
    def test_a_far_behind_branch_warns(self, tmp_path, monkeypatch):
        text = _CLEAN_BODY + "\n" + _queued(branch="directive/x")
        result = _lint(tmp_path, text, seams=_seams(git=_git_shas(behind="250")),
                       max_behind=200, monkeypatch=monkeypatch)
        hit = [f for f in _warnings(result) if f.code == "branch-behind"]
        assert hit and "250" in hit[0].message

    def test_a_conflicting_branch_is_an_error(self, tmp_path, monkeypatch):
        text = _CLEAN_BODY + "\n" + _queued(branch="directive/x")
        result = _lint(tmp_path, text,
                       seams=_seams(git=_git_shas(merge_rc=1,
                                    merge_out="CONFLICT (content): Merge conflict in src/a.py\n")),
                       monkeypatch=monkeypatch)
        hit = [f for f in result.errors if f.code == "branch-conflict"]
        assert hit and "src/a.py" in hit[0].message

    def test_a_fresh_branch_is_clean(self, tmp_path, monkeypatch):
        text = _CLEAN_BODY + "\n" + _queued(branch="directive/x")
        result = _lint(tmp_path, text, seams=_seams(git=_git_shas()),
                       monkeypatch=monkeypatch)
        assert "branch-behind" not in _codes(result)
        assert "branch-conflict" not in _codes(result)

    def test_a_branch_that_resolves_nowhere_is_skipped(self, tmp_path):
        seams = _seams(git=lambda repo, *a: (0, "a000\n") if "main" in a[-1] else (128, ""))
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued(branch="directive/never-cut"),
                       seams=seams)
        assert "branch-behind" not in _codes(result)
        assert "branch-conflict" not in _codes(result)

    def test_the_base_equals_branch_degenerate_row_is_guarded(self, tmp_path, monkeypatch):
        text = _CLEAN_BODY + "\n" + _queued(branch="directive/x", base_branch="directive/x")
        result = _lint(tmp_path, text, seams=_seams(git=_git_shas()),
                       monkeypatch=monkeypatch)
        assert "branch-conflict" not in _codes(result)

    def test_no_branch_row_means_nothing_to_check(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "branch-behind" not in _codes(result)


# --- §4.6 citations ------------------------------------------------------------------


def _git_with_files(exists, contents=None):
    """main and origin/main resolve; `ls-tree` lists `exists`; `git show
    <ref>:<token>` answers from `exists`/`contents` — the resolver's call shape
    (directive_lint_tree: worktree first, then origin/<base>, then local)."""
    contents = contents or {}
    def git(repo, *args):
        if args[0] == "rev-parse" and "--show-toplevel" in args:
            return (128, "")
        if args[0] == "rev-parse":
            return (0, "a000\n") if "main" in args[-1] else (128, "")
        if args[0] == "ls-tree":
            return (0, "".join(f"{p}\n" for p in sorted(exists)))
        if args[0] == "show":
            token = args[-1].split(":", 1)[-1]
            return (0, contents.get(token, "def helper():\n    pass\n")) if token in exists \
                else (128, "")
        return (0, "")
    return git


class TestCitations:
    def test_a_moved_path_warns(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nThis edits `packages/loop/agentflow_loop/old.py` in place.\n")
        result = _lint(tmp_path, text,
                       seams=_seams(git=_git_with_files(exists=set())))
        hit = [f for f in _warnings(result) if f.code == "cited-path"]
        assert hit and "old.py" in hit[0].message

    def test_an_existing_path_is_clean(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nThis edits `packages/loop/agentflow_loop/present.py:12` in place.\n")
        result = _lint(tmp_path, text,
                       seams=_seams(git=_git_with_files(exists={"packages/loop/agentflow_loop/present.py"})))
        assert "cited-path" not in _codes(result)

    def test_a_missing_symbol_warns(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nCall `gone_func()` (`packages/loop/agentflow_loop/present.py`).\n")
        result = _lint(tmp_path, text,
                       seams=_seams(git=_git_with_files(
                           exists={"packages/loop/agentflow_loop/present.py"})))
        hit = [f for f in _warnings(result) if f.code == "cited-symbol"]
        assert hit and "gone_func" in hit[0].message

    def test_a_present_symbol_is_clean(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nCall `helper()` (`packages/loop/agentflow_loop/present.py`).\n")
        result = _lint(tmp_path, text,
                       seams=_seams(git=_git_with_files(
                           exists={"packages/loop/agentflow_loop/present.py"},
                           contents={"packages/loop/agentflow_loop/present.py":
                                     "def helper():\n    pass\n"})))
        assert "cited-symbol" not in _codes(result)

    def test_a_path_inside_a_fence_is_illustration_not_a_claim(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\n```text\nedits packages/loop/agentflow_loop/gone.py\n```\n")
        result = _lint(tmp_path, text,
                       seams=_seams(git=_git_with_files(exists=set())))
        assert "cited-path" not in _codes(result)


# --- §4.7 verification section -------------------------------------------------------


class TestVerificationSection:
    def test_missing_section_is_an_error(self, tmp_path):
        text = ("# D\n\n## Why this exists\n\nx\n\n## Scope\n\nx\n\n"
                "## Completion criteria\n\nx\n\n## Report\n\nx\n\n" + _queued())
        result = _lint(tmp_path, text)
        hit = [f for f in result.errors if f.code == "verification-missing"]
        assert hit

    def test_a_bare_pytest_line_is_an_error(self, tmp_path):
        body = _CLEAN_BODY.replace("uv run pytest -q", "pytest -q")
        result = _lint(tmp_path, body + "\n" + _queued())
        hit = [f for f in result.errors if f.code == "bare-python"]
        assert hit and hit[0].line is not None

    def test_a_bare_python_line_is_an_error(self, tmp_path):
        body = _CLEAN_BODY.replace("uv run pytest -q", "python -m pytest -q")
        result = _lint(tmp_path, body + "\n" + _queued())
        assert "bare-python" in {f.code for f in result.errors}

    def test_a_lint_ignore_marker_waives_bare_python_on_its_line_only(self, tmp_path):
        body = _CLEAN_BODY.replace(
            "uv run pytest -q",
            "uv run pytest -q\nthe path ends in pytest <!-- lint-ignore: bare-python -->")
        result = _lint(tmp_path, body + "\n" + _queued())
        assert "bare-python" not in _codes(result)
        body = body.replace("the path ends", "pytest -q\nthe path ends")
        result = _lint(tmp_path, body + "\n" + _queued())
        assert "bare-python" in {f.code for f in result.errors}

    def test_uv_run_lines_and_python_prose_are_clean(self, tmp_path):
        body = _CLEAN_BODY.replace(
            "uv run pytest -q",
            "uv run pytest -q\nuv run python --version\n"
            "the Python version on this box is 3.12")
        result = _lint(tmp_path, body + "\n" + _queued())
        assert "bare-python" not in _codes(result)
        assert "verification-missing" not in _codes(result)

    def test_a_tests_section_satisfies_the_requirement(self, tmp_path):
        body = _CLEAN_BODY.replace("## Verification", "## Tests")
        result = _lint(tmp_path, body + "\n" + _queued())
        assert "verification-missing" not in _codes(result)


class TestVerificationHumanOnly:
    """Robert-answered question sheets are never dispatched, so there is no
    command to name (the 8 standing verification-missing errors, 2026-10-10)."""

    _NO_VERIF = ("# D\n\n## Why this exists\n\nx\n\n## Scope\n\nx\n\n"
                 "## Completion criteria\n\nx\n\n## Report\n\nx\n\n")

    def _block(self, who):
        return qb.render(qb.QueueState("Queued", who))

    @pytest.mark.parametrize("who", ["robert", "Robert", "ROBERT"])
    def test_robert_assigned_row_has_no_verification_error(self, tmp_path, who):
        result = _lint(tmp_path, self._NO_VERIF + self._block(who))
        assert "verification-missing" not in _codes(result)

    @pytest.mark.parametrize("who", ["devin", "claude"])
    def test_machine_assigned_row_still_needs_verification(self, tmp_path, who):
        result = _lint(tmp_path, self._NO_VERIF + self._block(who))
        assert "verification-missing" in _codes(result)

    @pytest.mark.parametrize("who", ["devin", "robert"])
    def test_auto_missing_direction_sheet_is_exempt_whoever_is_assigned(self, tmp_path, who):
        result = _lint(tmp_path, self._NO_VERIF + self._block(who),
                       name="Auto_missing-direction-direction.md")
        assert "verification-missing" not in _codes(result)


# --- §4.8 markers in fences ------------------------------------------------------------


class TestFencedMarkers:
    def test_a_marker_only_inside_a_fence_warns(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\n```text\n<!-- check: rm -rf build -->\n```\n")
        result = _lint(tmp_path, text)
        hit = [f for f in _warnings(result) if f.code == "marker-in-fence"]
        assert hit

    def test_a_real_marker_outside_wins(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\n<!-- check: uv run pytest -q -->\n"
                + "\n```text\n<!-- check: rm -rf build -->\n```\n")
        result = _lint(tmp_path, text)
        assert "marker-in-fence" not in _codes(result)

    def test_no_markers_at_all_is_clean(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "marker-in-fence" not in _codes(result)


# --- §4.9 secrets ----------------------------------------------------------------------


class TestSecrets:
    @pytest.mark.parametrize("leak", [
        "MY_API_KEY=abcdefghijklmnopqr",  # 20-char value
        "TOKEN=12345678901234567890",    # 20-char value
        "Bearer abcdefghijklmnopqr",     # Bearer + 20 chars
        "ghp_" + "a" * 20,               # ghp_ prefix + 20 chars
        "sk-ant-" + "b" * 20,            # sk-ant- prefix + 20 chars
        "AKIA" + "C" * 20,               # AKIA prefix + 20 chars
        "xoxb-" + "x" * 25,              # xoxb prefix + 25 chars
    ])
    def test_credential_shaped_patterns_are_errors(self, tmp_path, leak):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued() + f"\nleak: {leak}\n")
        hit = [f for f in result.errors if f.code == "secret"]
        assert hit and hit[0].line is not None, f"Expected error for: {leak}"

    @pytest.mark.parametrize("prose", [
        "the pattern (ghp_ included) is replaced before the gate sees it",
        '_SECRET_RE = re.compile(r"Bearer\\s|ghp_|gho_|sk-ant-|github_pat_")',
    ])
    def test_a_bare_credential_prefix_is_not_an_error(self, tmp_path, prose):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued() + f"\n{prose}\n")
        assert not [f for f in result.errors if f.code == "secret"]

    def test_bare_word_token_in_prose_is_not_an_error(self, tmp_path):
        # This is the Beat_State_Machine case: "token saving) and ..."
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nThe directive saves token saving) and continues.\n")
        result = _lint(tmp_path, text)
        secret_errors = [f for f in result.errors if f.code == "secret"]
        assert not secret_errors, "Bare word 'token' in prose should not flag"

    def test_short_values_do_not_flag(self, tmp_path):
        # < 16 chars for assignment values
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued() + "\nKEY=short\n")
        assert "secret" not in _codes(result)

    def test_placeholders_do_not_flag(self, tmp_path):
        # Various placeholder formats should not flag
        placeholders = [
            "KEY=<your-api-key>",          # <...> format
            "TOKEN=${API_TOKEN}",          # ${...} format
            "SECRET=***",                  # *** format
            "PASSWORD=xxx",                # xxx format
        ]
        for placeholder in placeholders:
            result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued() + f"\n{placeholder}\n")
            secret_errors = [f for f in result.errors if f.code == "secret"]
            assert not secret_errors, f"Placeholder {placeholder!r} should not flag"

    def test_a_keyword_argument_naming_a_function_does_not_flag(self, tmp_path):
        line = "pass `read_secret=doctor.read_secret` at the call site"
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued() + f"\n{line}\n")
        assert "secret" not in _codes(result)

    def test_the_matched_text_is_never_echoed(self, tmp_path):
        secret = "MY_API_KEY=s3cr3tv4lu3abc"  # 20+ chars
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued() + f"\n{secret}\n")
        for f in result.errors:
            assert "s3cr3tv4lu3" not in f.message

    def test_ordinary_prose_is_clean(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "secret" not in _codes(result)


# --- §4.10 protected repos --------------------------------------------------------------


class TestProtectedRepos:
    def test_a_directive_inside_a_protected_repo_is_an_error(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued(),
                       repo="ProtectedApp",
                       protected={"ProtectedApp"})
        hit = [f for f in result.errors if f.code == "protected-repo"]
        assert hit

    def test_a_body_mention_as_target_is_a_warning(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nThis also patches `ProtectedApp`'s copy.\n")
        result = _lint(tmp_path, text, protected={"ProtectedApp"})
        hit = [f for f in _warnings(result) if f.code == "protected-mention"]
        assert hit and "ProtectedApp" in hit[0].message

    def test_no_protected_involvement_is_clean(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "protected-repo" not in _codes(result)
        assert "protected-mention" not in _codes(result)


# --- §4.11 section structure --------------------------------------------------------------


class TestSections:
    def test_each_missing_section_is_one_warning(self, tmp_path):
        result = _lint(tmp_path, "# Bare\n\n" + _queued())
        misses = {f.message for f in _warnings(result) if f.code == "section-missing"}
        assert len(misses) == 5

    def test_a_numbered_heading_shape_counts(self, tmp_path):
        body = _CLEAN_BODY.replace("## Why this exists", "## 1. Why this exists") \
                          .replace("## Scope", "## 2. Scope")
        result = _lint(tmp_path, body + "\n" + _queued())
        assert "section-missing" not in _codes(result)

    def test_the_full_shape_is_clean(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "section-missing" not in _codes(result)


# --- §4.12 model row -----------------------------------------------------------------------


class TestModelRow:
    def test_no_model_row_is_a_warning(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        hit = [f for f in _warnings(result) if f.code == "model-row"]
        assert hit

    def test_an_unlisted_model_is_an_error_via_service(self, tmp_path, monkeypatch):
        import directive_queue_mcp.service as qservice
        monkeypatch.setattr(qservice, "_model_row_error",
                            lambda state: f"Model {state.model!r} is not in the models catalog")
        text = _CLEAN_BODY + "\n" + qb.render(qb.QueueState("Queued", "claude",
                                                            model="made-up-model"))
        result = _lint(tmp_path, text)
        hit = [f for f in result.errors if f.code == "model-row"]
        assert hit and "made-up-model" in hit[0].message

    def test_a_listed_model_is_clean(self, tmp_path, monkeypatch):
        import directive_queue_mcp.service as qservice
        monkeypatch.setattr(qservice, "_model_row_error", lambda state: None)
        text = _CLEAN_BODY + "\n" + qb.render(qb.QueueState("Queued", "claude",
                                                            model="swe-2-high"))
        result = _lint(tmp_path, text)
        assert "model-row" not in _codes(result)


# --- §4.13 in-progress overlap ----------------------------------------------------------------


class TestOverlap:
    def test_an_in_progress_directive_sharing_a_path_warns(self, tmp_path):
        other_path = tmp_path / "ws" / "DemoRepo" / "docs" / "directives" / "Other.md"
        seams = _seams(
            git=_git_with_files(exists={"packages/loop/agentflow_loop/shared.py"}),
            states={str(other_path): qb.QueueState("In progress", "devin")},
            texts={str(other_path): "This edits `packages/loop/agentflow_loop/shared.py` too.\n"},
            files=[("DemoRepo", other_path)],
        )
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nThis edits `packages/loop/agentflow_loop/shared.py`.\n")
        result = _lint(tmp_path, text, seams=seams)
        hit = [f for f in _warnings(result) if f.code == "overlap"]
        assert hit and "Other.md" in hit[0].message
        assert "packages/loop/agentflow_loop/shared.py" in hit[0].message

    def test_a_queued_directive_sharing_paths_is_not_overlap(self, tmp_path):
        other_path = tmp_path / "ws" / "DemoRepo" / "docs" / "directives" / "Other.md"
        seams = _seams(
            states={str(other_path): qb.QueueState("Queued", "devin")},
            texts={str(other_path): "edits `packages/loop/agentflow_loop/shared.py`"},
            files=[("DemoRepo", other_path)],
        )
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nThis edits `packages/loop/agentflow_loop/shared.py`.\n")
        result = _lint(tmp_path, text, seams=seams)
        assert "overlap" not in _codes(result)

    def test_no_shared_paths_is_clean(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        assert "overlap" not in _codes(result)


# --- lint_all, summary, main -----------------------------------------------------------------


class TestLintAll:
    def test_lint_all_skips_protected_repos_without_reading(self, tmp_path):
        ws = tmp_path / "ws"
        _write(ws, _CLEAN_BODY + "\n" + _queued(), repo="DemoRepo", name="Ok.md")
        secret_dir = ws / "ProtectedApp" / "docs" / "directives"
        secret_dir.mkdir(parents=True)
        trap = secret_dir / "Trap.md"
        trap.write_text("must never be read", encoding="utf-8")
        (ws / "ProtectedApp" / ".git").mkdir()
        (ws / "DemoRepo" / ".git").mkdir()
        results = directive_lint.lint_all(
            ws, protected={"ProtectedApp"}, seams=_seams())
        assert [r.path.name for r in results] == ["Ok.md"]

    def test_lint_all_covers_every_directive(self, tmp_path):
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)
        _write(ws, _CLEAN_BODY + "\n" + _queued(), name="A.md")
        _write(ws, _CLEAN_BODY + "\n" + _queued(), name="B.md")
        results = directive_lint.lint_all(ws, protected=frozenset(), seams=_seams())
        assert {r.path.name for r in results} == {"A.md", "B.md"}


class TestSummary:
    def test_clean(self):
        assert directive_lint.summary([]) == "lint: clean"
        result = directive_lint.LintResult(Path("x.md"), [])
        assert directive_lint.summary([result]) == "lint: clean"

    def test_counts_and_worst(self):
        bad = directive_lint.LintResult(
            Path("Bad.md"),
            [directive_lint.Finding(Path("Bad.md"), 1, "queue-status", "x", "error"),
             directive_lint.Finding(Path("Bad.md"), 2, "secret", "y", "error")])
        warn = directive_lint.LintResult(
            Path("Warn.md"),
            [directive_lint.Finding(Path("Warn.md"), 1, "cited-path", "x", "warning")])
        line = directive_lint.summary([bad, warn])
        assert "2 error(s)" in line and "1 warning(s)" in line and "2 directive(s)" in line
        assert "Bad.md" in line


class TestMain:
    def _settings(self, ws):
        return SimpleNamespace(workspace=str(ws), protected=frozenset())

    def test_single_target_clean_exits_0(self, tmp_path):
        ws = tmp_path / "ws"
        path = _write(ws, _CLEAN_BODY + "\n" + _queued())
        args = SimpleNamespace(target=str(path), all=False, repo=None, json=False)
        out = io.StringIO()
        assert directive_lint.main(self._settings(ws), args, out=out) == 0
        assert "error(s)" in out.getvalue()

    def test_single_target_with_errors_exits_1(self, tmp_path):
        ws = tmp_path / "ws"
        path = _write(ws, "# D\n" + "\n" + _queued())          # no Verification section
        args = SimpleNamespace(target=str(path), all=False, repo=None, json=False)
        assert directive_lint.main(self._settings(ws), args, out=io.StringIO()) == 1

    def test_a_bare_filename_resolves_through_repo(self, tmp_path):
        ws = tmp_path / "ws"
        _write(ws, _CLEAN_BODY + "\n" + _queued())
        (ws / "DemoRepo" / ".git").mkdir()
        args = SimpleNamespace(target="Demo_Directive.md", all=False,
                               repo="DemoRepo", json=False)
        assert directive_lint.main(self._settings(ws), args, out=io.StringIO()) == 0

    def test_all_json_shape(self, tmp_path):
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)
        _write(ws, "# D\n" + "\n" + _queued(), name="Bad.md")
        args = SimpleNamespace(target=None, all=True, repo=None, json=True)
        out = io.StringIO()
        assert directive_lint.main(self._settings(ws), args, out=out) == 1
        payload = json.loads(out.getvalue())
        assert isinstance(payload, list) and payload
        entry = payload[0]
        assert set(entry) == {"path", "findings"}
        assert set(entry["findings"][0]) == {"code", "message", "level", "line"}

    def test_all_clean_exits_0(self, tmp_path):
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)
        _write(ws, _CLEAN_BODY + "\n" + _queued(), name="Ok.md")
        args = SimpleNamespace(target=None, all=True, repo=None, json=False)
        assert directive_lint.main(self._settings(ws), args, out=io.StringIO()) == 0

    def test_no_target_and_no_all_is_usage(self, tmp_path, capsys):
        ws = tmp_path / "ws"
        ws.mkdir()
        args = SimpleNamespace(target=None, all=False, repo=None, json=False)
        assert directive_lint.main(self._settings(ws), args, out=io.StringIO()) == 2


class TestRobustness:
    def test_a_crashing_check_warns_and_does_not_gate(self, tmp_path, monkeypatch):
        def boom(text, path, ctx):
            raise RuntimeError("kaboom")
        monkeypatch.setattr(directive_lint, "CHECKS", [boom])
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        hit = [f for f in _warnings(result) if f.code == "check-error"]
        assert hit and "kaboom" in hit[0].message
        assert result.ok


class TestLintAll:
    """Tests for lint_all with status filtering and caching."""

    def test_lint_all_skips_done_rows_by_default(self, tmp_path):
        """lint_all with include_done=False should skip Done directives."""
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)

        # Create an active directive (Queued status)
        active = qb.render(qb.QueueState("Queued", "claude"))
        _write(ws, _CLEAN_BODY + "\n" + active, name="Active.md")

        # Create a done directive
        done = qb.render(qb.QueueState("Done", "claude"))
        _write(ws, _CLEAN_BODY + "\n" + done, name="Done.md")

        results = directive_lint.lint_all(ws, protected=set())
        paths = [r.path.name for r in results]

        assert "Active.md" in paths
        assert "Done.md" not in paths

    def test_lint_all_includes_done_rows_with_flag(self, tmp_path):
        """lint_all with include_done=True should include Done directives."""
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)

        # Create an active directive (Queued status)
        active = qb.render(qb.QueueState("Queued", "claude"))
        _write(ws, _CLEAN_BODY + "\n" + active, name="Active.md")

        # Create a done directive
        done = qb.render(qb.QueueState("Done", "claude"))
        _write(ws, _CLEAN_BODY + "\n" + done, name="Done.md")

        results = directive_lint.lint_all(ws, protected=set(), include_done=True)
        paths = [r.path.name for r in results]

        assert "Active.md" in paths
        assert "Done.md" in paths

    def test_lint_all_filters_active_statuses(self, tmp_path):
        """lint_all should only include ACTIVE statuses: Draft, Queued, Approved, In progress, Review, Blocked."""
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)

        active_statuses = ["Draft", "Queued", "Approved", "In progress", "Review", "Blocked"]
        inactive_statuses = ["Done", "Superseded"]

        for status in active_statuses:
            queue = qb.render(qb.QueueState(status, "claude"))
            _write(ws, _CLEAN_BODY + "\n" + queue, name=f"{status}.md")

        for status in inactive_statuses:
            queue = qb.render(qb.QueueState(status, "claude"))
            _write(ws, _CLEAN_BODY + "\n" + queue, name=f"{status}.md")

        results = directive_lint.lint_all(ws, protected=set(), include_done=False)
        paths = {r.path.name for r in results}

        for status in active_statuses:
            assert f"{status}.md" in paths, f"Missing {status}.md"

        for status in inactive_statuses:
            assert f"{status}.md" not in paths, f"Should not include {status}.md"

    def test_lint_all_caches_results(self, tmp_path):
        """lint_all should cache lint results by (path, mtime, branch sha) when state_dir is provided."""
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        # Create an active directive
        active = qb.render(qb.QueueState("Queued", "claude"))
        path = _write(ws, _CLEAN_BODY + "\n" + active, name="Test.md")

        # First run should create cache
        results1 = directive_lint.lint_all(ws, protected=set(), include_done=False, state_dir=state_dir)
        cache_file = state_dir / "lint_cache.json"
        assert cache_file.is_file(), "Cache file should be created"

        # Verify cache content
        cache_data = json.loads(cache_file.read_text(encoding="utf-8"))
        assert len(cache_data) > 0, "Cache should have entries"

        # Second run should use cache (same mtime)
        results2 = directive_lint.lint_all(ws, protected=set(), include_done=False, state_dir=state_dir)
        assert len(results1) == len(results2), "Should get same results from cache"

    def test_lint_all_invalidates_cache_on_mtime_change(self, tmp_path):
        """Cache should be invalidated when file mtime changes."""
        import os

        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        # Create a directive with an error
        active = qb.render(qb.QueueState("Queued", "claude"))
        body_with_error = _CLEAN_BODY + "\n" + active + "\nKEY=" + "a" * 20 + "\n"
        path = _write(ws, body_with_error, name="Test.md")

        # First run - should find the error
        results1 = directive_lint.lint_all(ws, protected=set(), include_done=False, state_dir=state_dir)
        errors1 = sum(len(r.errors) for r in results1)
        assert errors1 > 0, "Should have errors from credential"

        # Modify the file (remove the error) and move its mtime forward explicitly:
        # a 0.1 s sleep is below some filesystems' mtime resolution, which made this flaky
        before = path.stat().st_mtime_ns
        clean_text = _CLEAN_BODY + "\n" + active + "\n"
        path.write_text(clean_text, encoding="utf-8")
        os.utime(path, ns=(before + 2_000_000_000, before + 2_000_000_000))

        # Second run should re-lint due to mtime change
        results2 = directive_lint.lint_all(ws, protected=set(), include_done=False, state_dir=state_dir)
        errors2 = sum(len(r.errors) for r in results2)
        # The secret error should be gone now
        secret_errors = [f for r in results2 for f in r.errors if f.code == "secret"]
        assert len(secret_errors) == 0, "Secret error should be gone after file modification"


# --- §4.14 scope + criteria (Review_Gate_Scope_Criteria) -----------------------------


class TestScopeAndCriteria:
    def test_criteria_without_test_tags_warns(self, tmp_path):
        warnings = directive_lint.lint_scope_and_criteria(
            "## Completion criteria\n\n- [ ] the thing is done\n", tmp_path)
        assert warnings and any("test:" in w for w in warnings)

    def test_tagged_criteria_do_not_warn(self, tmp_path):
        warnings = directive_lint.lint_scope_and_criteria(
            "## Completion criteria\n\n- [ ] done <!-- test: t.py::test_x -->\n",
            tmp_path)
        assert warnings == []

    def test_a_scope_glob_matching_nothing_warns(self, tmp_path):
        warnings = directive_lint.lint_scope_and_criteria(
            "# D\n\n<!-- scope: does/not/exist/** -->\n", tmp_path)
        assert warnings and any("does/not/exist/**" in w for w in warnings)

    def test_scope_and_criteria_wired_correctly_are_quiet(self, tmp_path):
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
        text = ("# D\n\n<!-- scope: pkg/** -->\n\n"
                "## Completion criteria\n\n- [ ] done <!-- test: pkg/t.py::t -->\n")
        assert directive_lint.lint_scope_and_criteria(text, tmp_path) == []

    def test_the_rules_register_as_warning_findings(self, tmp_path):
        """_CLEAN_BODY's criteria carry no <!-- test: --> tag - the registered
        check emits a criteria-tests warning, never an error."""
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued())
        hit = [f for f in _warnings(result) if f.code == "criteria-tests"]
        assert hit and result.ok


# --- sandbox-wildcard-grant --------------------------------------------------------


def _with_needs(text: str, *bullets: str) -> str:
    return text + "\n" + _queued() + "\n## Sandbox needs\n\n" \
        + "".join(f"- {b}\n" for b in bullets)


def test_sandbox_wildcard_grant(tmp_path):
    """The rule fires on each glob character — `*`, `?`, `[` — inside a written
    `Exec(...)` need (RULES.md's `Exec(uv run pytest *)` death)."""
    for rule in ("Exec(uv run pytest *)", "Exec(uv run pytest -k test_a?)",
                 "Exec(git log --oneline -G[0-9])"):
        result = _lint(tmp_path, _with_needs(_CLEAN_BODY, rule))
        hit = [f for f in result.errors if f.code == "sandbox-wildcard-grant"]
        assert hit, f"no sandbox-wildcard-grant error for {rule!r}"
        assert hit[0].line is not None
        assert "grants are literal prefixes" in hit[0].message


class TestSandboxWildcardGrant:
    def test_a_clean_exec_prefix_is_not_flagged(self, tmp_path):
        result = _lint(tmp_path, _with_needs(
            _CLEAN_BODY, "Exec(uv run pytest)", "Exec(uv run agentflow lint)"))
        assert "sandbox-wildcard-grant" not in _codes(result)

    def test_a_lint_ignore_marker_waives_the_rule_on_its_bullet(self, tmp_path):
        result = _lint(tmp_path, _with_needs(
            _CLEAN_BODY,
            "Exec(uv run pytest *) <!-- lint-ignore: sandbox-wildcard-grant -->",
            "Exec(uv run pytest)"))
        assert "sandbox-wildcard-grant" not in _codes(result)

    def test_a_wildcard_example_inside_a_fence_declares_nothing(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\n## Sandbox needs\n\n```\n- Exec(uv run pytest *)\n```\n")
        result = _lint(tmp_path, text)
        assert "sandbox-wildcard-grant" not in _codes(result)

    def test_a_wildcard_exec_outside_the_needs_section_is_ignored(self, tmp_path):
        text = (_CLEAN_BODY + "\n" + _queued()
                + "\nThe old form was `- Exec(uv run pytest *)` — do not write it.\n")
        result = _lint(tmp_path, text)
        assert "sandbox-wildcard-grant" not in _codes(result)
