"""The `devin_store` janitor kind: watch Devin CLI's sessions.db
(AgentFlow_Devin_Store_Janitor_Directive). Read-only watch at warn_gib; a
crash-safe slim-copy swap at act_gib - retention inside the copy only, never
an in-place delete, the live store opened `mode=ro` everywhere but the swap's
own backup-API read. Any hold-check doubt defers the swap."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import closing, suppress
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import devin_store_hold as hold
from agentflow_loop import devin_store_slim as slim

KIND = "devin_store"
GIB = 1024 ** 3
#: The baseline's table list; absent ones report None, timeouts "unknown".
TABLES = ("sessions", "message_nodes", "tool_call_state", "subagent_heads",
          "rendered_commits", "prompt_history", "app_state",
          "refinery_schema_history", "sqlite_sequence")
DEFAULT_WARN_GIB, DEFAULT_ACT_GIB = 3.0, 8.0
DEFAULT_KEEP_LATEST = 100_000
DEFAULT_MESSAGE_KEEP_HOURS = 48.0
DEFAULT_SESSION_IDLE_DAYS = 7.0
DEFAULT_CHAT_MESSAGE_MAX_BYTES = 20_000
DEFAULT_BACKUP_GRACE_HOURS = 24.0
ROW_TIMEOUT_S = 5.0
RUN_LOCK_NAME = hold.RUN_LOCK_NAME


def _num(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def config(settings) -> dict:
    """[janitor.devin_store] thresholds and retention. The kind is report-only
    unless the install explicitly opts in with `[janitor] devin_store = "act"`
    or `mode = "act"` inside the table."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    sec_raw = get(KIND, {})
    mode = "report"
    if isinstance(sec_raw, str):
        mode, sec = sec_raw.strip().lower(), {}
    else:
        sec = dict(sec_raw) if isinstance(sec_raw, dict) else {}
        mode = str(sec.get("mode") or mode).strip().lower()
    warn = _num(sec.get("warn_gib"), DEFAULT_WARN_GIB)
    act = max(_num(sec.get("act_gib"), DEFAULT_ACT_GIB), warn)
    keep = int(_num(sec.get("tool_call_state_keep_latest"), DEFAULT_KEEP_LATEST))
    keep_hours = _num(sec.get("message_keep_hours"), DEFAULT_MESSAGE_KEEP_HOURS)
    idle_days = _num(sec.get("session_idle_days"), DEFAULT_SESSION_IDLE_DAYS)
    max_chat = int(_num(sec.get("chat_message_max_bytes"),
                        DEFAULT_CHAT_MESSAGE_MAX_BYTES))
    grace = _num(sec.get("backup_grace_hours"), DEFAULT_BACKUP_GRACE_HOURS)
    margin = int(_num(sec.get("free_margin_bytes"), GIB))
    return {"db_path": sec.get("db_path") or None, "mode": mode,
            "warn_bytes": int(warn * GIB), "act_bytes": int(act * GIB),
            "keep_latest": keep if keep > 0 else DEFAULT_KEEP_LATEST,
            "message_keep_hours": keep_hours if keep_hours > 0
            else DEFAULT_MESSAGE_KEEP_HOURS,
            "session_idle_days": idle_days if idle_days > 0
            else DEFAULT_SESSION_IDLE_DAYS,
            "chat_message_max_bytes": max_chat if max_chat > 0
            else DEFAULT_CHAT_MESSAGE_MAX_BYTES,
            "backup_grace_hours": grace if grace > 0
            else DEFAULT_BACKUP_GRACE_HOURS,
            "free_margin_bytes": margin if margin >= 0 else GIB}


def default_db_path() -> Path:
    appdata = os.environ.get("APPDATA")
    return (Path(appdata) if appdata else Path.home() / ".config") \
        / "devin" / "cli" / "sessions.db"


def extra_seams() -> dict:
    """The store-path seam; omitting it leaves the kind inert."""
    return {"devin_store_path": default_db_path}


