"""Headroom model - the pure "what can this box spare" layer (part C of
docs/specs/2026-10-11-machine-resource-profile.md).

predict() turns the machine-profile dict (the shape machine_profile owns
and machine_profile_store.load returns - accepted as a plain dict, never
imported), the running set and the machine totals into a Headroom: free RAM
and CPU over the next horizon_min, the confidence a caller may act on, a
human-readable basis and the end of the quiet window now sits inside.
gaps() finds the quiet hour-of-week windows ahead. Part D decides what
admission does with the number; this module only reports it.

- Running, profiled app: a running app with at least MIN_SESSIONS_PROFILE
  session records drives the prediction from its SESSION peaks (p90 of
  peak_rss_mb / peak_cpu) - the app is already on, so hour-of-week
  statistics are the wrong prior. Several profiled apps sum (their
  footprints really are additive). Apps in the `harness` category are
  skipped: our own load is the caller's to price, so it is neither
  subtracted-from nor added-to the user's headroom here.
- Otherwise the prediction is the maximum, over the hour-of-week buckets
  the horizon interval touches, of the per-category p90 sums (cat:* keys,
  cat:harness excluded for the same reason). Conservative by construction.
- confidence is "low" when the driving series is thin - fewer than
  CONF_LOW_SESSIONS sessions or CONF_LOW_BUCKET_N bucket samples - else
  "medium", "high" at CONF_HIGH_N and up. A low-confidence Headroom still
  carries numbers for display; callers ignore it.
- gaps() scans hour-of-week buckets from the current hour: an hour is
  quiet only when every contributing category bucket is proven (n >=
  GAP_MIN_BUCKET_N) and the summed p90 stays under the threshold (default:
  CPU under GAP_CPU_PCT and RSS under GAP_RSS_FRAC of the machine's total
  RAM). Contiguous quiet hours become (start, end, ram_free_gb,
  cpu_free_pct) windows reporting the tightest hour in the run, wrapping
  past Sunday 23:00 into Monday 00:00 like any other boundary.
- Fail-soft throughout: nothing raises. An empty or malformed profile
  yields a low-confidence Headroom(basis="no profile") of the machine
  totals minus OS_RESERVE_GB. No I/O, no wall clock (`now` is a
  parameter), no ambient state - identical inputs give identical outputs.

Session evidence lives in three places in the profile dict, all in the
record shape the machine-sessions ledger and the fold's flush queue share:
`sessions` (a caller-attached list - the pure seam a caller fills from
machine_profile_store.read_sessions), `closed` (the unflushed queue) and
`open` (sessions still in progress, counted once they hold
machine_profile.MIN_SESSION_ROWS rows so single-sample noise does not
inflate the series).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from agentflow_loop import machine_profile as mp

#: Fixed cost of the OS itself, always held back from the predicted free
#: RAM (the spec's OS reserve).
OS_RESERVE_GB = 2.0

#: A running app counts as profiled - its session peaks may drive the
#: prediction - once this many session records exist for it.
MIN_SESSIONS_PROFILE = 5

#: Confidence gates on the driving series: below these the model returns
#: numbers for display only; CONF_HIGH_N and up is "high".
CONF_LOW_SESSIONS = 5
CONF_LOW_BUCKET_N = 10
CONF_HIGH_N = 20

#: An hour-of-week counts as proven-quiet evidence only when every
#: contributing category bucket feeding it has at least this many samples.
GAP_MIN_BUCKET_N = 10

#: Default quiet threshold: summed p90 use under 25% CPU and under 40% of
#: total RAM.
GAP_CPU_PCT = 25.0
GAP_RSS_FRAC = 0.40

#: Bound on the quiet_until forward scan - one full hour-of-week cycle.
QUIET_SCAN_H = 168

#: The harness's own category (machine_scrub.CATEGORIES): excluded from
#: every sum here because the caller prices agent load separately.
HARNESS_CAT = "harness"
HARNESS_KEY = f"cat:{HARNESS_CAT}"

_MB_PER_GB = 1024.0


@dataclass(frozen=True)
class Headroom:
    """predict()'s answer: free RAM (GB) and CPU (%) over the horizon, the
    confidence a caller may act on, a human-readable basis naming the
    driving series, and the end of the quiet window `now` sits in (None
    when the current hour is not proven quiet)."""
    ram_free_gb: float
    cpu_free_pct: float
    confidence: str
    basis: str
    quiet_until: datetime | None = None


# --- small tolerant readers -----------------------------------------------------


def _num(value):
    """float(value) or None - one tolerant read for every untrusted field."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _aware(now):
    """`now` as an aware datetime (a naive stamp reads as local time, the
    same rule machine_profile.parse_ts applies); None when unusable."""
    if not isinstance(now, datetime):
        return None
    return now if now.tzinfo is not None else now.astimezone()


