"""lint_scope: the docs tier's directive lint, scoped to the branch's own files.

`lint --all` judges every directive in the workspace; the scoping rule keeps the
veto for the branch's own directive files only. Fake run_lint seams feed the
measured 31-error shape - no real lint, no shell, no git.
"""

import functools
import json

import pytest

from agentflow_loop import lint_scope
from directive_queue_mcp import queue_block as qb

# The workspace-wide `lint --all` pass is opt-in (default off); the tests below
# that exercise the other-directives behaviour run with it switched on.
_main = functools.partial(lint_scope.main, others=True)


def _finding(code="verification-missing", level="error", line=1, message="m"):
    return {"code": code, "message": message, "level": level, "line": line}


def measured_snapshot():
    """A `lint --all --json` payload shaped like the 2026-10-11 measurement:
    31 errors across 28 files (16 branch-conflict, 11 verification-path-missing,
    4 verification-missing) - none of them on docs/directives/Own.md."""
    codes = ["branch-conflict"] * 16 + ["verification-path-missing"] * 8 \
        + ["verification-missing"] * 4
    entries = []
    for i, code in enumerate(codes):
        findings = [_finding(code=code, line=i + 1)]
        if i < 3:                                   # 28 files carry 31 errors
            findings.append(_finding(code="verification-path-missing", line=99))
        entries.append({"path": f"docs/directives/Other{i:02d}.md",
                        "findings": findings})
    entries.append({"path": "docs/directives/Own.md", "findings": []})
    return json.dumps(entries)


def test_own_directives_picks_only_directive_md_paths():
    files = ["docs/directives/A.md", "docs/notes/n.md", "README.md",
             "docs/directives/B.txt", "docs/directives/A.md",
             "packages/loop/x.py", "docs/directives/C.md", "", "  "]
    assert lint_scope.own_directives(files) == ["docs/directives/A.md",
                                                "docs/directives/C.md"]


def test_other_directives_errors_are_a_note_not_a_veto(capsys):
    """The measurable gate: fed the measured 31-error workspace, a branch whose
    own directive is clean vetoes nothing - N vetoes from unrelated directives
    = 0 - and the 31 errors land in one informational note."""
    calls = []

    def fake_run_lint(own):
        calls.append(list(own))
        return 1, measured_snapshot()

    rc = _main(["docs/directives/Own.md"], run_lint=fake_run_lint)
    assert rc == 0
    assert calls == [["docs/directives/Own.md"]]    # lint --all ran exactly ONCE
    out = capsys.readouterr().out
    assert "note: 31 error(s) in 28 other directive(s) (not a veto for this " \
           "branch)" in out
    assert "docs/directives/Other00.md" in out      # the first of the first 5
    assert "veto:" not in out


def test_own_directive_error_vetoes(capsys):
    """A branch whose own directive has an error still fails: the veto lists
    it first, the other files' errors remain a note."""
    payload = json.dumps([
        {"path": "docs/directives/Own.md", "findings": [_finding()]},
        {"path": "docs/directives/Other.md",
         "findings": [_finding(code="branch-conflict")]},
    ])
    rc = _main(["docs/directives/Own.md"], run_lint=lambda own: (1, payload))
    assert rc == 1
    out = capsys.readouterr().out
    assert out.startswith("veto: docs/directives/Own.md:1: "
                          "verification-missing: m")
    assert "note: 1 error(s) in 1 other directive(s) (not a veto for this " \
           "branch): docs/directives/Other.md" in out


def test_branch_conflict_on_another_directive_never_vetoes(capsys):
    """branch-conflict means THAT file's branch cannot merge into main - it must
    never be charged to a different branch."""
    payload = json.dumps([
        {"path": "docs/directives/Other.md",
         "findings": [_finding(code="branch-conflict")]},
        {"path": "docs/directives/Own.md", "findings": []},
    ])
    rc = _main(["docs/directives/Own.md"], run_lint=lambda own: (1, payload))
    assert rc == 0
    out = capsys.readouterr().out
    assert "veto:" not in out
    assert "note: 1 error(s) in 1 other directive(s)" in out


def test_own_directive_branch_conflict_vetoes(capsys):
    """The symmetric half: a branch-conflict on the branch's OWN directive
    still fails - and a basename-only path in the lint output still matches."""
    payload = json.dumps([{"path": "Own.md",
                           "findings": [_finding(code="branch-conflict")]}])
    rc = _main(["docs/directives/Own.md"], run_lint=lambda own: (1, payload))
    assert rc == 1
    assert "veto: Own.md:1: branch-conflict" in capsys.readouterr().out


