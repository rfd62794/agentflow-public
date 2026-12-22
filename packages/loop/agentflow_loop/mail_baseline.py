"""Where the mail-eval fixtures live (anchored to the repo root, not the cwd)
and a loader that never hides a missing or corrupt baseline."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CASES_DIR = ROOT / "docs" / "evals" / "role_cases" / "mail-route"
BASELINE = ROOT / "docs" / "evals" / "mail" / "baseline.json"


def load_baseline(path) -> tuple:
    """(baseline dict, "") or ({}, "missing" | "unreadable"); no contents leak."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError):
        return {}, "unreadable"
    return (data, "") if isinstance(data, dict) else ({}, "unreadable")
