"""The proposals ledger (spec 7): `<state_dir>/context/proposals.jsonl`,
append-only - agents never write memory, they propose, and no line is ever
edited or removed. A correction is a new proposal whose `supersedes` names
the old id; `status` is derived on read from the later records, not stored
by editing.

On write: secret scan (a hit refuses with the pattern NAME, never the
value), de-dup by a normalised-text hash against live proposals, size cap.
Promotion into memory or standing rules is Robert's - there is no promotion
code in v1."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import redact
from .types import Proposal

PROPOSALS_FILE = "proposals.jsonl"
PROPOSAL_MAX_CHARS = 4000


def proposals_path(state_dir: Path) -> Path:
    return Path(state_dir) / "context" / PROPOSALS_FILE


def _norm_hash(text: str) -> str:
    normalised = " ".join((text or "").lower().split())
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def _read_all(state_dir: Path) -> list[dict]:
    try:
        lines = proposals_path(state_dir).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def live(state_dir: Path, *, now_iso: str) -> list[Proposal]:
    """All proposals with status derived on read: `superseded` when a later
    line's `supersedes` names its id, `expired` past `expires_at`, else
    `proposed`. Nothing is edited or removed."""
    records = _read_all(state_dir)
    superseded = {r.get("supersedes") for r in records if r.get("supersedes")}
    out = []
    for r in records:
        status = "proposed"
        if r.get("id") in superseded:
            status = "superseded"
        elif r.get("expires_at") and str(r["expires_at"]) <= now_iso:
            status = "expired"
        out.append(Proposal(
            id=str(r.get("id") or ""), scope=str(r.get("scope") or ""),
            text=str(r.get("text") or ""), source=str(r.get("source") or ""),
            supersedes=r.get("supersedes"),
            written_at=str(r.get("written_at") or ""),
            expires_at=r.get("expires_at"), status=status))
    return out


def propose(state_dir: Path, *, scope: str, text: str, source: str,
            supersedes: str | None = None, expires_at: str | None = None,
            clock, memory=None) -> tuple[Proposal | None, str | None]:
    """Append one proposal. Returns (proposal, None) or (None, refusal) - the
    refusal names the gate that fired and a secret scan names the pattern,
    never the value. `memory`, when given, de-dups against existing memory
    keys too (read-only)."""
    hits = redact.scan(text or "")
    if hits:
        return None, f"refused: secret-shaped text ({hits[0].pattern})"
    text = (text or "").strip()
    if not text:
        return None, "refused: empty text"
    if len(text) > PROPOSAL_MAX_CHARS:
        return None, (f"refused: over the {PROPOSAL_MAX_CHARS}-char cap "
                      f"({len(text)})")
    now_iso = clock.now_iso()
    digest = _norm_hash(text)
    for existing in live(state_dir, now_iso=now_iso):
        if existing.status != "proposed":       # only live proposals de-dup
            continue
        if _norm_hash(existing.text) == digest:
            return None, f"refused: duplicate of {existing.id}"
    pid = "prop-" + digest[:12]
    if memory is not None:
        try:
            if memory.get(pid) is not None:
                return None, f"refused: already in memory as {pid}"
        except Exception:                            # noqa: BLE001
            pass                                     # a dead store cannot dedup
    record = {"id": pid, "scope": str(scope or ""), "text": text,
              "source": str(source or ""), "supersedes": supersedes,
              "written_at": now_iso, "expires_at": expires_at,
              "status": "proposed"}
    path = proposals_path(state_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        return None, f"refused: could not append: {exc.__class__.__name__}"
    return Proposal(**record), None


def as_items(state_dir: Path, *, now_iso: str) -> list:
    """Live proposals as pack items - for a future section or inspection;
    expiry and supersede already applied by `live`."""
    from .types import Item
    return [Item(id=p.id, kind="proposal", text=p.text, source=p.source,
                 written_at=p.written_at, scope=p.scope, tag="proposal",
                 expires_at=p.expires_at)
            for p in live(state_dir, now_iso=now_iso)
            if p.status == "proposed"]