def test_no_own_directive_files_exits_zero(capsys):
    """A docs-only diff that touches no directive has nothing for the
    directive lint to judge - lint is never called."""
    rc = _main(
        [], run_lint=lambda own: pytest.fail("lint must not run"))
    assert rc == 0
    assert capsys.readouterr().out.strip() == \
        "lint-scope: no directive files in this diff; nothing to lint"


def test_unparseable_lint_output_fails_closed(capsys):
    """Unreadable lint output is never clean: rc 1 with the reason."""
    rc = _main(["docs/directives/Own.md"],
                         run_lint=lambda own: (0, "{not json"))
    assert rc == 1
    assert "unparseable lint output" in capsys.readouterr().out


def test_lint_crash_fails_closed(capsys):
    """A lint run that cannot run at all (a spawn crash, or an exit code that
    is not 0 findings-clean / 1 findings-reported) fails closed too."""
    def boom(own):
        raise RuntimeError("spawn failed")

    assert _main(["docs/directives/Own.md"], run_lint=boom) == 1
    assert "lint failed to run" in capsys.readouterr().out
    rc = _main(["docs/directives/Own.md"], run_lint=lambda own: (2, ""))
    assert rc == 1
    assert "lint exited 2" in capsys.readouterr().out


WS_COPY = "C:/Github/AgentFlow/docs/directives/Own.md"       # main's copy in --all
OWN = "docs/directives/Own.md"


def _ws_payload(findings):
    return json.dumps([{"path": WS_COPY, "findings": findings}])


def test_workspace_copy_veto_with_clean_branch_copy_is_not_a_veto(capsys):
    """The bug: `--all` reads the live checkout's main copy of the directive, so
    a branch that FIXED it was vetoed on main's unfixed text. The branch copy is
    the verdict: a workspace-copy error with a clean branch copy passes."""
    seen = []

    def lint_file(path, repo):
        seen.append((path, repo))
        return 0, "[]"                              # branch copy: no findings

    rc = _main([OWN], run_lint=lambda own: (1, _ws_payload([_finding()])),
                         lint_file=lint_file)
    assert rc == 0
    assert seen == [(OWN, "AgentFlow")]             # repo recovered from the --all path
    out = capsys.readouterr().out
    assert "veto:" not in out and "note:" not in out
    assert "lint-scope: clean" in out


def test_branch_copy_error_vetoes_under_the_repo_relative_path(capsys):
    """The symmetric half: an error in the BRANCH copy vetoes, reported by the
    own (repo-relative) path even when the workspace copy was clean/unlisted."""
    payload = json.dumps([{"path": OWN, "findings": [_finding(code="grant-gap")]}])
    rc = _main([OWN], run_lint=lambda own: (0, "[]"),
                         lint_file=lambda path, repo: (1, payload))
    assert rc == 1
    assert "veto: docs/directives/Own.md:1: grant-gap: m" in capsys.readouterr().out


def test_branch_copy_replaces_workspace_findings_but_other_notes_stay(capsys):
    payload = json.dumps([
        {"path": WS_COPY, "findings": [_finding(code="verification-missing")]},
        {"path": "C:/Github/AgentFlow/docs/directives/Other.md",
         "findings": [_finding(code="branch-conflict")]},
    ])
    rc = _main([OWN], run_lint=lambda own: (1, payload),
                         lint_file=lambda path, repo: (0, "[]"))
    assert rc == 0
    out = capsys.readouterr().out
    assert "veto:" not in out
    assert "note: 1 error(s) in 1 other directive(s)" in out


def test_own_path_missing_from_the_cwd_keeps_the_workspace_result(capsys):
    """No branch copy to read (lint_file -> None): the --all result stands."""
    rc = _main([OWN], run_lint=lambda own: (1, _ws_payload([_finding()])),
                         lint_file=lambda path, repo: None)
    assert rc == 1
    assert "veto:" in capsys.readouterr().out


def test_branch_copy_lint_failures_fail_closed(capsys):
    ok = lambda own: (0, "[]")                                   # noqa: E731
    assert _main([OWN], run_lint=ok,
                           lint_file=lambda p, r: (2, "")) == 1
    assert "exited 2" in capsys.readouterr().out
    assert _main([OWN], run_lint=ok,
                           lint_file=lambda p, r: (0, "{nope")) == 1
    assert "unparseable lint output" in capsys.readouterr().out

    def boom(path, repo):
        raise RuntimeError("spawn failed")

    assert _main([OWN], run_lint=ok, lint_file=boom) == 1
    assert "lint failed to run" in capsys.readouterr().out


