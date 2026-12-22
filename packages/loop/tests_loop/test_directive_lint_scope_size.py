"""`scope-file-near-limit` lint check tests.

test_architecture.SIZE_LIMIT (600) went red repeatedly on 2026-10-11 because
directives grew files already near the cap with no split step. The check
warns - never errors - when a `## Scope`-named `*.py` file already has
NEAR_LIMIT (560) lines and the directive neither says `split` nor excuses
the file under `## What NOT to do`. Fake seams, real files under tmp_path:
`checkout_root` walks the real tree, so the fixture builds a minimal repo
layout (docs/directives marker plus the scope file itself).
"""

from __future__ import annotations

from types import SimpleNamespace

from agentflow_loop import directive_lint
from directive_queue_mcp import queue_block as qb

_BODY = """# Demo Directive

## Why this exists

Because the demo needs doing.

## Scope

{scope}

## The work

{work}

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


def _write_source(ws, rel: str, lines: int):
    target = ws / "DemoRepo" / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n" * lines, encoding="utf-8")


def _lint(tmp_path, scope: str, work: str, *, repo="DemoRepo",
          dispatch=False):
    ws = tmp_path / "ws"
    path = ws / repo / "docs" / "directives" / "Demo_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_BODY.format(scope=scope, work=work) + "\n" + _queued(),
                    encoding="utf-8")
    return directive_lint.lint(path, workspace_root=ws, repo=repo,
                               seams=_seams(), protected=frozenset(),
                               dispatch=dispatch)


def _hits(result):
    return [f for f in result.findings if f.code == "scope-file-near-limit"]


def test_scope_file_at_560_lines_warns(tmp_path):
    _write_source(tmp_path / "ws", "pkg/big.py", 560)
    result = _lint(tmp_path, "1. Edit `pkg/big.py`.", "Grow it a little.")
    hits = _hits(result)
    assert len(hits) == 1
    assert "pkg/big.py is 560 lines" in hits[0].message


def test_scope_file_below_560_is_silent(tmp_path):
    _write_source(tmp_path / "ws", "pkg/big.py", 559)
    result = _lint(tmp_path, "1. Edit `pkg/big.py`.", "Grow it a little.")
    assert _hits(result) == []


def test_split_step_silences_the_warning(tmp_path):
    _write_source(tmp_path / "ws", "pkg/big.py", 600)
    result = _lint(tmp_path, "1. Edit `pkg/big.py`.",
                   "Split `pkg/big.py` into two modules first.")
    assert _hits(result) == []


def test_missing_scope_file_is_skipped(tmp_path):
    result = _lint(tmp_path, "1. Edit `pkg/gone.py`.", "Grow it a little.")
    assert _hits(result) == []


def test_finding_level_is_warning_never_error(tmp_path):
    """A near-limit file is advice, not a gate - the run-death class is the
    ratchet failing mid-run, and an error would block approve outright."""
    _write_source(tmp_path / "ws", "pkg/big.py", 602)
    result = _lint(tmp_path, "1. Edit `pkg/big.py`.", "Grow it a little.")
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "warning"
    assert "602 lines" in hits[0].message
