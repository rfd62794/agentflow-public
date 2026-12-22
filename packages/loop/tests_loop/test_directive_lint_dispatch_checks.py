"""Dispatch dry-run check tests.

These exercise the three checks that run only when `lint(dispatch=True)`
(or service.approve, which sets the same flag). Seams are fakes: git is a
callable, run/prepare/cleanup are in-memory stubs, so no test cuts a real
worktree or spawns a real process.
"""

from __future__ import annotations

import io
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import directive_lint
from agentflow_loop import directive_lint_dispatch_checks as dldc
from directive_queue_mcp import queue_block as qb

_P = Path("D.md")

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


def _queued(assigned_to="devin", **kw) -> str:
    return qb.render(qb.QueueState("Queued", assigned_to, **kw))


def _write(ws: Path, text: str, *, repo: str = "DemoRepo", name: str = "Demo_Directive.md") -> Path:
    target = ws / repo / "docs" / "directives" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _seams(git=None, run=None, prepare=None, cleanup=None, states=None, texts=None, files=None,
           default_branch="main"):
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: (states or {}).get(str(Path(p))),
            default_branch=lambda repo_root: default_branch,
            merged=lambda repo_root, branch, into: False,
        ),
        git=git or (lambda repo, *a: (0, "")),
        run=run or (lambda cmd, cwd, timeout: (0, "ok\n")),
        prepare=prepare or (lambda repo_root, tree: []),
        cleanup=cleanup or (lambda tree: None),
        read_state=lambda p: (states or {}).get(str(Path(p))),
        read_text=lambda p: (texts or {}).get(str(Path(p))),
        directive_files=lambda ws, protected: list(files or []),
    )


def _lint(tmp_path, text, *, seams=None, repo="DemoRepo", name="Demo_Directive.md",
          protected=frozenset(), dispatch=False, run_check=None):
    ws = tmp_path / "ws"
    path = _write(ws, text, repo=repo, name=name)
    return directive_lint.lint(path, workspace_root=ws, repo=repo,
                               seams=seams or _seams(), protected=protected,
                               dispatch=dispatch, run_check=run_check)


def _codes(result) -> set[str]:
    return {f.code for f in result.findings}


def _errors(result) -> list:
    return [f for f in result.findings if f.level == "error"]


# --- 1. Commands vs the Devin allow list ---------------------------------------

