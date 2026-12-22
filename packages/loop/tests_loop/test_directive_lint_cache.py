"""directive_lint_cache tests: the lint_cache.json load/save pair.

The state dirs are tmp_path trees, so no test touches a live install.
"""

from __future__ import annotations

import json
from pathlib import Path

from agentflow_loop import directive_lint
from agentflow_loop import directive_lint_cache, lint_cache_key


def _current_key(stem: str) -> str:
    return f"{stem}|v{lint_cache_key.rules_version()}"


def _write_cache(state_dir: Path, text: str) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "lint_cache.json").write_text(text, encoding="utf-8")


def test_load_returns_empty_when_the_cache_file_is_missing(tmp_path):
    assert directive_lint_cache._load_lint_cache(tmp_path) == {}


def test_load_reconstructs_results_and_defaults(tmp_path):
    target = tmp_path / "docs" / "directives" / "Demo.md"
    data = {
        "demo-key": {
            "path": str(target),
            "findings": [
                {"line": 7, "code": "queue-status", "message": "bad status"},
                {"line": None, "code": "dep-cycle", "message": "cycle", "level": "warning"},
            ],
        },
        "empty-key": {"path": str(target)},
    }
    _write_cache(tmp_path, json.dumps(data))

    loaded = directive_lint_cache._load_lint_cache(tmp_path)

    assert loaded["demo-key"] == directive_lint.LintResult(target, [
        directive_lint.Finding(target, 7, "queue-status", "bad status"),
        directive_lint.Finding(target, None, "dep-cycle", "cycle", "warning"),
    ])
    assert loaded["empty-key"] == directive_lint.LintResult(target, [])


def test_load_returns_empty_for_corrupt_json(tmp_path):
    _write_cache(tmp_path, "{not json")

    assert directive_lint_cache._load_lint_cache(tmp_path) == {}


def test_load_returns_empty_when_an_entry_is_malformed(tmp_path):
    data = {
        "good-key": {"path": str(tmp_path / "Good.md"), "findings": []},
        "bad-key": {"findings": []},
    }
    _write_cache(tmp_path, json.dumps(data))

    assert directive_lint_cache._load_lint_cache(tmp_path) == {}


def test_save_writes_current_entries_and_round_trips(tmp_path):
    state_dir = tmp_path / "state"
    target = tmp_path / "Demo.md"
    finding = directive_lint.Finding(target, 4, "scope-glob", "missing scope", "warning")
    keep_key = _current_key("fresh")
    cache = {
        keep_key: directive_lint.LintResult(target, [finding]),
        "stale|vOLD": directive_lint.LintResult(tmp_path / "Stale.md", []),
        f"trailing|v{lint_cache_key.rules_version()}-extra":
            directive_lint.LintResult(tmp_path / "Trailing.md", []),
    }

    directive_lint_cache._save_lint_cache(state_dir, cache)

    data = json.loads((state_dir / "lint_cache.json").read_text(encoding="utf-8"))
    assert list(data) == [keep_key]
    loaded = directive_lint_cache._load_lint_cache(state_dir)
    assert loaded[keep_key] == directive_lint.LintResult(target, [finding])
    assert not list(state_dir.glob("*.tmp"))


def test_save_creates_a_missing_state_dir(tmp_path):
    state_dir = tmp_path / "missing" / "state"
    key = _current_key("fresh")

    directive_lint_cache._save_lint_cache(
        state_dir, {key: directive_lint.LintResult(tmp_path / "Demo.md", [])})

    assert (state_dir / "lint_cache.json").is_file()


def test_save_failure_is_silent(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    key = _current_key("fresh")

    def broken_replace(*args):
        raise OSError("replace denied")

    monkeypatch.setattr(directive_lint_cache.os, "replace", broken_replace)
    directive_lint_cache._save_lint_cache(
        state_dir, {key: directive_lint.LintResult(tmp_path / "Demo.md", [])})

    assert not (state_dir / "lint_cache.json").exists()
