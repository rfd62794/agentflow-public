"""sandbox-needs-preflight lint check tests.

A dispatch-mode lint runs service._dispatch's own `preflight.needs` so a
missing `Read(<drive>:/Github/<other>/**)` grant refuses the approval instead
of the dispatch (2026-10-10: Janitor_Reaps_Done_Worktrees blocked at preflight
twice after a clean approve). Same fake-seam convention as
test_directive_lint_dispatch_checks: no git, no writes, `tmp_path` directives.
"""

from __future__ import annotations

from types import SimpleNamespace

from agentflow_loop import directive_lint
from directive_queue_mcp import queue_block as qb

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

#: A cross-repo worktree citation with no matching declared Read grant.
_CITE = "The agent reads `C:/Github/.worktrees/foo/out.txt`."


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
    return [f for f in result.findings if f.code == "sandbox-needs-preflight"]


def test_a_worktrees_path_without_the_grant_is_an_error(tmp_path):
    body = (_BODY + "\n" + _queued() + "\n" + _CITE + "\n"
            + "\n## Sandbox needs\n\n- Read(packages/loop/README.md)\n")
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "error"
    assert "Read(C:/Github/.worktrees/foo/**)" in hits[0].message
    # the finding points at the ## Sandbox needs heading line
    heading = [n for n, line in enumerate(body.splitlines(), 1)
               if line.strip() == "## Sandbox needs"]
    assert hits[0].line == heading[0]


def test_the_declared_grant_silences_it(tmp_path):
    body = (_BODY + "\n" + _queued() + "\n" + _CITE + "\n"
            + "\n## Sandbox needs\n\n- Read(C:/Github/.worktrees/**)\n")
    result = _lint(tmp_path, body)
    assert _hits(result) == []


def test_no_needs_section_leaves_the_line_unset(tmp_path):
    body = _BODY + "\n" + _queued() + "\n" + _CITE + "\n"
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].line is None


def test_a_plain_lint_never_runs_preflight(tmp_path):
    """Like its dispatch-check siblings the check is dispatch-mode only - a
    plain `agentflow lint` (or a Done sweep) never reaches preflight."""
    body = _BODY + "\n" + _queued() + "\n" + _CITE + "\n"
    result = _lint(tmp_path, body, dispatch=False)
    assert _hits(result) == []
