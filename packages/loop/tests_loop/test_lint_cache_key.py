"""lint_cache_key tests: the computed rules version and what it does to the
lint_all result cache — a stale-version entry misses and is pruned on save,
a same-version entry is served without a lint call.

Same fixture convention as test_directive_lint.py: the workspace is a
tmp_path tree, no test touches a live queue or a real repo.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentflow_loop import directive_lint, lint_cache_key
from directive_queue_mcp import queue_block as qb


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


@pytest.fixture
def rules_dir(tmp_path, monkeypatch):
    """A temp dir standing in for the package dir, with the lru cache cleared
    both ways so a monkeypatched RULES_DIR never leaks a stale version."""
    d = tmp_path / "pkg"
    d.mkdir()
    monkeypatch.setattr(lint_cache_key, "RULES_DIR", d)
    lint_cache_key.rules_version.cache_clear()
    yield d
    lint_cache_key.rules_version.cache_clear()


def _write(ws: Path, text: str, *, repo: str = "DemoRepo", name: str = "Test.md") -> Path:
    target = ws / repo / "docs" / "directives" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _ws(tmp_path: Path) -> tuple[Path, Path]:
    """A one-repo workspace with one active directive and a state dir."""
    ws = tmp_path / "ws"
    (ws / "DemoRepo" / ".git").mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _write(ws, _CLEAN_BODY + "\n" + qb.render(qb.QueueState("Queued", "claude")))
    return ws, state_dir


# --- the computed version ------------------------------------------------------


def test_rules_version_is_stable_and_12_hex():
    v1 = lint_cache_key.rules_version()
    assert v1 == lint_cache_key.rules_version()
    assert len(v1) == 12
    assert all(c in "0123456789abcdef" for c in v1)


def test_rules_version_tracks_rule_source_bytes(rules_dir):
    (rules_dir / "directive_lint_a.py").write_text("x = 1\n", encoding="utf-8")
    (rules_dir / "directive_lint_b.py").write_text("x = 2\n", encoding="utf-8")
    v1 = lint_cache_key.rules_version()

    (rules_dir / "directive_lint_a.py").write_text("x = 3\n", encoding="utf-8")
    lint_cache_key.rules_version.cache_clear()
    v2 = lint_cache_key.rules_version()

    assert v1 != v2


def test_rules_version_ignores_non_lint_files(rules_dir):
    (rules_dir / "directive_lint_a.py").write_text("x = 1\n", encoding="utf-8")
    v1 = lint_cache_key.rules_version()

    (rules_dir / "other.py").write_text("x = 9\n", encoding="utf-8")
    (rules_dir / "lint_cache_key.py").write_text("x = 8\n", encoding="utf-8")
    lint_cache_key.rules_version.cache_clear()

    assert lint_cache_key.rules_version() == v1


# --- the cache under lint_all ----------------------------------------------------


def test_stale_version_entry_is_a_miss_and_relinted(tmp_path):
    """An entry stored under an old version never matches a fresh key, so its
    bogus finding is not returned."""
    ws, state_dir = _ws(tmp_path)
    path = ws / "DemoRepo" / "docs" / "directives" / "Test.md"
    key = f"{path}|{path.stat().st_mtime:.1f}|none|vOLD"
    stale = {"path": str(path),
             "findings": [{"line": 1, "code": "bogus-stale",
                           "message": "yesterday's finding", "level": "error"}]}
    (state_dir / "lint_cache.json").write_text(json.dumps({key: stale}),
                                              encoding="utf-8")

    results = directive_lint.lint_all(ws, protected=set(), state_dir=state_dir)

    assert "bogus-stale" not in {f.code for r in results for f in r.findings}
    assert any(r.path == path for r in results)


def test_same_version_entry_is_a_hit_without_lint(tmp_path, monkeypatch):
    """A second lint_all run serves the cached result without calling lint."""
    ws, state_dir = _ws(tmp_path)
    first = directive_lint.lint_all(ws, protected=set(), state_dir=state_dir)
    assert first

    calls = []
    real_lint = directive_lint.lint

    def counting(*a, **kw):
        calls.append(a)
        return real_lint(*a, **kw)

    monkeypatch.setattr(directive_lint, "lint", counting)
    second = directive_lint.lint_all(ws, protected=set(), state_dir=state_dir)

    assert calls == []
    assert [str(r.path) for r in second] == [str(r.path) for r in first]


def test_stale_version_entry_is_pruned_on_save(tmp_path):
    """After lint_all saves the cache, the old-version entry is gone from the
    file rather than accumulating forever."""
    ws, state_dir = _ws(tmp_path)
    stale_key = f"{tmp_path}/gone.md|0|none|vOLD"
    cache_file = state_dir / "lint_cache.json"
    cache_file.write_text(json.dumps({stale_key: {"path": "gone.md", "findings": []}}),
                          encoding="utf-8")

    directive_lint.lint_all(ws, protected=set(), state_dir=state_dir)

    assert stale_key not in json.loads(cache_file.read_text(encoding="utf-8"))
