"""Adaptive verify time limits (Verify_Adaptive_Time_Limits_Directive).

Fixed wall-clock limits were the verify lane's only answer to a suite that
slows down on a loaded box. Tower A, 2026-11-21: three full-tier runs
burned the 18000s cap and died at ~86-88% progress - steadily advancing the
whole time - while the same tier had taken ~40 min on 2026-10-17. A timeout
kill used to record `not_safe`, the same outcome a red suite earns, so an
infrastructure kill read as a defect on the diff.

This module is the directive's three phases behind one config section:

- P1 (the runner): `run_watched` replaces `procs.run_killing_tree` when
  `[verify.adaptive] enabled = true`. It streams the suite's output while it
  runs, tracks pytest-style `[ NN%]` progress markers (and any output as an
  activity signal for marker-less runners), and knows three kills: the same
  hard ceiling as before (`<timed out>`), a stall kill when the progress
  signal has not advanced for `stall_s` (`<stalled>`), and - with
  `project_action = "abort"` - a projection kill when
  `elapsed / pct` says the suite cannot finish inside `limit x slack`
  (`<projected over limit>`). `project_action = "warn"` (the default) never
  kills early: it stamps a `<projection warn: ...>` line into the output so
  the report records the projected total while the run keeps its full
  ceiling. A suite that keeps advancing is never killed before the hard
  ceiling, and a cold-start reseed can RAISE the ceiling for a suite with
  no measured history.
- P2 (the outcome): `kill_marker`/`kill_reason_text` name every early stop
  ("timeout", "stalled", "projected_over_limit") so verify_reports can file
  it as `inconclusive` instead of `not_safe`, and the lane parks the
  (repo, branch, sha) in the same backoff ledger it already used for
  timeouts - one durable record carrying the reason and the tier, never a
  tight retry loop.
- P3 (the scale): `scaled_measured_limit` sizes the limit from the p90 of
  the last `history_runs` green runs for that (repo, tier), scaled by the
  share of the box the suite is expected to get (the median mean_cpu share
  past verify-suite runs consumed, vs `100 - current cpu_load`), clamped to
  [tier default, `limit_cap_s`]. With no green record the run seeds its own
  ceiling from cold-start throughput. `capacity_check` answers "would this
  tier's projected run even fit under the cap" so the lane can leave a head
  for a faster installation instead of starting a run it must lose.

`enabled = false` (the default) is byte-identical to the old behavior:
`_run` keeps calling `procs.run_killing_tree`, `measured_limit` keeps its
newest-record semantics, no warn marker, no stall or projection kill. A
missing marker, a missing ledger, or an unreadable resource reading all
fall back to today's limit and today's run. Nothing here changes the
green/red verdict, `-n` sizing, lane width, `heavy_test_slot`, or the
governor's CPU caps.
"""

from __future__ import annotations

import os
import re
import statistics
import subprocess
import threading
import time

from agentflow_loop import procs, resource_sampler, verify_recipe

#: `[verify.adaptive]` - inside the existing permissive [verify] section so
#: an old process reading a new agentflow.toml only sees unknown keys in a
#: known section (same posture as verify.heavy_slot).
SECTION = "adaptive"

ADAPTIVE_DEFAULTS = {
    "enabled": False,
    "stall_s": 1800,
    "project_min_pct": 10,
    "project_min_s": 900,
    "project_slack": 1.25,
    "project_action": "warn",
    "cold_start_s": 300,
    "inconclusive_backoff_s": 86400,
    "history_runs": 7,
    "limit_cap_s": 21600,
}

_NUM_KEYS = ("stall_s", "project_min_pct", "project_min_s", "cold_start_s",
             "inconclusive_backoff_s", "history_runs", "limit_cap_s")

#: The markers `_run` appends to a killed run's output, each on its own
#: line - `<timed out>` predates this module. Every marker on the left maps
#: to the kill reason stored on the report and in the park ledger.
KILL_MARKERS = (
    (verify_recipe.TIMED_OUT, "timeout"),
    ("<stalled>", "stalled"),
    ("<projected over limit>", "projected_over_limit"),
)
KILL_REASONS = tuple(name for _, name in KILL_MARKERS)
NEVER_JUDGED = "; the suite never judged the branch"

