"""repoman_gates tests: a synthetic RepoState and directive text per gate -
one tripping and one clean case per code, no git and no files on disk. The
fact-gathering half is test_repoman_gates_facts.py; the CLI exit codes are
covered at the bottom through dispatch() with a stubbed gather."""

from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

from agentflow_loop import repoman_gates as rg
from directive_queue_mcp import queue_block as qb


def _state(**kw) -> rg.RepoState:
    base = dict(
        repo="DemoRepo", repo_root="ws/DemoRepo", branch="directive/demo",
        porcelain=(),
        main_files=frozenset({"docs/directives/Demo_Directive.md",
                              "docs/directives/Parent_Directive.md",
                              "tests/test_x.py"}),
        remote_files={}, open_pr_files={}, live_titles={},
        is_isolated_worktree=True, pyproject_text=None,
        baseline_red_text="# substrings red at baseline\n",
        origin_main_sha="a" * 40, queue_ref=None)
    return rg.RepoState(**{**base, **kw})


def _directive(status="Queued", needs="none", title="# Demo Directive",
               verify="uv run pytest -q tests/test_x.py",
               prose="", **queue) -> str:
    needs_sec = ("\n## Sandbox needs\n\n- " + needs + "\n"
                 if needs is not None else "")
    return (title + "\n\n## Scope\n\n1. A thing.\n" + prose + "\n\n"
            "## Verification\n\n```bash\n" + verify + "\n```\n" + needs_sec
            + "\n" + qb.render(qb.QueueState(status, "devin", **queue)))


def _check(state=None, text=None, name="Demo_Directive.md", **kw):
    return rg.check_batch(state or _state(),
                          {name: text if text is not None else _directive()},
                          **kw)


def _hits(gates, code):
    return [g for g in gates if g.code == code]


# --- repo-level gates --------------------------------------------------------


def test_on_main_fires_on_main_and_master_only():
    for branch in ("main", "master"):
        hits = _hits(_check(state=_state(branch=branch)), "on-main")
        assert hits and hits[0].severity == "error"
    assert _hits(_check(), "on-main") == []


def test_live_checkout_dirty_unrelated_change_only():
    state = _state(is_isolated_worktree=False,
                   porcelain=(" M media/hero.png", " M site/out.html"))
    hits = _hits(_check(state=state), "live-checkout-dirty")
    assert hits and hits[0].severity == "error"
    assert "media/hero.png" in hits[0].message
    # an isolated dispatch worktree, and the batch's own file, do not count
    for state in (
            _state(is_isolated_worktree=True, porcelain=(" M media/hero.png",)),
            _state(is_isolated_worktree=False,
                   porcelain=("?? docs/directives/Demo_Directive.md",))):
        assert _hits(_check(state=state), "live-checkout-dirty") == []


def test_secret_named_untracked_credential_names_only():
    hits = _hits(_check(state=_state(porcelain=("?? wp_nonpub.json",))),
                 "secret-named-untracked")
    assert hits and hits[0].severity == "warn"
    state = _state(porcelain=("?? notes.txt",))
    assert _hits(_check(state=state), "secret-named-untracked") == []


# --- sandbox gates -----------------------------------------------------------


def test_no_sandbox_needs_missing_section_only():
    hits = _hits(_check(text=_directive(needs=None)), "no-sandbox-needs")
    assert hits and hits[0].severity == "error"
    assert _hits(_check(), "no-sandbox-needs") == []


def test_exec_uncovered_comes_from_sandbox_needs_preflight():
    cite = "The agent reads `C:/Github/.worktrees/other/out.txt`."
    hits = _hits(_check(text=_directive(prose=cite)), "exec-uncovered")
    assert hits and hits[0].severity == "error"
    assert "Read(C:/Github/.worktrees/other/**)" in hits[0].message
    covered = _directive(prose=cite, needs="Read(C:/Github/.worktrees/**)")
    assert _hits(_check(text=covered), "exec-uncovered") == []


# --- depends-on gates --------------------------------------------------------


