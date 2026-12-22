"""directive_doctor tests: `agentflow directive doctor` repairs the three
mechanical directive defects that blocked dispatches on 2026-10-04/06 - a
bare path citation the dispatch lint resolves from the repo root, a bare
`Exec(git)` sandbox need, and a backticked runtime-state path that reads as
a repo path - and reports a fourth it never rewrites: a `| Status |` cell
outside queue_block.STATUSES (the "Review (fix round 1: ...)" wedge of
2026-10-14). diagnose/apply are pure text; main()'s git seam is faked.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import directive_doctor as doctor

_REPO_FILES = [
    "packages/budget/agentflow_budget/store.py",
    "packages/free/agentflow_free/usage.py",
    "packages/other/agentflow_free/usage.py",
    "docs/directives/Other_Directive.md",
]

_QUEUE = """<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Queued |

**Status log**
- 2026-10-06 · dev · the log quotes `agentflow_budget/store.py` - prose, not a citation
<!-- queue:end -->
"""

_WEDGED_QUEUE = """<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Review (fix round 1: B1 idle guard) |
| Branch | directive/x |

**Status log**
- 2026-10-14 · devin · In progress → Review — fix round 1
<!-- queue:end -->
"""


def _kinds(fixes):
    return [f.kind for f in fixes]


class TestBareCitation:
    def test_a_unique_suffix_match_is_rewritten(self):
        text = "Edits `agentflow_budget/store.py` here.\n"
        fixes = doctor.diagnose(text, _REPO_FILES)
        assert _kinds(fixes) == ["bare-citation"]
        fix = fixes[0]
        assert fix.before == "agentflow_budget/store.py"
        assert fix.after == "packages/budget/agentflow_budget/store.py"
        assert doctor.apply(text, fixes) == \
            "Edits `packages/budget/agentflow_budget/store.py` here.\n"

    def test_a_correct_repo_root_path_is_left_alone(self):
        text = "Edits `packages/budget/agentflow_budget/store.py` here.\n"
        assert doctor.diagnose(text, _REPO_FILES) == []

    def test_an_ambiguous_citation_is_reported_not_fixed(self):
        text = "Edits `agentflow_free/usage.py` here.\n"
        fixes = doctor.diagnose(text, _REPO_FILES)
        assert len(fixes) == 1
        fix = fixes[0]
        assert fix.after is None
        assert "packages/free/agentflow_free/usage.py" in fix.note
        assert "packages/other/agentflow_free/usage.py" in fix.note
        assert doctor.apply(text, fixes) == text

    def test_a_citation_matching_nothing_is_reported(self):
        text = "Edits `nope/missing.py` here.\n"
        fixes = doctor.diagnose(text, _REPO_FILES)
        assert _kinds(fixes) == ["bare-citation"]
        assert fixes[0].after is None
        assert doctor.apply(text, fixes) == text

    def test_a_declared_new_path_is_not_a_defect(self):
        text = ("Creates `pkgs/new_file.py`.\n"
                "<!-- new: pkgs/new_file.py -->\n")
        assert doctor.diagnose(text, _REPO_FILES) == []

    def test_a_citation_inside_a_fence_is_illustration(self):
        text = "```text\nsee agentflow_budget/store.py\n```\n"
        assert doctor.diagnose(text, _REPO_FILES) == []

    def test_the_line_suffix_is_kept(self):
        text = "Edits `agentflow_budget/store.py:120` here.\n"
        new = doctor.apply(text, doctor.diagnose(text, _REPO_FILES))
        assert "packages/budget/agentflow_budget/store.py:120" in new


class TestBareExecGit:
    def test_a_bare_exec_git_bullet_is_dropped(self):
        text = ("## Sandbox needs\n\n- Exec(git)\n- Exec(uv run pytest)\n\n"
                "## Verification\n\nuv run pytest -q\n")
        fixes = doctor.diagnose(text, [])
        assert _kinds(fixes) == ["bare-exec-git"]
        assert "already allowed" in fixes[0].note
        new = doctor.apply(text, fixes)
        assert "Exec(git)" not in new
        assert "Exec(uv run pytest)" in new

    def test_a_scoped_exec_git_need_is_kept(self):
        text = "## Sandbox needs\n\n- Exec(git log)\n\n## Verification\n\nx\n"
        assert doctor.diagnose(text, []) == []

    def test_a_fenced_needs_section_is_illustration(self):
        text = "```md\n## Sandbox needs\n\n- Exec(git)\n```\n"
        assert doctor.diagnose(text, []) == []


class TestStatePath:
    def test_a_known_state_token_is_reworded(self):
        text = "lane's own store (`<state_dir>/free/usage.jsonl`), not pools.\n"
        fixes = doctor.diagnose(text, _REPO_FILES)
        assert _kinds(fixes) == ["state-path"]
        new = doctor.apply(text, fixes)
        assert "the free-usage ledger under the install state dir" in new
        assert "usage.jsonl" not in new

    def test_an_unknown_state_token_is_reported_not_guessed(self):
        text = "writes `<state_dir>/mystery/blob.jsonl` nightly.\n"
        fixes = doctor.diagnose(text, _REPO_FILES)
        assert len(fixes) == 1
        assert fixes[0].kind == "state-path"
        assert fixes[0].after is None
        assert doctor.apply(text, fixes) == text

    def test_a_state_token_in_a_needs_grant_is_not_a_citation(self):
        text = "## Sandbox needs\n\n- Read(<state_dir>/free/usage.jsonl)\n\n## Verification\n\nx\n"
        assert doctor.diagnose(text, _REPO_FILES) == []


class TestVerificationSection:
    _GENERATED = """# D

