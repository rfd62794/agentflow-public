#!/usr/bin/env python3
"""Idle shutdown for the verify VM (Robert, 2026-12-13 01:04Z: "I'm not saying stop to
verifying I'm saying don't let it run when it's not being used"; RULES.md, "Idle by
default, cheapest first", register F-19).

Runs ON the VM, stdlib only, so a systemd timer can call it with the system python3 and no
project environment. The VM's main workload is the cloud verify serve: the
`agentflow-verify-lane.timer` runs `uv run agentflow verify-lane` as user `verify` about
every 60 s, and each pass that claims a request writes a `started` marker
(`<lane state>/verify/<repo>/<branch>@<sha>.started.json`, `{pid, proc_started, at, ...}`)
just before the suite and removes it when the outcome lands.

"A gate is running" means exactly one of these, and nothing else:

- a lane `started` marker whose pid is alive, whose process started before the marker was
  written (so a recycled pid does not count) and, when the marker carries `proc_started`,
  started at that time; the marker must also be from this boot;
- a live `run --` wrapper heartbeat under `<state>/jobs/` (this boot, its process alive or
  refreshed in the last few minutes), or a `vm_idle_shutdown.py run` wrapper process.

The lane timer's idle polling (a `verify-lane` pass that finds nothing) is not a gate, and
neither is a bare pytest or `agentflow verify` command line: no command-line patterns.

Commands:

- `check [--apply]`: the timer's entry. Powers the VM off (`systemctl poweroff`) when no gate
  runs and nothing happened for the idle limit (default 20 minutes, at most 20), and the
  serve's `agentflow-verify-lane.service` is not mid-pass (honoured for at most 15 minutes in
  a row with no started marker: LANE_OVERRIDE_MAX_S). As a backstop it powers off when
  every live started marker is stuck (past its own `limit_s` plus the serve's overdue grace
  and a margin, at most the backstop limit) and no wrapper job runs, or when it has been
  continuously busy with no new started marker or wrapper job for the backstop limit
  (default 6 hours). The decision is also PUT to the instance's guest attributes
  (`agentflow/idle`), which the requester reads with gcloud, without ssh.
- `run -- <gate command>`: wraps a hand-run gate in a heartbeat.
- `touch`: marks the VM as just used (per user: `touch-<uid>.json`).
- `status [--json]`: the same decision, read-only.

`decide` is pure; everything that reads the machine is outside it.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass, replace
from pathlib import Path

STATE_ENV = "AGENTFLOW_VM_STATE"
DEFAULT_STATE = "/var/lib/agentflow-vm"
LANE_STATE_ENV = "AGENTFLOW_VERIFY_STATE"
DEFAULT_LANE_STATE = "/var/lib/agentflow-verify"   # the serve's state_dir on the VM
IDLE_MINUTES = 20            # the rule's ceiling (RULES.md: "20 minutes at most")
BACKSTOP_HOURS = 6.0         # busy this long with no new marker or job: power off anyway
BACKSTOP_MAX_HOURS = 24.0
HEARTBEAT_EVERY_S = 60
HEARTBEAT_STALE_S = 300      # a heartbeat not refreshed for this long proves nothing alone
FUTURE_LIMIT_S = 3600        # a timestamp further ahead than this is corrupt, not skew
START_SLACK_S = 5            # /proc start time against a marker's `proc_started` or `at`
#: A live started marker past `at + limit_s + STARTED_GRACE_S + STUCK_MARGIN_S` is stuck: the
#: serve's own overdue sweep (verify_lane_overdue.sweep_overdue) kills a run at
#: `at + limit_s + STARTED_GRACE_S`. This file is stdlib-only and cannot import it, so the
#: grace is copied from agentflow_loop.verify_lane_started.STARTED_GRACE_S (600 s); the margin
#: gives that sweep a few lane passes to land. The backstop (6 h) stays the ceiling.
STARTED_GRACE_S = 600
STUCK_MARGIN_S = 900
LANE_UNIT = "agentflow-verify-lane.service"
#: How long `systemctl is-active` on LANE_UNIT may turn an idle shutdown into "stay". The
#: serve's timer (OnUnitInactiveSec=60) and this watcher's (OnUnitActiveSec=2min) can
#: phase-lock so that every check lands mid-pass, and a hung pass stays "active" for hours;
#: a pass that claims a request writes its started marker within seconds, so 15 minutes of
#: "active" with no live marker is no gate. `override_since` in watcher.json starts the spell
#: and any check where the unit was not asked, or not active, clears it.
LANE_OVERRIDE_MAX_S = 15 * 60
SYSTEMCTL_TIMEOUT_S = 10
GUEST_ATTR_URL = ("http://metadata.google.internal/computeMetadata/v1/instance/"
                  "guest-attributes/agentflow/idle")
WRAPPER = "vm_idle_shutdown.py"
VALUE_OPTS = ("--state", "--lane-state", "--idle-minutes", "--backstop-hours")


@dataclass(frozen=True)
class Decision:
    action: str              # "stay" or "shutdown"
    busy: bool               # a gate is running now
    reason: str
    idle_for_s: float        # seconds since the last activity seen (0 while busy)
    idle_limit_s: float
    backstop: bool = False   # powered off by the busy-without-progress backstop
    busy_since: float | None = None
    last_progress_at: float | None = None


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        else None


def _sane(t, now: float) -> float | None:
    t = _num(t)
    return t if t is not None and t <= now + FUTURE_LIMIT_S else None


def _live_job(job: dict, *, now: float, boot_id: str) -> bool:
    """A wrapper heartbeat holds the VM only when it is from this boot and either its
    process is alive and is the wrapper that wrote it (started no later than the job's
    `started_at`, so a recycled pid does not count) or it was refreshed recently (a wrapper
    killed with -9 stops)."""
    if not isinstance(job, dict) or not boot_id or job.get("boot_id") != boot_id:
        return False
    if job.get("pid_alive") is True:
        began, started = _sane(job.get("started_at"), now), _num(job.get("pid_started"))
        if began is None or started is None or started <= began + START_SLACK_S:
            return True
    updated = _sane(job.get("updated_at"), now)
    return updated is not None and now - updated <= HEARTBEAT_STALE_S


def _live_marker(m: dict, *, now: float, boot_at: float | None) -> bool:
    """A lane started marker means a gate runs only when its pid is alive and is the
    process that wrote it: started before the marker's `at` (a recycled pid starts later),
    at `proc_started` when the marker has one, and the marker is from this boot."""
    if not isinstance(m, dict) or m.get("pid_alive") is not True:
        return False
    at, started = _sane(m.get("at"), now), _num(m.get("pid_started"))
    if at is None or started is None or started > at + START_SLACK_S:
        return False
    if boot_at is None or at < boot_at - START_SLACK_S:
        return False
    recorded = _num(m.get("proc_started"))
    return recorded is None or abs(recorded - started) <= START_SLACK_S


def stuck_at(m: dict, now: float, backstop_s: float) -> float | None:
    """When a live marker counts as stuck: its own `at + limit_s + grace + margin`, never
    later than `at + backstop_s`; None when its `at` is unreadable."""
    at = _sane(m.get("at"), now)
    if at is None:
        return None
    limit = _num(m.get("limit_s"))
    ceiling = at + backstop_s
    if limit is None or limit <= 0:
        return ceiling
    return min(at + limit + STARTED_GRACE_S + STUCK_MARGIN_S, ceiling)


def decide(*, now: float, idle_limit_s: float, boot_id: str, boot_at: float | None,
           jobs: list, last: dict | None, touched_at: float | None,
           last_busy_at: float | None, markers: list = (), wrappers: list = (),
           busy_since: float | None = None, last_progress_at: float | None = None,
           backstop_s: float = BACKSTOP_HOURS * 3600,
           override_since: float | None = None) -> Decision:
    """Stay or power off. Idle: waits until nothing (boot, a job's end, a touch, the watcher
    last seeing a gate) happened for the idle limit. Busy: stays, unless every live started
    marker is stuck (past its own limit, `stuck_at`) and no wrapper job runs, or busy without
    progress (no new started marker or wrapper job) for longer than the backstop.

    Clock safe: a time slightly ahead of `now` counts as "just now"; one more than an hour
    ahead is corrupt and ignored, so one bad file cannot hold the VM up for ever.
    `override_since` is gather's fact for `cmd_check` (the lane-unit spell); unused here."""
    limit = max(0.0, float(idle_limit_s))
    live_m = [m for m in markers if _live_marker(m, now=now, boot_at=boot_at)]
    live_j = [j for j in jobs if _live_job(j, now=now, boot_id=boot_id)]
    wraps = [w for w in wrappers if isinstance(w, dict)]
    starts = [_sane(m.get("at"), now) for m in live_m] \
        + [_sane(j.get("started_at"), now) for j in live_j] \
        + [_sane(w.get("started"), now) for w in wraps]
    progress = [t for t in starts + [_sane(last_progress_at, now)] if t is not None]
    progress_at = max(progress) if progress else None
    if live_m or live_j or wraps:
        if live_m:
            what = f"verify gate running (started marker, pid {live_m[0].get('pid')})"
        elif live_j:
            what = f"wrapped job running (heartbeat, pid {live_j[0].get('pid')})"
        else:
            what = f"wrapped job running (process {wraps[0].get('pid')})"
        since = _sane(busy_since, now)
        since = now if since is None else min(since, now)
        quiet_for = now - (progress_at if progress_at is not None else since)
        stuck = [m for m in live_m if (stuck_at(m, now, backstop_s) or 0.0) < now]
        young = len(stuck) < len(live_m)
        if live_m and not young and not live_j and not wraps:
            m = stuck[0]
            return Decision("shutdown", True,
                            f"backstop: started marker {m.get('marker', '')} (pid "
                            f"{m.get('pid')}) is past its own limit "
                            f"({_num(m.get('limit_s')) or 0:g} s) + grace; the serve's "
                            "overdue sweep did not end it", 0.0, limit, True, since,
                            progress_at)
        if backstop_s > 0 and now - since > backstop_s and quiet_for > backstop_s \
                and not young:
            return Decision("shutdown", True,
                            f"backstop: busy {(now - since) / 3600:.1f} h with no new "
                            f"started marker or job for {quiet_for / 3600:.1f} h (limit "
                            f"{backstop_s / 3600:g} h); {what}", 0.0, limit, True,
                            since, progress_at)
        return Decision("stay", True, what, 0.0, limit, False, since, progress_at)
    seen = [boot_at, touched_at, last_busy_at]
    if isinstance(last, dict):
        seen.append(last.get("finished_at"))
    for job in jobs:                       # a stale job of this boot still counts as activity
        if isinstance(job, dict) and boot_id and job.get("boot_id") == boot_id:
            seen.append(job.get("updated_at"))
    times = [t for t in (_sane(s, now) for s in seen) if t is not None]
    if not times:
        return Decision("stay", False, "no activity time readable; staying up", 0.0, limit,
                        last_progress_at=progress_at)
    idle_for = max(0.0, now - max(times))
    if idle_for < limit:
        return Decision("stay", False, f"idle {idle_for / 60:.1f} of {limit / 60:.0f} min",
                        idle_for, limit, last_progress_at=progress_at)
    return Decision("shutdown", False, f"no gate for {idle_for / 60:.1f} min "
                    f"(limit {limit / 60:.0f})", idle_for, limit,
                    last_progress_at=progress_at)