def test_depends_missing_row_prose_dependency_only():
    text = _directive(prose="This work depends on Parent_Directive.md.")
    hits = _hits(_check(text=text), "depends-missing-row")
    assert hits and hits[0].severity == "error"
    assert "Parent_Directive.md" in hits[0].message
    text = _directive(prose="This work depends on Parent_Directive.md.",
                      depends_on=["Parent_Directive.md"])
    assert _hits(_check(text=text), "depends-missing-row") == []


def test_depends_unknown_file_absent_only():
    text = _directive(depends_on=["Missing_Directive.md"])
    hits = _hits(_check(text=text), "depends-unknown-file")
    assert hits and hits[0].severity == "error"
    assert "Missing_Directive.md" in hits[0].message
    for dep in ("Parent_Directive.md", "OtherRepo:Whatever_Directive.md"):
        text = _directive(depends_on=[dep])
        assert _hits(_check(text=text), "depends-unknown-file") == [], dep


# --- verification gates ------------------------------------------------------


def test_accept_path_missing_nowhere_else_only():
    text = _directive(verify="uv run pytest -q tests/test_gone.py")
    hits = _hits(_check(text=text), "accept-path-missing")
    assert hits and hits[0].severity == "error"
    assert "tests/test_gone.py" in hits[0].message
    # a main_files path resolves, and so does a declared-new path
    assert _hits(_check(), "accept-path-missing") == []
    text = _directive(verify="uv run pytest -q tests/test_new.py\n"
                      "<!-- new: tests/test_new.py -->")
    assert _hits(_check(text=text), "accept-path-missing") == []


def test_accept_rewrites_tracked_fix_flag_and_named_rewriter():
    for verify in ("uv run ruff check --fix tests/test_x.py",
                   "uv run python tools/check_arcade.py"):
        hits = _hits(_check(text=_directive(verify=verify)),
                     "accept-rewrites-tracked")
        assert hits and hits[0].severity == "error", verify
    clean = _directive(verify="uv run ruff check tests/test_x.py")
    assert _hits(_check(text=clean), "accept-rewrites-tracked") == []


def test_accept_baseline_red_listed_substring_only():
    state = _state(baseline_red_text="uv run pytest -q tests/test_flaky.py\n")
    text = _directive(verify="uv run pytest -q tests/test_flaky.py")
    hits = _hits(_check(state=state, text=text), "accept-baseline-red")
    assert hits and hits[0].severity == "error"
    assert _hits(_check(state=state), "accept-baseline-red") == []


def test_baseline_list_absent_warns_only_when_missing():
    hits = _hits(_check(state=_state(baseline_red_text=None)),
                 "baseline-list-absent")
    assert hits and hits[0].severity == "warn"
    assert _hits(_check(), "baseline-list-absent") == []


_GROUPS_ONLY = "[dependency-groups]\ndev = [\"pytest\"]\n"
_GROUPS_AND_EXTRA = ("[dependency-groups]\ndev = [\"pytest\"]\n"
                    "[project.optional-dependencies]\ndev = [\"pytest\"]\n")


def test_accept_wrong_runner_extra_unknown_to_optional_deps():
    text = _directive(verify="uv run --extra dev pytest -q tests/test_x.py")
    hits = _hits(_check(state=_state(pyproject_text=_GROUPS_ONLY), text=text),
                 "accept-wrong-runner")
    assert hits and hits[0].severity == "warn"
    # an existing extra, or a pyproject without dependency-groups: no gate
    for pyproject in (_GROUPS_AND_EXTRA,
                      "[project.optional-dependencies]\ndev = [\"pytest\"]\n"):
        state = _state(pyproject_text=pyproject)
        assert _hits(_check(state=state, text=text),
                     "accept-wrong-runner") == []


# --- dedup + liveness gates --------------------------------------------------


