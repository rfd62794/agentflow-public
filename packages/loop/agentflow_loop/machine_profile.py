"""Machine profile aggregation - the pure fold (part B of
docs/specs/2026-10-11-machine-resource-profile.md).

fold(profile, rows, now) folds raw machine-samples rows
(`{v, ts, cycle_ms, total, groups:[{app, cat, n, cpu, rss_mb}], chrome?, gpu?}`)
into the bounded, versioned profile dict this module owns the SHAPE of (the
store owns the file):

- Buckets keyed (app | "cat:<category>") x hour-of-week 0..167 in LOCAL time
  (row ts .astimezone(tz); Monday 00:00 = 0). Each bucket holds `n` plus a
  bounded reservoir per metric (cpu/rss_mb/gpu, or
  windows/tab_proxy/browser/child for the `chrome` pseudo-app), cap
  RESERVOIR_CAP = the spec's "cap 200": on overflow keep every 2nd value
  (deterministic) and double the recorded stride `k`, so a stored value
  stands for k observations.
- Rolling window: a per-day ring (at most WINDOW_DAYS slots keyed by ISO
  date) records each day's contribution COUNT. The directive's simplest
  correct approach - per-day reservoirs merged on read - cannot meet the
  same directive's 2 MB bound: a 28-slot reservoir skeleton costs ~100+
  bytes per day per bucket whether or not the bucket is dense, which is
  ~8 MB of skeleton alone on a feed that fills most (key, hour) pairs.
  Instead, when a day ages out its count `c` is subtracted from `n` and each
  reservoir is thinned by the fraction c/n (deterministic stride, recorded
  in `k`): a reservoir is a uniform sample of the window, so keeping a
  uniform (n-c)/n of it leaves an unbiased sample of what survived -
  approximately correct where merge-on-read is exact, and small enough to
  honour the byte bound. That trade is documented here per the directive.
- Sessions: an app (and the `chrome` pseudo-app) is running while present in
  consecutive rows; a gap over SESSION_GAP x the observed sampler interval
  (median of the last few inter-row deltas, capped at the sampler's 300 s
  ceiling - row timestamps, never a constant) closes it. Open sessions live
  in profile["open"] so a restart resumes them; closed ones collect in
  profile["closed"] for the store to flush to the machine-sessions ledger
  (sessions shorter than MIN_SESSION_ROWS rows drop as noise). All session
  math runs on UTC datetimes so a DST or clock step cannot split a session.
- Privacy: only whitelisted fields are copied. An app name that fails
  machine_scrub's safe-name rule folds into `other` - a hostile group entry
  can carry titles, URLs or command lines and none survive into the profile.

Fail-soft: telemetry never raises; malformed rows and fields are skipped.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from statistics import median

from agentflow_loop import machine_scrub

#: The file/profile schema version - machine_profile_store stamps it.
SCHEMA_V = 1

#: Bucket addressing: (app | "cat:<cat>") x hour-of-week 0..167 local.
HOURS_PER_WEEK = 168

#: The rolling window: a bucket's day ring holds at most this many ISO-date
#: slots; the day a slot ages past is subtracted and dropped.
WINDOW_DAYS = 28

#: The spec's "cap 200": one reservoir per metric per bucket, halved
#: deterministically on overflow (stride k recorded).
RESERVOIR_CAP = 200

#: Session rules: a gap over this multiple of the observed sampler interval
#: closes a session; one-sample sessions are dropped as noise.
SESSION_GAP = 3.0
MIN_SESSION_ROWS = 2

#: The sampler's own ceiling (machine_sampler.MAX_INTERVAL_S) caps the
#: inter-row delta that may enter the step estimate, so an outage cannot
#: stretch "the interval" and keep dead sessions alive.
_MAX_STEP_S = 300.0
_STEP_WINDOW = 5

#: Metrics folded per source: a groups entry, and the chrome block under the
#: CHROME_KEY pseudo-app. `gpu` is the system GPU util attributed to game
#: groups only (row["gpu"]["util"]), matching the sampler's attribution.
GROUP_METRICS = ("cpu", "rss_mb", "gpu")
CHROME_KEY = "chrome"
CHROME_METRICS = ("windows", "tab_proxy", "browser", "child")

#: Apps that never open sessions: the `other` rollup is always "running" and
#: its session would be noise; its hour-of-week buckets still fold normally.
NO_SESSION_APPS = frozenset({"other"})


def empty() -> dict:
    """A fresh, serializable profile. `open` = live sessions, `closed` = the
    flush queue the store drains to the machine-sessions ledger,
    `step_deltas`/`last_row_ts` carry the interval estimate across updates,
    `last_seen`/`app_cat` feed the report's last-seen and category columns."""
    return {"v": SCHEMA_V, "cursor_ts": None, "last_row_ts": None,
            "step_deltas": [], "buckets": {}, "open": {}, "closed": [],
            "last_seen": {}, "app_cat": {}}


