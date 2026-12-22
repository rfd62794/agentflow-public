"""Core invariants watchdog (Core_Invariants_Watchdog_Directive - the
deterministic-core ADR's P0).

Six pure checks over injected seams: no I/O inside a decision. Each `check_*`
gathers facts through `seams` and hands them to a `decide_*` of plain values;
the Finding it returns names the state it read and, for everything the watchdog
may not fix itself, the exact command that fixes it. The cadence/alert/restart
side lives in `core_invariants_watchdog`; doctor rows in `core_invariants_doctor`.

`[core]` (permissive section): accounts_stale_s, checkout_stranded_min,
heartbeat_stale_s, session_open_fail_streak, sig_fail_per_hour, clock_skew_s,
alert_grace_passes, escalate_every_passes, watchdog_interval_s, watchdog_kill,
watchdog_kill_dry_run, watchdog_kill_backoff_s.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop.core_invariants_probes import (
    _NO_WINDOW, _exe_locked, _hub_health, _import_probe, _kill_tree,
    _mail_marked, _pid_alive)

QUEUE_DIR = "docs/directives"
ACCOUNTS_STAMP = "accounts-ok"
LANES_DIR = "lanes"
SUPERVISOR_HEARTBEAT = "shell-heartbeat.json"
SUPERVISOR_PID_FILE = "shell.pid"
DRIVER_STATE = "overseer-driver.json"
DRIVER_EVENTS = "overseer_events.jsonl"

DEFAULTS = {
    "accounts_stale_s": 3900,        # levels.py's own gate is 2*full_minutes[1]+5
                                     # min = 65 on the default pulse; match it
    "checkout_stranded_min": 60,     # seconds-old rows are writes in flight, not
                                     # the 2026-11-23 stranded-on-a-branch shape
    "heartbeat_stale_s": 300,        # shell_liveness.STALE_AFTER_S: missed ticks
    "session_open_fail_streak": 12,  # overseer_driver.OPEN_FAIL_ESCALATE
    "sig_fail_per_hour": 5,          # ~85/day real failures vs a directory blip
    "clock_skew_s": 300,
    "alert_grace_passes": 2,         # one quiet pass never pages (mid-tick edges)
    "escalate_every_passes": 12,     # after the first alert, re-page every N fails
    "watchdog_interval_s": 300,      # the watchdog task's own cadence
    "watchdog_kill": False,          # process actuation is opt-in, never default
    "watchdog_kill_dry_run": False,  # verify and record the kill, but do not send it
    "watchdog_kill_backoff_s": 3600, # one kill attempt per target per hour
}


@dataclass(frozen=True)
class Finding:
    """One check's verdict. `state` is "ok", "fail", or "unknown" - unknown
    means the fact could not be read, so the watchdog must alert rather than
    call the invariant healthy. `key` is the dedupe/ledger condition id;
    `restart` is the ONLY self-fix the watchdog owns - {kind, name, pid,
    started, heartbeat, at} for a stale-heartbeat lane or the supervisor.

    The second constructor argument still accepts a bool for the original
    callers: True means "ok", False means "fail"."""
    key: str
    state: str | bool
    text: str
    fix: str = ""
    restart: dict | None = None

    def __post_init__(self) -> None:
        if isinstance(self.state, bool):
            object.__setattr__(self, "state", "ok" if self.state else "fail")
        if self.state not in {"ok", "fail", "unknown"}:
            raise ValueError(f"unknown finding state: {self.state}")

    @property
    def ok(self) -> bool:
        return self.state == "ok"

    @property
    def unknown(self) -> bool:
        return self.state == "unknown"


def _cfg(settings) -> dict:
    core = getattr(settings, "core", None) or {}
    out = dict(DEFAULTS)
    for key, default in out.items():
        value = core.get(key)
        if isinstance(default, bool):
            if isinstance(value, bool):
                out[key] = value
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value >= 0:
            out[key] = type(default)(value)
    return out


def _parse_iso(text) -> float | None:
    """Epoch seconds for an ISO stamp; None on anything unreadable."""
    try:
        stamp = datetime.fromisoformat(str(text).strip())
    except (ValueError, TypeError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.astimezone()
    return stamp.timestamp()


# --- the six checks ------------------------------------------------------------


def check_checkout(repo, *, git, home_branch, queue_dirty, now,
                   stranded_min_s) -> Finding:
    """(a) The live queue checkout sits on its home branch and no uncommitted
    queue-row changes have stranded older than checkout_stranded_min minutes.
    Names the branch and the stranded files."""
    code, out = git(repo, "branch", "--show-current")
    if code != 0:
        return Finding("checkout", "unknown",
                       "core checkout: git branch --show-current failed "
                       f"({out.strip() or f'exit {code}'}) - cannot tell "
                       "whether the live checkout is on its home branch",
                       fix="inspect the live checkout manually; the watchdog "
                           "must not call an unreadable checkout healthy")
    branch = out.strip()
    home = home_branch(repo)
    return _decide_checkout(branch, home, queue_dirty(repo), now, stranded_min_s)


def _decide_checkout(branch, home, dirty, now, stranded_min_s) -> Finding:
    if dirty is None:
        return Finding("checkout", "unknown",
                       "core checkout: git status for docs/directives failed - "
                       "cannot tell whether queue writes are stranded",
                       fix="inspect the live checkout manually; the watchdog "
                           "must not call an unreadable checkout healthy")
    problems = []
    if branch != home:
        problems.append(f"live checkout on {branch or '(detached HEAD)'} "
                        f"(home branch: {home})")
    stranded = sorted(path for path, mtime in dirty
                      if mtime is not None and (now - mtime) >= stranded_min_s)
    if stranded:
        shown = ", ".join(stranded[:5]) + ("..." if len(stranded) > 5 else "")
        problems.append(f"{len(stranded)} stranded queue write(s) "
                        f"older than {int(stranded_min_s) // 60} min: {shown}")
    if not problems:
        return Finding("checkout", True,
                       f"core checkout: live checkout on {home}, "
                       f"{len(dirty)} uncommitted queue file(s) all fresh")
    return Finding("checkout", False, "core checkout: " + "; ".join(problems),
                   fix="branch work belongs in a worktree (`agentflow spawn` makes "
                       "one); commit the queue rows or `git restore` them, then "
                       f"switch the live checkout back to {home}")


def check_accounts_stamp(state_dir, *, read_text, now, stale_s) -> Finding:
    """(b) The `accounts-ok` stamp the flow level's gate writes is fresh."""
    raw = read_text(Path(state_dir) / ACCOUNTS_STAMP)
    stamp = _parse_iso(raw)
    if stamp is None:
        if raw is not None:
            return Finding("accounts", "unknown",
                           "core accounts: accounts-ok exists but is not a "
                           "readable timestamp - cannot tell whether the "
                           "account gate is fresh",
                           fix="run `uv run agentflow tick` - the account gate "
                               "re-verifies the accounts and rewrites the stamp")
        # Absent like an absent lane: "not run yet", never a failure - a fresh
        # install has no stamp, and the pulse-task checks already name a tick
        # that never ran. The finding is the stamp going STALE on a live install.
        return Finding("accounts", True,
                       "core accounts: no accounts-ok stamp yet "
                       "(the account gate has not run here)")
    age = max(0.0, now - stamp)
    if age <= stale_s:
        return Finding("accounts", True,
                       f"core accounts: stamp {int(age)}s old (under {int(stale_s)}s)")
    return Finding("accounts", False,
                   f"core accounts: accounts-ok stamp is {int(age)}s old "
                   f"(stale after {int(stale_s)}s)",
                   fix="run `uv run agentflow tick` - the account gate re-verifies "
                       "the accounts and rewrites the stamp")