def test_title_line_prefers_the_heading_over_a_preamble():
    """The one shared title rule - first heading, else first non-blank. The
    live-titles path took the first non-blank line, so a directive with any
    line before its heading produced one title batched and another off
    origin/main, and duplicate-live-directive silently missed."""
    preamble = "<!-- drafted -->\nplain line\n# M1.2 Widget Directive\n"
    assert rg._title_line(preamble) == "# M1.2 Widget Directive"
    assert rg._title_line("no heading\n\nsecond\n") == "no heading"
    # and the batch path really uses it: a preamble must not hide the id
    state = _state(live_titles={
        "origin/main:docs/directives/Other_Directive.md": "# M1.2 Other"})
    hits = _hits(_check(state=state, text=_directive(title=preamble)),
                 "duplicate-live-directive")
    assert hits and hits[0].severity == "error"


def test_duplicate_live_directive_shared_step_id_elsewhere_only():
    titled = _directive(title="# M1.2 Widget Directive")
    state = _state(live_titles={
        "origin/main:docs/directives/Other_Directive.md": "# M1.2 Other"})
    hits = _hits(_check(state=state, text=titled),
                 "duplicate-live-directive")
    assert hits and hits[0].severity == "error"
    assert "Other_Directive.md" in hits[0].message
    # the file itself on a branch, and a titleless/id-less twin: no gate
    for titles in (
            {"origin/feat:docs/directives/Demo_Directive.md":
             "# M1.2 Widget Directive"},
            {"origin/main:docs/directives/Other_Directive.md":
             "# Plain title"}):
        state = _state(live_titles=titles)
        assert _hits(_check(state=state, text=titled),
                     "duplicate-live-directive") == []


def test_uncommitted_live_every_unmerged_shape():
    rel = "docs/directives/Demo_Directive.md"
    cases = [
        (_state(main_files=frozenset(), porcelain=(f"?? {rel}",)),
         "untracked"),
        (_state(main_files=frozenset({rel}), porcelain=(f" M {rel}",)),
         "dirty"),
        (_state(main_files=frozenset(),
                remote_files={"origin/feature-x": frozenset({rel})}),
         "origin/feature-x"),
        (_state(main_files=frozenset(),
                open_pr_files={"origin/pr/42": frozenset({rel})}),
         "origin/pr/42"),
        (_state(main_files=frozenset()), "absent from origin/main"),
    ]
    for state, want in cases:
        hits = _hits(_check(state=state), "uncommitted-live")
        assert hits and hits[0].severity == "error" and want in \
            hits[0].message, want


def test_uncommitted_live_silent_merged_or_not_live():
    assert _hits(_check(), "uncommitted-live") == []          # merged to main
    state = _state(main_files=frozenset(),
                   porcelain=("?? docs/directives/Demo_Directive.md",))
    text = _directive(status="Draft")                          # not queued
    assert _hits(_check(state=state, text=text),
                 "uncommitted-live") == []


def test_uncommitted_live_declared_base_is_the_queue_ref():
    """The queue line a queued file must reach is the row's declared Base
    branch, not literally origin/main: a dev-convention repo (ExampleMCP -
    its main runs ~433 behind) queues on `dev`, so a file committed on
    origin/dev is live. The declared row also wins over the gathered fact -
    the row is an explicit override, never one of two guesses."""
    rel = "docs/directives/Demo_Directive.md"
    text = _directive(base_branch="dev")
    dev = dict(branch="dev", is_isolated_worktree=False,
               main_files=frozenset())
    # committed on the declared queue branch: live - no gate, even when the
    # gathered live-worktree fact names another ref
    state = _state(**dev, queue_ref="origin/qa",
                   remote_files={"origin/dev": frozenset({rel})})
    assert _hits(_check(state=state, text=text), "uncommitted-live") == []
    # present only on the gathered ref: the declared row still wins and flags
    state = _state(**dev, queue_ref="origin/qa",
                   remote_files={"origin/qa": frozenset({rel})})
    hits = _hits(_check(state=state, text=text), "uncommitted-live")
    assert hits and hits[0].severity == "error"
    assert "origin/dev" in hits[0].message