_STALL_NOTE_RE = re.compile(r"no progress for (\d+(?:\.\d+)?)s")
_PROJ_NOTE_RE = re.compile(
    r"elapsed (\d+(?:\.\d+)?)s at (\d+(?:\.\d+)?)% projects "
    r"(\d+(?:\.\d+)?)s \(limit (\d+(?:\.\d+)?)s")
_WARN_RE = re.compile(
    r"<projection warn: elapsed (\d+(?:\.\d+)?)s at (\d+(?:\.\d+)?)% "
    r"projects (\d+(?:\.\d+)?)s over limit ([^>]+)s>")


def _num(val, default: float) -> float:
    try:
        if isinstance(val, bool):
            return default
        n = float(val)
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


def _secs(seconds) -> str:
    try:
        return str(int(float(seconds) + 0.5))
    except (TypeError, ValueError):
        return "?"


def config_for(settings) -> dict:
    """`[verify.adaptive]` merged over ADAPTIVE_DEFAULTS; the known keys get
    normalized (numeric floors at 0, project_action restricted to
    warn/abort). Anything unreadable answers the defaults."""
    raw = getattr(settings, "verify", None) or {}
    section = raw.get(SECTION) if isinstance(raw, dict) else None
    cfg = dict(ADAPTIVE_DEFAULTS)
    if isinstance(section, dict):
        for key, val in section.items():
            if key in cfg:
                cfg[key] = val
    for key in _NUM_KEYS:
        cfg[key] = _num(cfg[key], ADAPTIVE_DEFAULTS[key])
    cfg["project_slack"] = _num(cfg["project_slack"],
                                ADAPTIVE_DEFAULTS["project_slack"])
    cfg["project_slack"] = max(1.0, cfg["project_slack"])
    cfg["enabled"] = cfg["enabled"] if isinstance(cfg["enabled"], bool) \
        else str(cfg["enabled"]).strip().lower() in ("1", "true", "yes", "on")
    cfg["project_action"] = str(cfg["project_action"]).strip().lower()
    if cfg["project_action"] not in ("warn", "abort"):
        cfg["project_action"] = ADAPTIVE_DEFAULTS["project_action"]
    return cfg


def install_config() -> dict:
    """The install's `[verify.adaptive]` config, loaded the same fail-soft
    way heavy_test_slot._settings loads: a missing/unreadable config file
    answers the defaults (adaptive off), it never breaks a run."""
    try:
        from agentflow_loop import config as loop_config
        return config_for(loop_config.load())
    except Exception:                                            # noqa: BLE001
        return dict(ADAPTIVE_DEFAULTS)


def enabled(cfg) -> bool:
    return bool((cfg or {}).get("enabled"))


def kill_marker(lines) -> str | None:
    """The kill reason a run's output names - the runner's note is matched as
    a substring because `_run` appends the marker after arbitrary tail text.
    None means the run ended on its own (green or red verdict, or a crash)."""
    text = "\n".join(str(ln) for ln in lines) \
        if isinstance(lines, (list, tuple)) else str(lines or "")
    for marker, reason in KILL_MARKERS:
        if marker in text:
            return reason
    return None


def kill_marker_strict(lines) -> str | None:
    """Own-line marker match for the lane's park check - the same posture
    verify_lane_skip.timed_out already took (`the <timed out> word mid-line`
    is commentary, not a kill)."""
    marks = {m: r for m, r in KILL_MARKERS}
    for ln in (str(x).strip() for x in (lines or [])):
        if ln in marks:
            return marks[ln]
    return None


def warn_marker(lines) -> str | None:
    """The `<projection warn: ...>` line a warn-mode run stamped, if any."""
    text = "\n".join(str(ln) for ln in lines) \
        if isinstance(lines, (list, tuple)) else str(lines or "")
    m = _WARN_RE.search(text)
    return m.group(0) if m else None