def _coerce(profile) -> dict:
    """Return `profile` with every required top-level key present - a dict
    missing keys (a partial load, a hand-built fixture) is topped up, not
    rejected."""
    base = empty()
    if isinstance(profile, dict):
        base.update(profile)
    for key, default in (("buckets", {}), ("open", {}), ("closed", []),
                         ("last_seen", {}), ("app_cat", {}),
                         ("step_deltas", [])):
        if not isinstance(base.get(key), type(default)):
            base[key] = default
    return base


def parse_ts(value) -> datetime | None:
    """An aware datetime from a row/profile timestamp; a naive stamp reads as
    local time (astimezone() on naive assumes local). None when unparseable."""
    try:
        ts = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.astimezone()
    return ts


def hour_of_week(ts, tz=None) -> int:
    """0..167 in local time (Monday 00:00 = 0). `tz` is the fold-time seam:
    None means the machine's local zone (astimezone()); tests pass a fake
    zone so DST behaviour is deterministic."""
    local = ts.astimezone(tz)
    return local.weekday() * 24 + local.hour


# --- the buckets ----------------------------------------------------------------


def _reservoir_add(bucket: dict, metric: str, value) -> None:
    """Append one value to a metric's reservoir; at the cap keep every 2nd
    (deterministic) and double the recorded stride k - each stored value
    then stands for k observations."""
    try:
        v = round(float(value), 1)
    except (TypeError, ValueError):
        return
    vals = bucket["m"].setdefault(metric, [])
    vals.append(v)
    if len(vals) > RESERVOIR_CAP:
        del vals[1::2]
        bucket["k"][metric] = bucket["k"].get(metric, 1) * 2


