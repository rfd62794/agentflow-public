"""Per-agent resource measurement (Agent_Resource_Tracking_Directive).

Robert's question: "do we have a way of tracking how much resources each agent
uses to have accurate resource reads?" Admission sized concurrency from two flat
guesses ([limits] agent_ram_gb / agent_cpu_pct) and nothing measured per process.
This module is the measurement layer under that: for one run's process tree it
samples RSS and CPU every `sample_interval_s`, keeps the live sample on disk
while the run lives, and appends ONE JSON line per run to
<state_dir>/resource-runs.jsonl:

    {at, agent_kind, repo, file, pid, peak_mb, mean_mb, peak_cpu, mean_cpu,
     seconds, exit}            (+ workers, peak_worker_mb, samples when known)

`exit` is the run's exit code or a reason string ("released", "max-age",
"exited", "resource-kill-suspected").

No psutil - the directive's standing rule. The ledger paths, the JSONL
read/write, the live-sample files, the exit-code read and the OS process
readers (Windows CreateToolhelp32Snapshot/GetProcessMemoryInfo/GetProcessTimes,
POSIX /proc/<pid>/{stat,status}) live in resource_sampler_io.py - split under
the 600-line ratchet; their names are re-imported here so callers and
monkeypatching tests keep working unchanged. Every reader sits behind the
`readers` seam so tests run on fakes with no real process tree.

Posture everywhere: telemetry, never a gate. A raising reader, an unwritable
ledger or a never-seen pid leaves a partial or empty record - and never an
exception. The callers that spawn the watcher (service._dispatch,
agent_gate, verify._run) must see identical behaviour with or without it.
"""

from __future__ import annotations

import argparse
import math
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import resource_shared_pid
from agentflow_loop.resource_sampler_io import (
    LIVE_DIRNAME, RUNS_FILENAME, WATCH_DIRNAME, append, default_readers,
    read_records, record, runs_path, session_root_pid, stop_path, _exit_code,
    _iso, _live_dir, _live_path, _parse, _read_live, _same_run, _watch_dir,
    _write_live)

DEFAULT_INTERVAL_S = 15.0
DEFAULT_TYPICAL_RUNS = 20
DEFAULT_MIN_SAMPLES = 5
#: The pre-measurement per-worker guess item 6 replaces when enough records
#: exist: worker_count used to divide free RAM GB by 1.0 per xdist worker.
FLAT_WORKER_MB = 1024.0
VERIFY_KIND = "verify-suite"
#: How long the detached watcher waits on <log>.exit.json after the tree died
#: before recording "resource-kill-suspected" (exitwatch writes promptly).
EXIT_GRACE_S = 6.0


# --- the watcher --------------------------------------------------------------

