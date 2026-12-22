"""disk_report's doctor block (Disk_Report_Doctor_Directive).

Four `disk:` rows, all read-only: the configured volume's free GB and
[janitor.disk] tier (red at aggressive or worse), the 7-day trend with its
days-to-critical estimate (red under 3 days), the top-3 line from the cached
daily scan (<state_dir>/janitor/disk_top.json - this block never walks the
disk), and the last janitor pass (red when the disk_pressure kind is disabled
while the tier is aggressive or worse, naming the exact [janitor.kinds] key).
A missing reading is always ok - "could not look" is never a fail.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from agentflow_loop import disk_pressure as dp
from agentflow_loop import disk_report, disk_report_io

_GB = 1024 ** 3


def _gb(bytes_) -> float:
    try:
        return float(bytes_) / _GB
    except (TypeError, ValueError):
        return 0.0


STALE_AFTER_S = 3600           # a ledger row older than this is "stale"


def _age_text(seconds) -> str:
    if seconds < 7200:
        return f"{int(seconds // 60)}m"
    if seconds < 172800:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def _stale(now, ts) -> str | None:
    """" [stale: last sample 3h ago]" when `ts` is over STALE_AFTER_S old."""
    age = disk_report_io.age_s(now, ts)
    if age is None or age < STALE_AFTER_S:
        return None
    return f" [stale: {_age_text(age)} ago]"


def _free_row(settings, rows, now) -> tuple[bool, str]:
    """`disk: C: 11.9 GB free, tier=ok` - the latest ledgered sample."""
    cfg = dp.config(settings)
    latest = rows[-1] if rows else None
    if latest is None:
        return True, f"disk: {cfg['volume']} no reading yet"
    volume = latest.get("volume") or cfg["volume"]
    free, tier = latest.get("free_gb"), latest.get("tier")
    if not isinstance(free, (int, float)) or isinstance(free, bool):
        return True, f"disk: {volume} free space unreadable"
    text = f"disk: {volume} {float(free):.1f} GB free, tier={tier or 'ok'}"
    stale = _stale(now, latest.get("ts"))
    if stale:
        return True, text + stale       # an old reading is not a live alarm
    return tier not in ("aggressive", "critical"), text


def _trend_row(rows, now) -> tuple[bool, str]:
    """`disk: trend -2.4 GB/day, ~5 days to critical` - red under 3 days."""
    tr = disk_report.trend(rows, now)
    if tr["free_now"] is None:
        return True, "disk: trend: no history yet"
    delta = tr["delta_gb_per_day"]
    if delta is None:
        return True, "disk: trend: not enough history for a rate"
    d2c = tr["days_to_critical"]
    text = f"disk: trend {delta:+.1f} GB/day"
    if d2c is not None:
        text += f", ~{d2c:g} days to critical"
    return (d2c is None or d2c >= 3), text


def _top_row(settings) -> tuple[bool, str]:
    """`disk: top: worktrees 100.9 GB (private venvs 78.8 GB), ...` - the
    daily file's top 3, stamped "as of <date>"; never a fresh walk."""
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return True, "disk: top: no state_dir configured"
    data = disk_report_io.load_json(Path(state_dir) / "janitor"
                                    / disk_report.TOP_FILE)
    rows = [r for r in data.get("rows") or [] if isinstance(r, dict)]
    if not rows:
        return True, "disk: top: no daily scan yet"
    parts = []
    for r in rows[:3]:
        seg = f"{r.get('category')} {_gb(r.get('bytes')):.1f} GB"
        venv = r.get("venv_bytes")
        if isinstance(venv, (int, float)) and venv > 0:
            seg += f" (private venvs {_gb(venv):.1f} GB)"
        parts.append(seg)
    stamp = str(data.get("ts") or "")[:10] or "unknown date"
    suffix = " [truncated]" if data.get("truncated") else ""
    return True, f"disk: top: {', '.join(parts)} (as of {stamp}){suffix}"


def _kinds_enabled(settings, kind: str) -> bool:
    """Whether [janitor.kinds] <kind> = true under the janitor's own _cfg
    (absent section = everything off, its standing rule)."""
    try:
        from agentflow_loop import janitor
        return bool(janitor._cfg(settings)["kinds"].get(kind))
    except Exception:                                                    # noqa: BLE001
        return False


def _janitor_row(settings, now) -> tuple[bool, str]:
    """`disk: last janitor pass <ts>: tier=<t> reaped=<n> would_free=<GB>` -
    red only when the disk_pressure kind is disabled while the recorded tier
    is aggressive or worse, naming the exact [janitor.kinds] key to set."""
    last = disk_report_io.last_janitor(settings)
    if last is None:
        return True, "disk: last janitor pass: none recorded"
    ts = last.get("ts") or "unknown time"
    text = (f"disk: last janitor pass {ts}: tier={last.get('tier') or 'unknown'} "
            f"reaped={last.get('reaped', 0)} "
            f"would_free={float(last.get('would_free_gb') or 0):.1f} GB"
            + (_stale(now, last.get("ts")) or ""))
    if last.get("tier") in ("aggressive", "critical") \
            and not _kinds_enabled(settings, "disk_pressure"):
        return (False, text + " - the disk_pressure janitor kind is disabled; "
                "set [janitor.kinds] disk_pressure = true")
    return True, text


def doctor_checks(settings, *, now=None) -> list[tuple[bool, str]]:
    """The doctor `disk:` block - one row per report aspect; a missing
    reading is ok, never a fail."""
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return [(True, "disk: no state_dir configured")]
    now = now or datetime.now().astimezone()
    rows = disk_report._history(settings)
    return [_free_row(settings, rows, now),
            _trend_row(rows, now),
            _top_row(settings),
            _janitor_row(settings, now)]