def _ram_total(source):
    """ram_total_gb out of a totals-shaped dict; None when absent."""
    return _num(source.get("ram_total_gb")) if isinstance(source, dict) else None


def _has_data(profile):
    """True when the dict carries anything the model can read - buckets or
    session stores - vs the empty()/malformed case."""
    for key in ("buckets", "open"):
        value = profile.get(key)
        if isinstance(value, dict) and value:
            return True
    for key in ("sessions", "closed"):
        value = profile.get(key)
        if isinstance(value, list) and value:
            return True
    return False


def _level(n, low_below):
    """low / medium / high for a driving series of n samples."""
    if n < low_below:
        return "low"
    return "high" if n >= CONF_HIGH_N else "medium"


def _running(running):
    """(app_names, categories) normalized out of the `running` argument.

    Accepted forms: a bare iterable of scrubbed exe names; an iterable of
    (app, cat) pairs or {"app", "cat"} dicts; or a 2-sequence
    (apps_iterable, cats_set). Anything else yields two empty sets. The
    category set is accepted for callers that track categories; per-app
    categories are resolved from the profile's session records and app_cat
    map, which is where the fold records them."""
    apps, cats = set(), set()
    if running is None:
        return apps, cats
    if isinstance(running, str):
        return {running.lower()}, cats
    try:
        items = list(running)
    except TypeError:
        return apps, cats
    if len(items) == 2 \
            and isinstance(items[0], (list, tuple, set, frozenset)) \
            and isinstance(items[1], (set, frozenset)):
        seq_apps, seq_cats = items
        return ({str(a).strip().lower() for a in seq_apps},
                {str(c) for c in seq_cats})
    for it in items:
        if isinstance(it, str):
            apps.add(it.strip().lower())
        elif isinstance(it, dict):
            if it.get("app"):
                apps.add(str(it["app"]).strip().lower())
            if it.get("cat"):
                cats.add(str(it["cat"]))
        elif isinstance(it, (list, tuple)) and len(it) == 2 \
                and all(isinstance(x, str) for x in it):
            apps.add(it[0].strip().lower())
            cats.add(it[1])
        elif isinstance(it, (list, tuple, set, frozenset)):
            apps |= {str(a).strip().lower() for a in it}
    return apps, cats


# --- profile access -------------------------------------------------------------


def _app_sessions(profile):
    """{app: [normalized session record]} from the profile's session stores
    (`sessions`, `closed`, `open` - see the module docstring). Each record
    keeps only cat, peak_rss_mb and peak_cpu."""
    out = {}

    def add(app, cat, peak_rss_mb, peak_cpu):
        app = str(app or "").strip().lower()
        if not app:
            return
        out.setdefault(app, []).append(
            {"cat": str(cat or ""), "peak_rss_mb": _num(peak_rss_mb),
             "peak_cpu": _num(peak_cpu)})

    for key in ("sessions", "closed"):
        records = profile.get(key)
        if not isinstance(records, list):
            continue
        for rec in records:
            if isinstance(rec, dict):
                add(rec.get("app"), rec.get("cat"),
                    rec.get("peak_rss_mb"), rec.get("peak_cpu"))
    live = profile.get("open")
    if isinstance(live, dict):
        for key, sess in live.items():
            if not isinstance(sess, dict):
                continue
            try:
                if int(sess.get("n") or 0) < mp.MIN_SESSION_ROWS:
                    continue
            except (TypeError, ValueError):
                continue
            add(sess.get("app") or key, sess.get("cat"),
                sess.get("peak_rss"), sess.get("peak_cpu"))
    return out


def _app_cat(profile, app, recs):
    """The app's category: its latest session record's cat, else the
    profile's app_cat map."""
    if recs and recs[-1].get("cat"):
        return recs[-1]["cat"]
    app_cat = profile.get("app_cat")
    return app_cat.get(app) if isinstance(app_cat, dict) else None


def _hour_parts(profile, how):
    """[(n, rss_p90_mb, cpu_p90)] for each cat:* bucket at hour-of-week
    `how` - cat:harness excluded, a metric is None when its reservoir is
    empty."""
    out = []
    buckets = profile.get("buckets")
    if not isinstance(buckets, dict):
        return out
    for key, hours in buckets.items():
        key = str(key)
        if not key.startswith("cat:") or key == HARNESS_KEY:
            continue
        if not isinstance(hours, dict):
            continue
        bucket = hours.get(str(how))
        if not isinstance(bucket, dict):
            continue
        out.append((mp.bucket_observations(bucket),
                    mp.percentile(mp.bucket_values(bucket, "rss_mb"), 0.90),
                    mp.percentile(mp.bucket_values(bucket, "cpu"), 0.90)))
    return out