def watch(*, pid, agent_kind, state_dir, repo="", file="", key=None,
          workers=None, interval_s=None, readers=None, stop=None,
          stop_file=None, exit_holder=None, log_path=None,
          max_seconds=None, sleeper=None, clock=time.monotonic,
          now=datetime.now, exit_poll_s: float | None = None,
          extra_holder=None) -> dict | None:
    """Sample the tree at `pid` until it dies or a stop signal lands, then write
    one record. Returns the record (None only when the ledger append itself was
    impossible AND no record could be formed - callers never branch on it).

    stop: a threading.Event (the in-process verify sampler). stop_file: the
    lease path agent-release drops (resource-watch/<id>.stop) -> "released".
    exit_holder: a dict the caller fills with {"exit": code} before setting
    stop - how verify hands the run's real outcome to the record.
    log_path: the dispatch log; after the tree dies the watcher waits up to
    EXIT_GRACE_S for exitwatch's <log>.exit.json - a code lands in `exit`, and
    a dead tree with no code at all records "resource-kill-suspected" (the same
    signal item 5's tick path publishes when the watcher never ran).
    extra_holder: a shared dict whose contents are copied into the record's
    `extra` at write time - how the suite governor's samples land in the same
    run record without a second runtime store (Verify_Suite_Governor).
    """
    readers = readers or default_readers()
    interval_s = DEFAULT_INTERVAL_S if interval_s is None else float(interval_s)
    stop = stop if stop is not None else threading.Event()
    sleeper = sleeper or (lambda s: stop.wait(s))
    key = str(key if key is not None else int(pid))
    pid = int(pid)
    t0 = clock()
    started = now()
    rss_series: list[float] = []
    cpu_series: list[float] = []
    peak_worker = 0.0
    prev_cpu = None
    prev_t = t0
    live = _live_path(state_dir, key)
    while True:
        try:
            pids = list(readers.tree_pids(pid))
        except Exception:                                                # noqa: BLE001
            pids = []
        t = clock()
        if not pids:
            break
        rss_total, worker_peak, cpu_total = 0.0, 0.0, None
        for p in pids:
            try:
                rss = readers.rss_mb(p)
                rss = float(rss) if rss is not None else 0.0
            except Exception:                                            # noqa: BLE001
                rss = 0.0
            rss_total += rss
            worker_peak = max(worker_peak, rss)
            try:
                cpu = readers.cpu_seconds(p)
                if cpu is not None:
                    cpu_total = (cpu_total or 0.0) + float(cpu)
            except Exception:                                            # noqa: BLE001
                pass
        rss_series.append(rss_total)
        peak_worker = max(peak_worker, worker_peak)
        if cpu_total is not None:
            if prev_cpu is not None and t > prev_t:
                cpu_series.append(
                    100.0 * max(0.0, cpu_total - prev_cpu)
                    / ((t - prev_t) * (os.cpu_count() or 1)))
            prev_cpu, prev_t = cpu_total, t
        _write_live(live, {"key": key, "agent_kind": agent_kind, "repo": repo,
                           "file": file, "pid": pid,
                           "rss_mb": round(rss_total, 1),
                           "cpu_pct": round(cpu_series[-1], 1) if cpu_series else 0.0,
                           "peak_mb": round(max(rss_series), 1),
                           "mean_mb": round(sum(rss_series) / len(rss_series), 1),
                           "peak_cpu": round(max(cpu_series), 1) if cpu_series else 0.0,
                           "mean_cpu": round(sum(cpu_series) / len(cpu_series), 1)
                           if cpu_series else 0.0,
                           "peak_worker_mb": round(peak_worker, 1),
                           "samples": len(rss_series),
                           "seconds": round(t - t0, 1),
                           "workers": workers,
                           "started": _iso(started), "updated": _iso(now())})
        if _stopped(stop, stop_file):
            break
        if max_seconds is not None and t - t0 >= max_seconds:
            break
        if sleeper(max(0.0, interval_s)):
            break                            # stop.wait() woke early = stop set
    exit_value = None
    if exit_holder is not None:
        exit_value = exit_holder.get("exit")
    if exit_value is None and _stopped(stop, stop_file):
        exit_value = "released"
    if exit_value is None and max_seconds is not None \
            and clock() - t0 >= max_seconds:
        exit_value = "max-age"
    if exit_value is None and log_path is not None:
        exit_value = _exit_code(log_path, poll_s=(
            EXIT_GRACE_S if exit_poll_s is None else exit_poll_s))
    if exit_value is None:
        exit_value = "resource-kill-suspected" if log_path is not None else "exited"
    extra = dict(resource_shared_pid.lease_extra(
        state_dir, key, pid, agent_kind, rss_series) or {})
    if isinstance(extra_holder, dict):
        extra.update(extra_holder)
    rec = record(at=now(), agent_kind=agent_kind, repo=repo, file=file, pid=pid,
                 rss_series=rss_series, cpu_series=cpu_series,
                 seconds=clock() - t0, exit=exit_value, workers=workers,
                 peak_worker_mb=peak_worker or None, samples=len(rss_series),
                 extra=extra)
    append(runs_path(state_dir), rec)
    try:
        live.unlink()
    except OSError:
        pass
    return rec


def _stopped(stop, stop_file) -> bool:
    if stop.is_set():
        return True
    if stop_file is not None:
        try:
            return Path(stop_file).exists()
        except OSError:
            return False
    return False