def _thin_to(vals: list, target: int) -> int:
    """Keep a deterministic uniform `target` of `vals` (every s-th by
    ceiling stride); returns the stride applied (1 when nothing thinned)."""
    if target >= len(vals):
        return 1
    if target <= 0:
        n = len(vals)
        del vals[:]
        return n or 1
    stride = max(1, -(-len(vals) // target))            # ceil(len/target)
    keep = _stride_pick(vals, stride, target)
    del vals[:]
    vals.extend(keep)
    return stride


def _stride_pick(vals: list, stride: int, target: int) -> list:
    """Every stride-th value, at most `target` of them - deterministic and
    index-stable so repeated thinning compounds cleanly."""
    out = []
    for i, v in enumerate(vals):
        if i % stride == 0 and len(out) < target:
            out.append(v)
    return out


def _fold_metric(profile: dict, key: str, hour: int, date: str,
                 metrics: dict) -> None:
    hours = profile["buckets"].setdefault(key, {})
    bucket = hours.setdefault(str(hour),
                              {"n": 0, "days": {}, "m": {}, "k": {}})
    bucket["n"] += 1
    days = bucket["days"]
    days[date] = days.get(date, 0) + 1
    for metric, value in metrics.items():
        _reservoir_add(bucket, metric, value)


def bucket_values(bucket: dict, metric: str) -> list:
    """The bucket's stored reservoir for `metric` (already bounded to
    RESERVOIR_CAP; stride k recorded alongside)."""
    return list((bucket.get("m") or {}).get(metric, []))


def bucket_observations(bucket: dict) -> int:
    """Observations across the bucket's surviving window."""
    return int(bucket.get("n") or 0)


def percentile(values, q: float):
    """Linear-interpolation quantile (the numpy `linear` method) over a small
    series; None on empty input."""
    s = sorted(float(v) for v in values)
    if not s:
        return None
    if len(s) == 1:
        return s[0]
    h = (len(s) - 1) * q
    lo = int(h)
    return s[lo] + (s[lo + 1] - s[lo]) * (h - lo)


def bucket_percentiles(bucket: dict) -> dict:
    """{metric: {"p50","p90","p99"}} for every metric the bucket carries."""
    return {metric: {"p50": percentile(vals, 0.50),
                     "p90": percentile(vals, 0.90),
                     "p99": percentile(vals, 0.99)}
            for metric, vals in sorted((bucket.get("m") or {}).items())
            if vals}


# --- sessions -----------------------------------------------------------------


def _safe_app(name, cat) -> tuple[str, str]:
    """The fold-time name gate (same rule machine_scrub._group applies at
    write): a group name that is not a plausible exe base name collapses to
    other/other and is never stored."""
    if cat in machine_scrub.CATEGORIES and isinstance(name, str) \
            and len(name) <= machine_scrub._SAFE_APP_MAX \
            and machine_scrub._SAFE_APP_RE.fullmatch(name):
        return name.lower(), cat
    return "other", "other"


def _session_close(profile: dict, key: str) -> None:
    """Pop an open session; at least MIN_SESSION_ROWS rows -> one closed
    record on the flush queue, else drop it as noise."""
    sess = profile["open"].pop(key, None)
    if not sess or sess["n"] < MIN_SESSION_ROWS:
        return
    start = parse_ts(sess["start"])
    end = parse_ts(sess["last"])
    if start is None or end is None:
        return
    rec = {"app": sess["app"], "cat": sess["cat"],
           "start": sess["start"], "end": sess["last"],
           "seconds": round(max(0.0, (end - start).total_seconds())),
           "peak_rss_mb": round(sess["peak_rss"], 1),
           "mean_rss_mb": round(sess["sum_rss"] / sess["n"], 1),
           "peak_cpu": round(sess["peak_cpu"], 1),
           "mean_cpu": round(sess["sum_cpu"] / sess["n"], 1)}
    if sess.get("peak_gpu") is not None:
        rec["peak_gpu"] = round(sess["peak_gpu"], 1)
    profile["closed"].append(rec)


def _session_touch(profile: dict, key: str, cat: str, ts_utc: datetime,
                   step_s, vals: dict) -> None:
    """Extend or open the session for `key`: close-and-reopen when the gap
    since it was last seen beats SESSION_GAP x the observed step."""
    sess = profile["open"].get(key)
    if sess is not None and step_s is not None:
        last = parse_ts(sess["last"])
        if last is not None \
                and (ts_utc - last).total_seconds() > SESSION_GAP * step_s:
            _session_close(profile, key)
            sess = None
    if sess is None:
        sess = {"app": key, "cat": cat, "start": ts_utc.isoformat(),
                "last": ts_utc.isoformat(), "n": 0,
                "sum_rss": 0.0, "peak_rss": 0.0,
                "sum_cpu": 0.0, "peak_cpu": 0.0, "peak_gpu": None}
        profile["open"][key] = sess
    sess["n"] += 1
    sess["last"] = ts_utc.isoformat()
    try:
        rss = float(vals.get("rss_mb") or 0.0)
        cpu = float(vals.get("cpu") or 0.0)
    except (TypeError, ValueError):
        rss = cpu = 0.0
    sess["sum_rss"] += rss
    sess["peak_rss"] = max(sess["peak_rss"], rss)
    sess["sum_cpu"] += cpu
    sess["peak_cpu"] = max(sess["peak_cpu"], cpu)
    if vals.get("gpu") is not None:
        try:
            gpu = float(vals["gpu"])
        except (TypeError, ValueError):
            gpu = None
        if gpu is not None:
            sess["peak_gpu"] = gpu if sess["peak_gpu"] is None \
                else max(sess["peak_gpu"], gpu)


def _step(profile: dict, ts_utc: datetime):
    """Update the inter-row delta window from the previous row's ts and
    return the current step estimate (median of the last _STEP_WINDOW
    deltas, each capped at _MAX_STEP_S); None until one delta exists."""
    prev = parse_ts(profile.get("last_row_ts"))
    if prev is not None:
        delta = (ts_utc - prev).total_seconds()
        if delta > 0:
            profile["step_deltas"].append(min(delta, _MAX_STEP_S))
            del profile["step_deltas"][:-_STEP_WINDOW]
    deltas = profile["step_deltas"]
    return median(deltas) if deltas else None


def _fold_sessions(profile: dict, row: dict, ts_utc: datetime,
                   step_s) -> None:
    """Present keys this row: every named group app plus the `chrome`
    pseudo-app when a chrome block exists (its rss/cpu borrowed from the
    chrome.exe group's own numbers). Absent open sessions past the gap
    threshold close."""
    present = {}
    groups = row.get("groups")
    if isinstance(groups, list):
        for g in groups:
            if not isinstance(g, dict):
                continue
            app, cat = _safe_app(g.get("app"), g.get("cat"))
            if app in NO_SESSION_APPS:
                continue
            gpu = None
            if cat == "game" and isinstance(row.get("gpu"), dict):
                gpu = row["gpu"].get("util")
            present[app] = {"cat": cat, "rss_mb": g.get("rss_mb"),
                            "cpu": g.get("cpu"), "gpu": gpu}
    if isinstance(row.get("chrome"), dict):
        chrome = {"cat": "browser", "rss_mb": 0.0, "cpu": 0.0, "gpu": None}
        group = present.get("chrome.exe")
        if group:
            chrome["rss_mb"], chrome["cpu"] = group["rss_mb"], group["cpu"]
        present[CHROME_KEY] = chrome
    for key in list(profile["open"]):
        if key in present or step_s is None:
            continue
        last = parse_ts(profile["open"][key]["last"])
        if last is not None \
                and (ts_utc - last).total_seconds() > SESSION_GAP * step_s:
            _session_close(profile, key)
    for key, vals in present.items():
        _session_touch(profile, key, vals["cat"], ts_utc, step_s, vals)


# --- the fold -----------------------------------------------------------------


def _fold_row(profile: dict, row: dict, date: str, hour: int,
              ts_utc: datetime, step_s) -> None:
    """One row into buckets (every group under app and cat:key; the chrome
    block under `chrome`), then session tracking, then last_seen/app_cat."""
    groups = row.get("groups")
    gpu_util = row.get("gpu", {}).get("util") \
        if isinstance(row.get("gpu"), dict) else None
    if isinstance(groups, list):
        for g in groups:
            if not isinstance(g, dict):
                continue
            app, cat = _safe_app(g.get("app"), g.get("cat"))
            metrics = {"cpu": g.get("cpu"), "rss_mb": g.get("rss_mb")}
            if cat == "game" and gpu_util is not None:
                metrics["gpu"] = gpu_util
            _fold_metric(profile, app, hour, date, metrics)
            _fold_metric(profile, f"cat:{cat}", hour, date, metrics)
            profile["last_seen"][app] = ts_utc.isoformat()
            profile["last_seen"][f"cat:{cat}"] = ts_utc.isoformat()
            profile["app_cat"][app] = cat
    chrome = row.get("chrome")
    if isinstance(chrome, dict):
        metrics = {m: chrome.get(m) for m in CHROME_METRICS}
        _fold_metric(profile, CHROME_KEY, hour, date, metrics)
        profile["last_seen"][CHROME_KEY] = ts_utc.isoformat()
        profile["app_cat"][CHROME_KEY] = "browser"
    _fold_sessions(profile, row, ts_utc, step_s)


def _subtract(bucket: dict, lost: int) -> None:
    """Age one day's contribution out of a bucket: n drops by the day's
    count and each reservoir keeps a uniform (n-lost)/n of itself - the
    counts-ring approximation documented in the module docstring."""
    before = bucket["n"]
    after = max(0, before - lost)
    bucket["n"] = after
    if not before or after == before:
        return
    for metric, vals in (bucket.get("m") or {}).items():
        target = round(len(vals) * (after / before))
        ks = bucket.setdefault("k", {})
        ks[metric] = ks.get(metric, 1) * _thin_to(vals, target)


def age(profile: dict, now, tz=None) -> dict:
    """Drop every day ring slot older than the window (age >= WINDOW_DAYS
    days by the local date - the 29th day ages out), subtracting its count
    and thinning reservoirs proportionally; hour/key shells left empty are
    dropped too. Safe to call on a 0-row update."""
    profile = _coerce(profile)
    if now is None:
        now = datetime.now().astimezone()
    cutoff = (now.astimezone(tz).date()
              - timedelta(days=WINDOW_DAYS)).isoformat()
    for key in list(profile["buckets"]):
        hours = profile["buckets"][key]
        for hour in list(hours):
            bucket = hours[hour]
            days = bucket.get("days") if isinstance(bucket, dict) else None
            if not isinstance(days, dict):
                del hours[hour]
                continue
            for date in list(days):
                if date <= cutoff:
                    _subtract(bucket, days.pop(date))
            if not days or bucket.get("n", 0) <= 0:
                del hours[hour]
        if not hours:
            del profile["buckets"][key]
    return profile


def fold(profile, rows, now=None, tz=None) -> dict:
    """Fold rows (an iterable of raw ledger records in timestamp order - the
    store feeds file order, which IS chronological) into `profile`. Row ts
    is the local-time axis for buckets and days (via `tz`, default local)
    and the UTC axis for sessions; a row with no parseable ts is skipped.
    Aging runs on every call so a 0-row update still rolls the window."""
    profile = _coerce(profile)
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = parse_ts(row.get("ts"))
        if ts is None:
            continue
        local = ts.astimezone(tz)
        ts_utc = ts.astimezone(timezone.utc)
        step_s = _step(profile, ts_utc)
        _fold_row(profile, row, local.date().isoformat(),
                  local.weekday() * 24 + local.hour, ts_utc, step_s)
        profile["last_row_ts"] = ts_utc.isoformat()
    return age(profile, now, tz)


def thin(profile: dict) -> bool:
    """Halve every stored reservoir (keep every 2nd, double k) - the global
    size bound the store applies when the serialized profile would exceed
    its byte budget. Returns False when nothing could thin further."""
    profile = _coerce(profile)
    changed = False
    for hours in profile["buckets"].values():
        for bucket in hours.values():
            for metric, vals in (bucket.get("m") or {}).items():
                if len(vals) > 1:
                    ks = bucket.setdefault("k", {})
                    ks[metric] = ks.get(metric, 1) \
                        * _thin_to(vals, max(1, len(vals) // 2))
                    changed = True
    return changed