# ---- reading the machine ---------------------------------------------------------------

def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict) -> None:
    """Atomic: a temp file in the same folder, then os.replace (which replaces a planted
    symlink instead of following it)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, sort_keys=True)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _newest(state: Path, prefix: str, key: str, now: float):
    """The record with the newest `key` among `<prefix>.json` (legacy) and the per-user
    `<prefix>-<uid>.json` files: each user writes only its own file, so a sticky shared
    folder never refuses a write. A `key` more than FUTURE_LIMIT_S ahead is corrupt and
    skipped, so it cannot hide a sane newer record."""
    best = None
    for f in [state / f"{prefix}.json", *sorted(state.glob(f"{prefix}-*.json"))]:
        rec = _read_json(f)
        if isinstance(rec, dict) and _sane(rec.get(key), now) is not None \
                and (best is None or rec[key] > best[key]):
            best = rec
    return best


def boot_id(proc: Path = Path("/proc")) -> str:
    try:
        return (proc / "sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def boot_at(proc: Path = Path("/proc")) -> float | None:
    try:
        for line in (proc / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def pid_started(pid, proc: Path = Path("/proc"), btime: float | None = None) -> float | None:
    """A process's start time (epoch) from /proc/<pid>/stat field 22, or None."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        raw = (proc / str(pid) / "stat").read_text()
        ticks = float(raw[raw.rindex(")") + 2:].split()[19])
        hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    except (OSError, ValueError, IndexError):
        return None
    base = btime if btime is not None else boot_at(proc)
    return None if base is None else base + ticks / float(hz or 100)


