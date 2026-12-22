"""The beat ledger: `<state_dir>/beat-ledger.jsonl`, one append-only JSON line
per overseer beat (Deterministic_Overseer_P0_Measure). Phase 0 measures - it
changes no beat behaviour: `record` never raises, never retries, and every hook
caller wraps it so a ledger error cannot alter a verb's output or exit code.

`tokens` is the session's context size - what a turn re-reads - from the same
`context-latest.json` sidecar the statusline reads; it is not billed spend.
The one-line `action` is clipped and token-scrubbed: callers pass ids and
counts, never message text.

Layering: this module and `beat_ledger_summary` import nothing from the CLI;
the CLI and the hook edits import them, never the reverse.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentflow_loop import ledgers

LEDGER_FILE = "beat-ledger.jsonl"
_STAMP_FILE = "beat-ledger-rotate.stamp"

KINDS = ("digest-empty", "action", "mail", "pr", "review", "other")
SOURCES = ("beat", "beat-report", "news-hook", "overseer")

_ACTION_CAP = 160
_DEFAULT_RETENTION_DAYS = 30
_ROTATE_INTERVAL_S = 24 * 3600


def _cfg(cfg) -> dict:
    """[beat_ledger] from agentflow.toml - a plain dict on Settings like
    settings.janitor. Absent section -> enabled, 30-day retention."""
    raw = cfg if cfg is not None else {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    try:
        retention = int(get("retention_days", _DEFAULT_RETENTION_DAYS))
    except (TypeError, ValueError):
        retention = _DEFAULT_RETENTION_DAYS
    return {"enabled": bool(get("enabled", True)),
            "retention_days": max(retention, 1)}


def _scrub(action: str) -> str:
    """The one-line action, clipped to the cap with secrets masked first - a
    clipped tail must not smuggle a credential. scrub_text is the shared
    write-boundary pass; the clip comes after it, never before."""
    from agentflow_loop import scrub
    text = scrub.scrub_text(str(action).splitlines()[0] if action else "")
    return text[:_ACTION_CAP]


def _sidecar_tokens(state_dir) -> int | None:
    """The newest context-latest.json record's `context` - the size a model turn
    re-reads. None when the sidecar is missing or names no usable record."""
    try:
        data = json.loads((Path(state_dir) / "context-latest.json")
                        .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    newest, newest_ts = None, ""
    for rec in data.values():
        if not isinstance(rec, dict):
            continue
        try:
            ctx = int(rec.get("context") or 0)
        except (TypeError, ValueError):
            continue
        if ctx > 0 and str(rec.get("ts") or "") >= newest_ts:
            newest, newest_ts = ctx, str(rec.get("ts") or "")
    return newest


def _rotate_if_due(path: Path, retention_days: int, now: datetime) -> None:
    """Drop lines older than the retention window, at most once a day (the
    stamp file keeps the hot path a pure append). A corrupt line is skipped,
    never fatal."""
    stamp = path.with_name(_STAMP_FILE)
    try:
        if stamp.exists() and \
                now.timestamp() - stamp.stat().st_mtime < _ROTATE_INTERVAL_S:
            return
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(now.isoformat(), encoding="utf-8")
        if not path.exists():
            return
        cutoff = now - timedelta(days=retention_days)
        kept = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                ts = datetime.fromisoformat(json.loads(line).get("ts", ""))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff:
                    kept.append(line)
            except (ValueError, AttributeError):
                pass                                     # corrupt: dropped
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass                                         # rotation is best-effort


def record(state_dir, kind: str, *, source: str, model_turn: bool,
           trigger=None, action: str = "", tokens=None, now=None, cfg=None,
           cadence: dict | None = None) -> None:
    """Append one ledger line. Never raises: an unwritable dir, a bad value or
    a config hiccup all land on the floor, because the beat that just ran is
    the thing that matters, not its measurement.

    `cadence` is the adaptive-wait's optional object (`streak`, `wait_min`,
    `digest_s`, `reported`) - `beat-next` is its only writer; lines without it
    read as "no cadence data"."""
    try:
        c = _cfg(cfg)
        if not c["enabled"]:
            return
        now = now or datetime.now().astimezone()
        record = {
            "ts": now.isoformat(timespec="seconds"),
            "kind": kind if kind in KINDS else "other",
            "source": source if source in SOURCES else str(source or "other"),
            "model_turn": bool(model_turn),
            "tokens": int(tokens) if tokens is not None
                      else _sidecar_tokens(state_dir),
            "trigger": str(trigger)[:40] if trigger else None,
            "action": _scrub(action)}
        if isinstance(cadence, dict):
            record["cadence"] = {
                k: cadence[k]
                for k in ("streak", "wait_min", "digest_s", "reported")
                if k in cadence}
        state_dir = Path(state_dir)
        path = state_dir / LEDGER_FILE
        ledgers.append(state_dir, "beat-ledger", record, now=now)
        _rotate_if_due(path, c["retention_days"], now)
    except Exception:                                                    # noqa: BLE001
        return
