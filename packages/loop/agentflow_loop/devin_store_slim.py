"""Slim-copy construction and verification for the Devin store janitor.

Everything here runs inside the sibling copy (or read-only against the live
store); the live sessions.db is never updated in place.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path

GIB = 1024 ** 3
MIN_ESTIMATE_BYTES = 64 * 1024 ** 2
TRUNC_MARK = "...[truncated by agentflow devin-store janitor]"
_BACKUP_RE = re.compile(r"\.pre-janitor-(\d{8}T\d{6}Z(?:-\d+)?)$")
_LEGACY_BACKUP_RE = re.compile(r"\.pre-janitor-(\d{4}-\d{2}-\d{2})$")


def _cols(con, table: str) -> list[str]:
    with suppress(sqlite3.Error):
        return [r[1] for r in con.execute(f'pragma table_info("{table}")')]
    return []


def _has_table(con, table: str) -> bool:
    with suppress(sqlite3.Error):
        return con.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (table,)).fetchone() is not None
    return False


def _scaled_cutoff(con, table: str, expr: str, cutoff_epoch_s: float) -> float:
    """`cutoff_epoch_s` in the column's own units (the real store uses seconds;
    the ms shape is accepted so a schema/provider drift fails safe)."""
    try:
        row = con.execute(f'select max({expr}) from "{table}"').fetchone()
        newest = float(row[0]) if row and row[0] is not None else 0.0
    except (sqlite3.Error, TypeError, ValueError):
        newest = 0.0
    return cutoff_epoch_s * 1000.0 if newest > 100_000_000_000 else cutoff_epoch_s


def _id_column(cols: list[str]) -> str | None:
    if "id" in cols:
        return "id"
    return next((c for c in cols if c.lower() in ("session_id", "key", "sid")), None)


def _session_column(cols: list[str]) -> str | None:
    if "session_id" in cols:
        return "session_id"
    return next((c for c in cols if "session" in c.lower()), None)


def _drop_idle_sessions(con, cfg: dict, now_ts: float) -> int:
    cols = _cols(con, "sessions")
    if not cols:
        return 0
    idle_s = float(cfg.get("session_idle_days", 7.0)) * 86400.0
    cutoff = now_ts - idle_s
    if "last_activity_at" in cols and "created_at" in cols:
        expr = 'coalesce("last_activity_at", "created_at")'
    elif "last_activity_at" in cols:
        expr = '"last_activity_at"'
    elif "created_at" in cols:
        expr = '"created_at"'
    else:
        return 0
    cutoff_native = _scaled_cutoff(con, "sessions", expr, cutoff)
    with suppress(sqlite3.Error):
        return con.execute(
            f'delete from "sessions" where {expr} is not null and {expr} < ?',
            (cutoff_native,)).rowcount or 0
    return 0


def _drop_orphan_rows(con) -> dict:
    out = {}
    scols = _cols(con, "sessions")
    pid = _id_column(scols)
    if not pid:
        return out
    for table in ("message_nodes", "tool_call_state"):
        cols = _cols(con, table)
        scol = _session_column(cols)
        if not scol:
            continue
        with suppress(sqlite3.Error):
            out[table + "_orphans"] = con.execute(
                f'delete from "{table}" where "{scol}" not in '
                f'(select "{pid}" from "sessions")').rowcount or 0
    return out


def _drop_old_messages(con, cfg: dict, now_ts: float) -> int:
    cols = _cols(con, "message_nodes")
    if "created_at" not in cols:
        return 0
    keep_s = float(cfg.get("message_keep_hours", 48.0)) * 3600.0
    cutoff = _scaled_cutoff(con, "message_nodes", '"created_at"', now_ts - keep_s)
    with suppress(sqlite3.Error):
        return con.execute(
            'delete from "message_nodes" where "created_at" is not null '
            'and "created_at" < ?', (cutoff,)).rowcount or 0
    return 0


def _byte_clip(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:max(0, limit)].decode("utf-8", "ignore")


def _clip_with_marker(text: str, limit: int) -> str:
    mark_len = len(TRUNC_MARK.encode("utf-8"))
    if limit <= mark_len:
        return _byte_clip(TRUNC_MARK, limit)
    return _byte_clip(text, limit - mark_len) + TRUNC_MARK


def _truncate_strings(value):
    if isinstance(value, str):
        return _clip_with_marker(value, 1024) \
            if len(value.encode("utf-8")) > 1024 else value
    if isinstance(value, list):
        return [_truncate_strings(v) for v in value]
    if isinstance(value, dict):
        return {k: _truncate_strings(v) for k, v in value.items()}
    return value


def _json_dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def truncate_chat_message(text: str, max_bytes: int) -> str:
    """A valid-JSON best-effort truncation under max_bytes, with a marker.

    Long strings inside the original shape are clipped first. If the shape
    itself is still too large, a small same-role/message_id shell replaces it;
    the fallback is still JSON, never a half JSON document.
    """
    raw_len = len(text.encode("utf-8"))
    if raw_len <= max_bytes:
        return text
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return _clip_with_marker(text, max_bytes)
    candidate = _json_dumps(_truncate_strings(obj))
    if len(candidate.encode("utf-8")) <= max_bytes:
        return candidate
    note = f"[{raw_len}-byte chat_message {TRUNC_MARK}]"
    shell = {}
    if isinstance(obj, dict):
        for key in ("message_id", "role", "content", "name", "tool_call_id"):
            if key in obj and key != "content":
                shell[key] = obj[key]
        shell["content"] = note
    else:
        shell = {"role": "assistant", "content": note}
    shell["agentflow_truncated"] = {"original_bytes": raw_len, "marker": TRUNC_MARK}
    candidate = _json_dumps(shell)
    overhead = len(candidate.encode("utf-8")) - len(note.encode("utf-8"))
    if len(candidate.encode("utf-8")) > max_bytes:
        shell["content"] = _clip_with_marker(note, max(0, max_bytes - overhead))
        candidate = _json_dumps(shell)
    if len(candidate.encode("utf-8")) > max_bytes:
        candidate = _json_dumps({"role": "assistant",
                                 "content": _clip_with_marker(note, max_bytes // 2)})
    return _byte_clip(candidate, max_bytes)


def _truncate_long_messages(con, max_bytes: int) -> int:
    if "chat_message" not in _cols(con, "message_nodes") or max_bytes <= 0:
        return 0
    changed = 0
    try:
        rowids = [r[0] for r in con.execute(
            'select rowid from "message_nodes" '
            'where length(cast("chat_message" as blob)) > ?', (max_bytes,))]
    except sqlite3.Error:
        return 0
    for rowid in rowids:
        try:
            row = con.execute(
                'select "chat_message" from "message_nodes" where rowid=?',
                (rowid,)).fetchone()
        except sqlite3.Error:
            continue
        text = row[0] if row else None
        if not isinstance(text, str) or len(text.encode("utf-8")) <= max_bytes:
            continue
        slim = truncate_chat_message(text, max_bytes)
        with suppress(sqlite3.Error):
            changed += con.execute(
                'update "message_nodes" set "chat_message"=? where rowid=?',
                (slim, rowid)).rowcount or 0
    return changed


def apply_retention(con, cfg: dict, now: datetime | None = None) -> dict:
    """Retention inside the slim copy only: sessions idle >7d go, their rows
    go, message history keeps only the last 48h, kept chat_message payloads
    are capped, and tool_call_state keeps its newest keep_latest rows."""
    now = now or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    out = {}
    dropped = _drop_idle_sessions(con, cfg, now_ts)
    if dropped:
        out["sessions_idle"] = dropped
    out.update({k: v for k, v in _drop_orphan_rows(con).items() if v})
    old_nodes = _drop_old_messages(con, cfg, now_ts)
    if old_nodes:
        out["message_nodes_old"] = old_nodes
    truncated = _truncate_long_messages(
        con, int(cfg.get("chat_message_max_bytes", 20_000)))
    if truncated:
        out["message_nodes_truncated"] = truncated
    if _cols(con, "tool_call_state"):
        keep = int(cfg.get("keep_latest", 100_000) or 100_000)
        with suppress(sqlite3.Error):       # WITHOUT ROWID or odd schema
            out["tool_call_state"] = con.execute(
                'delete from "tool_call_state" where rowid not in '
                '(select rowid from "tool_call_state" order by rowid desc '
                'limit ?)', (keep,)).rowcount or 0
    out.update({k: v for k, v in _drop_orphan_rows(con).items() if v})
    return out


def estimate_slim_bytes(con, cfg: dict, now: datetime | None = None) -> int:
    """A conservative post-retention size estimate from SQL payload lengths.

    It is deliberately floor-limited: sqlite page overhead, indexes and the
    tables this estimate does not model still occupy space.
    """
    now = now or datetime.now(timezone.utc)
    try:
        page_size = int(con.execute("pragma page_size").fetchone()[0])
        page_count = int(con.execute("pragma page_count").fetchone()[0])
    except (sqlite3.Error, TypeError, ValueError):
        return MIN_ESTIMATE_BYTES
    current = max(0, page_size * page_count)
    msg_total = msg_kept = 0
    mcols = _cols(con, "message_nodes")
    if "chat_message" in mcols:
        try:
            if "created_at" in mcols:
                keep_s = float(cfg.get("message_keep_hours", 48.0)) * 3600.0
                cutoff = _scaled_cutoff(con, "message_nodes", '"created_at"',
                                        now.timestamp() - keep_s)
                row = con.execute(
                    'select coalesce(sum(length(cast("chat_message" as blob))),0), '
                    'coalesce(sum(case when "created_at" >= ? then '
                    'min(length(cast("chat_message" as blob)), ?) else 0 end),0) '
                    'from "message_nodes"', (cutoff, int(cfg.get(
                        "chat_message_max_bytes", 20_000)))).fetchone()
            else:
                row = con.execute(
                    'select coalesce(sum(length(cast("chat_message" as blob))),0), '
                    'coalesce(sum(min(length(cast("chat_message" as blob)), ?)),0) '
                    'from "message_nodes"', (int(cfg.get(
                        "chat_message_max_bytes", 20_000)),)).fetchone()
            msg_total, msg_kept = int(row[0] or 0), int(row[1] or 0)
        except (sqlite3.Error, TypeError, ValueError):
            pass
    tcs_total = tcs_kept = 0
    tcols = _cols(con, "tool_call_state")
    payload_cols = [c for c in ("tool_call_json", "tool_call_update_json", "state")
                    if c in tcols]
    if payload_cols:
        expr = "+".join(
            f'length(cast(coalesce("{c}", \'\') as blob))' for c in payload_cols)
        try:
            row = con.execute(
                f'select count(*), coalesce(sum({expr}),0) from "tool_call_state"'
            ).fetchone()
            count, tcs_total = int(row[0] or 0), int(row[1] or 0)
            keep = int(cfg.get("keep_latest", 100_000) or 100_000)
            tcs_kept = int(tcs_total * (min(count, keep) / count)) if count else 0
        except (sqlite3.Error, TypeError, ValueError, ZeroDivisionError):
            pass
    total, kept = msg_total + tcs_total, msg_kept + tcs_kept
    ratio = kept / total if total > 0 else 0.5
    ratio = max(0.05, min(1.0, ratio))
    return max(MIN_ESTIMATE_BYTES, int(current * ratio * 1.25))


def _table_stats(con, table: str) -> tuple[int, float | None] | None:
    if not _has_table(con, table):
        return None
    try:
        count = int(con.execute(f'select count(*) from "{table}"').fetchone()[0])
    except (sqlite3.Error, TypeError, ValueError):
        return None
    cols = _cols(con, table)
    newest = None
    expr = None
    if table == "sessions":
        if "last_activity_at" in cols and "created_at" in cols:
            expr = 'coalesce("last_activity_at", "created_at")'
        elif "last_activity_at" in cols:
            expr = '"last_activity_at"'
        elif "created_at" in cols:
            expr = '"created_at"'
    elif "created_at" in cols:
        expr = '"created_at"'
    if expr:
        with suppress(sqlite3.Error, TypeError, ValueError):
            row = con.execute(f'select max({expr}) from "{table}"').fetchone()
            newest = float(row[0]) if row and row[0] is not None else None
    if newest is None:
        with suppress(sqlite3.Error, TypeError, ValueError):
            row = con.execute(f'select max(rowid) from "{table}"').fetchone()
            newest = float(row[0]) if row and row[0] is not None else None
    return count, newest


def verify_copy(src: Path, dst: Path) -> str | None:
    """None when dst is a coherent slim copy of src; otherwise the hold reason."""
    try:
        with closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5)) as s, \
                closing(sqlite3.connect(f"file:{dst}?mode=ro", uri=True, timeout=5)) as d:
            integrity = d.execute("pragma integrity_check").fetchone()
            if not integrity or str(integrity[0]).lower() != "ok":
                return f"integrity_check: {integrity[0] if integrity else 'no result'}"
            d.execute("select count(*) from sqlite_master").fetchone()
            for table in ("sessions", "message_nodes", "tool_call_state"):
                before = _table_stats(s, table)
                if before is None:
                    continue
                after = _table_stats(d, table)
                if after is None:
                    return f"{table}: missing or unreadable in slim copy"
                if after[0] > before[0]:
                    return f"{table}: row count grew {before[0]} -> {after[0]}"
                if before[1] is not None and after[1] is not None \
                        and after[1] > before[1]:
                    return f"{table}: newest marker moved forward {before[1]} -> {after[1]}"
    except (sqlite3.Error, OSError) as exc:
        return f"verify open failed: {exc}"
    return None


def backup_path(path: Path, now: datetime | None = None) -> Path:
    now = now or datetime.now(timezone.utc)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{path.name}.pre-janitor-{stamp}")
    n = 2
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.pre-janitor-{stamp}-{n}")
        n += 1
    return candidate


def install_marker_path(backup: Path) -> Path:
    return backup.with_name(backup.name + ".install.json")


def _write_install_marker(path: Path, backup: Path) -> None:
    st = path.stat()
    payload = {"path": str(path), "size_bytes": st.st_size,
               "mtime_ns": st.st_mtime_ns,
               "installed_at": datetime.now(timezone.utc).isoformat()}
    install_marker_path(backup).write_text(
        json.dumps(payload, sort_keys=True), encoding="utf-8")


def free_space_precheck(con, path: Path, cfg: dict, seams,
                        now: datetime | None = None) -> dict | None:
    """None when the copy may start; a hold dict when free space cannot carry it."""
    estimate = estimate_slim_bytes(con, cfg, now)
    # Real PEAK, not the final size: src.backup(dst) first writes a FULL-size copy,
    # the VACUUM needs about another slim-size, and the pre-janitor backup is a
    # second full-size file kept for the grace period => 2 x current + 1.5 x slim.
    try:
        current = int(path.stat().st_size)
    except OSError:
        current = 0
    required = 2 * current + int(estimate * 1.5) + int(cfg.get("free_margin_bytes", GIB))
    reader = getattr(seams, "disk_free_gb", None)
    if reader is None:
        return {"held": "free-space precheck unavailable: no disk_free_gb seam",
                "estimate_bytes": estimate, "required_bytes": required}
    try:
        from agentflow_loop import disk_pressure as dp
        volume = dp.volume_for(path) or "C:"
        free_gb = dp.free_gb(volume, reader)
    except Exception:                                                # noqa: BLE001
        free_gb = None
    if free_gb is None:
        return {"held": "free-space precheck unavailable: free space unreadable",
                "estimate_bytes": estimate, "required_bytes": required}
    free_bytes = int(float(free_gb) * GIB)
    if free_bytes < required:
        return {"held": "free-space precheck: "
                        f"{free_bytes / GIB:.1f}GiB free < {required / GIB:.1f}GiB "
                        f"required (estimate {estimate / GIB:.1f}GiB)",
                "estimate_bytes": estimate, "required_bytes": required,
                "free_bytes": free_bytes}
    return None


def swap(path, cfg: dict, seams, hold_reason, now: datetime | None = None) -> dict:
    """Build, verify and install the slim copy. `hold_reason` is the caller's
    fail-closed holder probe, run before and after the copy is built."""
    path = Path(path)
    now = now or datetime.now(timezone.utc)
    reason = hold_reason(path, seams)
    if reason:
        return {"swapped": False, "held": reason}
    before = path.stat().st_size
    tmp = path.with_name(path.name + ".janitor-new")
    backup = backup_path(path, now)
    with suppress(OSError):
        tmp.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                                     timeout=5)) as src:
            hold = free_space_precheck(src, path, cfg, seams, now)
            if hold:
                return {"swapped": False, **hold}
            with closing(sqlite3.connect(str(tmp))) as dst:
                src.backup(dst)
                retention = apply_retention(dst, cfg, now)
                dst.commit()
                dst.execute("vacuum")
    except (sqlite3.Error, OSError) as exc:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        return {"swapped": False, "held": f"slim copy failed: {exc}"}
    problem = verify_copy(path, tmp)
    if problem:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        return {"swapped": False, "held": f"verify failed: {problem}"}
    reason = hold_reason(path, seams)
    if reason:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        return {"swapped": False, "held": reason}
    try:
        shutil.copy2(path, backup)
    except OSError as exc:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        return {"swapped": False, "held": f"backup failed: {exc}"}
    for suffix in ("-wal", "-shm"):
        with suppress(OSError):
            os.replace(path.with_name(path.name + suffix),
                       path.with_name(backup.name + suffix))
    try:
        os.replace(tmp, path)
    except OSError as exc:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        return {"swapped": False, "held": f"replace failed: {exc}",
                "backup": str(backup)}
    try:
        _write_install_marker(path, backup)
    except OSError:
        pass
    after = path.stat().st_size
    return {"swapped": True, "before_bytes": before, "after_bytes": after,
            "freed_bytes": before - after, "backup": str(backup),
            "retention": retention}


def _backup_time(path: Path) -> datetime | None:
    match = _BACKUP_RE.search(path.name)
    if match:
        stamp = match.group(1).split("-", 1)[0]
        try:
            return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc)
        except ValueError:
            return None
    legacy = _LEGACY_BACKUP_RE.search(path.name)
    if legacy:
        try:
            return datetime.strptime(legacy.group(1), "%Y-%m-%d").replace(
                tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def replacement_was_used(path: Path, backup: Path) -> bool:
    """Evidence the replacement store has been written since installation:
    the sidecar captured size/mtime at swap time; either changing means Devin
    opened and wrote the new store. No evidence means no backup deletion."""
    try:
        info = json.loads(install_marker_path(backup).read_text(encoding="utf-8"))
        st = path.stat()
    except (OSError, ValueError, TypeError):
        return False
    return st.st_size != info.get("size_bytes") \
        or st.st_mtime_ns != info.get("mtime_ns")


def cleanup_old_backups(path, cfg: dict, now: datetime | None = None) -> list[dict]:
    """Delete time-stamped pre-janitor backups after their grace period, only
    once replacement_was_used proves the new store has been opened and written."""
    path = Path(path)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    grace_s = float(cfg.get("backup_grace_hours", 24.0)) * 3600.0
    removed = []
    for candidate in sorted(path.parent.glob(path.name + ".pre-janitor-*")):
        if candidate.name.endswith((".install.json", "-wal", "-shm")):
            continue
        stamp = _backup_time(candidate)
        if stamp is None or (now - stamp).total_seconds() < grace_s:
            continue
        if not replacement_was_used(path, candidate):
            continue
        try:
            size = candidate.stat().st_size
            candidate.unlink()
            for suffix in ("-wal", "-shm", ".install.json"):
                with suppress(OSError):
                    candidate.with_name(candidate.name + suffix).unlink(missing_ok=True)
            removed.append({"backup": str(candidate), "bytes": size})
        except OSError:
            continue
    return removed
