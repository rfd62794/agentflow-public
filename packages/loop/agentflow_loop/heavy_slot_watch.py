"""The heavy-test slot watchdog: `agentflow doctor` sees a monopolising holder.

The slot's `.info` sidecar (os_file_lock.info_path on each
heavy_test_slot.slot_path) already records {pid, at, verb} for every holder;
nothing read it, so pid 16228 held the one machine-wide slot all of
2026-11-15/16 invisible. doctor_checks turns a long hold into a warning row
naming the holder's pid, its verb, and - when the verb maps to a live ledger
request (open or claimed) - how long that request has waited.

Read-only on purpose: the lock primitive, the acquire loop and the `.info`
writer are untouched, and a missing or half-written sidecar is skipped, never
an error (same advisory posture as heavy_test_slot._holder).

    [verify.heavy_slot]
    hold_warn_s = 5400    # a live holder older than this warns (default 90m)
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from agentflow_loop import heavy_test_slot, os_file_lock

DEFAULT_HOLD_WARN_S = 90 * 60                 # 90 min - 2x the 45m wait bound


def hold_warn_s(settings) -> float:
    """[verify.heavy_slot] hold_warn_s; defaults on anything unreadable."""
    raw = getattr(settings, "verify", None)
    cfg = raw.get("heavy_slot") if isinstance(raw, dict) else None
    cfg = cfg if isinstance(cfg, dict) else {}
    try:
        return float(cfg.get("hold_warn_s", DEFAULT_HOLD_WARN_S))
    except (TypeError, ValueError):
        return float(DEFAULT_HOLD_WARN_S)


def _request_age(settings, repo: str, branch: str, now_ts: float) -> str | None:
    """"vr-... filed 12.0d ago" for the oldest still-live ledger request on
    (repo, branch) - open or claimed; None when none matches or the ledger
    cannot be read (the row then simply omits the age, never raises)."""
    try:
        from agentflow_loop import verify_lane
        from agentflow_loop.verify_ledger import _fold
        from agentflow_loop.verify_lane_expiry import _origin
        ledger = verify_lane.default_ledger(settings)
        if ledger is None:
            return None
        best = None
        for slot in _fold(ledger.read()).values():
            req = slot.get("request") or {}
            if (str(req.get("repo") or "") != repo
                    or str(req.get("branch") or "") != branch
                    or any(k in slot for k in ("result", "unclaimed", "requeued"))):
                continue
            try:
                at = _parse_at(_origin(req))
            except (TypeError, ValueError, OverflowError):
                continue
            if best is None or at < best[0]:
                best = (at, str(req.get("id") or ""))
        if best is None:
            return None
        age = max(0.0, now_ts - best[0])
        unit = f"{age / 86400:.1f}d" if age >= 86400 \
            else f"{age / 3600:.1f}h" if age >= 3600 else f"{int(age // 60)}m"
        return f"request {best[1]} filed {unit} ago"
    except Exception:                                            # noqa: BLE001
        return None


def _parse_at(at) -> float:
    from datetime import datetime, timezone
    then = datetime.fromisoformat(str(at))
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return then.timestamp()


def doctor_checks(settings, *, now=None, pid_alive=None) -> list[tuple[bool, str]]:
    """One warning row per slot held past hold_warn_s by a LIVE pid."""
    enabled, slots, _wait = heavy_test_slot.config_of(settings)
    sd = getattr(settings, "state_dir", None)
    if not enabled or not sd:
        return []
    now_ts = float(now() if callable(now) else
                   (now if now is not None else time.time()))
    if pid_alive is None:
        try:
            from directive_queue_mcp import runner
            pid_alive = runner.pid_alive
        except Exception:                                        # noqa: BLE001
            def pid_alive(_pid):                    # unprovable reads as alive
                return True
    warn_s = hold_warn_s(settings)
    out = []
    for i in range(slots):
        try:
            info = json.loads(os_file_lock.info_path(
                heavy_test_slot.slot_path(Path(sd), i)).read_text(
                    encoding="utf-8"))
            pid = int(info["pid"])
            age = now_ts - float(info["at"])
        except (OSError, ValueError, TypeError, KeyError):
            continue                          # gone, mid-write or malformed
        if age <= warn_s or not pid_alive(pid):
            continue
        verb = str(info.get("verb") or "a test suite")
        row = f"heavy test slot held {int(age // 60)}m by pid {pid} ({verb})"
        parts = verb.split(None, 2)
        if len(parts) == 3 and parts[0] == "verify":
            age_text = _request_age(settings, parts[1], parts[2], now_ts)
            if age_text:
                row += f"; {age_text}"
        out.append((False, row))
    return out
