"""disk_report: the daily disk report's pure-ish half
(Disk_Report_Doctor_Directive).

C: went from 11.8 GB free to 3 MB overnight on 2026-10-12 because nothing
recorded free space over time or said what was eating it. This module is the
measurement: `sample()` is the cheap free-space read appended to the
`disk-report` ledger at most every 15 minutes; `top_consumers()` is the
expensive directory walk, run at most once a day and cached in
<state_dir>/janitor/disk_top.json - the doctor reads the file, never walks.
`trend()` turns the last 7 days of ledger rows into a GB/day rate and a
days-to-critical estimate.

Read-only by construction: nothing here deletes, moves or prunes. The walk
never touches Steam, Videos, Downloads, $Recycle.Bin, hiberfil/pagefile,
secrets files or WSL/Docker disks, and never follows a junction - those are
explicitly out of scope (the directive names them NEVER scanned).
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import disk_pressure as dp
from agentflow_loop import disk_report_io, disk_report_scan, ledgers
from agentflow_loop.disk_report_scan import (  # noqa: F401  (re-exported API)
    TOP_FILE, TOP_GAP_HOURS, top_consumers)

#: The ledger file ledgers.append resolves under state_dir (the registry owns
#: the relpath; this literal is the writer the test_registry_complete scan
#: needs to find here).
_log = logging.getLogger(__name__)

SAMPLES_FILENAME = "disk-report.jsonl"
LEDGER_NAME = "disk-report"
RETENTION_DAYS = 30

SAMPLE_GAP_MINUTES = 15        # at most one ledger line per this many minutes
MIN_TREND_SPAN_H = 6           # no GB/day rate from a shorter span of rows

_call = disk_report_scan.call


def _norm_volumes(raw) -> list | None:
    if not isinstance(raw, (list, tuple)):
        return None
    out = []
    for v in raw:
        if not isinstance(v, dict):
            return None
        try:
            free = float(v.get("free_gb"))
        except (TypeError, ValueError):
            free = None
        out.append({"drive": str(v.get("drive") or ""), "free_gb": free})
    return out


# --- the sample -----------------------------------------------------------------


def _history(settings) -> list:
    """Prior disk-report rows, oldest first; [] when the ledger is missing or
    corrupt (a read failure must never break the sample)."""
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return []
    try:
        records, _bad = ledgers.read(state_dir, LEDGER_NAME)
    except Exception:                                                    # noqa: BLE001
        return []
    return [r for r in records if isinstance(r, dict)]


def sample(settings, seams, now) -> dict:
    """One disk-report row: free GB per fixed volume, the [janitor.disk] tier
    for the configured volume, and the last janitor pass summary. Every read
    is fail-soft - a volume that cannot be read lands as None and reports
    "unreadable" downstream, never an exception."""
    cfg = dp.config(settings)
    volumes = _norm_volumes(_call(seams, "read_volumes"))
    free = dp.free_gb(cfg["volume"], lambda _v: volumes)
    return {"volumes": volumes, "volume": cfg["volume"], "free_gb": free,
            "tier": dp.tier(free, cfg), "critical_gb": cfg["critical_gb"],
            "last_janitor": disk_report_io.last_janitor(settings)}


# --- trend -------------------------------------------------------------------------


def trend(rows, now) -> dict:
    """From the last 7 days of disk-report rows: free_now, free_24h_ago (the
    newest row at or before now-24h, else the window's oldest),
    delta_gb_per_day over that span - only when the span is at least
    MIN_TREND_SPAN_H hours, else None (a 5 GB download is not a trend),
    and days_to_critical =
    (free_now - critical_gb) / -delta when delta is negative - else None.
    critical_gb rides each row from sample() so the math needs no settings."""
    out = {"free_now": None, "free_24h_ago": None, "delta_gb_per_day": None,
           "days_to_critical": None}
    try:
        cutoff = now - timedelta(days=7)
    except TypeError:
        return out
    pts = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = ledgers._record_ts(row)
        free = row.get("free_gb")
        if ts is None or ts < cutoff or not isinstance(free, (int, float)) \
                or isinstance(free, bool):
            continue
        pts.append((ts, float(free), row.get("critical_gb")))
    if not pts:
        return out
    pts.sort(key=lambda p: p[0])
    free_now = pts[-1][1]
    out["free_now"] = free_now
    target = now - timedelta(hours=24)
    before = [p for p in pts if p[0] <= target]
    ref = before[-1] if before else pts[0]
    out["free_24h_ago"] = ref[1]
    try:
        span_days = (pts[-1][0] - ref[0]).total_seconds() / 86400
    except TypeError:
        span_days = (pts[-1][0].replace(tzinfo=None)
                     - ref[0].replace(tzinfo=None)).total_seconds() / 86400
    if span_days * 24 < MIN_TREND_SPAN_H:
        return out                      # too short a span for a rate: not enough history
    delta = (free_now - ref[1]) / span_days
    out["delta_gb_per_day"] = delta
    crit = pts[-1][2]
    if not isinstance(crit, (int, float)) or isinstance(crit, bool):
        crit = dp.FALLBACK_CRITICAL_GB
    if delta < 0:
        out["days_to_critical"] = (free_now - float(crit)) / (-delta)
    return out


def _usage_free_gb(volume) -> float | None:
    """A fresh free-GB read for `volume` - shutil.disk_usage on the volume's
    root, no WMI round-trip. None when the volume cannot be read (the alert
    mail then falls back to quoting the ledgered row)."""
    root = str(volume or "").strip()
    if not root:
        return None
    if root.endswith(":"):
        root += os.sep            # a bare "C:" is drive-relative; its root is "C:\\"
    try:
        return shutil.disk_usage(root).free / (1024 ** 3)
    except Exception:                                                    # noqa: BLE001
        return None


def _fresh_free_gb(volume, seams) -> float | None:
    """The send-time free-GB read for the alert mail: the seams' own
    read_volumes table first (the reader sample() mines), then the direct
    shutil.disk_usage probe. The ledger row that raised the alert can be
    hours old when the mail actually goes out - the mail never quotes it
    without re-reading."""
    volumes = _call(seams, "read_volumes")
    free = dp.free_gb(volume, lambda _v: volumes)
    return free if free is not None else _usage_free_gb(volume)


def maybe_alert(settings, rows, now, *, seams=None) -> bool:
    """One mail per cooldown when the trend says under 3 days to critical or
    the latest tier is aggressive+. Goes through disk_guard's mail helper -
    the same mailbox helper Disk_Admission_Guard_Directive.md uses - stamped
    under "report_alert_at" in disk_alert.json so a resend inside the
    cooldown is suppressed. The free/tier in the text come from a fresh
    send-time read (_fresh_free_gb), not the last sampled row - that row can
    be hours stale when the mail lands (a recovered disk once re-mailed as
    still-critical). The trend/days-to-critical stays context from
    trend(rows, now). Mail only: Telegram is off in this install."""
    if getattr(settings, "state_dir", None) is None:
        return False
    try:
        from agentflow_loop import disk_guard
    except ImportError:
        return False                     # not merged yet: the doctor row stands alone
    row = rows[-1] if rows else None
    tr = trend(rows, now)
    d2c = tr.get("days_to_critical")
    urgent = (row or {}).get("tier") in ("aggressive", "critical") \
        or (d2c is not None and d2c < 3)
    if not urgent:
        return False
    cfg = dp.config(settings)
    free = _fresh_free_gb(cfg["volume"], seams)
    if free is None:                     # no live read: the ledgered row stands in
        free = (row or {}).get("free_gb")
        tier = (row or {}).get("tier") or "unknown"
    else:
        tier = dp.tier(free, cfg)
    free_s = (f"{float(free):.1f} GB free"
              if isinstance(free, (int, float)) and not isinstance(free, bool)
              else "free space unreadable")
    d2c_s = f", ~{d2c:g} day(s) to critical" if d2c is not None else ""
    text = (f"disk report: {cfg['volume']} {free_s}, "
            f"tier={tier}{d2c_s}; "
            "run `agentflow janitor --kind disk_pressure --dry-run`")
    send = getattr(seams, "send_mail", None) if seams is not None else None
    if send is None:
        try:
            from agentflow_loop import hardware_alerts
            send = hardware_alerts._send_mail
        except ImportError:
            return False
    disk_guard._mail_once(settings, "report_alert_at", text, "disk-report",
                          now, SimpleNamespace(send_mail=send))
    return True


def maybe_sample(settings, now=None, *, seams=None):
    """The attention level's call beside hardware_health.maybe_sample: at most
    one disk-report ledger line per SAMPLE_GAP_MINUTES (the last row's ts
    paces it - no stamp file), plus the daily top-consumers refresh and the
    alert gate. None when state_dir is unset or the gap has not passed; the
    new row otherwise."""
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return None
    now = now or datetime.now().astimezone()
    rows = _history(settings)
    last = ledgers._record_ts(rows[-1]) if rows else None
    if last is not None:
        if last.tzinfo is None and now.tzinfo is not None:
            last = last.replace(tzinfo=now.tzinfo)
        if now - last < timedelta(minutes=SAMPLE_GAP_MINUTES):
            return None
    if seams is None:
        seams = disk_report_io.default_seams()
    try:
        row = sample(settings, seams, now)
        ledgers.append(state_dir, LEDGER_NAME, row, now=now,
                       secrets_file=getattr(settings, "secrets_file", None))
    except Exception:                                                    # noqa: BLE001
        return None
    try:
        disk_report_scan.maybe_refresh_top(settings, seams, now)
    except Exception as exc:                                             # noqa: BLE001
        _log.warning("disk-report: top refresh failed: %s", exc)
    try:
        maybe_alert(settings, _history(settings), now, seams=seams)
    except Exception as exc:                                             # noqa: BLE001
        _log.warning("disk-report: alert gate failed: %s", exc)
    return row
