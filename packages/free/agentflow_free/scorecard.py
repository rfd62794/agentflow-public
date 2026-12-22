"""The per-model scorecard the inventory picks read (§3.1, last bullet).

Two sources merge into `{slug: {"pass": n, "fail": n}}`:

- `<state_dir>/free/scorecard.json` — the daily fill's own advisory trials:
  a model's answer graded against the eval task's reference patch.
- `<state_dir>/evals/evals.jsonl` — real harness trials written by
  `agentflow eval run --config aider:<slug>` (the Eval_Harness_Adapter path
  the fill spawns). A row counts as a pass when `resolved` is true.

Nothing here raises: a missing or unreadable store is an empty card.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

CARD_FILE = "scorecard.json"


def _empty() -> dict:
    return {"pass": 0, "fail": 0}


def note(state_dir, slug: str, passed: bool, now: datetime | None = None) -> None:
    """Bump one model's count in free/scorecard.json."""
    if state_dir is None or not slug:
        return
    path = Path(state_dir) / "free" / CARD_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data.get("models"), dict):
        data["models"] = {}
    entry = data["models"].setdefault(str(slug), _empty())
    entry["pass" if passed else "fail"] = int(entry.get(
        "pass" if passed else "fail") or 0) + 1
    entry["at"] = (now or datetime.now()).isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _eval_rows(state_dir) -> dict:
    """aider:<slug> trials in evals.jsonl -> pass/fail counts. `resolved` is
    the harness verdict; anything else fair (exit != 0, timeout) is a fail.
    Infra rows (refused > 0, or a note stamped `billing:`/`refused:`) are
    skipped entirely - a billing or sandbox failure is the harness's or
    config's fault, never a mark against the model (2026-09-29: the paid
    gemini-pro-latest billing-error trials counted as real fails)."""
    out: dict[str, dict] = {}
    try:
        lines = (Path(state_dir) / "evals" / "evals.jsonl").read_text(
            encoding="utf-8").splitlines()
    except (OSError, TypeError):
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        config = str(row.get("config") or "")
        if not config.startswith("aider:"):
            continue
        slug = config.split(":", 1)[1]
        if not slug:
            continue
        try:
            refused = int(row.get("refused") or 0)
        except (TypeError, ValueError):
            refused = 0
        note = str(row.get("note") or "").strip().lower()
        if refused > 0 or note.startswith(("billing:", "refused:")):
            continue                            # infra loss: neither pass nor fail
        entry = out.setdefault(slug, _empty())
        entry["pass" if row.get("resolved") else "fail"] += 1
    return out


def load(state_dir) -> dict:
    """The merged card: `{slug: {"pass": n, "fail": n}}`, both sources summed."""
    card: dict[str, dict] = {}
    if state_dir is None:
        return card
    try:
        data = json.loads((Path(state_dir) / "free" / CARD_FILE).read_text(encoding="utf-8"))
        models = data.get("models") if isinstance(data, dict) else None
    except (OSError, ValueError):
        models = None
    for slug, entry in (models or {}).items():
        try:
            card[str(slug)] = {"pass": int(entry.get("pass") or 0),
                               "fail": int(entry.get("fail") or 0)}
        except (AttributeError, TypeError, ValueError):
            continue
    for slug, entry in _eval_rows(state_dir).items():
        merged = card.setdefault(slug, _empty())
        merged["pass"] += entry["pass"]
        merged["fail"] += entry["fail"]
    return card
