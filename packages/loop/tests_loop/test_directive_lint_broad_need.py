"""`sandbox-need-too-broad` lint check tests.

`sandbox.validate` runs over the directive's own `## Sandbox needs` entries
in every lint mode, so a too-broad declaration (`Exec(uv run python)` ->
`python -c` access, `Exec(uv run agentflow)` -> the never-grantable merge
family) fails at draft time instead of at dispatch (2026-10-11 death class
2). Same fake-seam convention as test_directive_lint_sandbox_checks: no git,
no writes, `tmp_path` directives.
"""

from __future__ import annotations

import importlib
import sys
from types import SimpleNamespace

from agentflow_loop import directive_lint
from directive_queue_mcp import queue_block as qb, sandbox

_BODY = """# Demo Directive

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


def _seams():
    return SimpleNamespace(
        gates=SimpleNamespace(
            read_state=lambda p: None,
            default_branch=lambda repo_root: "main",
            merged=lambda repo_root, branch, into: False,
        ),
        git=lambda repo, *a: (0, ""),
        run=lambda cmd, cwd, timeout: (0, "ok\n"),
        read_state=lambda p: None,
        read_text=lambda p: None,
        directive_files=lambda ws, protected: [],
    )


def _lint(tmp_path, text, *, repo="DemoRepo", dispatch=True):
    ws = tmp_path / "ws"
    path = ws / repo / "docs" / "directives" / "Demo_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return directive_lint.lint(path, workspace_root=ws, repo=repo,
                               seams=_seams(), protected=frozenset(),
                               dispatch=dispatch)


def _hits(result):
    return [f for f in result.findings if f.code == "sandbox-need-too-broad"]


def test_exec_uv_run_python_is_too_broad(tmp_path):
    body = (_BODY + "\n" + _queued()
            + "\n## Sandbox needs\n\n- Exec(uv run python)\n")
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "error"
    assert "python -c" in hits[0].message
    # the finding points at the ## Sandbox needs heading line
    heading = [n for n, line in enumerate(body.splitlines(), 1)
               if line.strip() == "## Sandbox needs"]
    assert hits[0].line == heading[0]


def test_exec_uv_run_agentflow_asks_for_a_merge(tmp_path):
    body = (_BODY + "\n" + _queued()
            + "\n## Sandbox needs\n\n- Exec(uv run agentflow)\n")
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "error"
    assert "merge" in hits[0].message


def test_exec_agentflow_publish_is_too_broad(tmp_path):
    """The bare `Exec(agentflow)` grant opens the whole agentflow family -
    publish included - and validate refuses it. (`Exec(agentflow publish)`
    itself is grantable: `_check_rule` pins merge/merge-ready and has no
    publish family, and a form validate does not flag is out of scope for
    this check - the spec's third example was wrong on that point.)"""
    body = (_BODY + "\n" + _queued()
            + "\n## Sandbox needs\n\n- Exec(agentflow publish)\n"
            + "- Exec(agentflow)\n")
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1
    assert "Exec(agentflow)" in hits[0].message
    assert "publish" not in hits[0].message


def test_specific_read_only_grant_is_clean(tmp_path):
    body = (_BODY + "\n" + _queued()
            + "\n## Sandbox needs\n\n- Exec(git status)\n"
            + "- Exec(git worktree list)\n")
    result = _lint(tmp_path, body)
    assert _hits(result) == []


def test_runs_in_plain_lint_mode_too(tmp_path):
    """Unlike `sandbox_needs_preflight` the check is NOT dispatch-gated: a
    too-broad declaration is wrong at authoring time in every lint mode."""
    body = (_BODY + "\n" + _queued()
            + "\n## Sandbox needs\n\n- Exec(uv run python)\n")
    result = _lint(tmp_path, body, dispatch=False)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "error"


def test_validate_exception_degrades_to_warning(tmp_path, monkeypatch):
    """A validate() crash is one warning, never a lint failure - the same
    degrade shape `sandbox_needs_preflight` uses."""
    def boom(rules, **kw):
        raise RuntimeError("rules file vanished")

    monkeypatch.setattr(sandbox, "validate", boom)
    body = (_BODY + "\n" + _queued()
            + "\n## Sandbox needs\n\n- Exec(uv run python)\n")
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "warning"
    assert "could not evaluate" in hits[0].message


def test_new_check_modules_import_without_a_cycle():
    """The three new check modules import `check` back from directive_lint
    while directive_lint's import chain (through directive_lint_sandbox_checks'
    bottom registration) imports them: purge `agentflow_loop.directive_lint*`
    and re-import each new module FIRST to prove no cycle closes."""
    doomed = [k for k in sys.modules
              if k.startswith("agentflow_loop.directive_lint")]
    saved = {k: sys.modules[k] for k in doomed}
    for k in doomed:
        del sys.modules[k]
    try:
        for name in ("directive_lint_grant_gap_checks",
                     "directive_lint_broad_need_checks",
                     "directive_lint_scope_size_checks"):
            importlib.import_module(f"agentflow_loop.{name}")
    finally:
        sys.modules.update(saved)
        # The re-imports above also rebound each submodule as an attribute of
        # the parent package; `from agentflow_loop import directive_lint` reads
        # that attribute, so leaving the fresh copies there splits every later
        # test's module object from the one the code under test imports.
        import agentflow_loop
        for k, mod in saved.items():
            setattr(agentflow_loop, k.rsplit(".", 1)[-1], mod)