def projected_total_of(lines) -> float | None:
    """The projected total seconds a projection note or warn marker recorded
    (`elapsed/(pct/100)` at the time), else None."""
    text = "\n".join(str(ln) for ln in lines) \
        if isinstance(lines, (list, tuple)) else str(lines or "")
    m = _PROJ_NOTE_RE.search(text) or _WARN_RE.search(text)
    try:
        return float(m.group(3)) if m else None
    except (TypeError, ValueError, IndexError):
        return None


def elapsed_of(lines) -> float | None:
    text = "\n".join(str(ln) for ln in lines) \
        if isinstance(lines, (list, tuple)) else str(lines or "")
    m = _PROJ_NOTE_RE.search(text) or _WARN_RE.search(text)
    try:
        return float(m.group(1)) if m else None
    except (TypeError, ValueError, IndexError):
        return None


def stalled_reason(lines, limit_s: int) -> str:
    """The `stalled` stop's report reason: the gap the watchdog measured (or
    the configured limit when the note is unreadable), the last observed
    progress, and the 'never judged' clause every early stop carries."""
    text = "\n".join(str(ln) for ln in lines)
    m = _STALL_NOTE_RE.search(text)
    gap = m.group(1) if m else _secs(limit_s)
    pct = verify_recipe.progress_of(lines)
    return (f"stalled: no progress for {gap}s at ~{pct}% progress; "
            f"process tree killed{NEVER_JUDGED}")


def projected_reason(lines, limit_s: int) -> str:
    """The `projected_over_limit` stop's report reason: elapsed, observed
    progress, projected total, the limit it was compared against, and the
    'never judged' clause."""
    text = "\n".join(str(ln) for ln in lines)
    m = _PROJ_NOTE_RE.search(text)
    if m:
        elapsed, pct, projected, limit = m.groups()
        return (f"projected over limit: elapsed {_secs(elapsed)}s at ~{pct}% "
                f"projects {_secs(projected)}s (limit {_secs(limit)}s); "
                f"process tree killed{NEVER_JUDGED}")
    return (f"projected over limit: stopped early on the projection "
            f"(limit {_secs(limit_s)}s); process tree killed{NEVER_JUDGED}")


def kill_reason_text(lines, limit_s: int, reason: str | None,
                     adaptive: bool = True) -> str:
    """The report reason for any early stop; `timeout` keeps
    verify_recipe.timeout_reason's shape, with the NEVER_JUDGED clause only
    when `adaptive` (disabled installs keep the pre-adaptive text byte for
    byte; stalled/projected stops only exist under adaptive)."""
    if reason == "stalled":
        return stalled_reason(lines, limit_s)
    if reason == "projected_over_limit":
        return projected_reason(lines, limit_s)
    return verify_recipe.timeout_reason(lines, limit_s, never_judged=adaptive)


# ---- P1: the watched runner --------------------------------------------------


def _drain(stream, key: str, parts: dict, state: dict, lock, clock) -> None:
    """Reader thread: feed one stream into parts, stamp the activity and the
    newest progress marker. Any read failure just ends the stream's share."""
    try:
        for line in stream:
            now = clock()
            with lock:
                parts[key].append(line)
                state["activity_t"] = now
                m = verify_recipe._PROGRESS_RE.search(str(line))
                if m is not None:
                    state["pct"] = int(m.group(1))
                    state["marker_t"] = now
    except Exception:                                            # noqa: BLE001
        pass


def _kill_and_drain(proc, parts: dict, lock) -> str:
    """Same drain discipline procs.run_killing_tree uses after a tree kill:
    one bounded communicate for whatever the dead tree left in the pipes."""
    procs._kill_tree(proc)
    try:
        out, err = proc.communicate(timeout=procs._DRAIN_TIMEOUT_S)
    except Exception:                                            # noqa: BLE001
        out, err = "", ""
    with lock:
        if out:
            parts["out"].append(out)
        if err:
            parts["err"].append(err)
    return "".join(parts["out"]) + "".join(parts["err"])