class Sampler:
    """The in-process thread sampler verify._run uses: start() once the suite's
    Popen exists, finish(exit) after run_killing_tree returns - the same one
    record shape a detached watcher writes, without a second python."""

    def __init__(self, *, agent_kind, state_dir, repo="", file="", workers=None,
                 interval_s=None, readers=None, extra_holder=None):
        self._kw = {"agent_kind": agent_kind, "state_dir": state_dir,
                    "repo": repo, "file": file, "workers": workers,
                    "interval_s": interval_s, "readers": readers,
                    "extra_holder": extra_holder}
        self._stop = threading.Event()
        self._holder: dict = {}
        self._thread: threading.Thread | None = None
        self.record: dict | None = None

    def start(self, proc) -> None:
        try:
            pid = int(getattr(proc, "pid", proc))
            self._thread = threading.Thread(target=self._run, args=(pid,),
                                            daemon=True)
            self._thread.start()
        except Exception:                                                # noqa: BLE001
            self._thread = None

    def _run(self, pid: int) -> None:
        try:
            self.record = watch(pid=pid, stop=self._stop,
                                exit_holder=self._holder, **self._kw)
        except Exception:                                                # noqa: BLE001
            pass

    def finish(self, exit, timeout_s: float = 10.0) -> dict | None:
        """Stamp the run's outcome, stop the sampler, join briefly; never
        blocks the caller longer than timeout_s and never raises."""
        try:
            self._holder["exit"] = exit
            self._stop.set()
            if self._thread is not None:
                self._thread.join(timeout_s)
        except Exception:                                                # noqa: BLE001
            pass
        return self.record


def spawn(pid, *, agent_kind, state_dir, repo="", file="", key=None,
          stop_file=None, log_path=None, max_seconds=None, interval_s=None,
          popen=None, python=None) -> bool:
    """Detach ``python -m agentflow_loop.resource_sampler`` for one run - the
    exitwatch.spawn posture: fire-and-forget, outlives the dispatcher, never
    raises and never blocks the caller."""
    try:
        argv = [python or sys.executable, "-m", "agentflow_loop.resource_sampler",
                "--pid", str(int(pid)), "--kind", str(agent_kind),
                "--state-dir", str(state_dir)]
        if repo:
            argv += ["--repo", str(repo)]
        if file:
            argv += ["--file", str(file)]
        if key is not None:
            argv += ["--key", str(key)]
        if stop_file is not None:
            argv += ["--stop-file", str(stop_file)]
        if log_path is not None:
            argv += ["--log", str(log_path)]
        if max_seconds is not None:
            argv += ["--max-seconds", str(max_seconds)]
        if interval_s is not None:
            argv += ["--interval", str(interval_s)]
        kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL, "close_fds": True}
        if os.name == "nt":
            # python.exe here may be uv's venv trampoline, which spawns the real
            # interpreter as a child; DETACHED_PROCESS leaves the trampoline with
            # no console, so that grandchild allocates a visible one.
            # CREATE_NO_WINDOW gives the trampoline an invisible console the
            # whole tree inherits (laptop 2026-10-09).
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        (popen or subprocess.Popen)(argv, **kwargs)
        return True
    except Exception:                                                    # noqa: BLE001
        return False


