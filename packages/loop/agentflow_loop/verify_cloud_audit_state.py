"""Audit state files, corruption checks, and circuit breaker for cloud verify."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

KEY_FILE = "verify-cloud-audit.key"
STATE_FILE = "verify-cloud-audit.json"
DIVERGENCE_FILE = "verify-cloud-divergences.jsonl"
BREAKER_FILE = "verify-cloud.off"


def now_iso(now=None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _create_key(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    key = os.urandom(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    return key


def ensure_state(state_dir, *, now=None) -> tuple[bool, str, bytes | None, dict | None]:
    """Validate existing audit files (never recreate corrupt ones) or create
    absent key + burn-in marker on first use."""
    if not state_dir:
        return False, "audit state_dir unavailable", None, None
    sd = Path(state_dir)
    if (sd / BREAKER_FILE).exists():
        return False, "cloud circuit breaker tripped (verify-cloud.off)", None, None
    div_path = sd / DIVERGENCE_FILE
    if div_path.exists():
        try:
            for ln in div_path.read_text(encoding="utf-8").splitlines():
                if ln.strip() and not isinstance(json.loads(ln), dict):
                    return False, "audit divergence log corrupt or unreadable", None, None
        except (OSError, ValueError):
            return False, "audit divergence log corrupt or unreadable", None, None
    key_path, st_path = sd / KEY_FILE, sd / STATE_FILE
    if key_path.exists():
        try:
            key = key_path.read_bytes()
        except OSError:
            return False, "audit key corrupt or unreadable", None, None
        if len(key) != 32:
            return False, "audit key corrupt or unreadable", None, None
    else:
        try:
            key = _create_key(key_path)
        except OSError:
            return False, "audit key could not be created", None, None
    if st_path.exists():
        try:
            state = json.loads(st_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, "audit state corrupt or unreadable", None, None
        if not isinstance(state, dict) or not isinstance(state.get("first_enabled_at"), str):
            return False, "audit state corrupt or unreadable", None, None
        try:
            datetime.fromisoformat(state["first_enabled_at"])
            agr, div = state.get("agreements", 0), state.get("divergences", 0)
            if isinstance(agr, bool) or isinstance(div, bool) or int(agr) < 0 or int(div) < 0:
                return False, "audit state corrupt or unreadable", None, None
        except (ValueError, TypeError):
            return False, "audit state corrupt or unreadable", None, None
    else:
        state = {"first_enabled_at": now_iso(now), "agreements": 0,
                 "divergences": 0, "audited": {}}
        try:
            sd.mkdir(parents=True, exist_ok=True)
            write_json(st_path, state)
        except OSError:
            return False, "audit state could not be created", None, None
    return True, "", key, state


def _mail_overseers(settings, text: str, mail=None) -> None:
    send = mail
    recipients: list[str] = []
    try:
        from agentflow_loop import power
        recipients = sorted(power._own_overseers(settings))
    except Exception:                                                # noqa: BLE001
        recipients = []
    if not recipients:
        recipients = ["overseers"]
    if send is None:
        try:
            from agentflow_loop.verify_lane_requests import _config_env, _mailer
            send = _mailer(_config_env(settings))
        except Exception:                                            # noqa: BLE001
            return
    for to in recipients:
        try:
            send(to, "alert", text)
        except Exception:                                            # noqa: BLE001
            pass


def trip_breaker(settings, reason: str, *, mail=None, now=None) -> Path | None:
    """Write `<state_dir>/verify-cloud.off` and mail overseers."""
    sd = getattr(settings, "state_dir", None)
    off = None
    if sd:
        off = Path(sd) / BREAKER_FILE
        try:
            off.parent.mkdir(parents=True, exist_ok=True)
            write_json(off, {"at": now_iso(now), "reason": reason})
        except OSError:
            pass
    _mail_overseers(settings, f"verify-cloud circuit breaker tripped: {reason}", mail=mail)
    return off


def trip_if_cloud(settings, evidence_tier: str, *, repo: str = "", branch: str = "",
                  head: str = "", detail: str = "", mail=None, now=None) -> bool:
    """Trip the circuit breaker if a `ledger-cloud` merge failed post-merge re-verify."""
    if evidence_tier != "ledger-cloud":
        return False
    trip_breaker(settings, f"red post-merge re-verify for {repo}/{branch}@{head[:12]}: {detail}",
                 mail=mail, now=now)
    return True