class TestDispatchCommandRefused:
    def test_an_unallowed_command_is_an_error_for_devin(self, tmp_path, monkeypatch):
        body = _CLEAN_BODY + "\n" + _queued("devin") + "\n" \
            "## Verification\n\n```bash\nnpm install package\n```\n"
        result = _lint(tmp_path, body, dispatch=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-command-refused"]
        assert hit and "npm install package" in hit[0].message

    def test_the_same_command_is_clean_for_a_claude_assignee(self, tmp_path):
        body = _CLEAN_BODY + "\n" + _queued("claude") + "\n" \
            "## Verification\n\n```bash\nnpm install package\n```\n"
        result = _lint(tmp_path, body, dispatch=True)
        assert "dispatch-command-refused" not in _codes(result)

    def test_the_check_is_skipped_without_dispatch(self, tmp_path):
        body = _CLEAN_BODY + "\n" + _queued("devin") + "\n" \
            "## Verification\n\n```bash\nnpm install package\n```\n"
        result = _lint(tmp_path, body, dispatch=False)
        assert "dispatch-command-refused" not in _codes(result)

    def test_a_sandbox_needs_declaration_covers_the_command(self, tmp_path):
        body = _CLEAN_BODY + "\n" + _queued("devin") + "\n" \
            "## Sandbox needs\n\n- Exec(npm install)\n" \
            "## Verification\n\n```bash\nnpm install package\n```\n"
        result = _lint(tmp_path, body, dispatch=True)
        assert "dispatch-command-refused" not in _codes(result)


class TestFencedVerificationCommands:
    """Untagged Verification fences: the general sweep reads only tagged shell
    fences, so these lines used to go unchecked until the run typed them."""

    def test_fenced_command_preflight(self, tmp_path):
        """A refused command inside an untagged Verification fence is reported
        by preflight before dispatch — with the section it came from."""
        body = (_CLEAN_BODY.replace("uv run pytest -q", "```\nnpm install package\n```")
                + "\n" + _queued("devin"))
        result = _lint(tmp_path, body, dispatch=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-command-refused"]
        assert hit and "npm install package" in hit[0].message
        assert "Verification" in hit[0].message

    def test_a_fenced_allowed_command_is_clean(self, tmp_path):
        body = (_CLEAN_BODY.replace("uv run pytest -q", "```\nuv run pytest -q\n```")
                + "\n" + _queued("devin"))
        result = _lint(tmp_path, body, dispatch=True)
        assert "dispatch-command-refused" not in _codes(result)

    def test_a_fenced_line_that_is_not_a_command_is_ignored(self, tmp_path):
        body = (_CLEAN_BODY.replace(
                    "uv run pytest -q",
                    "```\nuv run pytest -q\n3 passed in 1.2s\npaste the output above\n```")
                + "\n" + _queued("devin"))
        result = _lint(tmp_path, body, dispatch=True)
        assert "dispatch-command-refused" not in _codes(result)

    def test_a_needs_declaration_covers_a_fenced_command(self, tmp_path):
        body = (_CLEAN_BODY.replace("uv run pytest -q", "```\nnpm install package\n```")
                + "\n" + _queued("devin")
                + "\n## Sandbox needs\n\n- Exec(npm install)\n")
        result = _lint(tmp_path, body, dispatch=True)
        assert "dispatch-command-refused" not in _codes(result)

    def test_a_fenced_command_in_a_tagged_fence_reports_once(self, tmp_path):
        """A tagged-fence refused command was always caught; the fenced walk
        must not double-report it."""
        body = (_CLEAN_BODY.replace("uv run pytest -q", "```bash\nnpm install package\n```")
                + "\n" + _queued("devin"))
        result = _lint(tmp_path, body, dispatch=True)
        hits = [f for f in _errors(result) if f.code == "dispatch-command-refused"]
        assert len(hits) == 1


# --- 2. Test command on the base ------------------------------------------------
#
# The run itself is additionally gated on `ctx.run_check`: `agentflow lint
# --dispatch` sets it always (tests pass run_check=True to simulate the CLI),
# while the dispatch=True call approve() makes leaves it to `[dispatch]
# lint_run_check` — default false, so the subprocess stays out of the
# approve-time gate (2026-09-27 cleanroom send-back).

class TestDispatchCheckCommand:
    def _body_with_check(self, assigned_to="devin", command="uv run pytest -q"):
        return (_CLEAN_BODY + "\n" + _queued(assigned_to)
                + f"\n<!-- check: {command} -->\n")

    def test_a_failing_command_is_an_error(self, tmp_path):
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        run = lambda cmd, cwd, timeout: (1, "FAILED test_x.py\n1 failed\n")
        seams = _seams(git=git, run=run)
        result = _lint(tmp_path, self._body_with_check(), seams=seams,
                       dispatch=True, run_check=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-check-failed"]
        assert hit and "1 failed" in hit[0].message

    def test_a_passing_command_is_clean(self, tmp_path):
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        run = lambda cmd, cwd, timeout: (0, "12 passed\n")
        seams = _seams(git=git, run=run)
        result = _lint(tmp_path, self._body_with_check(), seams=seams,
                       dispatch=True, run_check=True)
        assert "dispatch-check-failed" not in _codes(result)

    def test_no_check_marker_emits_nothing(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued(),
                       dispatch=True, run_check=True)
        assert "dispatch-check-failed" not in _codes(result)

    def test_a_non_pytest_timeout_is_not_an_error(self, tmp_path):
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        run = lambda cmd, cwd, timeout: ("timeout", "killed\n")
        seams = _seams(git=git, run=run)
        result = _lint(tmp_path, self._body_with_check(command="npm test"), seams=seams,
                       dispatch=True, run_check=True)
        assert "dispatch-check-failed" not in _codes(result)

    def test_a_pytest_timeout_with_clean_collect_only_is_not_an_error(self, tmp_path):
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        calls = []
        def run(cmd, cwd, timeout):
            calls.append(cmd)
            return ("timeout", "killed\n") if "--collect-only" not in cmd else (0, "1 collected\n")
        seams = _seams(git=git, run=run)
        result = _lint(tmp_path, self._body_with_check(), seams=seams,
                       dispatch=True, run_check=True)
        assert "dispatch-check-failed" not in _codes(result)
        assert calls == ["uv run pytest -q", "uv run pytest -q --collect-only"]

    def test_a_pytest_timeout_with_failed_collect_only_is_an_error(self, tmp_path):
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        calls = []
        def run(cmd, cwd, timeout):
            calls.append(cmd)
            return ("timeout", "killed\n") if "--collect-only" not in cmd \
                else (2, "collected 0 items\n")
        seams = _seams(git=git, run=run)
        result = _lint(tmp_path, self._body_with_check(), seams=seams,
                       dispatch=True, run_check=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-check-failed"]
        assert hit and "collect-only" in hit[0].message
        assert calls == ["uv run pytest -q", "uv run pytest -q --collect-only"]

    def test_the_worktree_is_prepared_and_cleaned_up(self, tmp_path):
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        order = []
        def run(cmd, cwd, timeout):
            order.append(("run", Path(cwd).exists()))
            return (0, "ok\n")
        def prepare(repo_root, tree):
            order.append("prepare")
            return []
        def cleanup(tree):
            order.append(("cleanup", Path(tree).exists()))
        seams = _seams(git=git, run=run, prepare=prepare, cleanup=cleanup)
        result = _lint(tmp_path, self._body_with_check(), seams=seams,
                       dispatch=True, run_check=True)
        assert order == ["prepare", ("run", True), ("cleanup", True)]
        assert "dispatch-check-failed" not in _codes(result)

    def test_a_base_ref_resolution_failure_is_an_error(self, tmp_path):
        git = lambda repo, *a: (128, "")
        seams = _seams(git=git)
        result = _lint(tmp_path, self._body_with_check(), seams=seams,
                       dispatch=True, run_check=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-check-failed"]
        assert hit and "could not create scratch worktree" in hit[0].message

    def test_the_check_is_skipped_without_dispatch(self, tmp_path):
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        run = lambda cmd, cwd, timeout: (1, "FAILED\n")
        seams = _seams(git=git, run=run)
        result = _lint(tmp_path, self._body_with_check(), seams=seams, dispatch=False)
        assert "dispatch-check-failed" not in _codes(result)

    def test_dispatch_alone_never_runs_the_command(self, tmp_path):
        """dispatch=True with no run_check — the call shape approve() makes —
        leaves lint_run_check at its default false: no subprocess, no finding."""
        calls = []
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        def run(cmd, cwd, timeout):
            calls.append(cmd)
            return (1, "FAILED\n")
        result = _lint(tmp_path, self._body_with_check(),
                       seams=_seams(git=git, run=run), dispatch=True)
        assert calls == []
        assert "dispatch-check-failed" not in _codes(result)

    def test_lint_run_check_config_opts_dispatch_lint_in(self, tmp_path, monkeypatch):
        """`[dispatch] lint_run_check = true` makes the same dispatch=True call
        an approve() makes run the base check command — the documented opt-in."""
        monkeypatch.setattr(directive_lint, "_lint_run_check", lambda: True)
        calls = []
        git = lambda repo, *a: (0, "a000\n") if a[-1] == "main" else (128, "")
        def run(cmd, cwd, timeout):
            calls.append(cmd)
            return (1, "FAILED\n")
        result = _lint(tmp_path, self._body_with_check(),
                       seams=_seams(git=git, run=run), dispatch=True)
        assert calls == ["uv run pytest -q"]
        assert "dispatch-check-failed" in _codes(result)


# --- 3. Paths exist on the base --------------------------------------------------

class TestDispatchPathsExist:
    def _git_with_files(self, exists):
        def git(repo, *args):
            if args[0] == "rev-parse":
                return (0, "a000\n") if "main" in args[-1] else (128, "")
            if args[0] == "show":
                token = args[-1].split(":", 1)[-1]
                return (0, "contents\n") if token in exists else (128, "")
            return (0, "")
        return git

    def test_a_missing_tracked_path_is_an_error(self, tmp_path):
        git = self._git_with_files(set())
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis edits `packages/loop/old.py`.\n",
                       seams=_seams(git=git), dispatch=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-path-missing"]
        assert hit and "packages/loop/old.py" in hit[0].message

    def _git_tree(self, tracked):
        base = self._git_with_files(set())
        def git(repo, *args):
            if args[0] == "ls-tree":
                return (0, "\n".join(tracked) + "\n")
            return base(repo, *args)
        return git

    def _cite(self, tmp_path, tracked, sentence):
        return _lint(tmp_path, _CLEAN_BODY + "\n" + _queued() + "\n" + sentence + "\n",
                     seams=_seams(git=self._git_tree(tracked)), dispatch=True)

    def test_a_unique_shorthand_path_is_not_an_error(self, tmp_path):
        result = self._cite(tmp_path, ["packages/loop/pulse_steps/queue.py"],
                            "This edits `pulse_steps/queue.py`.")
        assert "dispatch-path-missing" not in _codes(result)

    def test_an_ambiguous_shorthand_path_is_an_error(self, tmp_path):
        result = self._cite(tmp_path, ["packages/a/loop/queue.py", "packages/b/loop/queue.py"],
                            "This edits `loop/queue.py`.")
        assert [f for f in _errors(result) if f.code == "dispatch-path-missing"]

    def test_a_path_cited_as_deleted_is_a_warning_not_an_error(self, tmp_path):
        result = self._cite(tmp_path, [],
                            "The doc documents deleted paths: `src/engine/director.py`.")
        assert "dispatch-path-missing" not in _codes(result)
        hit = [f for f in result.findings if f.code == "dispatch-path-unverified"]
        assert hit and hit[0].level == "warning"

    def test_a_path_declared_new_is_not_a_missing_citation(self, tmp_path):
        git = self._git_with_files(set())
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis creates `packages/loop/fresh.py`.\n"
                       + "<!-- new: packages/loop/fresh.py -->\n",
                       seams=_seams(git=git), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)

    def test_a_new_module_warns_once_across_all_its_citations(self, tmp_path):
        """`New module` + a later `<!-- test: -->` cite of the same file: the
        doc-wide declaration covers both — one warning, never the error."""
        git = self._git_with_files(set())
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis adds a new module `pkg/fresh.py` for the work.\n"
                       + "<!-- test: pkg/fresh.py -->\n",
                       seams=_seams(git=git), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)
        hits = [f for f in result.findings if f.code == "cited-path-new"]
        assert len(hits) == 1 and hits[0].level == "warning"
        assert "pkg/fresh.py" in hits[0].message

    def test_a_create_block_declares_each_bullet(self, tmp_path):
        git = self._git_with_files(set())
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\n**Create:**\n"
                       + "- `pkg/one.py` — the module\n"
                       + "- `pkg/two.py` — its tests\n",
                       seams=_seams(git=git), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)
        warned = [f.message for f in result.findings if f.code == "cited-path-new"]
        assert any("pkg/one.py" in m for m in warned)
        assert any("pkg/two.py" in m for m in warned)

    def test_an_existing_path_miss_still_errors_next_to_new_ones(self, tmp_path):
        """The exemption is not widened: a path cited as existing and missing
        stays dispatch-path-missing even in a directive that declares new files."""
        git = self._git_with_files(set())
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis adds a new module `pkg/fresh.py`.\n"
                       + "This edits `pkg/gone.py`.\n",
                       seams=_seams(git=git), dispatch=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-path-missing"]
        assert hit and "pkg/gone.py" in hit[0].message
        warned = [f.message for f in result.findings if f.code == "cited-path-new"]
        assert any("pkg/fresh.py" in m for m in warned)

    def test_an_existing_path_is_clean(self, tmp_path):
        git = self._git_with_files({"packages/loop/present.py"})
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis edits `packages/loop/present.py:12`.\n",
                       seams=_seams(git=git), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)

    def test_an_absolute_path_outside_the_repo_is_a_warning(self, tmp_path):
        """2026-09-27 cleanroom: an absolute citation anywhere else is a
        warning for one release — error-level refused ~half the live queue."""
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis edits `C:\\Github\\Other\\file.py`.\n",
                       seams=_seams(git=self._git_with_files(set())), dispatch=True)
        hit = [f for f in result.findings if f.code == "dispatch-absolute-path"]
        assert hit and hit[0].level == "warning"
        assert "C:\\Github\\Other\\file.py" in hit[0].message
        assert "extension" in hit[0].message

    def test_an_absolute_path_inside_the_repo_is_an_error(self, tmp_path):
        """A citation under the directive's own repo root (C:/GitHub/<repo>/...)
        stays error-level — that one is a real portability defect."""
        ws = tmp_path / "ws"
        inside = str(ws / "DemoRepo" / "inner" / "file.py")
        body = _CLEAN_BODY + "\n" + _queued() + f"\nThis edits `{inside}`.\n"
        result = _lint(tmp_path, body,
                       seams=_seams(git=self._git_with_files(set())), dispatch=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-absolute-path"]
        assert hit and inside in hit[0].message

    def test_a_gitignored_miss_gets_an_explanation(self, tmp_path):
        def git(repo, *args):
            if args[0] == "rev-parse":
                return (0, "a000\n") if "main" in args[-1] else (128, "")
            if args[0] == "show":
                return (128, "")
            if args[0] == "check-ignore":
                return (0, ".gitignore:generated.py  generated.py\n")
            return (0, "")
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis edits `packages/generated.py`.\n",
                       seams=_seams(git=git), dispatch=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-path-missing"]
        assert hit and "gitignore" in hit[0].message

    def test_the_check_is_skipped_without_dispatch(self, tmp_path):
        result = _lint(tmp_path, _CLEAN_BODY + "\n" + _queued()
                       + "\nThis edits `packages/loop/old.py`.\n",
                       seams=_seams(git=self._git_with_files(set())), dispatch=False)
        assert "dispatch-path-missing" not in _codes(result)
        assert "dispatch-absolute-path" not in _codes(result)

    def test_an_unresolvable_base_falls_back_to_the_checkout(self, tmp_path):
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / "tracked").mkdir(parents=True)
        (ws / "DemoRepo" / "tracked" / "present.md").write_text("x\n", encoding="utf-8")
        path = _write(ws, _CLEAN_BODY + "\n" + _queued()
                      + "\nThis edits `tracked/present.md`.\n")
        git = lambda repo, *a: (128, "")
        result = directive_lint.lint(path, workspace_root=ws, repo="DemoRepo",
                                   seams=_seams(git=git), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)

    def test_a_needs_section_read_grant_is_not_a_path_citation(self, tmp_path):
        git = self._git_with_files(set())
        body = (_CLEAN_BODY + "\n" + _queued()
                + "\n## Sandbox needs\n\n- Read(C:\\Scratch\\tool_out.txt)\n")
        result = _lint(tmp_path, body, seams=_seams(git=git), dispatch=True)
        assert "dispatch-absolute-path" not in _codes(result)
        assert "dispatch-path-missing" not in _codes(result)


