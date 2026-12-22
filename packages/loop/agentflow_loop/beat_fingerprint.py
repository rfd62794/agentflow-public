"""Fingerprint + acked pending-change store for `beat-digest`
(Beat_Digest_Escalate_On_Change_Directive).

`beat_digest.digest` consumes its own baseline: once a change prints, the next
digest says NOTHING NEW whether a model beat saw it or not. The
`beat-fingerprint.json` pending store accumulates every printed change until
`beat-digest --ack` clears it, and fingerprint() names the set stably.

`--needs-model` prints the normal digest output and exits 1 = run the model
beat (pending items, a first run or an unreadable store - any doubt means
run) / 0 = skip, plus a `fingerprint: <fp>` line on exit 1. With `--since` it
is a peek: the store is untouched and the exit code follows the digest alone.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

STATE_FILE = "beat-fingerprint.json"


def fingerprint(sources: dict, unknown: list) -> str:
    """sha256[:16] of the change set as canonical JSON - order-independent."""
    canon = {"sources": {str(name): sorted(str(line) for line in lines)
                         for name, lines in (sources or {}).items()},
             "unknown": sorted(str(name) for name in (unknown or []))}
    blob = json.dumps(canon, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _path(settings) -> Path:
    return Path(settings.state_dir) / STATE_FILE


def _read(settings) -> dict | None:
    """Stored {"acked", "pending"}; {} when missing, None when corrupt."""
    try:
        data = json.loads(_path(settings).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(settings, store: dict) -> None:
    path = _path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _pending(store: dict | None) -> dict:
    """Pending normalised: {name: sorted unique lines} + sorted unique unknown;
    a missing or malformed pending reads as empty."""
    raw = (store or {}).get("pending")
    sources = raw.get("sources") if isinstance(raw, dict) else None
    unknown = raw.get("unknown") if isinstance(raw, dict) else None
    sources = sources if isinstance(sources, dict) else {}
    unknown = unknown if isinstance(unknown, list) else []
    return {"sources": {str(n): sorted({str(x) for x in lines})
                        for n, lines in sources.items()
                        if isinstance(lines, list) and lines},
            "unknown": sorted({str(u) for u in unknown})}


def _merge(pending: dict, sources: dict, unknown: list) -> dict:
    """Union a digest's non-empty source lines and unknown names into pending."""
    merged = {name: set(lines) for name, lines in pending["sources"].items()}
    for name, lines in (sources or {}).items():
        if lines:
            merged.setdefault(str(name), set()).update(str(x) for x in lines)
    return {"sources": {n: sorted(s) for n, s in merged.items()},
            "unknown": sorted(set(pending["unknown"])
                              | {str(u) for u in (unknown or [])})}


def _needs(store: dict | None, pending: dict, first_run: bool) -> bool:
    """Fail open: corrupt store, first-run digest or any pending item -> run."""
    if store is None:
        return True
    return bool(first_run or pending["sources"] or pending["unknown"])


def ack(settings) -> str:
    """Acknowledge pending: store its fingerprint, clear it, return the fp."""
    pending = _pending(_read(settings))
    fp = fingerprint(pending["sources"], pending["unknown"])
    _write(settings, {"acked": fp, "pending": {"sources": {}, "unknown": []}})
    return fp


def add_flags(p) -> None:
    """The two beat-digest flags this module owns."""
    p.add_argument("--needs-model", action="store_true",
                   help="exit 1 when unacknowledged change says the model beat "
                        "should run, 0 when nothing moved since the last --ack")
    p.add_argument("--ack", action="store_true",
                   help="mark the pending change set acknowledged and clear it "
                        "(prints 'acked <fp>', exit 0)")


def main(settings, args, *, seams=None) -> int:
    """The --ack / --needs-model half of beat-digest dispatch."""
    if getattr(args, "ack", False):
        print(f"acked {ack(settings)}")
        return 0
    since = getattr(args, "since", None)
    try:
        override = datetime.fromisoformat(since) if since else None
    except ValueError:
        print(f"beat-digest: --since {since!r} is not an ISO timestamp")
        return 2
    from agentflow_loop import beat_digest
    result = beat_digest.digest(settings, seams=seams, since=override)
    if getattr(args, "json", False):
        print(json.dumps({"nothing_new": result["nothing_new"],
                          "sources": result["sources"],
                          "unknown": result["unknown"]}, indent=1))
    else:
        print("\n".join(result["lines"]))
    if override is not None:                     # a peek never touches the store
        needs = not result["nothing_new"]
        fp = fingerprint(result["sources"], result["unknown"])
    else:
        store = _read(settings)
        pending = _merge(_pending(store), result["sources"], result["unknown"])
        _write(settings, {"acked": str((store or {}).get("acked") or ""),
                          "pending": pending})
        needs = _needs(store, pending, bool(result["first_run"]))
        fp = fingerprint(pending["sources"], pending["unknown"])
    if needs:
        print(f"fingerprint: {fp}")
        return 1
    return 0