def run_watched(command, cwd, *, shell, timeout, env=None, creationflags=0,
                cfg, on_spawn=None, popen=subprocess.Popen,
                clock=time.monotonic, sleeper=time.sleep, poll_s=0.25):
    """The adaptive counterpart of procs.run_killing_tree. Spawns the suite
    with the same stdio shape, drains both pipes on reader threads so the
    progress signal is visible WHILE the run advances (communicate() only
    returns at the end, which is why the old seam could never watch), and
    answers `(code, out)` where code is the exit code or one of the kill
    codes "timeout" | "stalled" | "projected" - the caller maps them onto
    the KILL_MARKERS text.

    Kill order each poll tick: the hard ceiling first (a run may always use
    its full limit), then the stall watchdog (the progress signal - markers,
    or any output for a marker-less runner - flat for stall_s), then, per
    progress-marker CHANGE, the projection `elapsed/(pct/100) > ceiling x
    slack` (abort kills, warn stamps a marker once), then the cold-start
    reseed (a seed-enabled run with no measured history may RAISE its
    ceiling toward 1.5x its own projected total, capped at limit_cap_s)."""
    kwargs = dict(cwd=cwd, shell=shell, env=env,
                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                  stdin=subprocess.DEVNULL, text=True,
                  encoding="utf-8", errors="replace")
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc = popen(command, creationflags=creationflags | procs._NO_WINDOW,
                 **kwargs)
    if on_spawn is not None:
        try:
            on_spawn(proc)
        except Exception:                                        # noqa: BLE001
            pass
    parts: dict = {"out": [], "err": []}
    state = {"activity_t": clock(), "marker_t": None, "pct": None}
    lock = threading.Lock()
    readers = [
        threading.Thread(target=_drain, daemon=True,
                         args=(proc.stdout, "out", parts, state, lock, clock)),
        threading.Thread(target=_drain, daemon=True,
                         args=(proc.stderr, "err", parts, state, lock, clock)),
    ]
    for reader in readers:
        reader.start()
    start, ceiling = clock(), float(timeout)
    warned, cold_seeded = False, False
    stall_s = float(_num(cfg.get("stall_s"), 0))
    min_pct = float(_num(cfg.get("project_min_pct"), 0))
    min_s = float(_num(cfg.get("project_min_s"), 0))
    slack = float(_num(cfg.get("project_slack"), 1.1)) or 1.1
    cold_s = float(_num(cfg.get("cold_start_s"), 0))
    cap_s = float(_num(cfg.get("limit_cap_s"), ADAPTIVE_DEFAULTS["limit_cap_s"]))
    reason, note = None, ""
    seen_marker = None          # the (stamp, pct) the projection last judged
    projected = None            # the projection that marker produced
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        now, elapsed = clock(), clock() - start
        if elapsed >= ceiling:
            reason = "timeout"
            note = f"timed out after {_secs(elapsed)}s (limit {_secs(ceiling)}s)"
            break
        with lock:
            activity_t, marker_t, pct = \
                state["activity_t"], state["marker_t"], state["pct"]
        progress_t = marker_t if marker_t is not None else activity_t
        if stall_s > 0 and now - progress_t >= stall_s:
            reason = "stalled"
            note = f"stalled: no progress for {_secs(now - progress_t)}s"
            break
        if pct is not None and pct > 0 and (marker_t, pct) != seen_marker:
            # Once per progress-marker CHANGE (spec): elapsed is the time the
            # marker arrived, so a run parked on one long test is never
            # re-projected as its idle time grows (the stall watchdog and the
            # hard ceiling cover that case). A single early marker still
            # feeds the projection and the cold-start reseed.
            seen_marker = (marker_t, pct)
            m_elapsed = marker_t - start
            projected = m_elapsed * 100.0 / pct
            if pct >= min_pct and m_elapsed >= min_s \
                    and projected > ceiling * slack:
                if cfg.get("project_action") == "abort":
                    reason = "projected"
                    note = (f"projected over limit: elapsed "
                            f"{_secs(m_elapsed)}s at {pct}% projects "
                            f"{_secs(projected)}s (limit "
                            f"{_secs(ceiling)}s x{slack} slack)")
                    break
                if not warned:
                    warned = True
                    with lock:
                        parts["out"].append(
                            f"<projection warn: elapsed "
                            f"{_secs(m_elapsed)}s at {pct}% projects "
                            f"{_secs(projected)}s over limit "
                            f"{_secs(ceiling)}s>\n")
        if projected is not None:
            if cfg.get("cold_start_seed") and not cold_seeded \
                    and elapsed >= cold_s:
                cold_seeded = True
                ceiling = max(ceiling, min(cap_s, 1.5 * projected))
        sleeper(poll_s)
    if reason is not None:
        tail = _kill_and_drain(proc, parts, lock).strip()
        note = f"{note}; process tree killed"
        return reason, f"{note}: {tail[-procs._OUTPUT_TAIL_CHARS:]}" \
            if tail else note
    for reader in readers:
        reader.join(timeout=1.0)
    with lock:
        combined = "".join(parts["out"]) + "".join(parts["err"])
    return rc, combined.strip()


