"""Employee records: the front door's lease + heartbeat registry under state_dir.

This is deliberately the same shape of machinery as the harness's other leases:
a small atomic JSON record, a freshness rule read by status surfaces, and a
reaper that removes stale records rather than ever trusting or blocking on
them. It stores identifiers and metadata only - never credential values.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DIRNAME = "employees"
STALE_AFTER_S = 15 * 60
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Employee:
    kind: str
    pid: int
    console: str
    lanes: tuple[str, ...]
    model: str
    started_at: str
    heartbeat_at: str
    proc_started: float | None = None
    persona: str = ""
    skill: str = ""
    sandbox_profile: str = ""
    path: Path | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(at: datetime | None = None) -> str:
    return (at or _utcnow()).isoformat(timespec="seconds")


def _parse_time(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError, OSError):
        return None


def employees_dir(state_dir: Path) -> Path:
    return Path(state_dir) / DIRNAME


def record_path(state_dir: Path, kind: str, pid: int, lease_id: str = "") -> Path:
    safe = _SAFE_NAME.sub("-", str(kind).strip()).strip(".-") or "employee"
    suffix = _SAFE_NAME.sub("-", str(lease_id).strip()).strip(".-") or str(int(pid))
    return employees_dir(state_dir) / f"{safe}-{suffix}.json"


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_record(state_dir: Path, *, kind: str, pid: int, console: str, lanes,
                 model: str, proc_started: float | None = None, persona: str = "",
                 skill: str = "", sandbox_profile: str = "", lease_id: str = "",
                 now: datetime | None = None) -> Path:
    """Write the launch lease. Heartbeat starts at launch time; loop hooks refresh it."""
    stamp = _stamp(now)
    path = record_path(state_dir, kind, pid, lease_id)
    lease = lease_id or f"{kind}-{int(pid)}"
    _atomic_write(path, {
        "version": 1,
        "lease": lease,
        "lease_id": lease,
        "kind": kind,
        "pid": int(pid),
        "console": console,
        "console_anchor": console,
        "lanes": [str(x) for x in lanes],
        "model": model,
        "started_at": stamp,
        "heartbeat": stamp,
        "heartbeat_at": stamp,
        "proc_started": proc_started,
        "persona": persona,
        "skill": skill,
        "sandbox_profile": sandbox_profile,
    })
    return path


def refresh_heartbeat(path: Path, *, now: datetime | None = None) -> bool:
    """Update one employee record's heartbeat; False when the record is gone/unreadable."""
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    payload["heartbeat_at"] = _stamp(now)
    payload["heartbeat"] = payload["heartbeat_at"]
    try:
        _atomic_write(path, payload)
    except OSError:
        return False
    return True


def _employee(path: Path) -> Employee | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    kind = str(data.get("kind") or "").strip()
    if not kind or pid <= 0:
        return None
    lanes = data.get("lanes") if isinstance(data.get("lanes"), list) else []
    try:
        proc_started = float(data["proc_started"]) if data.get("proc_started") is not None else None
    except (TypeError, ValueError):
        proc_started = None
    return Employee(kind=kind, pid=pid,
                    console=str(data.get("console") or data.get("console_anchor") or ""),
                    lanes=tuple(str(x) for x in lanes), model=str(data.get("model") or ""),
                    started_at=str(data.get("started_at") or ""),
                    heartbeat_at=str(data.get("heartbeat_at") or data.get("heartbeat") or ""),
                    proc_started=proc_started,
                    persona=str(data.get("persona") or ""),
                    skill=str(data.get("skill") or ""),
                    sandbox_profile=str(data.get("sandbox_profile") or ""),
                    path=path)


def list_records(state_dir: Path) -> list[Employee]:
    """Every readable employee lease, malformed ones ignored."""
    root = employees_dir(state_dir)
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return []
    return [e for e in (_employee(p) for p in paths) if e is not None]


def live(employee: Employee, pid_alive, *, now: datetime | None = None,
         stale_after_s: int = STALE_AFTER_S) -> bool:
    """A live lease means a live original process AND a fresh heartbeat."""
    try:
        alive = bool(pid_alive(employee.pid, employee.proc_started))
    except TypeError:
        alive = bool(pid_alive(employee.pid))
    if not alive:
        return False
    hb = _parse_time(employee.heartbeat_at)
    if hb is None:
        return False
    now_ts = (now or _utcnow()).timestamp()
    return now_ts - hb <= stale_after_s


def age_s(iso_time: str, *, now: datetime | None = None) -> float | None:
    ts = _parse_time(iso_time)
    if ts is None:
        return None
    return max(0.0, (now or _utcnow()).timestamp() - ts)


def prune_stale(state_dir: Path, pid_alive, *, kind: str | None = None,
                now: datetime | None = None,
                stale_after_s: int = STALE_AFTER_S) -> list[Employee]:
    """Remove stale leases (dead original pid or expired heartbeat) and return them.

    The live path never deletes a healthy employee: launch, doctor, dead-agents
    and janitors all share this one freshness rule, so a recycled pid or quiet
    loop can never block a fresh launch.
    """
    stale = []
    for emp in list_records(state_dir):
        if kind is not None and emp.kind.lower() != kind.lower():
            continue
        if live(emp, pid_alive, now=now, stale_after_s=stale_after_s):
            continue
        stale.append(emp)
        try:
            if emp.path is not None:
                emp.path.unlink(missing_ok=True)
        except OSError:
            pass
    return stale


def status_rows(state_dir: Path, pid_alive, *, now: datetime | None = None) -> list[dict]:
    rows = []
    for emp in list_records(state_dir):
        rows.append({"kind": emp.kind, "pid": emp.pid, "console": emp.console,
                     "console_anchor": emp.console,
                     "lanes": list(emp.lanes), "model": emp.model,
                     "persona": emp.persona, "skill": emp.skill,
                     "sandbox_profile": emp.sandbox_profile,
                     "started_at": emp.started_at, "heartbeat_at": emp.heartbeat_at,
                     "heartbeat_age_s": age_s(emp.heartbeat_at, now=now),
                     "live": live(emp, pid_alive, now=now)})
    return rows


def _fmt_age(seconds) -> str:
    if seconds is None:
        return "unknown"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m ago"


def render_rows(rows: list[dict]) -> list[str]:
    """One display line per employee: kind, pid, model, lanes and heartbeat."""
    out = []
    for row in rows:
        lanes = ",".join(row.get("lanes") or []) or "none"
        state = "live" if row.get("live") else "stale"
        console = row.get("console") or "unanchored"
        out.append(f"employee {row.get('kind')}: pid {row.get('pid')} · "
                   f"console {console} · "
                   f"model {row.get('model') or 'provider-default'} · lanes {lanes} · "
                   f"heartbeat {_fmt_age(row.get('heartbeat_age_s'))} · {state}")
    return out
