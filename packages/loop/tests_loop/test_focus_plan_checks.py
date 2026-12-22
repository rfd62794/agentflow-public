"""focus --plan's gate (Focus_Command_Directive §3e): generated text lints
with zero errors through the single-file API, a target filename already on
disk refuses the overwrite instead of clobbering it, and --plan on a protected
repo exits 2 before a single read."""

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import directive_lint, focus_plan, harness_freeze
from agentflow_loop.focus_plan import checks, prefill, scaffold
from directive_queue_mcp import config as qconfig


def _milestones():
    return [
        {"id": "M1", "title": "First push", "status": "active",
         "steps": [
             {"id": "M1.1", "title": "Write the module", "status": "pending",
              "directive": "", "detail": "d1"},
             {"id": "M1.2", "title": "Wire the prompt", "status": "pending",
              "directive": "", "detail": "d2"},
         ]},
    ]


def _seams():
    return SimpleNamespace(directive_files=lambda *a, **k: [],
                           read_state=lambda p: None,
                           read_text=lambda p: "")


@pytest.fixture(autouse=True)
def _hermetic_lint(monkeypatch):
    """The Model-row catalog check and the harness freeze read live install
    state; freeze them so the suite answers the same on every machine."""
    monkeypatch.setattr(qconfig, "model_slugs",
                        lambda env=None: frozenset({"swe-2-high", "swe-2"}))
    monkeypatch.setattr(harness_freeze, "current", lambda: None)


def test_generated_directives_lint_with_zero_errors(tmp_path):
    cands = scaffold.candidates("DemoRepo", _milestones(), [])
    for cand in cands:
        result = checks.lint_text(cand.text, repo="DemoRepo",
                                  workspace_root=tmp_path)
        assert result.errors == []
        assert result.ok


def test_overlap_refuses_existing_filename(tmp_path):
    ws = tmp_path / "ws"
    repo_root = ws / "DemoRepo"
    (repo_root / "docs" / "directives").mkdir(parents=True)
    cands = scaffold.candidates("DemoRepo", _milestones(), [])
    (repo_root / "docs" / "directives" / cands[0].filename).write_text(
        "# an older draft of the same name\n", encoding="utf-8")
    clean = directive_lint.LintResult(Path("x.md"), [])
    kept, rejected = checks.gate(cands, repo_root, repo="DemoRepo",
                                 workspace_root=ws, seams=_seams(),
                                 lint_fn=lambda p, **kw: clean)
    assert [c.filename for c in kept] == [cands[1].filename]
    assert [c.filename for c, _rs in rejected] == [cands[0].filename]
    assert any("exists" in r for r in rejected[0][1])
    # The pre-existing file was never overwritten.
    assert "an older draft" in (repo_root / "docs" / "directives"
                               / cands[0].filename).read_text(encoding="utf-8")


def test_protected_repo_exits_2_before_reading(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(prefill, "load_state",
                        lambda *a, **k: calls.append((a, k)))
    settings = SimpleNamespace(workspace=tmp_path,
                               protected={"GuardedRepo"},
                               state_dir=tmp_path / "state")
    out = io.StringIO()
    assert focus_plan.plan("GuardedRepo", settings, out=out) == 2
    assert calls == []
