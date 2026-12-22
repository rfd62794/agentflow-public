"""The machine profile's read surface (the CLI half of part E,
docs/specs/2026-10-11-machine-resource-profile.md).

build() turns a stored profile plus the machine-sessions ledger records into
plain dicts - per-category percentiles at the current hour-of-week, the
per-game session table, the Chrome block and the current context (open
sessions + last sample) - and render_text()/render_json() shape them for
`agentflow resources profile [--app X] [--json]`. The builders do no IO: the
CLI gathers profile and sessions, these functions only fold them into the
report. Everything the report can show comes from mapped app names,
categories, numbers and timestamps - the same fields the row schema carries
and nothing else.
"""

from __future__ import annotations

import json
from statistics import median

from agentflow_loop import machine_profile

SCHEMA = "machine-profile-report/1"

#: The metrics each table renders, in display order.
_CAT_METRICS = (("cpu", "cpu"), ("rss_mb", "rss"))
_CHROME_ROWS = (("windows", "windows"), ("tab_proxy", "proxy"),
                ("browser", "browser"), ("child", "children"))


def known_apps(profile, sessions) -> set:
    """Every name --app may legitimately name: bucket app keys (not the
    cat:<x> aggregates), open-session apps and apps with ledger sessions."""
    apps = {k for k in (profile.get("buckets") or {})
            if not str(k).startswith("cat:")}
    apps |= set((profile.get("open") or {}).keys())
    apps |= {r.get("app") for r in sessions if isinstance(r, dict)
             and r.get("app")}
    return {str(a).lower() for a in apps if a}


def _pct(bucket, metric, q):
    vals = machine_profile.bucket_values(bucket, metric)
    return machine_profile.percentile(vals, q)


def _pctile_block(bucket, metric) -> dict | None:
    vals = machine_profile.bucket_values(bucket, metric)
    if not vals:
        return None
    return {"p50": machine_profile.percentile(vals, 0.50),
            "p90": machine_profile.percentile(vals, 0.90),
            "p99": machine_profile.percentile(vals, 0.99),
            "n": machine_profile.bucket_observations(bucket)}


def _session_end(rec):
    ts = machine_profile.parse_ts(rec.get("end"))
    return ts.isoformat() if ts else str(rec.get("end") or "")


def _categories(profile, sessions, hour, cats=None) -> list:
    """One row per category present in the profile or the session ledger
    (`cats` restricts to the --app narrowing when given): the
    now-hour-of-week bucket's cpu/rss percentiles, the session count from
    the ledger, and last seen."""
    out = []
    buckets = profile.get("buckets") or {}
    sess_by_cat = {}
    for rec in sessions:
        if isinstance(rec, dict) and rec.get("cat"):
            sess_by_cat[rec["cat"]] = sess_by_cat.get(rec["cat"], 0) + 1
    last_seen = profile.get("last_seen") or {}
    wanted = cats if cats is not None else (
        {k[4:] for k in buckets if str(k).startswith("cat:")}
        | set(sess_by_cat))
    for cat in sorted(wanted):
        bucket = (buckets.get(f"cat:{cat}") or {}).get(str(hour)) or {}
        row = {"cat": cat, "obs": machine_profile.bucket_observations(bucket),
               "sessions": sess_by_cat.get(cat, 0),
               "last_seen": last_seen.get(f"cat:{cat}")}
        for metric, name in _CAT_METRICS:
            block = _pctile_block(bucket, metric)
            for q in ("p50", "p90", "p99"):
                row[f"{name}_{q}"] = block[q] if block else None
        out.append(row)
    return out


def _games(sessions, apps=None) -> list:
    """The per-game rows from the session ledger: sessions, median duration,
    peak-RSS p90, mean RSS, peak-CPU p90, last seen - sorted by last seen.
    `apps` narrows to one app's rows regardless of its category (--app)."""
    by_app = {}
    for rec in sessions:
        if not isinstance(rec, dict) or not rec.get("app"):
            continue
        if apps is None and rec.get("cat") != "game":
            continue
        if apps is not None and str(rec["app"]).lower() not in apps:
            continue
        by_app.setdefault(rec["app"], []).append(rec)
    out = []
    for app, recs in by_app.items():
        durs = [float(r.get("seconds") or 0.0) for r in recs]
        peaks_rss = [float(r.get("peak_rss_mb") or 0.0) for r in recs]
        means_rss = [float(r.get("mean_rss_mb") or 0.0) for r in recs]
        peaks_cpu = [float(r.get("peak_cpu") or 0.0) for r in recs]
        ends = sorted(_session_end(r) for r in recs)
        out.append({"app": app, "cat": recs[-1].get("cat"),
                    "sessions": len(recs),
                    "median_s": round(median(durs)),
                    "peak_rss_p90": machine_profile.percentile(peaks_rss, 0.90),
                    "mean_rss": round(median(means_rss), 1),
                    "peak_cpu_p90": machine_profile.percentile(peaks_cpu, 0.90),
                    "last_seen": ends[-1] if ends else None})
    out.sort(key=lambda r: (r["last_seen"] or "", r["app"]), reverse=True)
    return out


def _chrome(profile, hour) -> dict | None:
    bucket = (profile.get("buckets") or {}).get(
        machine_profile.CHROME_KEY, {}).get(str(hour))
    if not bucket:
        return None
    out = {"obs": machine_profile.bucket_observations(bucket)}
    for metric, label in _CHROME_ROWS:
        block = _pctile_block(bucket, metric)
        if block:
            out[label] = block
    return out