# ---- P2: the inconclusive park -----------------------------------------------


def inconclusive_retry_due(report, now=None, backoff_s=None) -> bool:
    """True for a stored `inconclusive` report old enough that a scan may
    file for the same sha again - the request path's analogue of the lane's
    park ledger (scan candidates get their park from verify_lane_skip)."""
    if not isinstance(report, dict) or report.get("outcome") != "inconclusive":
        return False
    from datetime import datetime, timezone
    try:
        at = datetime.fromisoformat(str(report.get("checked_at") or ""))
    except ValueError:
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    window = backoff_s if backoff_s else ADAPTIVE_DEFAULTS["inconclusive_backoff_s"]
    age = ((now or datetime.now(timezone.utc)) - at).total_seconds()
    return age >= float(window)


# ---- P3: the scale -----------------------------------------------------------

def expected_share(cpu_pct) -> float | None:
    """The share of the box a suite started now is expected to get: `100 -
    current cpu load`, floored so a saturated box never divides by ~0."""
    try:
        return max(5.0, 100.0 - float(cpu_pct))
    except (TypeError, ValueError):
        return None


def cpu_load(cpu_pct=None):
    """The injected reading, else the box's own cpu_load_pct - any failure
    answers None so the ratio falls back to 1 (today's limit)."""
    if cpu_pct is not None:
        try:
            return float(cpu_pct)
        except (TypeError, ValueError):
            return None
    try:
        from agentflow_loop import resources
        return float(resources.cpu_load_pct(0.25))
    except Exception:                                            # noqa: BLE001
        return None