def check_heartbeats(state_dir, *, heartbeat_files, read_json, pid_alive, now,
                    stale_s) -> list[Finding]:
    """(c) One row per lane heartbeat file under <state_dir>/lanes/, plus the
    supervisor. Absent lanes are "not yet split", never a failure. A stale or
    dead-but-recorded pid earns a restart candidate only when the record carries
    `started` (the pid+start-time identity a restart must re-check); without it
    the row is alert-only - never kill a pid you cannot prove is the same
    process."""
    out = []
    try:
        files = sorted(heartbeat_files(state_dir))
    except OSError:
        files = []
    for path in files:
        rec = read_json(path)
        name = str((rec or {}).get("name") or path.stem.removesuffix(".heartbeat"))
        out.append(_decide_lane(name, rec, path, pid_alive, now, stale_s))
    out.append(_decide_supervisor(state_dir, read_json, pid_alive, now, stale_s))
    if not files:
        out.insert(0, Finding("lanes", True,
                              "core lanes: no lane heartbeats yet "
                              "(lanes not yet split)"))
    return out


def _decide_lane(name, rec, path, pid_alive, now, stale_s) -> Finding:
    if not isinstance(rec, dict) or rec.get("pid") is None:
        return Finding(f"lane:{name}", False,
                       f"core lane {name}: heartbeat {path.name} unreadable or "
                       "has no pid",
                       fix="delete the stale record; the lane's task rewrites it "
                           "on its next beat")
    pid = int(rec["pid"])
    started = rec.get("started")
    age = None if (beat := _parse_iso(rec.get("at"))) is None else max(0.0, now - beat)
    alive = pid_alive(pid, started)
    restart = {"kind": "lane", "name": name, "pid": pid, "started": started,
               "heartbeat": Path(path), "at": rec.get("at")}
    if alive and age is not None and age < stale_s:
        return Finding(f"lane:{name}", True,
                       f"core lane {name}: pid {pid} alive, heartbeat {int(age)}s ago")
    if not alive:
        return Finding(f"lane:{name}", False,
                       f"core lane {name}: pid {pid} is gone or reused",
                       fix="its task relaunches it - the watchdog restarts the "
                           "recorded pid only while it can prove the same process",
                       restart=restart if started is not None else None)
    return Finding(f"lane:{name}", False,
                   f"core lane {name}: pid {pid} alive but heartbeat "
                   f"{('never written' if age is None else str(int(age)) + 's')} "
                   f"(stale after {int(stale_s)}s)",
                   fix="stop the verified stale process (or enable `[core] "
                       "watchdog_kill`); its task relaunches it",
                   restart=restart if started is not None else None)