def _hour_sums(parts):
    """(rss_mb, cpu_pct) - the summed p90 across a _hour_parts list."""
    return (sum(r or 0.0 for _n, r, _c in parts),
            sum(c or 0.0 for _n, _r, c in parts))


def _covered_hows(now, minutes, tz):
    """The hour-of-week indices the interval [now, now + minutes) touches -
    wraps 167 -> 0 and lands a mid-hour start in both hours."""
    seconds_into_hour = now.minute * 60 + now.second
    count = max(1, math.ceil((seconds_into_hour + minutes * 60.0) / 3600.0))
    base = now.replace(minute=0, second=0, microsecond=0)
    return [mp.hour_of_week(base + timedelta(hours=i), tz)
            for i in range(count)]


def _p90(values):
    """p90 of the non-None values, 0.0 when the series is empty."""
    vals = [v for v in values if v is not None]
    p = mp.percentile(vals, 0.90)
    return p if p is not None else 0.0


# --- the quiet-window scan -------------------------------------------------------


def _is_quiet(parts, cpu_lim, rss_lim_mb):
    """The gaps() quiet test for one hour's _hour_parts: at least one
    contributing bucket, every bucket proven (n >= GAP_MIN_BUCKET_N), and
    the summed p90 under the limits. An unobserved hour is unproven, not
    quiet."""
    if not parts:
        return False
    if any(n < GAP_MIN_BUCKET_N for n, _r, _c in parts):
        return False
    rss, cpu = _hour_sums(parts)
    return rss < rss_lim_mb and cpu < cpu_lim


def _gap_limits(threshold, totals, profile):
    """(cpu_lim_pct, rss_lim_mb, ram_total_gb|None) for gaps(): `threshold`
    may be a dict (cpu_pct, rss_gb or rss_frac of the resolved total,
    optionally its own ram_total_gb), a bare number (cpu_pct) or None for
    the defaults. The RAM total resolves from threshold, then `totals`,
    then profile["totals"] / ["machine"] / a top-level key."""
    cpu_lim, rss_gb, frac = GAP_CPU_PCT, None, GAP_RSS_FRAC
    if isinstance(threshold, dict):
        v = _num(threshold.get("cpu_pct"))
        if v is not None:
            cpu_lim = v
        rss_gb = _num(threshold.get("rss_gb"))
        v = _num(threshold.get("rss_frac"))
        if v is not None:
            frac = v
    else:
        v = _num(threshold)
        if v is not None:
            cpu_lim = v
    ram_total = _ram_total(totals) or _ram_total(threshold)
    if ram_total is None and isinstance(profile, dict):
        for key in ("totals", "machine"):
            ram_total = _ram_total(profile.get(key))
            if ram_total is not None:
                break
        if ram_total is None:
            ram_total = _ram_total(profile)
    if rss_gb is None and ram_total:
        rss_gb = frac * ram_total
    return (cpu_lim, rss_gb * _MB_PER_GB if rss_gb is not None else None,
            ram_total)


def gaps(profile, now, within_h=24.0, threshold=None, totals=None, tz=None):
    """[(start, end, ram_free_gb, cpu_free_pct)] - the contiguous
    hour-of-week windows inside `within_h` hours (hour-aligned from the
    current hour) whose summed p90 use stays under `threshold`. Each
    window's frees are the tightest hour in the run. Needs a resolvable
    RAM total (see _gap_limits); with none there are no provable windows
    -> []. Never raises."""
    if not isinstance(profile, dict) or not _has_data(profile):
        return []
    now = _aware(now)
    if now is None:
        return []
    cpu_lim, rss_lim_mb, ram_total = _gap_limits(threshold, totals, profile)
    if ram_total is None or rss_lim_mb is None:
        return []
    try:
        n_hours = max(1, math.ceil(float(within_h)))
    except (TypeError, ValueError):
        n_hours = 24
    base = now.replace(minute=0, second=0, microsecond=0)
    per_hour = [(base + timedelta(hours=i),
                 _hour_parts(profile,
                             mp.hour_of_week(base + timedelta(hours=i), tz)))
                for i in range(n_hours)]
    windows = []
    i = 0
    while i < n_hours:
        if not _is_quiet(per_hour[i][1], cpu_lim, rss_lim_mb):
            i += 1
            continue
        j, rss_use, cpu_use = i, 0.0, 0.0
        while j < n_hours and _is_quiet(per_hour[j][1], cpu_lim, rss_lim_mb):
            rss, cpu = _hour_sums(per_hour[j][1])
            rss_use, cpu_use = max(rss_use, rss), max(cpu_use, cpu)
            j += 1
        windows.append(
            (per_hour[i][0], per_hour[j - 1][0] + timedelta(hours=1),
             round(max(0.0, ram_total - OS_RESERVE_GB
                       - rss_use / _MB_PER_GB), 2),
             round(min(100.0, max(0.0, 100.0 - cpu_use)), 1)))
        i = j
    return windows


