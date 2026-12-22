"""The machine sampler (Machine_Sampler_Directive, part A of
docs/specs/2026-10-11-machine-resource-profile.md).

One `run_cycle` = a snapshot of every process, grouped by lowercase exe base
name (never a path), categorised (game | browser | ide | comms | media |
harness | other), scrubbed and appended as ONE JSONL line to
<state_dir>/machine-samples.jsonl via ledgers.append. This is the raw ledger
part B's aggregation reads - this module does no aggregation itself.

Cost posture (the spec's "well under 1% of one core"): the snapshot is one
toolhelp//proc pass; per-pid memory/time opens only the pids whose exe maps
to a non-"other" category; "other" is the machine total minus the classified
groups. The Chrome command-line reader runs every ROLE_RESOLVE_EVERY-th
cycle and nvidia-smi every GPU_EVERY-th. A cycle over SLOW_CYCLE_MS skips
those optional readers on the next cycle, and the moving average of
cycle_ms/(interval_s*1000) over the last OVERHEAD_WINDOW cycles doubles the
interval (cap 300 s) once it exceeds [profile] max_overhead_pct.

Fail-soft throughout: this is telemetry, never a gate. A raising reader, a
power-mode read that fails or an unwritable ledger yields status "error"
and no row, never an exception into the caller.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import games, ledgers, machine_scrub, power

#: The ledger file rotate() resolves under state_dir (the registry owns the
#: relpath for ledgers.append; this literal is the writer the
#: test_registry_complete scan needs to find here).
SAMPLES_FILENAME = "machine-samples.jsonl"
LEDGER_NAME = "machine-samples"
RETENTION_DAYS = 7

TOP_GROUPS = 12
DEFAULT_INTERVAL_S = 30.0
MIN_INTERVAL_S = 10.0
MAX_INTERVAL_S = 300.0
DEFAULT_OVERHEAD_PCT = 1.0
SLOW_CYCLE_MS = 1500.0        #: a cycle this slow skips the optional readers next cycle
ROLE_RESOLVE_EVERY = 10       #: chrome --type= command-line read cadence
GPU_EVERY = 4                 #: nvidia-smi cadence (only while a game group exists)
DEFAULT_FIXED_OVERHEAD = 4    #: chrome's non-renderer children until a resolved cycle teaches it
OVERHEAD_WINDOW = 10
ROTATE_EVERY_S = 3600.0       #: the serve loop rotates the raw ledger at most hourly


def new_state() -> SimpleNamespace:
    """The in-memory carry-over between cycles: previous per-pid CPU times
    (the delta the group CPU% is computed from), the previous system CPU
    counters, the overhead window, the last role-resolved Chrome numbers and
    the learned fixed_overhead. Nothing here is ever written."""
    return SimpleNamespace(
        prev_cpu={}, prev_cpu_t=None, prev_sys=None,
        cycles=0, overhead=[], skip_optional=False,
        chrome={"auto": set(), "overhead": DEFAULT_FIXED_OVERHEAD,
                "gpu_proc": 0},
        gpu_last=None)


def _call(seams, name, *args):
    """One optional seam call, fail-soft: a missing seam or a raising reader
    is None, never an exception - the posture every probe here shares."""
    fn = getattr(seams, name, None)
    if fn is None:
        return None
    try:
        return fn(*args)
    except Exception:                                                    # noqa: BLE001
        return None


def _profile(settings) -> dict:
    cfg = getattr(settings, "profile", None)
    return dict(cfg) if isinstance(cfg, dict) else {}


def _interval(profile: dict) -> float:
    try:
        return max(MIN_INTERVAL_S, float(profile.get("interval_s",
                                                     DEFAULT_INTERVAL_S)))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_S


def _overhead_pct(profile: dict) -> float:
    try:
        return float(profile.get("max_overhead_pct", DEFAULT_OVERHEAD_PCT))
    except (TypeError, ValueError):
        return DEFAULT_OVERHEAD_PCT


def _mode(settings, now) -> str:
    """The mode whose overlay is in force: adaptive(low) samples like low and
    adaptive(full/normal) like normal - the recorded name alone would never
    match "low"."""
    try:
        return str(power.effective_mode(settings, now))
    except Exception:                                                    # noqa: BLE001
        return "normal"


def run_cycle(settings, seams, now, state=None) -> dict:
    """One sample cycle: {status, row?, next_interval_s}.

    `paused` records nothing and asks for the same interval again; `low`
    still samples and doubles the next interval. `state` is the in-memory
    carry-over new_state() returns - the serve loop holds one for the whole
    session, --once lets a throwaway one form per call.
    """
    state = state if state is not None else new_state()
    profile = _profile(settings)
    interval = _interval(profile)
    mode = _mode(settings, now)
    if mode == "paused":
        return {"status": "paused", "next_interval_s": interval}
    clock = getattr(seams, "clock", None) or time.monotonic
    t0 = clock()
    try:
        raw = _sample(settings, seams, state, profile, clock)
    except Exception:                                                    # noqa: BLE001
        raw = None
    cycle_ms = (clock() - t0) * 1000.0
    state.skip_optional = cycle_ms > SLOW_CYCLE_MS
    next_interval = _next_interval(state, profile, interval, mode, cycle_ms)
    if raw is None:
        return {"status": "error", "next_interval_s": next_interval}
    raw["cycle_ms"] = round(cycle_ms, 1)
    try:
        row = machine_scrub.scrub(raw)
    except Exception:                                                    # noqa: BLE001
        return {"status": "error", "next_interval_s": next_interval}
    try:
        ledgers.append(getattr(settings, "state_dir", None), LEDGER_NAME, row,
                         now=now)
    except Exception:                                                    # noqa: BLE001
        pass                                 # evidence lost, never a crash
    return {"status": "ok", "row": row, "next_interval_s": next_interval}


def _next_interval(state, profile, interval, mode, cycle_ms) -> float:
    """next_interval_s: interval x2 under `low`, and doubled again (cap
    MAX_INTERVAL_S) when the 10-cycle moving average of
    cycle_ms/(interval_s*1000) exceeds [profile] max_overhead_pct."""
    state.overhead.append(cycle_ms)
    del state.overhead[:-OVERHEAD_WINDOW]
    nxt = interval * (2.0 if mode == "low" else 1.0)
    avg = sum(state.overhead) / len(state.overhead)
    if interval > 0 and (avg / (interval * 1000.0)) * 100.0 \
            > _overhead_pct(profile):
        nxt = min(nxt * 2.0, MAX_INTERVAL_S)
    return nxt


# --- the sample ----------------------------------------------------------------

def _sample(settings, seams, state, profile, clock):
    """Build the cycle's in-memory intermediate (the dict scrub() gates).
    None means the snapshot itself could not be read - an error, not an
    empty machine."""
    snap = _call(seams, "snapshot")
    if not isinstance(snap, dict) or not snap:
        return None
    cats = _categorize(snap, seams, profile, settings)
    t = clock()
    dt = t - state.prev_cpu_t if state.prev_cpu_t is not None else 0.0
    for pid, entry in snap.items():
        if cats.get(pid) == "other":
            continue
        if entry.get("rss_mb") is None or entry.get("cpu_time_ms") is None:
            st = _call(seams, "proc_stats", pid)
            if isinstance(st, dict):
                if entry.get("rss_mb") is None:
                    entry["rss_mb"] = st.get("rss_mb")
                if entry.get("cpu_time_ms") is None:
                    entry["cpu_time_ms"] = st.get("cpu_ms")
    groups, kept = _groups(snap, cats, state, t, dt)
    raw = {"total": _totals(seams, state, t), "groups": groups}
    _other_group(raw, snap, kept)
    chrome = _chrome(snap, seams, state)
    if chrome:
        raw["chrome"] = chrome
    gpu = _gpu(seams, state, profile, groups)
    if gpu:
        raw["gpu"] = gpu
    state.cycles += 1
    return raw


def _categorize(snap, seams, profile, settings) -> dict:
    """pid -> category. The exe's full path is resolved lazily, only for pids
    still unmapped after the name rules, only while a live game_dirs entry
    exists - it serves the `game` check in memory and is never stored."""
    power_cfg = getattr(settings, "power", None) or {}
    overrides = {str(k).lower(): str(v).lower()
                 for k, v in (profile.get("apps") or {}).items()}
    game_names = {str(n).lower() for n in power_cfg.get("game_processes") or []}
    dirs = power_cfg.get("game_dirs")
    dirs = list(games.DEFAULT_GAME_DIRS) if dirs is None else list(dirs)
    live_dirs = [games._norm(d) for d in dirs if _is_dir(d)]
    out = {}
    for pid, entry in snap.items():
        exe = str(entry.get("exe_base") or "").lower()
        cat = machine_scrub.category(exe, overrides=overrides,
                                     game_names=game_names)
        if cat == "other" and live_dirs:
            path = entry.get("path")
            if path is None:
                path = _call(seams, "exe_path", pid)
                entry["path"] = path
            if path and any(games._under_live_dir(path, d) for d in live_dirs):
                cat = "game"
        out[pid] = cat
    return out


def _is_dir(path) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def _groups(snap, cats, state, t, dt):
    """Per-exe aggregates for the classified pids: {app, cat, n, cpu, rss_mb}.
    cpu is the summed cpu_time_ms delta since the previous cycle / wall delta
    / logical cores - the first cycle's deltas are all absent, so it reports
    0. Returns (all_groups_sorted_by_rss_desc, kept_top_N)."""
    cores = os.cpu_count() or 1
    agg = {}
    cur_cpu = {}
    for pid, entry in snap.items():
        cat = cats.get(pid, "other")
        cur = entry.get("cpu_time_ms")
        if cat == "other":
            continue
        exe = str(entry.get("exe_base") or "").lower()
        grp = agg.setdefault(exe, {"app": exe, "cat": cat, "n": 0,
                                   "rss_mb": 0.0, "cpu_ms": 0.0})
        grp["n"] += 1
        try:
            grp["rss_mb"] += float(entry.get("rss_mb") or 0.0)
        except (TypeError, ValueError):
            pass
        if cur is None:
            continue
        try:
            cur = float(cur)
        except (TypeError, ValueError):
            continue
        cur_cpu[pid] = cur
        prev = state.prev_cpu.get(pid)
        if prev is not None and dt > 0:
            grp["cpu_ms"] += max(0.0, cur - prev)
    state.prev_cpu = cur_cpu
    state.prev_cpu_t = t
    groups = []
    for grp in agg.values():
        cpu = 100.0 * (grp.pop("cpu_ms") / 1000.0) / dt / cores if dt > 0 else 0.0
        grp["cpu"] = round(cpu, 1)
        grp["rss_mb"] = round(grp["rss_mb"], 1)
        groups.append(grp)
    groups.sort(key=lambda g: -g["rss_mb"])
    return groups, groups[:TOP_GROUPS]


def _totals(seams, state, t):
    """Machine-wide totals: cpu% from the system counter delta (0 the first
    cycle), ram_used/ram_free from the memory probe when it answers."""
    out = {"cpu": 0.0}
    sys_t = _call(seams, "system_times")
    if isinstance(sys_t, (list, tuple)) and len(sys_t) == 2:
        prev = state.prev_sys
        if prev is not None:
            didle = sys_t[0] - prev[0]
            dtotal = sys_t[1] - prev[1]
            if dtotal > 0:
                out["cpu"] = round(100.0 * max(0.0, 1.0 - didle / dtotal), 1)
        state.prev_sys = (sys_t[0], sys_t[1])
    mem = _call(seams, "mem_totals")
    if isinstance(mem, (list, tuple)) and len(mem) == 2:
        out["ram_used_mb"] = round(max(0.0, float(mem[0]) - float(mem[1])), 1)
        out["ram_free_mb"] = round(float(mem[1]), 1)
    return out


def _other_group(raw, snap, kept):
    """"other" = the machine total minus the kept (top-N) groups: the long
    tail of unmapped processes plus every mapped group that did not make the
    top 12. Names of rolled-up groups are dropped here."""
    kept_n = sum(g["n"] for g in kept)
    n = len(snap) - kept_n
    rss = None
    if raw["total"].get("ram_used_mb") is not None:
        rss = raw["total"]["ram_used_mb"] - sum(g["rss_mb"] for g in kept)
    else:
        rss = sum(g["rss_mb"] for g in raw["groups"][len(kept):])
    cpu = max(0.0, raw["total"].get("cpu", 0.0) - sum(g["cpu"] for g in kept))
    if n <= 0 and not raw["groups"][len(kept):]:
        return
    raw["groups"] = kept + [{"app": "other", "cat": "other",
                             "n": max(0, n), "cpu": round(cpu, 1),
                             "rss_mb": round(max(0.0, rss), 1)}]


def _chrome(snap, seams, state):
    """The chrome block, or None when no chrome.exe pid exists. browser =
    pids whose parent is not chrome.exe; children = the rest. Every
    ROLE_RESOLVE_EVERY-th cycle (never when the last cycle ran over
    SLOW_CYCLE_MS) the command-line seam resolves --type= roles and the
    automation set; between those cycles the learned fixed_overhead and the
    stored automation pids carry over. tab_proxy is a PROXY - Chrome's
    renderer-per-site model makes tab count invisible to process APIs."""
    chrome_pids = {p for p, e in snap.items()
                   if str(e.get("exe_base") or "").lower() == "chrome.exe"}
    if not chrome_pids:
        return None
    cstate = state.chrome
    if state.cycles % ROLE_RESOLVE_EVERY == 0 and not state.skip_optional:
        cmdlines = _call(seams, "chrome_cmdlines")
        if isinstance(cmdlines, dict):
            flags = {p: machine_scrub.chrome_flags(cmdlines.get(p, ""))
                     for p in chrome_pids}
            auto = machine_scrub.automation_pids(
                {p: (snap[p]["ppid"], flags[p]["automation"])
                 for p in chrome_pids})
            user = chrome_pids - auto
            browser = {p for p in user if snap[p]["ppid"] not in chrome_pids}
            children = user - browser
            renderers = sum(1 for p in children
                            if flags[p]["type"] == "renderer")
            cstate["auto"] = auto
            cstate["overhead"] = max(0, len(children) - renderers)
            cstate["gpu_proc"] = sum(1 for p in user
                                     if flags[p]["type"] == "gpu-process")
    auto = chrome_pids & set(cstate["auto"])
    user = chrome_pids - auto
    browser = {p for p in user if snap[p]["ppid"] not in chrome_pids}
    child = len(user) - len(browser)
    out = {"browser": len(browser), "child": child,
           "gpu_proc": cstate["gpu_proc"],
           "tab_proxy": max(0, child - cstate["overhead"]),
           "automation": len(auto)}
    windows = _call(seams, "chrome_windows", chrome_pids)
    if isinstance(windows, int):
        out["windows"] = windows
    return out


def _gpu(seams, state, profile, groups):
    """{"util", "vram_mb"} when [profile] gpu = true AND a game group is
    present - read at most every GPU_EVERY-th cycle (skipped with the other
    optional readers after a slow cycle); the last reading carries between
    reads. None otherwise."""
    try:
        enabled = bool(profile.get("gpu", False))
    except Exception:                                                    # noqa: BLE001
        enabled = False
    game_on = any(g.get("cat") == "game" for g in groups)
    if not enabled or not game_on:
        return None
    if state.cycles % GPU_EVERY == 0 and not state.skip_optional:
        fresh = _call(seams, "gpu")
        if isinstance(fresh, dict):
            state.gpu_last = {"util": fresh.get("util"),
                              "vram_mb": fresh.get("vram_mb")}
    return state.gpu_last


# --- rotation and the resident loop ---------------------------------------------

def rotate(state_dir, now) -> dict:
    """Drop machine-samples.jsonl lines older than RETENTION_DAYS (atomic
    rewrite, same posture as beat_ledger's rotation: corrupt lines drop, a
    read/write failure is a no-op). {"kept","dropped"} on success, {} when
    the file cannot be read."""
    try:
        path = Path(state_dir) / SAMPLES_FILENAME
        cutoff = now - timedelta(days=RETENTION_DAYS)
        kept, dropped = [], 0
        for line in path.read_text(encoding="utf-8",
                                   errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ts = datetime.fromisoformat(json.loads(line).get("ts", ""))
            except (ValueError, AttributeError):
                dropped += 1                            # corrupt: dropped
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=cutoff.tzinfo)
            if ts >= cutoff:
                kept.append(line)
            else:
                dropped += 1
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(kept) + ("\n" if kept else ""),
                       encoding="utf-8")
        os.replace(tmp, path)
        return {"kept": len(kept), "dropped": dropped}
    except (OSError, ValueError):
        return {}


def serve(settings, *, seams=None, sleep=None, out=print, iterations=None,
          now_fn=None) -> int:
    """The resident loop: run_cycle every next_interval_s, rotating the raw
    ledger at most hourly. [profile] enabled defaults false - unset means
    exit at once with a message (the --once probe works either way).
    iterations=None runs forever (the installed task); tests bound it."""
    profile = _profile(settings)
    if not bool(profile.get("enabled", False)):
        out("machine-sample: [profile] enabled is not set; exiting "
            "(`agentflow machine-sample --once` still runs one cycle)")
        return 0
    if seams is None:
        from agentflow_loop import machine_sampler_io
        seams = machine_sampler_io.default_seams()
    sleep = sleep or time.sleep
    now_fn = now_fn or (lambda: datetime.now().astimezone())
    clock = getattr(seams, "clock", None) or time.monotonic
    state = new_state()
    last_rotate = clock() - ROTATE_EVERY_S      # due on the first pass
    done = 0
    while iterations is None or done < iterations:
        result = run_cycle(settings, seams, now_fn(), state)
        if clock() - last_rotate >= ROTATE_EVERY_S:
            try:
                rotate(getattr(settings, "state_dir", None), now_fn())
            except Exception:                                            # noqa: BLE001
                pass
            last_rotate = clock()
        done += 1
        if iterations is None or done < iterations:
            sleep(result["next_interval_s"])
    return 0