def stop_lease(state_dir, lease_id) -> bool:
    """The agent-release signal a lease's watcher polls for. Best effort: an
    unwritable stop file leaves the watcher to die on its max_seconds, never
    on the release itself."""
    try:
        path = stop_path(state_dir, str(lease_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
        return True
    except OSError:
        return False


def install_sampling() -> tuple[Path, float] | None:
    """(state_dir, sample_interval_s) for hooks that hold no settings
    (verify._run); None when no install config resolves - no settings means no
    ledger to write to."""
    try:
        from agentflow_loop import config
        settings = config.load()
        return (Path(settings.state_dir),
                float(getattr(settings.limits, "sample_interval_s",
                              DEFAULT_INTERVAL_S)))
    except Exception:                                                    # noqa: BLE001
        return None


def agent_kind(agent) -> str:
    """The agent_kind a queue agent's samples aggregate under: install-scoped
    names measure the same CLI family (devin-tower -> devin)."""
    try:
        from directive_queue_mcp import runner
        if agent in runner.DEVIN_AGENTS:
            return "devin"
        if agent in runner.CLAUDE_AGENTS:
            return "claude"
        if agent in runner.FREE_AGENTS:
            return "free"
        if agent in runner.ANTIGRAVITY_AGENTS:
            return "antigravity"
    except Exception:                                                    # noqa: BLE001
        pass
    return str(agent or "")


# --- the rolling typical cost (item 3) ----------------------------------------

def p90(values) -> float | None:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    return vals[max(0, math.ceil(len(vals) * 0.9) - 1)]


def typical_cost(records, agent_kind: str, n_runs: int = DEFAULT_TYPICAL_RUNS
                 ) -> dict | None:
    """{"peak_mb", "peak_cpu", "n"}: p90s over the kind's last n_runs records;
    None when the kind has none."""
    records = resource_shared_pid.typical_view(records)
    recent = [r for r in records
              if r.get("agent_kind") == agent_kind][-int(n_runs):]
    if not recent:
        return None
    return {"peak_mb": p90([r.get("peak_mb") for r in recent]),
            "peak_cpu": p90([r.get("peak_cpu") for r in recent]),
            "n": len(recent)}


def typical_worker_mb(records, n_runs: int = DEFAULT_TYPICAL_RUNS
                      ) -> dict | None:
    """{"p90", "n"}: p90 of peak_worker_mb over the last n_runs verify-suite
    records that measured it; None when none did (item 6's fallback signal)."""
    recent = [r for r in records if r.get("agent_kind") == VERIFY_KIND
              and r.get("peak_worker_mb") is not None][-int(n_runs):]
    if not recent:
        return None
    return {"p90": p90([r.get("peak_worker_mb") for r in recent]),
            "n": len(recent)}


def _clamp(value, floor, ceiling) -> float:
    return max(float(floor), min(float(ceiling), float(value)))


def priced(limits, state_dir, kind: str) -> dict:
    """Admission's price for one agent kind (item 3): {"ram_gb", "cpu_pct",
    "n", "measured"}. With >= limits.typical_cost_min_samples records the p90s
    of the kind's last limits.typical_cost_runs runs, each clamped into
    [flat x 0.5, flat x 4]: the floor keeps a half-measured run (a run killed
    before it grew) from granting the box away, the ceiling keeps one
    swap-thrashed outlier from shrinking admission to nothing - a factor of 4
    is the range the guesses are allowed to be wrong by, not more. Below the
    sample floor, on a missing ledger or on any read failure: the flat
    agent_ram_gb / agent_cpu_pct guesses, measured=False - admission behaves
    byte-for-byte as before."""
    flat_ram = float(getattr(limits, "agent_ram_gb", 1.5) or 1.5)
    flat_cpu = float(getattr(limits, "agent_cpu_pct", 25) or 25)
    out = {"ram_gb": flat_ram, "cpu_pct": flat_cpu, "n": 0, "measured": False}
    try:
        n_runs = max(1, int(getattr(limits, "typical_cost_runs",
                                    DEFAULT_TYPICAL_RUNS)))
        min_samples = max(1, int(getattr(limits, "typical_cost_min_samples",
                                         DEFAULT_MIN_SAMPLES)))
    except (TypeError, ValueError):
        n_runs, min_samples = DEFAULT_TYPICAL_RUNS, DEFAULT_MIN_SAMPLES
    try:
        cost = typical_cost(read_records(runs_path(state_dir)), str(kind),
                            n_runs=n_runs)
    except Exception:                                                    # noqa: BLE001
        cost = None
    if not cost or cost["n"] < min_samples:
        out["n"] = int((cost or {}).get("n") or 0)
        return out
    ram_mb = cost.get("peak_mb") or 0.0
    cpu = cost.get("peak_cpu") or 0.0
    # Clamps use the flat values as the anchor: floor = flat x 0.5,
    # ceiling = flat x 4 (the documented bracket - see docstring).
    out.update({
        "ram_gb": _clamp(ram_mb / 1024, flat_ram * 0.5, flat_ram * 4),
        "cpu_pct": _clamp(cpu, flat_cpu * 0.5, flat_cpu * 4),
        "n": int(cost["n"]), "measured": True})
    return out


# --- the resources block (item 4) ----------------------------------------------

def publish_block(state_dir, *, min_samples: int = DEFAULT_MIN_SAMPLES,
                  n_runs: int = DEFAULT_TYPICAL_RUNS) -> dict:
    """{"agents": {<key>: latest live sample}, "typical": {<kind>: {peak_mb,
    peak_cpu, n, source}}} - the additive resources block swarm_status and
    budget-status.json carry. `source` names what admission would use: the
    measured p90 once min_samples exist, the flat guess below that."""
    agents = {}
    try:
        for path in _live_dir(state_dir).glob("*.json"):
            live = _read_live(path)
            if live is not None:
                agents[path.stem] = live
    except OSError:
        pass
    agents = resource_shared_pid.split_shared(agents)
    records = read_records(runs_path(state_dir))
    kinds = {str(r.get("agent_kind")) for r in records if r.get("agent_kind")}
    kinds |= {str(v.get("agent_kind")) for v in agents.values()
              if v.get("agent_kind")}
    typical = {}
    for kind in sorted(kinds):
        cost = typical_cost(records, kind, n_runs=n_runs)
        n = int((cost or {}).get("n") or 0)
        typical[kind] = {"peak_mb": (cost or {}).get("peak_mb"),
                         "peak_cpu": (cost or {}).get("peak_cpu"), "n": n,
                         "source": "measured" if n >= min_samples
                                   else "flat guess"}
    return {"agents": agents, "typical": typical}


# --- resource-kill suspicion (item 5) ------------------------------------------

def suspected(state_dir, *, repo, file, pid, log=None, now=None,
              poll_s: float = 1.0, sleeper=None) -> dict | None:
    """The tick's dead-dispatch hook: a run whose process is gone with NO exit
    code appends one resource-kill-suspected line carrying the last pre-death
    sample - the live record the detached watcher was still writing.

    A measured exit (<log>.exit.json with a code, after a short grace poll) is
    never a kill. An existing record for this (pid, repo, file) is respected:
    a suspected line returns itself (the call is idempotent across ticks), any
    other line means the watcher already filed the run - nothing to add. With
    no live sample there is nothing to carry: the run was never measured.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if _exit_code(log, poll_s=poll_s, sleeper=sleeper) is not None:
        return None
    for rec in read_records(runs_path(state_dir)):
        if _same_run(rec, pid=pid, repo=repo, file=file):
            return rec if rec.get("exit") == "resource-kill-suspected" else None
    live = _read_live(_live_path(state_dir, str(pid)))
    if live is None:
        return None
    line = {"at": _iso(now or datetime.now()),
            "agent_kind": live.get("agent_kind"), "repo": repo, "file": file,
            "pid": pid,
            "peak_mb": live.get("peak_mb", 0.0),
            "mean_mb": live.get("mean_mb", 0.0),
            "peak_cpu": live.get("peak_cpu", 0.0),
            "mean_cpu": live.get("mean_cpu", 0.0),
            "seconds": live.get("seconds", 0.0),
            "exit": "resource-kill-suspected",
            "samples": live.get("samples", 0)}
    for key in ("workers", "peak_worker_mb"):
        if live.get(key) is not None:
            line[key] = live[key]
    if append(runs_path(state_dir), line):
        try:
            _live_path(state_dir, str(pid)).unlink()
        except OSError:
            pass
        return line
    return None


def suspected_24h(state_dir, now: datetime | None = None) -> tuple[int, tuple[str, ...]]:
    """(count, kinds) of resource-kill-suspected records in the last 24h - the
    doctor check's numbers."""
    now = now or datetime.now()
    cutoff = now - timedelta(hours=24)
    n, kinds = 0, set()
    for rec in read_records(runs_path(state_dir)):
        if rec.get("exit") != "resource-kill-suspected":
            continue
        at = _parse(rec.get("at"))
        if at is None or at < cutoff:
            continue
        n += 1
        if rec.get("agent_kind"):
            kinds.add(str(rec["agent_kind"]))
    return n, tuple(sorted(kinds))


# --- the detached entry point ---------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentflow_loop.resource_sampler")
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--kind", required=True)
    # --state-dir is optional so callers that hold no settings (the detached
    # watcher devin_cli_mcp.launch_detached spawns) still land in the install
    # ledger: the install's own config resolves it here.
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--repo", default="")
    parser.add_argument("--file", default="")
    parser.add_argument("--key", default=None)
    parser.add_argument("--stop-file", default=None)
    parser.add_argument("--log", default=None)
    parser.add_argument("--max-seconds", type=float, default=None)
    parser.add_argument("--interval", type=float, default=None)
    args = parser.parse_args(argv)
    state_dir = args.state_dir
    interval = args.interval
    if state_dir is None or interval is None:
        install = install_sampling()
        if install is not None:
            if state_dir is None:
                state_dir = install[0]
            if interval is None:
                interval = install[1]
    if state_dir is None:
        return 0                            # no install -> no ledger to write to
    try:
        watch(pid=args.pid, agent_kind=args.kind, state_dir=state_dir,
              repo=args.repo, file=args.file, key=args.key,
              interval_s=interval, stop_file=args.stop_file,
              log_path=args.log, max_seconds=args.max_seconds)
    except Exception:                                                    # noqa: BLE001
        pass                                  # evidence, never a gate - same as spawn
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