def _quiet_until(profile, now, ram_total, tz):
    """End of the contiguous quiet window containing `now` - the gaps()
    hour test walked forward from the current hour, bounded at
    QUIET_SCAN_H - or None when the current hour is not proven quiet."""
    if not ram_total:
        return None
    cpu_lim, rss_lim_mb, _t = _gap_limits(None, {"ram_total_gb": ram_total},
                                          profile)
    if rss_lim_mb is None:
        return None
    base = now.replace(minute=0, second=0, microsecond=0)
    for i in range(QUIET_SCAN_H):
        parts = _hour_parts(
            profile, mp.hour_of_week(base + timedelta(hours=i), tz))
        if not _is_quiet(parts, cpu_lim, rss_lim_mb):
            return base + timedelta(hours=i) if i else None
    return base + timedelta(hours=QUIET_SCAN_H)


# --- the model --------------------------------------------------------------------


def confidence(profile, running, now=None, tz=None):
    """The confidence a predict() call would report for this running set:
    the session count of the strongest profiled running app, else the
    bucket samples at `now`'s hour-of-week. A missing `now` cannot name a
    driving bucket series -> "low"."""
    if not isinstance(profile, dict):
        return "low"
    sessions = _app_sessions(profile)
    best = 0
    for app in _running(running)[0]:
        recs = sessions.get(app)
        if not recs or _app_cat(profile, app, recs) == HARNESS_CAT:
            continue
        best = max(best, len(recs))
    if best:
        return _level(best, CONF_LOW_SESSIONS)
    now = _aware(now)
    if now is None:
        return "low"
    n = sum(n for n, _r, _c in
            _hour_parts(profile, mp.hour_of_week(now, tz)))
    return _level(n, CONF_LOW_BUCKET_N)


def predict(profile, now, running, totals, horizon_min=60, tz=None):
    """The Headroom the machine probably has over the next `horizon_min`
    minutes (the spec's 30/60/120, though any positive number works). See
    the module docstring for the two pricing paths; never raises, never
    reads a clock or a file."""
    ram_total = _ram_total(totals) or 0.0
    fallback = Headroom(round(max(0.0, ram_total - OS_RESERVE_GB), 2),
                        100.0, "low", "no profile", None)
    if not isinstance(profile, dict) or not _has_data(profile):
        return fallback
    now = _aware(now)
    if now is None:
        return fallback
    horizon = _num(horizon_min)
    if horizon is None or horizon <= 0:
        horizon = 60.0

    sessions = _app_sessions(profile)
    contrib = []
    for app in sorted(_running(running)[0]):
        recs = sessions.get(app)
        if not recs or len(recs) < MIN_SESSIONS_PROFILE:
            continue
        cat = _app_cat(profile, app, recs)
        if cat == HARNESS_CAT:
            continue
        contrib.append((app, cat or "other", len(recs),
                        _p90(r["peak_rss_mb"] for r in recs),
                        _p90(r["peak_cpu"] for r in recs)))
    if contrib:
        rss_mb = sum(p[3] for p in contrib)
        cpu = sum(p[4] for p in contrib)
        level = _level(min(p[2] for p in contrib), CONF_LOW_SESSIONS)
        basis = "; ".join(
            f"{cat} {app} running: p90 {rss / _MB_PER_GB:.1f} GB, "
            f"CPU {cpu_p:.0f}%, n={n} sessions"
            for app, cat, n, rss, cpu_p in contrib)
    else:
        stats = []
        for how in _covered_hows(now, horizon, tz):
            parts = _hour_parts(profile, how)
            rss_h, cpu_h = _hour_sums(parts)
            stats.append((rss_h, cpu_h, sum(n for n, _r, _c in parts)))
        best_rss = max(s[0] for s in stats)
        best_cpu = max(s[1] for s in stats)
        # The driving series: the binding hour's samples - and when the max
        # is 0 (no use measured), the weakest covered hour, since the
        # "nothing running" claim is only as strong as its thinnest hour.
        n_rss = min((s[2] for s in stats if s[0] == best_rss),
                    default=0) if best_rss else min(s[2] for s in stats)
        n_cpu = min((s[2] for s in stats if s[1] == best_cpu),
                    default=0) if best_cpu else min(s[2] for s in stats)
        rss_mb, cpu = best_rss, best_cpu
        level = _level(min(n_rss, n_cpu), CONF_LOW_BUCKET_N)
        basis = f"hour-of-week p90 over next {horizon:g} min"

    ram_free = max(0.0, ram_total - OS_RESERVE_GB - rss_mb / _MB_PER_GB)
    cpu_free = min(100.0, max(0.0, 100.0 - cpu))
    return Headroom(round(ram_free, 2), round(cpu_free, 1), level, basis,
                    _quiet_until(profile, now, ram_total, tz))