def inspect(path, seam) -> dict:
    """{size_bytes, free_gb, page_count, freelist_count, tables} for `path`,
    opened `file:...?mode=ro`; count(*) runs under seam.row_timeout_s."""
    path = Path(path)
    report = {"size_bytes": 0, "free_gb": None, "page_count": None,
              "freelist_count": None, "tables": {}}

    def _count(con, table: str, budget: float):
        """count(*) bounded by `budget` seconds: a watchdog thread interrupts
        the connection on expiry (the progress handler never fires for the
        count(*) plan). "unknown" on timeout, never raises."""
        if budget <= 0:
            return "unknown"
        stop = threading.Event()

        def _boom():
            stop.wait(budget)
            if not stop.is_set():
                with suppress(sqlite3.Error):
                    con.interrupt()

        timer = threading.Thread(target=_boom, daemon=True)
        timer.start()
        try:
            return int(con.execute(f'select count(*) from "{table}"')
                       .fetchone()[0])
        except sqlite3.Error:
            return "unknown"
        finally:
            stop.set()
            timer.join(timeout=0.2)

    with suppress(Exception):
        report["size_bytes"] = path.stat().st_size
        report["free_gb"] = seam.free_gb(path.drive or "")
    if not path.is_file():
        return report
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return report
    with closing(con), suppress(sqlite3.Error):
        existing = {r[0] for r in con.execute(
            "select name from sqlite_master where type='table'")}
        for pragma in ("page_count", "freelist_count"):
            with suppress(sqlite3.Error):
                report[pragma] = con.execute(f"pragma {pragma}").fetchone()[0]
        budget = _num(getattr(seam, "row_timeout_s", None), ROW_TIMEOUT_S)
        report["tables"] = {t: (_count(con, t, budget) if t in existing
                                else None) for t in TABLES}
    return report


def tier(report: dict, cfg: dict) -> str:
    """ok | warn | act on size_bytes against the configured GiB bounds."""
    size = report.get("size_bytes") or 0
    if size >= cfg["act_bytes"]:
        return "act"
    if size >= cfg["warn_bytes"]:
        return "warn"
    return "ok"


def _hold_reason(path: Path, seams) -> str | None:
    """The holder probe, kept behind this module's historical private name."""
    return hold.hold_reason(path, seams)


def _apply_retention(con, cfg: dict, now=None) -> dict:
    """Compatibility wrapper for the copy-only retention implementation."""
    return slim.apply_retention(con, cfg, now)


def swap(path, cfg: dict, seams, now=None) -> dict:
    """The act tier: build a slim copy, verify it, back up the original with
    a time-stamped name, then os.replace. The live store is never updated."""
    merged = {"keep_latest": DEFAULT_KEEP_LATEST,
              "message_keep_hours": DEFAULT_MESSAGE_KEEP_HOURS,
              "session_idle_days": DEFAULT_SESSION_IDLE_DAYS,
              "chat_message_max_bytes": DEFAULT_CHAT_MESSAGE_MAX_BYTES,
              "backup_grace_hours": DEFAULT_BACKUP_GRACE_HOURS,
              "free_margin_bytes": GIB, **cfg}
    return slim.swap(path, merged, seams, _hold_reason, now)


def _acquire_run_lock(settings, seams):
    return hold.acquire_run_lock(settings, seams)


def _release_run_lock(lock) -> None:
    hold.release_run_lock(lock)


def _send_act_mail(settings, seams, text: str, topic: str) -> None:
    send = getattr(seams, "send_mail", None)
    if send is None:
        return
    with suppress(Exception):
        from agentflow_loop import hardware_alerts
        send(settings, hardware_alerts._overseer_actor(settings) or "all",
             text, topic)