## 1. Why this exists

This directive was generated from a workspace scan, not written by hand.

## 3. The work

Verification: `uv run pytest -q` ends with 0 failed, 0 skipped. Run exactly this command.

## Rules for this run

- rule

## 5. If the finding is wrong

x

## 6. Completion criteria

x
"""

    def test_a_generated_directive_is_promoted_before_the_first_tail_heading(self):
        fixes = doctor.diagnose(self._GENERATED, [])
        assert _kinds(fixes) == ["verification-missing"]
        fix = fixes[0]
        assert fix.after == "uv run pytest -q"
        assert fix.insert_before == self._GENERATED.splitlines().index(
            "## 5. If the finding is wrong") + 1

        new = doctor.apply(self._GENERATED, fixes)
        expected = ("## Verification\n\n```\nuv run pytest -q\n```\n\n"
                    "## 5. If the finding is wrong")
        assert expected in new
        assert "Verification: `uv run pytest -q`" in new

    def test_the_promotion_is_idempotent(self):
        once = doctor.apply(self._GENERATED, doctor.diagnose(self._GENERATED, []))
        assert doctor.diagnose(once, []) == []
        assert doctor.apply(once, doctor.diagnose(once, [])) == once

    def test_a_tests_heading_counts_as_already_present(self):
        text = self._GENERATED.replace(
            "## 5. If the finding is wrong",
            "## Tests\n\n```\nuv run pytest -q\n```\n\n## 5. If the finding is wrong")
        assert doctor.diagnose(text, []) == []

    def test_a_non_generated_inline_command_is_reported_not_rewritten(self):
        text = self._GENERATED.replace(
            "This directive was generated from a workspace scan, not written by hand.",
            "This directive was written by hand.")
        fixes = doctor.diagnose(text, [])
        assert _kinds(fixes) == ["verification-missing"]
        assert fixes[0].after is None
        assert doctor.apply(text, fixes) == text

    def test_a_generated_shape_without_an_inline_command_needs_a_human(self):
        text = self._GENERATED.replace(
            "Verification: `uv run pytest -q` ends with 0 failed, 0 skipped. "
            "Run exactly this command.\n", "")
        fixes = doctor.diagnose(text, [])
        assert _kinds(fixes) == ["verification-missing"]
        assert fixes[0].after is None
        assert doctor.apply(text, fixes) == text

    def test_crlf_line_endings_are_preserved_in_the_inserted_section(self):
        text = self._GENERATED.replace("\n", "\r\n")
        new = doctor.apply(text, doctor.diagnose(text, []))
        assert ("\r\n## Verification\r\n\r\n```\r\nuv run pytest -q\r\n```\r\n\r\n"
                "## 5. If the finding is wrong") in new


class TestQueueBlock:
    def test_apply_never_touches_the_queue_block(self):
        text = "Edits `agentflow_budget/store.py`.\n\n" + _QUEUE
        fixes = doctor.diagnose(text, _REPO_FILES)
        # the bare citation on line 1 is fixed; the identical token quoted in
        # the queue block's status log is machine-managed text - untouched.
        assert len(fixes) == 1 and fixes[0].line == 1
        new = doctor.apply(text, fixes)
        queue = text[text.index("<!-- queue:start -->"):]
        assert new.endswith(queue)
        assert "Edits `packages/budget/agentflow_budget/store.py`." in new


class TestQueueStatus:
    """A `| Status |` cell outside STATUSES (Mailbox_Manager_Health's wedge):
    reported for a human, never rewritten - the annotation may be the only
    record of what the write meant, so repair stays a hand edit."""

    def test_an_annotated_status_cell_is_reported_for_a_human(self):
        text = "# D\n\n" + _WEDGED_QUEUE
        fixes = doctor.diagnose(text, [])
        assert _kinds(fixes) == ["queue-status"]
        fix = fixes[0]
        assert fix.before == "Review (fix round 1: B1 idle guard)"
        assert fix.after is None                       # report-only: never rewritten
        assert "wedged" in fix.note
        assert "status log" in fix.note
        assert text.splitlines()[fix.line - 1].startswith("| Status |")
        assert doctor.apply(text, fixes) == text

    def test_a_known_status_reports_nothing(self):
        assert doctor.diagnose("# D\n\n" + _QUEUE, []) == []

    def test_an_unset_status_reports_nothing(self):
        block = _QUEUE.replace("| Status | Queued |", "| Status | - |")
        assert doctor.diagnose("# D\n\n" + block, []) == []

    def test_no_queue_block_reports_nothing(self):
        assert doctor.diagnose("# D\n\nNo queue block here.\n", []) == []

    def test_a_status_row_outside_the_markers_is_prose_not_the_queue(self):
        # VoidDrift's SDD corrections-table shape: an unrelated prose table
        # with a `| Status |` row is not the queue block and must not flag.
        text = ("# D\n\n| Status | Review (fix round 1: x) |\n|---|---|\n\n" + _QUEUE)
        assert doctor.diagnose(text, []) == []

    def test_other_annotated_forms_flag_the_same_way(self):
        for bad in ("Review - fix round", "Done.", "review"):
            block = _WEDGED_QUEUE.replace(
                "Review (fix round 1: B1 idle guard)", bad)
            fixes = doctor.diagnose("# D\n\n" + block, [])
            assert _kinds(fixes) == ["queue-status"], bad
            assert fixes[0].before == bad


class TestCli:
    def _git(self, files):
        def git(repo, *args):
            if args[:2] == ("rev-parse", "--show-toplevel"):
                return (0, str(Path(repo)) + "\n")
            if args[0] == "ls-files":
                return (0, "".join(f"{f}\n" for f in files))
            return (0, "")
        return git

    def _main(self, monkeypatch, path, *, apply_flag):
        monkeypatch.setattr(doctor, "_git", self._git(_REPO_FILES))
        args = SimpleNamespace(file=str(path), apply=apply_flag)
        out = io.StringIO()
        rc = doctor.main(SimpleNamespace(), args, out=out)
        return rc, out.getvalue()

    def test_dry_run_leaves_the_file_byte_identical(self, tmp_path, monkeypatch):
        target = tmp_path / "D.md"
        raw = b"Edits `agentflow_budget/store.py`.\r\n\r\n" + _QUEUE.encode().replace(b"\n", b"\r\n")
        target.write_bytes(raw)
        rc, out = self._main(monkeypatch, target, apply_flag=False)
        assert rc == 1
        assert target.read_bytes() == raw
        assert "bare-citation" in out

    def test_apply_rewrites_and_reports(self, tmp_path, monkeypatch):
        target = tmp_path / "D.md"
        target.write_text("Edits `agentflow_budget/store.py`.\n", encoding="utf-8")
        rc, out = self._main(monkeypatch, target, apply_flag=True)
        assert rc == 1
        assert "packages/budget/agentflow_budget/store.py" in target.read_text(encoding="utf-8")
        assert "applied 1 fix" in out

    def test_apply_promotes_a_generated_verification_section_and_a_second_pass_is_clean(
            self, tmp_path, monkeypatch):
        target = tmp_path / "Generated.md"
        target.write_text(TestVerificationSection._GENERATED, encoding="utf-8")
        rc, out = self._main(monkeypatch, target, apply_flag=True)
        assert rc == 1
        assert "verification-missing" in out
        text = target.read_text(encoding="utf-8")
        assert "## Verification\n\n```\nuv run pytest -q\n```\n\n## 5." in text

        rc, out = self._main(monkeypatch, target, apply_flag=True)
        assert rc == 0
        assert "nothing to fix" in out
        assert target.read_text(encoding="utf-8") == text

    def test_a_clean_file_exits_zero(self, tmp_path, monkeypatch):
        target = tmp_path / "D.md"
        target.write_text("Edits `packages/budget/agentflow_budget/store.py`.\n",
                          encoding="utf-8")
        rc, out = self._main(monkeypatch, target, apply_flag=False)
        assert rc == 0
        assert "nothing to fix" in out

    def test_the_dry_run_report_on_the_small_fixes_7_defects(self, tmp_path, monkeypatch):
        """A fixture carrying the three defects Small_Fixes_7 was dispatched
        with on 2026-10-06 - the dry-run prints one line per fix."""
        text = (
            "# Repro\n\n"
            "lane's own store (`<state_dir>/free/usage.jsonl`), not pools.\n"
            "Edits `agentflow_budget/store.py`.\n\n"
            "## Sandbox needs\n\n"
            "- Exec(git)\n"
            "- Exec(uv run pytest)\n\n"
            "## Verification\n\nuv run pytest -q\n"
        )
        target = tmp_path / "SF7.md"
        target.write_text(text, encoding="utf-8")
        rc, out = self._main(monkeypatch, target, apply_flag=False)
        assert rc == 1
        assert target.read_text(encoding="utf-8") == text
        assert ("line 3  state-path  <state_dir>/free/usage.jsonl -> the "
                "free-usage ledger under the install state dir") in out
        assert ("line 4  bare-citation  agentflow_budget/store.py -> "
                "packages/budget/agentflow_budget/store.py") in out
        assert "line 8  bare-exec-git  - Exec(git) -> (dropped)" in out

    def test_the_wedged_status_row_surfaces_as_needs_a_human(self, tmp_path, monkeypatch):
        """The 2026-10-14 wedge: `agentflow directive doctor` names the raw
        cell under 'needs a human' and --apply leaves the file untouched."""
        text = "# D\n\n" + _WEDGED_QUEUE
        target = tmp_path / "W.md"
        target.write_text(text, encoding="utf-8")
        rc, out = self._main(monkeypatch, target, apply_flag=True)
        assert rc == 1
        assert "needs a human" in out
        assert ("queue-status  Review (fix round 1: B1 idle guard)") in out
        assert target.read_text(encoding="utf-8") == text