def _now(profile, now) -> dict:
    """The current context: when the last folded sample landed and which
    sessions are still open (app, cat, minutes so far, peaks)."""
    open_sessions = []
    for key in sorted(profile.get("open") or {}):
        sess = profile["open"][key]
        start = machine_profile.parse_ts(sess.get("start"))
        minutes = (round((now.astimezone(start.tzinfo) - start)
                         .total_seconds() / 60.0, 1)
                   if start is not None else None)
        open_sessions.append({"app": sess.get("app"), "cat": sess.get("cat"),
                              "start": sess.get("start"),
                              "minutes": minutes, "rows": sess.get("n"),
                              "peak_rss_mb": sess.get("peak_rss"),
                              "peak_cpu": sess.get("peak_cpu")})
    return {"sample_ts": profile.get("last_row_ts"),
            "cursor_ts": profile.get("cursor_ts"),
            "open": open_sessions}


def build(profile, sessions, now, tz=None, app=None) -> dict:
    """The report dict. `app` (lowercased exe name) narrows every section to
    one app: its category row only, its session rows only, chrome only when
    it IS the chrome pseudo-app."""
    app = str(app).lower() if app else None
    hour = machine_profile.hour_of_week(now, tz)
    apps = {app} if app else None
    cats = None
    if app:
        cat = (profile.get("app_cat") or {}).get(app)
        if cat is None:
            cat = next((r["cat"] for r in reversed(list(sessions))
                        if isinstance(r, dict) and r.get("app") == app
                        and r.get("cat")), None)
        cats = {cat} if cat else set()
    return {"schema": SCHEMA,
            "generated_at": now.astimezone(tz).isoformat(timespec="seconds"),
            "hour_of_week": hour,
            "app": app,
            "categories": _categories(profile, sessions, hour, cats),
            "games": _games(sessions, apps),
            "chrome": _chrome(profile, hour)
                      if app in (None, machine_profile.CHROME_KEY) else None,
            "now": _now(profile, now)}


# --- rendering -----------------------------------------------------------------


def _mb(value) -> str:
    if value is None:
        return "-"
    v = float(value)
    return f"{v / 1024.0:.1f} GB" if v >= 1024 else f"{v:.0f} MB"


def _cpu(value) -> str:
    return "-" if value is None else f"{float(value):.1f}%"


def _mins(value) -> str:
    if value is None:
        return "-"
    m = float(value)
    if m >= 90:
        return f"{m / 60.0:.1f}h"
    return f"{m:.0f}m"


def _dur(seconds) -> str:
    return _mins((float(seconds or 0) / 60.0))


def _seen(value) -> str:
    ts = machine_profile.parse_ts(value)
    return ts.strftime("%m-%d %H:%M") if ts else "-"


def _table(headers, rows) -> list:
    """A fixed-width text table: plain rows of padded cells, no box drawing."""
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, _widths(headers, rows)))]
    for row in rows:
        lines.append("  ".join(str(c).ljust(w)
                               for c, w in zip(row, _widths(headers, rows))))
    return lines


def _widths(headers, rows) -> list:
    return [max(len(str(h)), *(len(str(r[i])) for r in rows))
            for i, h in enumerate(headers)]


def render_text(report) -> list:
    """The --json-less form: four sections matching the report dict's keys."""
    lines = [f"machine profile - {report['generated_at']} "
             f"(hour-of-week {report['hour_of_week']})"]
    if report.get("app"):
        lines.append(f"app: {report['app']}")
    lines.append("")
    lines.append("category   sessions  cpu p50  cpu p90  rss p50   rss p90   "
                 "last seen")
    if not report["categories"]:
        lines.append("(no category buckets at this hour yet)")
    for r in report["categories"]:
        lines.append(
            f"{r['cat']:<10} {r['sessions']:>8}  {_cpu(r['cpu_p50']):>7}  "
            f"{_cpu(r['cpu_p90']):>7}  {_mb(r['rss_p50']):>7}  "
            f"{_mb(r['rss_p90']):>7}  {_seen(r['last_seen'])}")
    lines.append("")
    lines.append("games")
    lines.append("app          cat   sessions  median  peak rss p90  "
                 "mean rss  peak cpu p90  last seen")
    if not report["games"]:
        lines.append("(no sessions yet)")
    for r in report["games"]:
        lines.append(
            f"{r['app']:<12} {str(r['cat'] or '-'):<5} {r['sessions']:>8}  "
            f"{_dur(r['median_s']):>6}  {_mb(r['peak_rss_p90']):>12}  "
            f"{_mb(r['mean_rss']):>8}  {_cpu(r['peak_cpu_p90']):>12}  "
            f"{_seen(r['last_seen'])}")
    if report.get("chrome"):
        ch = report["chrome"]
        lines.append("")
        lines.append("chrome (counts; 'proxy' is the tab proxy)")
        for _metric, label in _CHROME_ROWS:
            block = ch.get(label)
            if not block:
                continue
            lines.append(f"{label:<10} p50 {block['p50']:.0f}  "
                         f"p90 {block['p90']:.0f}")
    ctx = report.get("now") or {}
    lines.append("")
    running = ", ".join(
        f"{o['app']} ({o['cat']}) {_mins(o['minutes'])}"
        for o in ctx.get("open") or []) or "nothing running"
    lines.append(f"now: {running}; last sample {_seen(ctx.get('sample_ts'))}")
    return lines


def render_json(report) -> str:
    return json.dumps(report, indent=2, default=str)