def test_uncommitted_live_gathered_queue_ref_covers_the_rowless_case():
    """With no Base branch row, the gathered live-worktree ref is the queue
    line. state.branch is the linked worktree's own branch here; it is not
    consulted, which is what lets a check run from a dispatch worktree see
    the live checkout's dev line."""
    rel = "docs/directives/Demo_Directive.md"
    rowless = dict(branch="directive/demo", is_isolated_worktree=True,
                   main_files=frozenset(), queue_ref="origin/dev")
    state = _state(**rowless, remote_files={"origin/dev": frozenset({rel})})
    assert _hits(_check(state=state), "uncommitted-live") == []
    # the union with origin/main stays: already merged there is still live
    state = _state(main_files=frozenset({rel}), queue_ref="origin/dev")
    assert _hits(_check(state=state), "uncommitted-live") == []
    # present nowhere: the error names both refs the union checked
    hits = _hits(_check(state=_state(**rowless)), "uncommitted-live")
    assert hits and hits[0].severity == "error"
    assert "origin/dev or origin/main" in hits[0].message


def test_uncommitted_live_factless_rowless_falls_back_to_origin_main():
    """Neither a Base branch row nor a gathered fact means the old fallback:
    the checkout's own branch alone never widens the check."""
    rel = "docs/directives/Demo_Directive.md"
    state = _state(branch="dev", is_isolated_worktree=False,
                   main_files=frozenset(), queue_ref=None,
                   remote_files={"origin/dev": frozenset({rel})})
    hits = _hits(_check(state=state), "uncommitted-live")
    assert hits and "absent from origin/main" in hits[0].message


# --- baseline claims ---------------------------------------------------------


def test_baseline_stale_mismatch_only_and_reports_skipped():
    text = _directive(prose="Baseline is 420 tests passing.")
    hits = _hits(_check(text=text, measured_count=423), "baseline-stale")
    assert hits and hits[0].severity == "warn"
    assert "420" in hits[0].message and "423" in hits[0].message
    text = _directive(prose="Baseline is 423 tests passing.")
    assert _hits(_check(text=text, measured_count=423), "baseline-stale") == []
    hits = _hits(_check(), "baseline-stale")
    assert hits and hits[0].severity == "warn" and "skipped" in hits[0].message


def test_a_clean_batch_has_no_error_gates():
    gates = _check(measured_count=423)
    assert [g for g in gates if g.severity == "error"] == []


def test_check_batch_child_none_is_byte_identical():
    """The child gates are strictly opt-in: `child=None` - the default, and
    what repoman-check passes without --child - returns exactly what
    check_batch returned before the parameter existed."""
    state, text = _state(), _directive()
    without = rg.check_batch(state, {"Demo_Directive.md": text})
    explicit = rg.check_batch(state, {"Demo_Directive.md": text}, child=None)
    assert explicit == without


# --- CLI exit codes ----------------------------------------------------------


def _dispatch(tmp_path, monkeypatch, name, text, *, state=None, **extra):
    """repoman_check.dispatch with gather stubbed to the synthetic state."""
    from agentflow_loop import repoman_gates_facts
    from agentflow_loop.cli_commands import repoman_check
    repo = tmp_path / "DemoRepo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "directives").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "directives" / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(repoman_gates_facts, "gather",
                        lambda repo, run=None: state or _state())
    args = SimpleNamespace(repo=str(repo), files=[name], all_new=False,
                           measured_count=None, json_out=False)
    args.__dict__.update(extra)
    return repoman_check.dispatch(args)


def test_dispatch_exits_1_on_an_error(tmp_path, monkeypatch, capsys):
    code = _dispatch(tmp_path, monkeypatch, "Bad_Directive.md",
                     _directive(needs=None),
                     state=_state(main_files=frozenset()))
    out = capsys.readouterr().out
    assert code == 1 and "no-sandbox-needs" in out


def test_dispatch_exits_0_on_warnings_only(tmp_path, monkeypatch, capsys):
    code = _dispatch(tmp_path, monkeypatch, "Demo_Directive.md", _directive())
    out = capsys.readouterr().out
    assert code == 0 and "baseline-stale" in out  # the skipped-check warning