# --- 4. The repo root is the linted file's own checkout --------------------------
#
# `.worktrees/<repo>--<slug>` sits under the workspace root but is not the live
# checkout: `lint --dispatch` run inside one used to resolve
# ctx.workspace_root / ctx.repo - the live tree - and raised false not-found
# errors for citations that exist only in the worktree (2026-10-06).

class TestWorktreeRepoRoot:
    def _body(self):
        return _CLEAN_BODY + "\n" + _queued() \
            + "\nThis edits `pkgs/only_here.py`.\n"

    def _git(self, top, exists, seen):
        """A git seam whose `rev-parse --show-toplevel` answers `top` (or
        raises it) and whose `show` knows `exists` = {(repo_root, token)} -
        `seen` records the root each `show` ran against."""
        def git(repo, *args):
            if args[:2] == ("rev-parse", "--show-toplevel"):
                if isinstance(top, BaseException):
                    raise top
                return (0, str(top) + "\n")
            if args[0] == "rev-parse":
                return (0, "a000\n") if "main" in args[-1] else (128, "")
            if args[0] == "show":
                seen.append(Path(repo))
                token = args[-1].split(":", 1)[-1]
                return (0, "x\n") if (Path(repo), token) in exists else (128, "")
            return (0, "")
        return git

    def test_a_citation_existing_only_in_the_worktree_passes(self, tmp_path):
        ws = tmp_path / "ws"
        wt = ws / ".worktrees" / "DemoRepo--slug"
        seen = []
        git = self._git(top=wt, exists={(wt, "pkgs/only_here.py")}, seen=seen)
        result = _lint(tmp_path, self._body(), seams=_seams(git=git), dispatch=True)
        assert "dispatch-path-missing" not in _codes(result)
        assert seen and all(root == wt for root in seen)

    def test_the_live_checkout_answer_still_fails_a_worktree_only_file(self, tmp_path):
        """When the linted file's toplevel IS the live checkout, nothing
        changes: a path absent there errors as before."""
        ws = tmp_path / "ws"
        live = ws / "DemoRepo"
        seen = []
        git = self._git(top=live, exists=set(), seen=seen)
        result = _lint(tmp_path, self._body(), seams=_seams(git=git), dispatch=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-path-missing"]
        assert hit and "pkgs/only_here.py" in hit[0].message

    def test_a_raising_seam_falls_back_to_the_old_root(self, tmp_path):
        seen = []
        git = self._git(top=RuntimeError("no git"), exists=set(), seen=seen)
        result = _lint(tmp_path, self._body(), seams=_seams(git=git), dispatch=True)
        hit = [f for f in _errors(result) if f.code == "dispatch-path-missing"]
        assert hit and "pkgs/only_here.py" in hit[0].message


# --- CLI wiring -----------------------------------------------------------------

class TestDispatchCli:
    def _settings(self, ws):
        return SimpleNamespace(workspace=str(ws), protected=frozenset())

    def test_dispatch_flag_runs_new_checks(self, tmp_path):
        ws = tmp_path / "ws"
        body = _CLEAN_BODY + "\n" + _queued("devin") + "\n" \
            "## Verification\n\n```bash\nnpm install package\n```\n"
        path = _write(ws, body)
        args = SimpleNamespace(target=str(path), all=False, repo=None, json=False,
                               dispatch=True)
        out = io.StringIO()
        assert directive_lint.main(self._settings(ws), args, out=out) == 1
        assert "dispatch-command-refused" in out.getvalue()

    def test_no_dispatch_flag_skips_new_checks(self, tmp_path):
        ws = tmp_path / "ws"
        body = _CLEAN_BODY + "\n" + _queued("devin") + "\n" \
            "## Verification\n\n```bash\nnpm install package\n```\n"
        path = _write(ws, body)
        args = SimpleNamespace(target=str(path), all=False, repo=None, json=False,
                               dispatch=False)
        assert directive_lint.main(self._settings(ws), args, out=io.StringIO()) == 0

    def test_all_with_dispatch_errors_out(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        args = SimpleNamespace(target=None, all=True, repo=None, json=False,
                               dispatch=True)
        assert directive_lint.main(self._settings(ws), args, out=io.StringIO()) == 2

    def test_all_without_dispatch_still_works(self, tmp_path):
        ws = tmp_path / "ws"
        (ws / "DemoRepo" / ".git").mkdir(parents=True)
        _write(ws, _CLEAN_BODY + "\n" + _queued(), name="Ok.md")
        args = SimpleNamespace(target=None, all=True, repo=None, json=False,
                               dispatch=False)
        assert directive_lint.main(self._settings(ws), args, out=io.StringIO()) == 0