def devin_store(settings, now, seams, out, ctx) -> None:
    """One pass: inspect read-only, tier on size, warn-mail once a day, and
    slim-copy swap only when the install explicitly opts into act mode."""
    from agentflow_loop import disk_guard, disk_pressure as dp
    cfg = config(settings)
    path_seam = getattr(seams, "devin_store_path", None)
    if cfg.get("db_path"):
        path = Path(cfg["db_path"])
    elif path_seam is not None:
        try:
            path = Path(path_seam())
        except Exception:                                                # noqa: BLE001
            out["errors"].append(f"{KIND}: store path seam failed")
            return
    else:
        return                          # no seam scoped the store - inert
    if not path.exists():
        out["skipped"].append(f"{KIND}: {path} absent")
        return
    reader = getattr(seams, "disk_free_gb", None)
    seam = SimpleNamespace(
        free_gb=(lambda v: dp.free_gb(v, reader)) if reader is not None
        else (lambda v: None), row_timeout_s=ROW_TIMEOUT_S)
    report = inspect(path, seam)
    t = tier(report, cfg)
    gib = lambda b: f"{(b or 0) / GIB:.1f}GiB"
    size = report.get("size_bytes") or 0
    if cfg["mode"] == "act" and not ctx["dry_run"]:
        for row in slim.cleanup_old_backups(path, cfg, now):
            out["reported"].append(
                f"{KIND}: removed expired backup {row['backup']} "
                f"({gib(row['bytes'])})")
            if ctx["log"]:
                _send_act_mail(
                    settings, seams,
                    f"devin_store janitor: removed expired backup {row['backup']} "
                    f"({gib(row['bytes'])}) after the replacement store was used",
                    "devin-store-backup-cleanup")
    if t == "ok":
        return
    if t == "warn":
        out["reported"].append(
            f"{KIND}: {path.name} {gib(size)} >= warn {gib(cfg['warn_bytes'])}")
        if ctx["log"] and not ctx["dry_run"]:
            disk_guard._mail_once(
                settings, "warn",
                f"devin_store warn: {path} is {gib(size)} "
                f"(warn {gib(cfg['warn_bytes'])}, act {gib(cfg['act_bytes'])})",
                "devin-store-warn", now, seams,
                cooldown_min=1440.0, state_name="devin_store_mail.json")
        return
    if ctx["dry_run"] or cfg["mode"] != "act":
        why = "--dry-run" if ctx["dry_run"] \
            else 'report-only default; set [janitor] devin_store = "act" to act'
        out["reported"].append(
            f"{KIND}: would swap {path.name} ({gib(size)} >= act "
            f"{gib(cfg['act_bytes'])}; {why})")
        return
    lock, lock_reason = _acquire_run_lock(settings, seams)
    if lock_reason:
        out["skipped"].append(f"{KIND}: swap deferred - {lock_reason}")
        return
    try:
        result = swap(path, cfg, seams, now)
    finally:
        _release_run_lock(lock)
    if not result.get("swapped"):
        held = str(result.get("held") or "unknown hold")
        out["skipped"].append(f"{KIND}: swap deferred - {held}")
        if ctx["log"] and ("free-space precheck" in held or "stale" in held):
            disk_guard._mail_once(
                settings, "swap-hold",
                f"devin_store janitor swap deferred for {path}: {held}",
                "devin-store-swap-hold", now, seams,
                cooldown_min=1440.0, state_name="devin_store_mail.json")
        return
    out["reported"].append(
        f"{KIND}: swapped {path.name} {gib(result['before_bytes'])} -> "
        f"{gib(result['after_bytes'])}; backup {result['backup']}")
    if ctx["log"]:
        retention = result.get("retention") or {}
        _send_act_mail(
            settings, seams,
            f"devin_store janitor: swapped {path}: "
            f"{gib(result['before_bytes'])} -> {gib(result['after_bytes'])} "
            f"(freed {gib(result['freed_bytes'])}); backup {result['backup']}; "
            f"retention {json.dumps(retention, sort_keys=True)}",
            "devin-store-swap")