def _decide_supervisor(state_dir, read_json, pid_alive, now, stale_s) -> Finding:
    pid_rec = read_json(Path(state_dir) / SUPERVISOR_PID_FILE)
    hb = read_json(Path(state_dir) / SUPERVISOR_HEARTBEAT)
    pid = (pid_rec or {}).get("pid") or (hb or {}).get("pid")
    if pid is None:
        return Finding("supervisor", True,
                       "core supervisor: not running (the pulse task is the "
                       "backstop)")
    pid = int(pid)
    started = (pid_rec or {}).get("started")
    since = started if isinstance(started, (int, float)) else 0.0     # garbage counts as unknown
    beat = max(_parse_iso((hb or {}).get("at")) or 0.0, since)
    age = max(0.0, now - beat) if beat else None   # an earlier run's beat counts from `started`
    alive = pid_alive(pid, started)
    restart = {"kind": "supervisor", "name": "supervisor", "pid": pid,
               "started": started,
               "heartbeat": Path(state_dir) / SUPERVISOR_HEARTBEAT,
               "at": (hb or {}).get("at")}
    if alive and age is not None and age < stale_s:
        return Finding("supervisor", True,
                       f"core supervisor: pid {pid} alive, heartbeat {int(age)}s ago")
    if not alive:
        return Finding("supervisor", False,
                       f"core supervisor: pid {pid} is gone or reused",
                       fix="`agentflow up` reclaims the pid file - the watchdog "
                           "only kills a proven-stale live pid",
                       restart=restart if since else None)
    return Finding("supervisor", False,
                   f"core supervisor: pid {pid} alive but heartbeat stale "
                   f"({('never written' if age is None else str(int(age)) + 's')})",
                   fix="stop the verified stale supervisor (or enable `[core] "
                       "watchdog_kill`); the pulse task relaunches it",
                   restart=restart if since else None)


def check_venv(venv_dir, *, run, exe_locked) -> Finding:
    """(d) The install venv imports `agentflow_loop` and agentflow.exe is not
    locked mid-sync (the half-uninstalled shape of a failed `uv sync`)."""
    python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    exe = venv_dir / ("Scripts/agentflow.exe" if os.name == "nt" else "bin/agentflow")
    if not python.is_file():
        return Finding("venv", False,
                       f"core venv: no python at {python}",
                       fix="run `uv sync` in the AgentFlow checkout")
    code, out = run([str(python), "-c", "import agentflow_loop"])
    if code != 0:
        return Finding("venv", False,
                       "core venv: `import agentflow_loop` fails in the install "
                       f"venv ({out.strip() or f'exit {code}'})",
                       fix="run `uv sync` - a sync killed mid-way half-uninstalls "
                           "the venv")
    if not exe.is_file():
        return Finding("venv", False,
                       f"core venv: {exe.name} missing - sync half-uninstalled",
                       fix="run `uv sync` in the AgentFlow checkout")
    from agentflow_loop.exe_in_use import LOCK_UNKNOWN, lock_state
    state = lock_state(exe, run, exe_locked)
    if state == LOCK_UNKNOWN:
        return Finding("venv", "unknown",
                       f"core venv: cannot tell whether {exe.name} is locked",
                       fix="inspect the venv manually; the watchdog must not "
                           "call an unreadable exe lock healthy")
    if state is None:
        return Finding("venv", False,
                       f"core venv: {exe.name} is locked mid-sync",
                       fix="close the process holding it (an update in flight), "
                           "then `uv sync`")
    return Finding("venv", True, "core venv: agentflow_loop imports, "
                   f"agentflow.exe present and {state}")


