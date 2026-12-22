"""The one human-facing event ledger ("what happened since you looked"): what
HAPPENED to Robert's work, not what he DID (Human_Signal_Ledger's stream).
emit() is the single writer; harvest() projects merge_log / death_events /
human-signal onto it incrementally, so `agentflow catchup` needs no daemon."""

from __future__ import annotations

import json
import re
from pathlib import Path

from agentflow_loop import ledgers

KINDS = ("merged", "verified-green", "verified-red", "run-died",
         "escalated", "decided", "done")

_CURSOR = "events-harvest.json"
_TOKEN_RUN = re.compile(r"[A-Za-z0-9_-]{32,}")
_SOURCES = ("merge_log", "dispatch_logs/death_events", "human-signal")


def emit(state_dir, kind: str, *, repo, ref, text, cause="") -> dict | None:
    """One event line via ledgers.append; None on unknown kind. Never raises."""
    if kind not in KINDS:
        return None
    first = str(text or "").splitlines()[0] if text else ""
    clean = _TOKEN_RUN.sub("<tok>", " ".join(first.split()))[:160]
    return ledgers.append(state_dir, "events",
                          {"kind": kind, "repo": str(repo or ""), "ref": str(ref or ""),
                           "text": clean, "cause": str(cause or "")})


def since(state_dir, ts_iso) -> list[dict]:
    """Events with `ts` strictly after `ts_iso`; [] on missing/corrupt ledger."""
    try:
        records, _ = ledgers.read(state_dir, "events")
    except ledgers.LedgerError:
        return []
    return [r for r in records
            if isinstance(r, dict) and str(r.get("ts") or "") > str(ts_iso)]


def _map(name: str, row: dict) -> dict | None:
    if name == "merge_log" and row.get("result") == "merged":
        pr = row.get("pr")
        return {"kind": "merged", "repo": row.get("repo", ""),
                "ref": f"#{pr}" if pr else "", "text": row.get("branch", ""),
                "cause": ""}
    if name == "dispatch_logs/death_events":
        directive = str(row.get("directive") or "")
        cause = str(row.get("cause") or "")
        return {"kind": "run-died", "repo": row.get("repo", ""),
                "ref": directive, "text": f"{directive} died: {cause}",
                "cause": cause}
    if (name == "human-signal" and row.get("kind") == "accept"
            and str(row.get("actor_class") or "human") == "human"):
        ref = str(row.get("ref") or row.get("directive") or "")
        return {"kind": "done", "repo": row.get("repo", ""), "ref": ref,
                "text": str(row.get("text") or f"{ref} accepted"), "cause": ""}
    return None


def harvest(settings, now=None) -> int:
    """Emit events for new merge_log/death_events/human-signal lines since the
    last harvest; a missing cursor starts each source at END (never floods)."""
    state_dir = settings.state_dir
    cursor_path = Path(state_dir) / _CURSOR
    try:
        raw = json.loads(cursor_path.read_text(encoding="utf-8"))
        cursor = raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        cursor = {}
    emitted, new_cursor = 0, dict(cursor)
    for name in _SOURCES:
        if name not in ledgers._BY_NAME:
            continue
        try:
            records, _ = ledgers.read(state_dir, name)
        except ledgers.LedgerError:
            continue
        key = name.rsplit("/", 1)[-1]
        for row in records[int(cursor.get(key, len(records))):]:
            if (isinstance(row, dict) and (mapped := _map(name, row))
                    and emit(state_dir, **mapped)):
                emitted += 1
        new_cursor[key] = len(records)
    try:
        cursor_path.write_text(json.dumps(new_cursor), encoding="utf-8")
    except OSError:
        pass
    return emitted