def test_dispatch_exits_2_on_a_protected_repo(tmp_path, monkeypatch):
    import directive_queue_mcp.config as config
    from agentflow_loop.cli_commands import repoman_check
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    args = SimpleNamespace(repo=str(tmp_path / "DemoRepo"),
                           files=["X_Directive.md"], all_new=False,
                           measured_count=None, json_out=False)
    assert repoman_check.dispatch(args) == 2


def test_dispatch_exits_2_on_bad_arguments(tmp_path):
    from agentflow_loop.cli_commands import repoman_check
    args = SimpleNamespace(repo=str(tmp_path / "DemoRepo"), files=None,
                           all_new=False, measured_count=None,
                           json_out=False)
    (tmp_path / "DemoRepo" / ".git").mkdir(parents=True)
    assert repoman_check.dispatch(args) == 2


def test_files_rejects_path_like_names(tmp_path, monkeypatch, capsys):
    """`--files ..\\..\\outside.md` reached a .md outside the repo on Windows
    (rsplit('/') strips nothing there). --files takes bare filenames only."""
    from agentflow_loop import repoman_gates_facts
    from agentflow_loop.cli_commands import repoman_check
    repo = tmp_path / "DemoRepo"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs" / "directives").mkdir(parents=True)
    (tmp_path / "outside.md").write_text(_directive(), encoding="utf-8")
    monkeypatch.setattr(repoman_gates_facts, "gather",
                        lambda repo, run=None: _state())
    for bad in ("../../outside.md", "..\\..\\outside.md",
                "docs/directives/Demo_Directive.md", "C:/x/outside.md",
                ".."):
        args = SimpleNamespace(repo=str(repo), files=[bad], all_new=False,
                               measured_count=None, json_out=False)
        assert repoman_check.dispatch(args) == 2, bad
        assert "refusing" in capsys.readouterr().err


def test_files_allows_dots_inside_a_bare_name(tmp_path, monkeypatch,
                                              capsys):
    """Traversal means a `..` path *component* - `..` inside a component,
    like `A..b_Directive.md`, is a legitimate filename and must not be
    refused."""
    # merged to origin/main, so uncommitted-live stays out of the way and
    # only the name check is under test
    state = _state(main_files=frozenset(
        {"docs/directives/A..b_Directive.md", "tests/test_x.py"}))
    code = _dispatch(tmp_path, monkeypatch, "A..b_Directive.md",
                     _directive(), state=state)
    out = capsys.readouterr()
    assert code == 0 and "refusing" not in out.err


def test_a_directive_symlinked_outside_is_not_read(tmp_path, monkeypatch,
                                                  capsys):
    """The working-tree read resolves inside docs/directives/ - a linked
    filename must not hand back a file elsewhere. Where the platform grants
    no symlink privilege a directory junction stands in (mklink /J needs
    none on Windows): either way the name resolves out of docs/directives/."""
    from agentflow_loop import repoman_gates_facts
    from agentflow_loop.cli_commands import repoman_check
    repo = tmp_path / "DemoRepo"
    (repo / ".git").mkdir(parents=True)
    directives = repo / "docs" / "directives"
    directives.mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text(_directive(), encoding="utf-8")
    link = directives / "Evil_Directive.md"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            raise
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link),
                        str(outside_dir)],
                       capture_output=True, text=True, check=True)
    monkeypatch.setattr(repoman_gates_facts, "gather",
                        lambda repo, run=None: _state())
    args = SimpleNamespace(repo=str(repo), files=["Evil_Directive.md"],
                           all_new=False, measured_count=None,
                           json_out=False)
    assert repoman_check.dispatch(args) == 2
    assert "cannot read Evil_Directive.md" in capsys.readouterr().err


def test_dispatch_exits_2_on_a_protected_repo_worktree(tmp_path, monkeypatch):
    """The check keys on the dir name, so a `<Repo>--<branch>` worktree of a
    protected repo must trip it too."""
    import directive_queue_mcp.config as config
    from agentflow_loop.cli_commands import repoman_check
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    args = SimpleNamespace(
        repo=str(tmp_path / ".worktrees" / "DemoRepo--some-branch"),
        files=["X_Directive.md"], all_new=False, measured_count=None,
        json_out=False)
    assert repoman_check.dispatch(args) == 2
