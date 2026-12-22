"""Static check: does a repo's own environment carry pytest-xdist?

A dispatched run's PYTEST_ADDOPTS gets `-n N` only when the target repo can
honour it. A repo whose lock/pyproject lacks pytest-xdist makes pytest exit 4
("unrecognized arguments: -n") - live, 2026-10-04: the repo's pre-push hook
(plain `pytest`, no -n of its own) inherited the dispatcher's PYTEST_ADDOPTS
and blocked a Devin run's push. Static on purpose: no `uv run` at dispatch.
"""
from __future__ import annotations

from pathlib import Path

_MANIFESTS = ("uv.lock", "pyproject.toml", "requirements-dev.txt", "requirements.txt")


def repo_has_xdist(*roots: Path | None) -> bool:
    """True if any manifest under any root mentions pytest-xdist.
    No manifest mentioning it (or none readable) means False: inject nothing."""
    for root in roots:
        if root is None:
            continue
        for name in _MANIFESTS:
            try:
                text = (Path(root) / name).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "xdist" in text.lower():
                return True
    return False


def repo_has_timeout(*roots: Path | None) -> bool:
    """True if any manifest under any root mentions pytest-timeout - the same
    static posture as repo_has_xdist (Agent_Resource_Tracking item 8): injecting
    `--timeout` into a repo without the plugin makes pytest exit 4 on the
    unrecognized flag. False when nothing mentions it."""
    for root in roots:
        if root is None:
            continue
        for name in _MANIFESTS:
            try:
                text = (Path(root) / name).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "pytest-timeout" in text.lower() or "pytest_timeout" in text.lower():
                return True
    return False
