"""Trigger files: one JSON file per piece of work, moved inbox -> processing -> done."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

TRIGGER_TTL_S = 24 * 3600  # a day-old unclaimed trigger is stale for the waits


def new_trigger(kind: str, now: datetime, key: str, notify_ok: bool, **fields) -> dict:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    return {
        "id": f"{now:%Y%m%d-%H%M%S}-{kind}-{digest}",
        "kind": kind,
        "created": now.isoformat(timespec="seconds"),
        "key": key,
        "notify_ok": notify_ok,
        **fields,
    }


def write(trigger: dict, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{trigger['id']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(trigger, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return path


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def pending(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def fresh_pending(folder: Path, *, max_age_s: float = TRIGGER_TTL_S,
                  now: float | None = None) -> list[Path]:
    """The waits' view of the inbox: triggers inside the TTL, same-key repeats
    collapsed to the newest. `pending` stays the pulse consumer's unfiltered
    view - stale files are never touched here; claim/finish and the janitor
    decide their fate. The key's digest rides in the id
    (`<stamp>-<kind>-<digest>`), so the filename alone groups repeats. Mtime
    is the age clock: `write` stamps creation and `claim` re-stamps on claim."""
    now = time.time() if now is None else now
    newest: dict[str, tuple[float, Path]] = {}
    for path in pending(folder):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if now - mtime >= max_age_s:
            continue
        group = path.stem.split("-", 2)[-1]
        if group not in newest or mtime > newest[group][0]:
            newest[group] = (mtime, path)
    return sorted(path for _, path in newest.values())


def move(path: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / path.name
    os.replace(path, dest)
    return dest


def claim(path: Path, processing: Path) -> Path:
    dest = move(path, processing)
    now = time.time()
    os.utime(dest, (now, now))
    return dest


def finish(path: Path, done: Path, result: dict) -> Path:
    data = read(path)
    data["result"] = result
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    try:
        os.replace(tmp, path)
    except OSError:
        tmp.unlink()
        raise
    return move(path, done)


def find(trigger_id: str, *folders: Path) -> Path | None:
    for folder in folders:
        candidate = folder / f"{trigger_id}.json"
        if candidate.exists():
            return candidate
    return None


def failed_keys(done: Path, kinds: tuple[str, ...] | None = None) -> set[str]:
    """The `key`s of finished triggers whose run did not succeed.

    A systemic failure leaves every trigger in done/ with its key still in
    state.handled, so the loop never retries them even once the cause is fixed — on
    2026-09-20 a dead API key failed ten reviews that way. Removing these keys is what
    lets the next tick regenerate those triggers.
    """
    out: set[str] = set()
    for path in pending(done):
        try:
            data = read(path)
        except (OSError, json.JSONDecodeError):
            continue
        result = data.get("result")
        key = data.get("key")
        if not isinstance(result, dict) or not key:
            continue
        if kinds and data.get("kind") not in kinds:
            continue
        if result.get("outcome") != "ok":
            out.add(key)
    return out


def older_than(path: Path, now: datetime, minutes: int) -> bool:
    try:
        created = datetime.fromisoformat(read(path)["created"])
        return now - created >= timedelta(minutes=minutes)
    except (KeyError, ValueError, json.JSONDecodeError, OSError):
        return False


def stuck(processing: Path, now: datetime, minutes: int) -> list[Path]:
    limit = now.timestamp() - minutes * 60
    return [p for p in pending(processing) if p.stat().st_mtime < limit]