def _is_wrapper(argv: list[str]) -> bool:
    """`... vm_idle_shutdown.py [opts] run ...`: argv, not a substring, so a shell whose
    command text merely mentions the wrapper, or the watcher's own `check`, does not count."""
    for i, arg in enumerate(argv):
        if Path(arg).name != WRAPPER:
            continue
        rest = argv[i + 1:]
        j = 0
        while j < len(rest) and rest[j].startswith("--"):
            j += 1 if "=" in rest[j] or rest[j] not in VALUE_OPTS else 2
        return j < len(rest) and rest[j] == "run"
    return False


def wrapper_processes(proc: Path = Path("/proc"), skip_pids=(),
                      btime: float | None = None) -> list[dict]:
    found = []
    try:
        entries = list(proc.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) in skip_pids:
            continue
        try:
            argv = [a.decode("utf-8", "replace")
                    for a in (entry / "cmdline").read_bytes().split(b"\0") if a]
        except OSError:
            continue
        if _is_wrapper(argv):
            pid = int(entry.name)
            found.append({"pid": pid, "cmd": " ".join(argv)[:120],
                          "started": pid_started(pid, proc, btime)})
    return sorted(found, key=lambda w: w["pid"])


def started_markers(lane_state: Path, proc: Path = Path("/proc"),
                    btime: float | None = None) -> list[dict]:
    """The serve's `started` markers, each with `pid_alive` and `pid_started` added."""
    out = []
    try:
        paths = sorted((lane_state / "verify").glob("*/*.started.json"))
    except OSError:
        return out
    for path in paths:
        rec = _read_json(path)
        if not isinstance(rec, dict):
            continue
        pid = rec.get("pid")
        ok = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
        out.append(dict(rec, marker=path.name, pid_alive=ok and (proc / str(pid)).is_dir(),
                        pid_started=pid_started(pid, proc, btime) if ok else None))
    return out


