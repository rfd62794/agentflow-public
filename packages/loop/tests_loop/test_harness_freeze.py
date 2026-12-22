"""Harness_Mechanism_Freeze: the pure applies() matrix, the lint rule's
severity, and the doctor line - same seam conventions as test_directive_lint
(injected fakes; `harness_freeze.current` is monkeypatched, never the live
agentflow.toml)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import directive_lint, harness_freeze
from directive_queue_mcp import queue_block as qb


def _freeze(**kw) -> harness_freeze.Freeze:
    base = {"until": date(2099, 12, 31),
            "repos": frozenset({"AgentFlow", "Agents"}),
            "allow_kinds": frozenset({"fix", "tests", "docs"}),
            "exempt_files": frozenset()}
    base.update(kw)
    return harness_freeze.Freeze(**base)


# --- applies(): the pure matrix ------------------------------------------------


def test_applies_matrix():
    today = date(2026, 10, 12)
    # no freeze configured -> nothing is ever refused
    assert harness_freeze.applies(
        None, "AgentFlow", "feature", "New_Thing_Directive.md", None, today) is None
    # an expired freeze is inert
    expired = _freeze(until=date(2026, 10, 1))
    assert harness_freeze.applies(
        expired, "AgentFlow", "feature", "New_Thing_Directive.md", None, today) is None

    freeze = _freeze()
    # a feature directive in a freeze repo is refused, with the reason naming
    # the freeze, the repo's kind and the ways through
    reason = harness_freeze.applies(
        freeze, "AgentFlow", "feature", "New_Thing_Directive.md", None, today)
    assert reason and "freeze" in reason and "2099-12-31" in reason
    # fix/tests/docs kinds pass
    for kind in ("fix", "tests", "docs"):
        assert harness_freeze.applies(
            freeze, "AgentFlow", kind, "New_Thing_Directive.md", None, today) is None
    # an exempted filename passes
    exempt = _freeze(exempt_files=frozenset({"New_Thing_Directive.md"}))
    assert harness_freeze.applies(
        exempt, "AgentFlow", "feature", "New_Thing_Directive.md", None, today) is None
    # Priority high/urgent passes - death-class escalations stay allowed
    for band in ("high", "urgent"):
        assert harness_freeze.applies(
            freeze, "AgentFlow", "feature", "New_Thing_Directive.md", band,
            today) is None
    # ... while normal/low/absent priorities are still refused
    for band in ("normal", "low", None):
        assert harness_freeze.applies(
            freeze, "AgentFlow", "feature", "New_Thing_Directive.md", band,
            today) is not None
    # a game/client repo is outside the freeze
    assert harness_freeze.applies(
        freeze, "RFDGameStudio", "feature", "New_Thing_Directive.md", None,
        today) is None
    # a missing Kind counts as feature -> refused
    assert harness_freeze.applies(
        freeze, "AgentFlow", None, "New_Thing_Directive.md", None, today)
    # the second default freeze repo refuses too
    assert harness_freeze.applies(
        freeze, "Agents", "build", "New_Thing_Directive.md", None, today)


# --- the lint rule -------------------------------------------------------------


def _directive(kind=None, priority=None) -> str:
    state = qb.QueueState("Queued", "devin", kind=kind, priority=priority)
    return ("# Feature Directive\n\n## Why this exists\n\nx\n\n## Scope\n\nx\n\n"
            "## Verification\n\nuv run pytest -q\n\n"
            "## Completion criteria\n\n- [ ] done\n\n## Report\n\nx\n\n"
            + qb.render(state))


def _seams() -> SimpleNamespace:
    return SimpleNamespace(
        gates=SimpleNamespace(read_state=lambda p: None,
                              default_branch=lambda repo_root: "main",
                              merged=lambda repo_root, branch, into: False),
        git=lambda repo, *a: (0, ""),
        read_state=lambda p: None,
        read_text=lambda p: None,
        directive_files=lambda ws, protected: [],
    )


def _lint(tmp_path, monkeypatch, text, *, freeze, repo="AgentFlow",
          name="New_Thing_Directive.md"):
    """directive_lint.lint with `harness_freeze.current` pinned - never the
    live install's toml."""
    monkeypatch.setattr(harness_freeze, "current", lambda: freeze)
    path = tmp_path / "ws" / repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return directive_lint.lint(path, workspace_root=tmp_path / "ws", repo=repo,
                               seams=_seams(), protected=frozenset())


