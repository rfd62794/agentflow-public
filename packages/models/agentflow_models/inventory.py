"""Refresh and snapshot the model catalog.

`refresh` runs `devin models list`, parses it and writes `models_catalog.json`
under `state_dir/models/` - the one place a snapshot is allowed to live (state
stays outside the repo; a dated copy is committed under docs/ for review).
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from .catalog import Catalog, parse_models

SNAPSHOT_NAME = "models_catalog.json"
PREVIOUS_NAME = "models_catalog.previous.json"
STALE_AFTER = timedelta(days=7)
LIST_TIMEOUT_SECONDS = 60

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class RefreshError(Exception):
    """The CLI could not produce a listing; no snapshot was written."""


def _run(argv: list[str]) -> str:
    """subprocess seam - tests inject a fake; the real call starts hidden."""
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=LIST_TIMEOUT_SECONDS,
            creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RefreshError(f"could not run {argv[0]!r}: {exc}") from exc
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip().splitlines()
        detail = f": {tail[-1]}" if tail else ""
        raise RefreshError(f"`{' '.join(argv)}` exited {result.returncode}{detail}")
    return result.stdout


def refresh(out_dir: Path, *, devin_cli: str = "devin", run=None,
            now: datetime | None = None) -> tuple[Path, Catalog]:
    """Fetch, parse and snapshot the catalog. Returns (snapshot path, catalog).

    `run` is the subprocess seam: run(argv) -> stdout. `now` stamps
    fetched_at; both exist so tests never touch the CLI or the clock.
    """
    now = now or datetime.now().astimezone()
    text = (run or _run)([devin_cli, "models", "list"])
    catalog = replace(parse_models(text), fetched_at=now.isoformat(timespec="seconds"))
    if not catalog.variants():
        # Exit 0 with an error message or nothing at all: keep the good snapshot, and its predecessor.
        first = next((line.strip() for line in text.splitlines() if line.strip()), "empty output")
        raise RefreshError(f"`{devin_cli} models list` listed no models ({first[:120]}); snapshot left as it was")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / SNAPSHOT_NAME
    existing = load_snapshot(out_dir)
    if target.exists() and existing is not None and existing.families != catalog.families:
        # Kept so `agentflow models changes` can say what this refresh changed. Only a refresh that
        # changed something rotates it: a repeat of the same listing must not erase the unread change.
        (out_dir / PREVIOUS_NAME).write_bytes(target.read_bytes())
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(catalog.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(temp, target)
    return target, catalog


def load_snapshot(out_dir: Path, name: str = SNAPSHOT_NAME) -> Catalog | None:
    """The last refreshed catalog (or the one before, by `name`), or None when
    missing/unreadable/malformed."""
    try:
        data = json.loads((Path(out_dir) / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return Catalog.from_dict(data)


def snapshot_age(catalog: Catalog, now: datetime | None = None) -> timedelta | None:
    """Age of the snapshot's fetched_at stamp; None when it cannot be read."""
    if not catalog.fetched_at:
        return None
    try:
        fetched = datetime.fromisoformat(catalog.fetched_at)
    except ValueError:
        return None
    now = now or datetime.now().astimezone()
    try:
        return now - fetched
    except TypeError:  # one aware, one naive: compare naive local
        return now.replace(tzinfo=None) - fetched.replace(tzinfo=None)


def stale_warning(catalog: Catalog, now: datetime | None = None) -> str | None:
    """The `agentflow models list` warning once the snapshot is older than a week."""
    age = snapshot_age(catalog, now)
    if age is None:
        return "snapshot has no readable fetched_at - run `agentflow models refresh`"
    if age <= STALE_AFTER:
        return None
    return (f"snapshot is {age.days} days old (stale after {STALE_AFTER.days}) - "
            "run `agentflow models refresh`")


def _price(variant) -> str:
    if variant.free:
        return "free"
    if variant.input_per_mtok is None:
        return "-"
    parts = [f"${variant.input_per_mtok:g}"]
    if variant.cached_per_mtok is not None:
        parts.append(f"${variant.cached_per_mtok:g} cached")
    if variant.output_per_mtok is not None:
        parts.append(f"${variant.output_per_mtok:g} out")
    return " / ".join(parts)


def render_list(catalog: Catalog, now: datetime | None = None) -> str:
    """Plain-text snapshot listing for `agentflow models list` - one header
    line per family, one indented line per variant."""
    lines = []
    warning = stale_warning(catalog, now)
    if warning:
        lines.append(f"warning: {warning}")
    for fam in catalog.families:
        free = sum(1 for v in fam.variants if v.free)
        head = f"{fam.name} ({fam.id})"
        if fam.aliases:
            head += f" - aliases: {', '.join(fam.aliases)}"
        head += f" - {len(fam.variants)} variant{'s' if len(fam.variants) != 1 else ''}"
        if free:
            head += f", {free} free"
        lines.append(head)
        for var in fam.variants:
            ctx = f"{var.context_tokens:,} ctx" if var.context_tokens else "ctx ?"
            flag = f" [{', '.join(var.flags)}]" if var.flags else ""
            lines.append(f"  {var.id} - {var.label} - {ctx} - {_price(var)}{flag}")
    total = sum(len(f.variants) for f in catalog.families)
    lines.append(
        f"{len(catalog.families)} families, {total} variants"
        + (f" - fetched {catalog.fetched_at}" if catalog.fetched_at else "")
    )
    return "\n".join(lines)