def gather(state: Path, *, now: float, proc: Path = Path("/proc"),
           lane_state: Path = Path(DEFAULT_LANE_STATE)) -> dict:
    btime = boot_at(proc)
    jobs = []
    for f in sorted((state / "jobs").glob("*.json")) if (state / "jobs").is_dir() else []:
        job = _read_json(f)
        if not isinstance(job, dict):
            continue                        # corrupt: ignored
        pid = job.get("pid")
        ok = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
        jobs.append(dict(job, pid_alive=ok and (proc / str(pid)).is_dir(),
                         pid_started=pid_started(pid, proc, btime) if ok else None))
    watcher = _read_json(state / "watcher.json")
    watcher = _this_boot(watcher if isinstance(watcher, dict) else {}, boot_id(proc), btime)
    touched = _newest(state, "touch", "at", now)
    return {"now": now, "boot_id": boot_id(proc), "boot_at": btime, "jobs": jobs,
            "last": _newest(state, "last", "finished_at", now),
            "touched_at": touched.get("at") if touched else None,
            "last_busy_at": watcher.get("last_busy_at"),
            "busy_since": watcher.get("busy_since"),
            "last_progress_at": watcher.get("last_progress_at"),
            "override_since": watcher.get("override_since"),
            "markers": started_markers(lane_state, proc, btime),
            "wrappers": wrapper_processes(proc, {os.getpid(), os.getppid()}, btime)}


def _this_boot(watcher: dict, bid: str, btime: float | None) -> dict:
    """The watcher's busy spell and progress time carry over only within one boot: a
    record from an earlier boot (another boot_id, or a time before this boot) starts over."""
    old_boot = bool(watcher.get("boot_id")) and bool(bid) and watcher.get("boot_id") != bid
    out = dict(watcher)
    for key in ("busy_since", "last_progress_at", "override_since"):
        t = _num(out.get(key))
        if old_boot or (t is not None and btime is not None and t < btime - START_SLACK_S):
            out[key] = None
    return out