def check_session_streak(state_dir, *, read_json, read_events, streak_max,
                         path_exists=None) -> Finding:
    """(e) The overseer driver's session-open failure streak. The streak itself
    lives in overseer-driver.json (the driver's own counter, which its escalate
    policy already reads - mid-streak failures are quiet in the events ledger,
    so only the state file can count them); the events tail names the last
    failure's error."""
    state_path = Path(state_dir) / DRIVER_STATE
    exists = path_exists or (lambda path: Path(path).exists())
    state = read_json(state_path)
    if state is None:
        if exists(state_path):
            return Finding("session", "unknown",
                           "core overseer session: overseer-driver.json exists "
                           "but is unreadable - cannot tell the session-open "
                           "failure streak",
                           fix="inspect overseer-driver.json and the driver's "
                               "log; the watchdog must not call a garbled "
                               "state file healthy")
        state = {}
    try:
        streak = int(state.get("open_fail_streak") or 0)
    except (TypeError, ValueError):
        streak = 0
    since = str(state.get("open_fail_since") or "")
    last = ""
    for rec in reversed(read_events(Path(state_dir) / DRIVER_EVENTS)):
        if rec.get("kind") == "alert" and str(rec.get("text", "")).startswith("devin acp"):
            last = str(rec.get("text", ""))
            break
    if streak < streak_max:
        return Finding("session", True,
                       f"core overseer session: open-fail streak {streak} "
                       f"(escalates at {streak_max})")
    detail = f" - last: {last}" if last else ""
    return Finding("session", False,
                   f"core overseer session: {streak} consecutive session-open "
                   f"failures since {since or 'unknown'}{detail}",
                   fix="a devin acp backend outage - the driver backs off 30m on "
                       "its own; check overseer-driver.log for the child's "
                       "stderr tail")


def check_mail(settings, *, mail, hub_health, now, sig_fail_per_hour,
               clock_skew_s) -> Finding:
    """(f) Mail health: signature failures/hour under the threshold, hub
    reachable, and the hub's clock inside clock_skew_s of ours (the skew the
    2026-11-23 incident let masquerade as late mail)."""
    msgs = mail(settings)
    problems = []
    sig_fail = None
    if msgs is not None:
        recent = [m for m in msgs if isinstance(m, dict) and m.get("verified") is False
                  and (age := _mail_age_s(m.get("at"), now)) is not None and age <= 3600]
        sig_fail = len(recent)
        if sig_fail > sig_fail_per_hour:
            problems.append(f"{sig_fail} signature failure(s) in the last hour "
                            f"(over {sig_fail_per_hour})")
    health = hub_health()
    if health is not None:
        answered, detail, payload = health
        if not answered:
            problems.append(f"hub unreachable ({detail})")
        else:
            skew = _hub_skew_s(payload, now)
            if skew is not None and skew > clock_skew_s:
                problems.append(f"hub clock skew {int(skew)}s "
                                f"(over {int(clock_skew_s)}s)")
    if problems:
        return Finding("mail", False, "core mail: " + "; ".join(problems),
                       fix="signature failures: pull main so docs/identity is "
                           "fresh; unreachable hub: check tailnet/`agentflow "
                           "mailbox serve`; skew: resync the clock on the "
                           "skewed side")
    if health is None and sig_fail is None:
        return Finding("mail", True, "core mail: no mailbox configured")
    count = "no mail data" if sig_fail is None else f"{sig_fail} signature failure(s)/h"
    hub = "hub healthy" if health is not None else "no hub configured"
    return Finding("mail", True, f"core mail: {count}, {hub}")


def _mail_age_s(stamp, now) -> float | None:
    ts = _parse_iso(stamp)
    return None if ts is None else max(0.0, now - ts)


def _hub_skew_s(payload: dict, now: float) -> float | None:
    """|hub_now - local_now| from the health payload: the hub stamps
    `last_request_at` and reports `idle_s` = its_now - last_request_at, so
    hub_now ~= last_request_at + idle_s at probe time. None when the payload
    cannot answer (a foreign hub shape is not a finding)."""
    if not isinstance(payload, dict):
        return None
    try:
        then = payload.get("last_request_at") or payload.get("started_at")
        if then is None:
            return None
        hub_now = float(then) + float(payload.get("idle_s") or 0)
    except (TypeError, ValueError):
        return None
    return abs(now - hub_now)


# --- default seams --------------------------------------------------------------


