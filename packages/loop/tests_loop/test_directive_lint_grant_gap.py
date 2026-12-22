"""`grant-gap` lint check tests.

The check replays the 2026-10-11 grant/fence mismatch class: a directive
declares `Exec(uv run --no-sync agentflow lint)` but its steps run
`uv run agentflow lint` (grants match by token prefix - the mismatch is
refused at dispatch), and `agentflow <sub> --help` probes named in prose
with no covering grant. Everything here is a WARNING: dispatch itself only
refuses Verification-fence commands and run-led spans, which
`dispatch-command-refused` already errors on - this check covers the rest.
Same fake-seam convention as test_directive_lint_sandbox_checks: no git, no
writes, `tmp_path` directives.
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

#: A prose-named command refused by the real devin_rules.json allow list
#: (`uv run agentflow lint` is not on it), phrased so the run/execute/type
#: trigger never leads the span and `refused_commands` never sees it.
_PROSE = "\nThe gate uses `uv run agentflow lint` before approve.\n"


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
    return [f for f in result.findings if f.code == "grant-gap"]


def test_prose_command_without_grant_is_a_grant_gap(tmp_path):
    """A command named in a plain backtick span - not a run-led span and not
    in a tagged fence, so `refused_commands` never reaches it - still warns."""
    body = _BODY + "\n" + _queued() + _PROSE
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "warning"
    assert "uv run agentflow lint" in hits[0].message


def test_no_sync_grant_does_not_cover_plain_uv_run_form(tmp_path):
    """The 2026-10-11 shape verbatim: `Exec(uv run --no-sync agentflow lint)`
    declared, `uv run agentflow lint` named - prefix grants are token-wise,
    so exactly one grant-gap warning results."""
    body = (_BODY + "\n" + _queued() + _PROSE
            + "\n## Sandbox needs\n\n- Exec(uv run --no-sync agentflow lint)\n")
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "warning"
    assert "PREFIX" in hits[0].message


def test_matching_grant_is_silent(tmp_path):
    """A declared `Exec(uv run agentflow lint)` covers the named form - no
    command warning, and `agentflow lint --help` is covered by prefix too."""
    body = (_BODY + "\n" + _queued() + _PROSE
            + "\n## Sandbox needs\n\n- Exec(uv run agentflow lint)\n")
    result = _lint(tmp_path, body)
    assert _hits(result) == []


def test_subcommand_help_covered_by_subcommand_grant_is_silent(tmp_path):
    """A subcommand grant covers the `--help` exploration form by prefix, so
    a directive naming `agentflow lint` with the grant declared stays silent."""
    body = (_BODY + "\n" + _queued()
            + "\nThe run may probe agentflow lint output.\n"
            + "\n## Sandbox needs\n\n- Exec(uv run agentflow lint)\n")
    result = _lint(tmp_path, body)
    assert _hits(result) == []


def test_uncovered_subcommand_help_is_a_warning(tmp_path):
    """`agentflow lint` named with no covering grant: the exploration form
    `agentflow lint --help` is what the run would reach for - one warning."""
    body = (_BODY + "\n" + _queued()
            + "\nThe run may probe agentflow lint output.\n")
    result = _lint(tmp_path, body)
    hits = _hits(result)
    assert len(hits) == 1 and hits[0].level == "warning"
    assert "agentflow lint --help is not covered" in hits[0].message


def test_plain_lint_without_dispatch_runs_nothing(tmp_path):
    """Dispatch mode only: a plain `agentflow lint` (or a Done sweep) never
    runs the grant-gap sweep - same gate as _dispatch_command_refused."""
    body = _BODY + "\n" + _queued() + _PROSE
    result = _lint(tmp_path, body, dispatch=False)
    assert _hits(result) == []


def test_command_already_reported_by_dispatch_command_refused_is_not_duplicated(tmp_path):
    """A refused command in a tagged shell fence is already a
    `dispatch-command-refused` error; the grant-gap sweep must not warn on
    the same refusal a second time."""
    body = (_BODY + "\n" + _queued()
            + "\n## Steps\n\n```bash\nuv run bandit\n```\n")
    result = _lint(tmp_path, body)
    refused = [f for f in result.findings
               if f.code == "dispatch-command-refused"]
    assert refused and "uv run bandit" in refused[0].message
    assert _hits(result) == []