def test_both_lint_calls_run_under_lint_timeout_s(monkeypatch, tmp_path):
    """The hardcoded 600s died inside cold verify worktrees (the env build
    lands in the same budget); both subprocess.run sites now share the
    raised LINT_TIMEOUT_S constant."""
    assert lint_scope.LINT_TIMEOUT_S == 1800
    seen = []

    class _Proc:
        returncode = 0
        stdout = "[]"

    def fake_run(cmd, **kwargs):
        seen.append(kwargs.get("timeout"))
        return _Proc()

    monkeypatch.setattr(lint_scope.subprocess, "run", fake_run)
    assert lint_scope._run_lint([]) == (0, "[]")
    active = tmp_path / "Active.md"
    active.write_text("# Active\n\n" + qb.render(qb.QueueState("Queued", "claude")),
                      encoding="utf-8")
    assert lint_scope._lint_file(str(active)) == (0, "[]")
    assert seen == [lint_scope.LINT_TIMEOUT_S, lint_scope.LINT_TIMEOUT_S]


def test_lint_file_skips_inactive_and_missing_branch_copies(tmp_path, monkeypatch):
    """The real seam mirrors `--all`: a Done branch copy is clean without a
    lint run, an absent one is None (the workspace result stands)."""
    monkeypatch.setattr(lint_scope.subprocess, "run",
                        lambda *a, **k: pytest.fail("lint must not run"))
    done = tmp_path / "Done_Directive.md"
    done.write_text("# Done\n\n## Queue\n\n| Field | Value |\n|---|---|\n"
                    "| Status | Done |\n", encoding="utf-8")
    assert lint_scope._lint_file(str(done)) == (0, "[]")
    legacy = tmp_path / "Legacy_Directive.md"
    legacy.write_text("# no queue block\n", encoding="utf-8")
    assert lint_scope._lint_file(str(legacy)) == (0, "[]")
    assert lint_scope._lint_file(str(tmp_path / "Absent.md")) is None


def test_both_lint_calls_run_under_this_interpreter_never_uv_run(monkeypatch, tmp_path):
    """The suite's cwd is the TARGET repo's worktree - `uv run agentflow`
    there resolves that repo's venv, which has no agentflow_loop, and the
    docs tier crashed into a false-green record (PokeAgent__91a6a1e9fa2c).
    Both subprocess sites must invoke this interpreter's cli module."""
    import sys
    seen = []

    class _Proc:
        returncode = 0
        stdout = "[]"

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return _Proc()

    monkeypatch.setattr(lint_scope.subprocess, "run", fake_run)
    assert lint_scope._run_lint([]) == (0, "[]")
    active = tmp_path / "Active.md"
    active.write_text("# Active\n\n" + qb.render(qb.QueueState("Queued", "claude")),
                      encoding="utf-8")
    assert lint_scope._lint_file(str(active)) == (0, "[]")
    for cmd in seen:
        assert cmd[0] == sys.executable
        assert cmd[1:4] == ["-m", "agentflow_loop.cli", "lint"]
        assert "uv" not in cmd[:2]


# --- the default (own files only) path: no workspace-wide lint ------------------------

OWN_ONLY = "docs/directives/Own.md"
NO_REPO = lambda path: None                                      # noqa: E731


def _file_lint(findings):
    """A lint_file seam returning `findings` for any own file; records calls."""
    calls = []

    def lint_file(p, repo):
        calls.append((p, repo))
        return 1, json.dumps([{"path": p, "findings": findings}])

    lint_file.calls = calls
    return lint_file


def _no_run_lint(own):
    pytest.fail("the workspace-wide lint --all must not run by default")


def test_default_lints_only_own_files_and_never_runs_lint_all(capsys):
    lf = _file_lint([])
    rc = lint_scope.main([OWN_ONLY, "docs/directives/Two.md"], run_lint=_no_run_lint,
                         lint_file=lf, workspace_repo=lambda path: "AgentFlow")
    assert rc == 0
    assert lf.calls == [(OWN_ONLY, "AgentFlow"), ("docs/directives/Two.md", "AgentFlow")]
    assert "lint-scope: clean" in capsys.readouterr().out


