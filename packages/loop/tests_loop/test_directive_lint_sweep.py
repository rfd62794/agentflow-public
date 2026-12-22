"""directive_lint_sweep: the budgeted workspace lint sweep doctor runs.

A fake clock advances only when a directive is actually linted, so the
budget tests are deterministic and never sleep.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agentflow_loop import directive_lint, directive_lint_sweep
from directive_queue_mcp import queue_block as qb

_BODY = """# Demo

## Why this exists

Because.

## Scope

1. A thing.

## Verification

uv run pytest -q

## Completion criteria

- [ ] done

## Report

What happened.
"""


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.linted: list[str] = []

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def world(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "Repo" / ".git").mkdir(parents=True)
    clock = Clock()
    real = directive_lint.lint

    def counting(path, **kw):
        clock.t += 10.0                         # every real lint costs "10 seconds"
        clock.linted.append(Path(path).name)
        return real(path, **kw)

    monkeypatch.setattr(directive_lint, "lint", counting)
    return ws, tmp_path / "state", clock


def _add(ws: Path, name: str) -> Path:
    p = ws / "Repo" / "docs" / "directives" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_BODY + "\n" + qb.render(qb.QueueState("Queued", "claude")), encoding="utf-8")
    return p


def _sweep(ws, state, clock, **kw):
    return directive_lint_sweep.sweep(ws, protected=set(), state_dir=state, clock=clock, **kw)


def test_budget_truncates_and_reports_partial(world):
    ws, state, clock = world
    for n in ("A.md", "B.md", "C.md"):
        _add(ws, n)
    stats: dict = {}
    results = _sweep(ws, state, clock, budget_s=15, stats=stats)
    assert clock.linted == ["A.md", "B.md"]            # third deferred: 20s >= 15s
    assert len(results) == 2                           # never linted -> omitted, not faked
    assert stats == {"total": 3, "fresh": 2, "deferred": 1, "omitted": 1,
                     "partial": True, "budget_s": 15}


def test_progress_persists_across_passes(world):
    ws, state, clock = world
    for n in ("A.md", "B.md", "C.md"):
        _add(ws, n)
    _sweep(ws, state, clock, budget_s=15)
    clock.t, clock.linted = 0.0, []
    stats: dict = {}
    results = _sweep(ws, state, clock, budget_s=15, stats=stats)
    assert clock.linted == ["C.md"]                    # only the one the last pass skipped
    assert len(results) == 3 and not stats["partial"]


def test_cache_hit_avoids_work(world):
    ws, state, clock = world
    _add(ws, "A.md")
    _sweep(ws, state, clock)
    clock.linted.clear()
    stats: dict = {}
    assert len(_sweep(ws, state, clock, budget_s=1, stats=stats)) == 1
    assert clock.linted == [] and not stats["partial"]


def test_deferred_file_reports_its_stale_result(world):
    ws, state, clock = world
    p = _add(ws, "A.md")
    before = _sweep(ws, state, clock)
    clock.linted.clear()
    ns = p.stat().st_mtime_ns + 5_000_000_000
    os.utime(p, ns=(ns, ns))                           # a miss: new mtime
    stats: dict = {}
    results = _sweep(ws, state, clock, budget_s=0, stats=stats)
    assert clock.linted == []
    assert stats["deferred"] == 1 and stats["omitted"] == 0
    assert [r.findings for r in results] == [r.findings for r in before]


def test_never_linted_files_go_before_stale_ones(world):
    ws, state, clock = world
    old = _add(ws, "A.md")
    _sweep(ws, state, clock)
    clock.t, clock.linted = 0.0, []
    ns = old.stat().st_mtime_ns + 5_000_000_000
    os.utime(old, ns=(ns, ns))                         # A.md is now stale
    _add(ws, "B.md")                                   # B.md was never linted
    _sweep(ws, state, clock, budget_s=5)
    assert clock.linted == ["B.md"]


def test_corrupt_cache_is_tolerated_and_rewritten(world):
    ws, state, clock = world
    _add(ws, "A.md")
    state.mkdir(parents=True)
    (state / "lint_cache.json").write_text("{not json", encoding="utf-8")
    assert len(_sweep(ws, state, clock, budget_s=60)) == 1
    assert isinstance(json.loads((state / "lint_cache.json").read_text(encoding="utf-8")), dict)
    assert not list(state.glob("*.tmp"))               # atomic save leaves no temp file


def test_without_budget_the_sweep_is_unbounded(world):
    ws, state, clock = world
    for n in ("A.md", "B.md", "C.md"):
        _add(ws, n)
    stats: dict = {}
    assert len(_sweep(ws, state, clock, stats=stats)) == 3
    assert stats["partial"] is False and stats["budget_s"] is None


def test_lint_all_keeps_its_public_shape(world):
    ws, state, clock = world
    _add(ws, "A.md")
    results = directive_lint.lint_all(ws, protected=set(), state_dir=state)
    assert len(results) == 1 and (state / "lint_cache.json").is_file()
