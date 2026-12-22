"""Handoff briefs and receipts (spec 9). Briefs live at
`<state_dir>/context/briefs/<agent>.jsonl` - append-only, newest line is
current, text is redacted on write. `ack` appends a receipt to
`<state_dir>/context/receipts.jsonl`; when the event log's writer exists on
main it should also emit a `context.ack` event - none is exposed on main
today, so `emit` is an injected seam the CLI leaves unset."""

from __future__ import annotations

import json
from pathlib import Path

from . import redact
from .types import Brief, Item, Receipt

BRIEFS_DIR = "briefs"
RECEIPTS_FILE = "receipts.jsonl"


def _context_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "context"


def _brief_path(state_dir: Path, agent: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in agent or "agent")
    return _context_dir(state_dir) / BRIEFS_DIR / f"{safe}.jsonl"


def write_brief(state_dir: Path, agent: str, *, text: str, install: str = "",
                cursor: int | None = None, open_items=(), clock) -> Brief:
    """Append the agent's new current brief (redacted on write; history kept)."""
    brief = Brief(agent=agent, install=install, written_at=clock.now_iso(),
                  cursor=cursor, text=redact.redact(text or ""),
                  open_items=tuple(open_items))
    path = _brief_path(state_dir, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "agent": brief.agent, "install": brief.install,
            "written_at": brief.written_at, "cursor": brief.cursor,
            "text": brief.text, "open_items": list(brief.open_items),
        }, ensure_ascii=False) + "\n")
    return brief


def last_brief(state_dir: Path, agent: str) -> Brief | None:
    try:
        lines = _brief_path(state_dir, agent).read_text(
            encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            return Brief(agent=str(r.get("agent") or agent),
                         install=str(r.get("install") or ""),
                         written_at=str(r.get("written_at") or ""),
                         cursor=r.get("cursor"),
                         text=str(r.get("text") or ""),
                         open_items=tuple(r.get("open_items") or ()))
    return None


def ack(state_dir: Path, agent: str, pack_hash: str, cursor: int | None,
        *, clock, emit=None) -> Receipt:
    """Append one receipt; `emit`, when a caller wires the event-log writer,
    also emits a `context.ack` event (none exists on main - the CLI passes
    no emitter and the report says so)."""
    receipt = Receipt(agent=agent, pack_hash=pack_hash, cursor=cursor,
                      ts=clock.now_iso())
    path = _context_dir(state_dir) / RECEIPTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "agent": receipt.agent, "pack_hash": receipt.pack_hash,
            "cursor": receipt.cursor, "ts": receipt.ts,
        }, ensure_ascii=False) + "\n")
    if emit is not None:
        emit({"kind": "context.ack", "agent": receipt.agent,
              "pack_hash": receipt.pack_hash, "cursor": receipt.cursor})
    return receipt


class FileHandoffStore:
    """The HandoffStore port over the jsonl files - the pack reads through
    this, never at the files itself."""

    def __init__(self, state_dir: Path):
        self._dir = Path(state_dir)

    def last_brief(self, agent: str) -> Item | None:
        brief = last_brief(self._dir, agent)
        if brief is None:
            return None
        return Item(id=f"brief:{agent}", kind="handoff", text=brief.text,
                    source="handoff", written_at=brief.written_at or None,
                    scope="shared", tag="brief")

    def newest(self, agent: str) -> float | None:
        path = _brief_path(self._dir, agent)
        try:
            return path.stat().st_mtime
        except OSError:
            return None