def _shared_jobs_dir(state: Path) -> None:
    """Root's watcher makes `jobs/` sticky and world-writable, so any user's `run` wrapper can
    drop its own heartbeat there (systemd's StateDirectoryMode makes the state folder so).
    Only a folder it has just made itself is chmod-ed, never an existing path."""
    jobs = state / "jobs"
    try:
        os.mkdir(jobs, 0o1777)
    except OSError:
        return
    try:
        os.chmod(jobs, 0o1777)             # mkdir's mode is cut by the umask
    except OSError:
        pass


def lane_unit_active(run=None) -> bool:
    """True when the serve's `agentflow-verify-lane.service` is running now (a pass may be
    about to claim or start a gate). False when it is not, and when systemctl fails or times
    out: the marker scan has already said idle, so only a positive answer keeps the VM up."""
    try:
        out = (run or subprocess.run)(
            ["systemctl", "is-active", LANE_UNIT], capture_output=True, text=True,
            timeout=SYSTEMCTL_TIMEOUT_S, check=False, stdin=subprocess.DEVNULL)
    except Exception:                                          # noqa: BLE001
        return False
    state = (getattr(out, "stdout", "") or "").strip()
    return state in ("active", "activating", "reloading")


def publish(record: dict, url: str = GUEST_ATTR_URL) -> bool:
    """PUT the decision to the guest attributes; best effort, never raises."""
    try:
        req = urllib.request.Request(url, data=json.dumps(record, sort_keys=True).encode(),
                                     method="PUT", headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            return 200 <= resp.status < 300
    except Exception:                                          # noqa: BLE001
        return False


# ---- commands --------------------------------------------------------------------------

def _user_key() -> str:
    """The per-user name of `last-*.json`/`touch-*.json`: the uid on POSIX, where a
    sticky shared state dir must keep one user's file from another's. On platforms
    without uids (Windows) the login name does the same job; the file stays per
    account either way."""
    if hasattr(os, "getuid"):
        return str(os.getuid())
    try:
        name = getpass.getuser()
    except Exception:                                            # noqa: BLE001
        name = ""
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in name) or "user"


def _state(args) -> Path:
    return Path(args.state or os.environ.get(STATE_ENV) or DEFAULT_STATE)


def _lane_state(args) -> Path:
    return Path(args.lane_state or os.environ.get(LANE_STATE_ENV) or DEFAULT_LANE_STATE)


def _limit_s(args, state: Path | None = None) -> float:
    """--idle-minutes; else the limit the timer's last check used (so a hand-run `status`
    reports what the timer decides); else 20. Capped at 20 either way."""
    minutes = getattr(args, "idle_minutes", None)
    if minutes is None and state is not None:
        rec = _read_json(state / "watcher.json")
        used = _num(rec.get("idle_limit_s")) if isinstance(rec, dict) else None
        minutes = used / 60.0 if used is not None else None
    minutes = IDLE_MINUTES if minutes is None else minutes
    return max(0.0, min(float(minutes), IDLE_MINUTES)) * 60.0


def _backstop_s(args) -> float:
    hours = getattr(args, "backstop_hours", None)
    hours = BACKSTOP_HOURS if hours is None else hours
    return max(0.5, min(float(hours), BACKSTOP_MAX_HOURS)) * 3600.0


def cmd_run(args) -> int:
    argv = list(args.command)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if not argv:
        print("usage: vm_idle_shutdown.py run -- <gate command...>", file=sys.stderr)
        return 2
    state = _state(args)
    me = os.getpid()
    job_file = state / "jobs" / f"{me}.json"
    started = time.time()
    beat = {"pid": me, "boot_id": boot_id(), "started_at": started, "updated_at": started,
            "cmd": Path(argv[0]).name}
    try:
        _write_json(job_file, beat)
    except OSError as exc:                  # the gate still runs; the process check holds it
        print(f"vm-idle: no heartbeat ({exc}); running anyway", file=sys.stderr)
    done = threading.Event()

    def refresh():
        while not done.wait(HEARTBEAT_EVERY_S):
            try:
                _write_json(job_file, dict(beat, updated_at=time.time()))
            except OSError:
                pass

    beater = threading.Thread(target=refresh, daemon=True)
    beater.start()
    rc = 127
    try:
        rc = subprocess.call(argv)
    finally:
        done.set()
        beater.join(timeout=10)             # no refresh may land after the unlink below
        try:
            _write_json(state / f"last-{_user_key()}.json",
                        {"finished_at": time.time(), "rc": rc, "cmd": beat["cmd"]})
        except OSError as exc:
            print(f"vm-idle: could not record the finish ({exc})", file=sys.stderr)
        try:
            job_file.unlink(missing_ok=True)
        except OSError as exc:
            print(f"vm-idle: could not remove the heartbeat ({exc})", file=sys.stderr)
    return rc