def baseline_share(run_records, *, runs: int = 7) -> float | None:
    """Median box-share past verify-suite runs actually consumed: the mean_cpu
    field resource_sampler records (percent of ONE cpu) normalized by core
    count. None when there is no usable sample - ratio then stays 1."""
    shares = []
    for rec in (run_records or []):
        try:
            if rec.get("agent_kind") != "verify-suite":
                continue
            mean = float(rec.get("mean_cpu") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if mean > 0:
            shares.append(mean)
    if not shares:
        return None
    cores = os.cpu_count() or 1
    recent = shares[-int(runs):] if runs > 0 else shares
    try:
        return statistics.median(recent) / cores
    except (TypeError, statistics.StatisticsError):
        return None


def _repo_durations(records, repo: str, tier: str, n: int) -> list:
    """The last n durations of green result records for this (repo, tier),
    newest first. A usable record is a real suite run - `type` "result",
    `safe` true, not a cache hit (its duration is the lookup, not a run) -
    with a finite positive duration_s; corrupt entries are skipped, not
    trusted."""
    out = []
    for rec in reversed(list(records or [])):
        if not isinstance(rec, dict) or rec.get("type") != "result" \
                or rec.get("repo") != repo or rec.get("safe") is not True \
                or (rec.get("tier") or "full") != (tier or "full") \
                or rec.get("cached"):
            continue
        try:
            duration = float(rec.get("duration_s") or 0)
        except (TypeError, ValueError):
            continue
        if duration > 0:
            out.append(duration)
        if len(out) >= n:
            break
    return out


def scaled_measured_limit(records, repo: str, tier: str, default_s,
                          *, cpu_pct=None, run_records=None, cfg=None) -> int | None:
    """P3: `1.5 x p90(green durations for repo,tier) x (baseline share /
    expected share now)`, clamped to [tier default, limit_cap_s]. None when
    no green record exists - the cold-start reseed covers that case at run
    time. An unreadable cpu reading keeps ratio 1 (today's behavior)."""
    cfg = cfg or dict(ADAPTIVE_DEFAULTS)
    n = max(1, int(_num(cfg.get("history_runs"),
                        ADAPTIVE_DEFAULTS["history_runs"])))
    durations = _repo_durations(records, repo, tier, n)
    if not durations:
        return None
    base = resource_sampler.p90(durations) or max(durations)
    baseline = baseline_share(run_records, runs=n)
    expected = expected_share(cpu_load(cpu_pct))
    ratio = baseline / expected if baseline and expected else 1.0
    floor = max(1.0, float(default_s or 0))
    cap = float(_num(cfg.get("limit_cap_s"), ADAPTIVE_DEFAULTS["limit_cap_s"]))
    return int(min(cap, max(floor, 1.5 * base * ratio)) + 0.5)


def projected_seconds(records, repo: str, tier: str,
                      *, cpu_pct=None, run_records=None, cfg=None) -> float | None:
    """What the suite is expected to take NOW: p90 of the green (repo, tier)
    durations scaled by the same share ratio scaled_measured_limit uses.
    None without records - an unknown cost is never a reason to skip."""
    cfg = cfg or dict(ADAPTIVE_DEFAULTS)
    n = max(1, int(_num(cfg.get("history_runs"),
                        ADAPTIVE_DEFAULTS["history_runs"])))
    durations = _repo_durations(records, repo, tier, n)
    if not durations:
        return None
    base = resource_sampler.p90(durations) or max(durations)
    baseline = baseline_share(run_records, runs=n)
    expected = expected_share(cpu_load(cpu_pct))
    ratio = baseline / expected if baseline and expected else 1.0
    return base * ratio


def capacity_check(records, repo: str, tier: str, default_s,
                   *, cpu_pct=None, run_records=None, cfg=None) -> dict:
    """Would a `tier` run for `repo`, started now, fit under the cap it would
    get? `projected > limit_cap_s` means the run must lose by construction:
    the lane leaves the head for a faster installation rather than starting
    it. With no usable projection the answer is `fits` - never refuse on
    doubt."""
    cfg = cfg or dict(ADAPTIVE_DEFAULTS)
    cap = float(_num(cfg.get("limit_cap_s"), ADAPTIVE_DEFAULTS["limit_cap_s"]))
    projected = projected_seconds(records, repo, tier, cpu_pct=cpu_pct,
                                  run_records=run_records, cfg=cfg)
    limit = scaled_measured_limit(records, repo, tier, default_s,
                                  cpu_pct=cpu_pct, run_records=run_records,
                                  cfg=cfg)
    return {"fits": projected is None or projected <= cap,
            "projected_s": projected,
            "limit_s": limit if limit is not None
            else max(1, int(default_s or 0)),
            "cap_s": cap,
            "expected_share": expected_share(cpu_load(cpu_pct))}


def capacity_gate(settings, state_dir, repo: str, tier: str, cfg,
                  *, cpu_pct=None) -> dict | None:
    """The lane's "would this tier's projected run even fit" answer for
    `repo`, or None when the ledgers/readings cannot be had - the gate never
    refuses on doubt. Reads the suite-results ledger and the resource-runs
    ledger itself so the caller stays a one-liner; only meaningful under
    [verify.adaptive] enabled."""
    try:
        from agentflow_loop import resource_sampler_io, verify_lane_requests
        from agentflow_loop import verify as verify_mod
        from pathlib import Path
        ledger = verify_lane_requests.default_ledger(settings)
        records = ledger.read() if ledger is not None else []
        run_records = resource_sampler_io.read_records(
            resource_sampler_io.runs_path(Path(state_dir))) \
            if state_dir is not None else []
        return capacity_check(
            records, repo, tier,
            verify_mod._tier_timeout_default(settings, tier),
            cpu_pct=cpu_pct, run_records=run_records, cfg=cfg)
    except Exception:                                            # noqa: BLE001
        return None