def _git(repo, *args) -> tuple[int, str]:
    try:
        result = subprocess.run(["git", "-C", str(repo), *args],
                                capture_output=True, text=True, timeout=15,
                                creationflags=_NO_WINDOW)
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    except Exception as exc:                                     # noqa: BLE001
        return 1, str(exc)


def _default_branch(repo) -> str:
    from directive_queue_mcp import store
    return store.default_branch(Path(repo))


def _queue_dirty(repo) -> list[tuple[str, float | None]] | None:
    """Uncommitted queue-row files under docs/directives/ with each file's
    mtime (the write's own clock - a just-landed row is fresh, not stranded).
    None means git status itself failed: the checkout's state is unknown, not
    clean."""
    code, out = _git(repo, "status", "--porcelain", "--", QUEUE_DIR)
    if code != 0:
        return None
    rows = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        rel = line[3:].strip().strip('"')
        if not rel:
            continue
        try:
            mtime = (Path(repo) / rel).stat().st_mtime
        except OSError:
            mtime = None
        rows.append((rel, mtime))
    return rows


def _read_text(path) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _read_json(path) -> dict | None:
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def _read_events(path, tail: int = 400) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8",
                                     errors="replace").splitlines()[-tail:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _lane_files(state_dir) -> list[Path]:
    return list(Path(state_dir).joinpath(LANES_DIR).glob("*.heartbeat.json"))



def default_seams(settings) -> SimpleNamespace:
    """The real seams: every fact read and every actuation, injectable by tests."""
    return SimpleNamespace(
        now=time.time,
        git=_git,
        home_branch=_default_branch,
        queue_dirty=_queue_dirty,
        read_text=_read_text,
        read_json=_read_json,
        read_events=_read_events,
        path_exists=lambda path: Path(path).exists(),
        heartbeat_files=_lane_files,
        pid_alive=_pid_alive,
        kill_tree=_kill_tree,
        run=_import_probe,
        exe_locked=_exe_locked,
        mail=_mail_marked,
        hub_health=lambda: _hub_health(settings),
    )


# --- gather + run ---------------------------------------------------------------


def run_all(settings, seams=None) -> list[Finding]:
    """All six invariants, each exception contained to one failed row - a broken
    seam is a finding, never a dead watchdog."""
    seams = seams or default_seams(settings)
    cfg = _cfg(settings)
    now = seams.now()
    repo = getattr(seams, "repo", None)
    if repo is None:
        from agentflow_loop.config import REPO_ROOT
        repo = REPO_ROOT
    out = []

    def guard(key, fn):
        try:
            rows = fn()
        except Exception as exc:                                 # noqa: BLE001
            return [Finding(key, False,
                            f"core {key}: check itself failed ({exc})",
                            fix="the seam above it is broken - fix the watchdog, "
                                "do not silence it")]
        return rows if isinstance(rows, list) else [rows]

    out += guard("checkout", lambda: check_checkout(
        repo, git=seams.git, home_branch=seams.home_branch,
        queue_dirty=seams.queue_dirty, now=now,
        stranded_min_s=float(cfg["checkout_stranded_min"]) * 60))
    out += guard("accounts", lambda: check_accounts_stamp(
        Path(settings.state_dir), read_text=seams.read_text, now=now,
        stale_s=float(cfg["accounts_stale_s"])))
    out += guard("lanes", lambda: check_heartbeats(
        Path(settings.state_dir), heartbeat_files=seams.heartbeat_files,
        read_json=seams.read_json, pid_alive=seams.pid_alive, now=now,
        stale_s=float(cfg["heartbeat_stale_s"])))
    out += guard("venv", lambda: check_venv(
        _venv_dir(repo), run=seams.run, exe_locked=seams.exe_locked))
    out += guard("session", lambda: check_session_streak(
        Path(settings.state_dir), read_json=seams.read_json,
        read_events=seams.read_events,
        streak_max=int(cfg["session_open_fail_streak"]),
        path_exists=getattr(seams, "path_exists", None)))
    out += guard("mail", lambda: check_mail(
        settings, mail=seams.mail, hub_health=seams.hub_health, now=now,
        sig_fail_per_hour=float(cfg["sig_fail_per_hour"]),
        clock_skew_s=float(cfg["clock_skew_s"])))
    return out


def _venv_dir(repo) -> Path:
    """The install venv: <repo>/.venv, the sync target a failed `uv sync` half-uninstalls."""
    return Path(repo) / ".venv"


def once(settings, seams=None) -> list[Finding]:
    """`agentflow core-watchdog --once` and doctor's read path: every finding,
    no alerts, no restarts, no state writes."""
    seams = seams or default_seams(settings)
    return run_all(settings, seams)