def _codes(result) -> set:
    return {f.code for f in result.findings}


def test_lint_rule(tmp_path, monkeypatch):
    freeze = _freeze(exempt_files=frozenset({"Exempted_Directive.md"}))

    # fires at error severity on a feature directive (no Kind row) in a freeze
    # repo - an ordinary error Finding, so it gates approve() exactly like the
    # other error rules and approve(lint_override=<reason>) waves it through
    result = _lint(tmp_path, monkeypatch, _directive(), freeze=freeze)
    hit = [f for f in result.errors if f.code == "harness-freeze"]
    assert hit and hit[0].level == "error" and not result.ok
    assert "harness-freeze" in {f.code for f in result.errors}

    # an explicit non-allowed Kind refuses the same way
    result = _lint(tmp_path, monkeypatch, _directive(kind="build"), freeze=freeze)
    assert "harness-freeze" in {f.code for f in result.errors}

    # allowed kinds pass under the same freeze
    for kind in ("fix", "tests", "docs"):
        result = _lint(tmp_path, monkeypatch, _directive(kind=kind), freeze=freeze)
        assert "harness-freeze" not in _codes(result)

    # Priority high passes (the death-class floor is non-negotiable)
    result = _lint(tmp_path, monkeypatch, _directive(priority="high"),
                   freeze=freeze)
    assert "harness-freeze" not in _codes(result)

    # the exempted file passes
    result = _lint(tmp_path, monkeypatch, _directive(), freeze=freeze,
                   name="Exempted_Directive.md")
    assert "harness-freeze" not in _codes(result)

    # outside the freeze repos there is no finding
    result = _lint(tmp_path, monkeypatch, _directive(), freeze=freeze,
                   repo="RFDGameStudio")
    assert "harness-freeze" not in _codes(result)

    # and no configured freeze at all means the rule is inert
    result = _lint(tmp_path, monkeypatch, _directive(), freeze=None)
    assert "harness-freeze" not in _codes(result)


# --- the doctor line -----------------------------------------------------------


def test_doctor_line():
    settings = SimpleNamespace(harness={})
    # no freeze configured -> no row at all
    assert harness_freeze.doctor_rows(settings) == []
    # an expired freeze -> no row
    old = SimpleNamespace(harness={"freeze_until": "2020-01-01"})
    assert harness_freeze.doctor_rows(old, now=date(2026, 10, 12)) == []

    # active freeze, no overnight report -> the date alone
    live = SimpleNamespace(harness={"freeze_until": "2099-12-31"})
    rows = harness_freeze.doctor_rows(live, now=date(2026, 10, 12),
                                      overnight=lambda s, d: None)
    assert rows == [(True, "harness-freeze: active until 2099-12-31")]

    # when `agentflow report overnight` can answer, the 7-night numbers print
    # beside their [harness] freeze_exit thresholds
    numbers = lambda s, d: {"prep_minutes": 12.0, "blocks_per_night": 1.0,
                            "acceptance": 0.85}
    rows = harness_freeze.doctor_rows(live, now=date(2026, 10, 12),
                                      overnight=numbers)
    assert len(rows) == 1 and rows[0][0] is True
    line = rows[0][1]
    assert "harness-freeze: active until 2099-12-31" in line
    assert "prep 12m (exit <= 15)" in line
    assert "blocks 1/night (<= 2)" in line
    assert "acceptance 85% (>= 0.8)" in line

    # configured thresholds replace the defaults on the line
    tuned = SimpleNamespace(harness={
        "freeze_until": "2099-12-31",
        "freeze_exit": {"prep_minutes_max": 20, "blocks_per_night_max": 3,
                        "acceptance_min": 0.9}})
    line = harness_freeze.doctor_rows(tuned, now=date(2026, 10, 12),
                                      overnight=numbers)[0][1]
    assert "prep 12m (exit <= 20)" in line
    assert "blocks 1/night (<= 3)" in line
    assert "acceptance 85% (>= 0.9)" in line