def test_default_own_error_still_vetoes(capsys):
    lf = _file_lint([_finding(code="grant-gap")])
    rc = lint_scope.main([OWN_ONLY], run_lint=_no_run_lint, lint_file=lf,
                         workspace_repo=NO_REPO)
    assert rc == 1
    assert "veto: docs/directives/Own.md:1: grant-gap: m" in capsys.readouterr().out


def test_default_missing_own_copy_is_skipped_not_vetoed(capsys):
    rc = lint_scope.main([OWN_ONLY], run_lint=_no_run_lint,
                         lint_file=lambda p, r: None, workspace_repo=NO_REPO)
    assert rc == 0
    assert "lint-scope: clean" in capsys.readouterr().out


def test_default_lint_failures_fail_closed(capsys):
    kw = dict(run_lint=_no_run_lint, workspace_repo=NO_REPO)
    assert lint_scope.main([OWN_ONLY], lint_file=lambda p, r: (2, ""), **kw) == 1
    assert "exited 2" in capsys.readouterr().out
    assert lint_scope.main([OWN_ONLY], lint_file=lambda p, r: (0, "{nope"), **kw) == 1
    assert "unparseable lint output" in capsys.readouterr().out


def test_default_run_through_real_seam_never_passes_all(tmp_path, monkeypatch):
    """The REAL _lint_file with subprocess.run recorded: exactly one
    `lint <file> --json` call per own file, never `--all`."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LINT_SCOPE_OTHERS", raising=False)
    own = tmp_path / "docs" / "directives" / "Own.md"
    own.parent.mkdir(parents=True)
    own.write_text("# Own\n\n" + qb.render(qb.QueueState("Queued", "claude")),
                   encoding="utf-8")
    cmds = []

    class _Proc:
        returncode = 0
        stdout = "[]"

    monkeypatch.setattr(lint_scope.subprocess, "run",
                        lambda cmd, **kw: (cmds.append(list(cmd)), _Proc())[1])
    assert lint_scope.main([OWN_ONLY], workspace_repo=NO_REPO) == 0
    assert len(cmds) == 1 and "--all" not in cmds[0]
    assert cmds[0][-2:] == [OWN_ONLY, "--json"]


def test_others_flag_env_and_kwarg_opt_in_to_the_workspace_pass(monkeypatch, capsys):
    """Opt-in: `--others`, LINT_SCOPE_OTHERS=1, or others=True each run the
    `lint --all` pass exactly once and print its note; off by default."""
    payload = json.dumps([{"path": "docs/directives/Other.md",
                           "findings": [_finding(code="branch-conflict")]}])
    for kind in ("flag", "env", "kwarg"):
        calls = []
        monkeypatch.delenv("LINT_SCOPE_OTHERS", raising=False)
        args, kw = [OWN_ONLY], {}
        if kind == "flag":
            args.append("--others")
        elif kind == "env":
            monkeypatch.setenv("LINT_SCOPE_OTHERS", "1")
        else:
            kw["others"] = True
        rc = lint_scope.main(args, run_lint=lambda own: (calls.append(own), (1, payload))[1],
                             lint_file=lambda p, r: None, workspace_repo=NO_REPO, **kw)
        assert rc == 0 and calls == [[OWN_ONLY]], kind
        assert "note: 1 error(s) in 1 other directive(s)" in capsys.readouterr().out
    monkeypatch.setenv("LINT_SCOPE_OTHERS", "0")
    assert lint_scope.main([OWN_ONLY], run_lint=_no_run_lint,
                           lint_file=lambda p, r: None, workspace_repo=NO_REPO) == 0


def test_workspace_repo_finds_the_unique_workspace_copy(tmp_path, monkeypatch):
    from directive_queue_mcp import config as qconfig
    for repo in ("RepoA", "RepoB"):
        (tmp_path / repo / "docs" / "directives").mkdir(parents=True)
    (tmp_path / "RepoA" / "docs" / "directives" / "Only_A.md").write_text("x")
    (tmp_path / "RepoA" / "docs" / "directives" / "Both.md").write_text("x")
    (tmp_path / "RepoB" / "docs" / "directives" / "Both.md").write_text("x")
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", tmp_path)
    assert lint_scope._workspace_repo("docs/directives/Only_A.md") == "RepoA"
    assert lint_scope._workspace_repo("docs/directives/Both.md") is None   # ambiguous
    assert lint_scope._workspace_repo("docs/directives/New.md") is None