def cmd_touch(args) -> int:
    _write_json(_state(args) / f"touch-{_user_key()}.json", {"at": time.time()})
    print("touched")
    return 0


def _decision(args, state: Path) -> tuple[Decision, dict]:
    facts = gather(state, now=time.time(), lane_state=_lane_state(args))
    return decide(idle_limit_s=_limit_s(args, state), backstop_s=_backstop_s(args),
                  **facts), facts


def cmd_status(args) -> int:
    d, facts = _decision(args, _state(args))
    if args.json:
        print(json.dumps(dict(asdict(d), running_jobs=len(facts["jobs"]),
                              live_markers=len(facts["markers"])), sort_keys=True))
    else:
        print(f"{d.action}: {d.reason}")
    return 0


def cmd_check(args) -> int:
    state = _state(args)
    d, facts = _decision(args, state)
    now, override_since = facts["now"], None
    # An idle shutdown (so no live marker: a live one makes `decide` stay or backstop) waits
    # for a pass mid-claim, the window before its started marker, but not for ever.
    if d.action == "shutdown" and not d.backstop and lane_unit_active():
        since = _sane(facts.get("override_since"), now)
        override_since = now if since is None else min(since, now)
        if now - override_since < LANE_OVERRIDE_MAX_S:
            d = replace(d, action="stay", reason=f"{LANE_UNIT} is running a pass ({d.reason})")
        else:
            d = replace(d, reason=f"lane unit active for >{LANE_OVERRIDE_MAX_S // 60} min with "
                                  f"no started marker ({d.reason})")
    record = {"checked_at": facts["now"], "action": d.action, "busy": d.busy,
              "reason": d.reason, "backstop": d.backstop, "idle_for_s": d.idle_for_s,
              "idle_limit_s": d.idle_limit_s, "busy_since": d.busy_since,
              "last_progress_at": d.last_progress_at,
              "last_busy_at": facts["now"] if d.busy else facts["last_busy_at"],
              "boot_at": facts["boot_at"], "boot_id": facts["boot_id"],
              "override_since": override_since}
    try:
        _write_json(state / "watcher.json", record)
        _shared_jobs_dir(state)
    except OSError as exc:
        print(f"vm-idle: cannot write {state / 'watcher.json'}: {exc}", file=sys.stderr)
    publish(record)
    print(f"vm-idle: {d.action}: {d.reason}")
    if d.action != "shutdown" or not args.apply:
        return 0
    if d.backstop:
        print("vm-idle: powering off by the backstop; the gate is cut and will be re-run "
              "(the requester's cloud-lost sweep requeues it)", file=sys.stderr)
    return subprocess.call(["systemctl", "poweroff"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog=WRAPPER, description=__doc__.split("\n")[0])
    ap.add_argument("--state", default=None, help=f"state folder (default ${STATE_ENV} or "
                                                  f"{DEFAULT_STATE})")
    ap.add_argument("--lane-state", default=None,
                    help=f"the serve's state_dir (default ${LANE_STATE_ENV} or "
                         f"{DEFAULT_LANE_STATE})")
    ap.add_argument("--idle-minutes", type=float, default=None,
                    help=f"idle limit in minutes (default and maximum {IDLE_MINUTES})")
    ap.add_argument("--backstop-hours", type=float, default=None,
                    help=f"busy with no new marker or job this long: power off anyway "
                         f"(default {BACKSTOP_HOURS:g}, 0.5 to {BACKSTOP_MAX_HOURS:g})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="run a gate command under a job heartbeat")
    run.add_argument("command", nargs=argparse.REMAINDER)
    sub.add_parser("touch", help="mark the VM as just used")
    st = sub.add_parser("status", help="print the decision; changes nothing")
    st.add_argument("--json", action="store_true")
    ck = sub.add_parser("check", help="the timer's entry: decide, and power off with --apply")
    ck.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    return {"run": cmd_run, "touch": cmd_touch, "status": cmd_status,
            "check": cmd_check}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
