"""Tests for the dispatch `path-missing` exemptions.

`_dispatch_paths_exist` consults `directive_lint_path_exemptions` after the
base-tip existence test; these cover each exempt class plus the guard that
real missing read dependencies still error. Helpers are imported from
test_directive_lint_dispatch_checks; `_git_with_files` is copied from its
TestDispatchPathsExist with an empty `exists` set so every cited path is
absent at the base tip.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop import directive_lint_dispatch_checks as dldc
from tests_loop.test_directive_lint_dispatch_checks import (
    _CLEAN_BODY,
    _codes,
    _errors,
    _lint,
    _queued,
    _seams,
)


def _git_with_files(exists):
    def git(repo, *args):
        if args[0] == "rev-parse":
            return (0, "a000\n") if "main" in args[-1] else (128, "")
        if args[0] == "show":
            token = args[-1].split(":", 1)[-1]
            return (0, "contents\n") if token in exists else (128, "")
        return (0, "")
    return git


def _seam():
    return _seams(git=_git_with_files(set()))


def _missing(result):
    return [f for f in _errors(result) if f.code == "dispatch-path-missing"]


def _manifest(tmp_path: Path, entries, repo: str = "DemoRepo") -> None:
    target = tmp_path / "ws" / repo / ".agentflow"
    target.mkdir(parents=True, exist_ok=True)
    (target / "worktree-files").write_text(
        "\n".join(entries) + "\n", encoding="utf-8")


# --- class 1: the worktree-files manifest --------------------------------------

class TestWorktreeFilesManifest:
    def test_a_manifest_path_is_not_a_missing_citation(self, tmp_path):
        _manifest(tmp_path, ["# generated files a dispatch needs",
                             "ts/src/games/game-metadata.json"])
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis needs `ts/src/games/game-metadata.json`.\n",
                       seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)

    def test_no_manifest_means_the_same_path_still_errors(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis needs `ts/src/games/game-metadata.json`.\n",
                       seams=_seam(), dispatch=True)
        assert _missing(result)

    def test_a_manifest_naming_a_different_path_does_not_exempt(self, tmp_path):
        _manifest(tmp_path, ["other/generated.json"])
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis needs `ts/src/games/game-metadata.json`.\n",
                       seams=_seam(), dispatch=True)
        assert _missing(result)


# --- class 2: files the run creates --------------------------------------------

class TestNewFileLines:
    def test_new_before_a_backticked_path_is_exempt(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\n1. New `packages/x/fresh.py` - the module.\n",
                       seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)

    def test_a_list_item_under_files_to_create_is_exempt(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nFiles to create:\n\n- `pkg/a/new_one.py` does x\n",
                       seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)

    def test_a_list_item_under_a_new_lead_in_is_exempt(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nNew:\n\n- `pkg/b/fresh.py` does y\n",
                       seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)


# --- class 3: unresolvable fragments -------------------------------------------

class TestFragments:
    def test_leading_dots_reach_the_token(self):
        """_PATH_TOKEN_RE's first component admits dots, so `...`/`../` arrive
        intact - class 3 keys on the token itself, not pre-column text."""
        tokens = {t for _n, t, _c, _a in dldc._dispatch_path_tokens(
            "a `.../deep/file.json` b `../sibling/file.md` c\n")}
        assert ".../deep/file.json" in tokens
        assert "../sibling/file.md" in tokens

    def test_fragment_citations_produce_no_finding(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nPaths `.../deep/file.json`, `../sibling/file.md` "
                       "and `assets/index-abc123.js`.\n",
                       seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)


# --- class 4: guardrail mentions ------------------------------------------------

class TestGuardrails:
    def test_a_do_not_edit_line_is_exempt(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\n- do not edit `a/b.json`\n",
                       seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)

    def test_an_unchanged_line_is_exempt(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\n`a/b.json` stays unchanged.\n",
                       seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)

    def test_a_path_under_what_not_to_do_is_exempt(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\n## 4. What NOT to do\n\n- editing `docs/children.json`\n",
                       seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)


# --- the guard: real missing reads still error ----------------------------------

class TestRealMissesStillError:
    def test_a_missing_path_in_read_first_errors(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\n## Read first\n\nRead `packages/loop/old.py` first.\n",
                       seams=_seam(), dispatch=True)
        assert _missing(result)

    def test_a_missing_path_in_the_work_errors(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\n## 3. The work\n\nThis edits `packages/loop/old.py`.\n",
                       seams=_seam(), dispatch=True)
        assert _missing(result)

    def test_a_guardrail_mention_does_not_hide_a_real_citation(self, tmp_path):
        """Exemption is per line: the same token cited again under a later,
        ordinary section still reports - the `seen` dedup must not keep it."""
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\n## 4. What NOT to do\n\n- do not edit `shared/util.py`\n"
                       + "\n## 3. The work\n\nThis edits `shared/util.py`.\n",
                       seams=_seam(), dispatch=True)
        hit = _missing(result)
        assert hit and "shared/util.py" in hit[0].message


# --- the RFDGameStudio fixture, end to end ---------------------------------------

class TestFixture:
    def test_lines_165_and_203_with_the_manifest_are_clean(self, tmp_path):
        """The two lines that made the real lint report the only two errors on
        Dissonance_Origin_Link_Directive.md (2026-10-05), verbatim."""
        _manifest(tmp_path, ["# generated files a dispatch needs",
                             "ts/src/games/game-metadata.json"])
        body = (_CLEAN_BODY + "\n" + _queued()
                + "\n## Verification\n\n"
                "Expected: no output, exit 0 (verified with the changes in "
                "place; needs the gitignored `ts/src/games/game-metadata.json`, "
                "copied by the dispatcher).\n"
                "\n## 4. What NOT to do\n\n"
                "- Committing to or pushing main; pushing at all; deploying; "
                "installing or fetching anything; reading outside the worktree; "
                "touching protected repos; editing `archive/`, "
                "`docs/children.json` or `tests/fixtures/demo_lists_snapshot.json`.\n")
        result = _lint(tmp_path, body, seams=_seam(), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)
