"""`agentflow reboot plan`: is it safe to reboot this host right now?

Safe_Reboot_And_Recovery directive, phase 0 (REPORT ONLY). `evaluate(settings,
seams, now)` returns a Verdict - READY, DEFER (busy, with the reasons and a
`retry_after` in seconds) or HOLD (never automatic: a protected-repo run, a
freeze, a person mid-session, the restart-storm bounds). It reads; it never
starts or stops a process, writes a queue row, pushes a ref, sets power or
reboots, and it writes no file at all.

Fail closed: every probe runs inside its own guard. A probe that raises, a
seam the namespace lacks, an unreadable ledger, a pid whose start time cannot
be compared - none of them is ever READY. READY needs every probe to answer
'safe'. `wanted` lists the reasons a reboot is wanted (uptime, kernel pool,
a pending update); they are informational and never block.

Every effect-free read goes through the `seams` namespace (the
boot_overseer.run shape), so tests use fakes and never touch a real process,
file, clock or power state.
"""

from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

READY, DEFER, HOLD = "READY", "DEFER", "HOLD"

LEDGER_FILE = "reboot-report.jsonl"
#: A DEFER with no learned finish (or one further away) retries after this.
RETRY_CAP_S = 1800.0
#: pid start times closer than this are the same process (runner.pid_alive's 5 s).
START_TOLERANCE_S = 5.0

DEFAULTS = {
    "max_reboots_per_day": 1,
    "max_reboots_per_week": 2,
    "min_uptime_minutes": 60,
    "max_uptime_days": 7,
    "pool_warn_gb": 3.0,
    "interactive_idle_min": 15,
    "device_profile": "auto",
}


@dataclass(frozen=True)
class Verdict:
    state: str
    reasons: tuple = ()
    retry_after: float | None = None
    wanted: tuple = ()


def _cfg(settings) -> dict:
    raw = getattr(settings, "reboot", None)
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = raw.get(key, default)
        if isinstance(default, (int, float)) and not isinstance(default, bool):
            try:
                value = type(default)(value)
            except (TypeError, ValueError):
                value = default
        out[key] = value
    return out


# -- probes: each returns a list of (level, reason, retry_after_s|None) ------------


def _run_is_live(seams, run: dict) -> bool:
    """Live unless PROVABLY dead: the pid is gone, or the same pid carries a
    different start time (recycled). Anything uncomparable counts as live."""
    pid = int(run.get("pid") or 0)
    if pid <= 0:
        return True
    try:
        if not seams.pid_alive(pid):
            return False
    except Exception:                                            # noqa: BLE001
        return True
    recorded = run.get("proc_started")
    if recorded is None:
        return True
    try:
        actual = seams.proc_started(pid)
    except Exception:                                            # noqa: BLE001
        return True
    if actual is None:
        return True
    try:
        return abs(float(actual) - float(recorded)) <= START_TOLERANCE_S
    except (TypeError, ValueError):
        return True


def _retry(seams, item: dict, now: float) -> float:
    end = seams.expected_end(item)
    if end is None:
        return RETRY_CAP_S
    return max(0.0, min(RETRY_CAP_S, float(end) - now))


def _label(item) -> str:
    if isinstance(item, dict):
        return str(item.get("name") or item.get("holder") or item.get("pid") or "?")
    return str(item)


def _probe_runs(cfg, seams, now):
    out = []
    for run in seams.live_runs():
        if not _run_is_live(seams, run):
            continue
        if run.get("protected"):
            out.append((HOLD, f"runs: protected-repo run {_label(run)} is live", None))
        else:
            out.append((DEFER, f"runs: {_label(run)} is live", _retry(seams, run, now)))
    return out


def _listed(kind: str):
    def probe(cfg, seams, now):
        items = list(getattr(seams, kind)())
        return [(DEFER, f"{kind}: {_label(i)} is live", _retry(seams, i, now))
                for i in items]
    return probe


def _probe_heavy(cfg, seams, now):
    slot = seams.heavy_slot()
    if not slot:
        return []
    # the real slot is one of the gate/verify leases those probes already name;
    # report it once, not a second time under "heavy slot"
    try:
        listed = list(seams.gates()) + list(seams.verifies())
    except _ProbeError:
        listed = []                 # the gates/verifies probe already holds on it
    if slot in listed:
        return []
    return [(DEFER, f"heavy slot: held by {_label(slot)}", _retry(seams, slot, now))]


def _probe_claims(cfg, seams, now):
    return [(DEFER, f"claims: {_label(c)} in flight", None) for c in seams.claims()]


def _probe_worktrees(cfg, seams, now):
    out = [(DEFER, f"unpushed work in harness worktree {_label(w)}", None)
           for w in seams.unpushed_worktrees()]
    if not seams.online():
        out.append((DEFER, "offline: the wip checkpoint cannot be pushed", None))
    return out


def _probe_orders(cfg, seams, now):
    return [(HOLD, f"held order: {_label(o)}", None) for o in seams.held_orders()]


def _probe_interactive(cfg, seams, now):
    idle = seams.interactive_idle_min()
    if idle is None:
        return []
    if float(idle) < float(cfg["interactive_idle_min"]):
        return [(HOLD, f"interactive session present (idle {float(idle):.0f} min)", None)]
    return []


def _probe_power(cfg, seams, now):
    out = []
    mode = seams.power_mode()
    if mode == "gaming":
        out.append((DEFER, "power: mode gaming", None))
    battery = seams.on_battery()
    if _laptop(cfg, seams) and battery:
        out.append((DEFER, "power: on battery (laptop profile)", None))
    return out


def _laptop(cfg, seams) -> bool:
    profile = str(cfg["device_profile"]).lower()
    if profile in ("laptop", "tower"):
        return profile == "laptop"
    return bool(seams.is_laptop())


def _probe_storm(cfg, seams, now):
    uptime = float(seams.uptime_s())
    boots = [float(t) for t in seams.boot_times()]
    current = now - uptime
    if not any(abs(t - current) < 300 for t in boots):
        boots.append(current)
    out = []
    mins = uptime / 60.0
    if mins < float(cfg["min_uptime_minutes"]):
        out.append((HOLD, f"uptime {mins:.0f} min is under min_uptime_minutes "
                          f"{cfg['min_uptime_minutes']}", None))
    for label, span, key in (("24h", 86400.0, "max_reboots_per_day"),
                             ("week", 7 * 86400.0, "max_reboots_per_week")):
        n = sum(1 for t in boots if 0 <= now - t <= span)
        cap = int(cfg[key])
        if n >= cap:
            out.append((HOLD, f"restart storm: {n} boot{'s' if n != 1 else ''} in the last "
                              f"{label} ({key} {cap})", None))
    return out


def _probe_pending(cfg, seams, now):
    seams.update_pending()          # an unreadable flag is a probe error (fail closed)
    return []


PROBES = (
    ("runs", _probe_runs), ("gates", _listed("gates")), ("verifies", _listed("verifies")),
    ("heavy_slot", _probe_heavy), ("claims", _probe_claims),
    ("unpushed_worktrees", _probe_worktrees), ("held_orders", _probe_orders),
    ("interactive_idle_min", _probe_interactive), ("power_mode", _probe_power),
    ("uptime_s", _probe_storm), ("update_pending", _probe_pending),
)


def _wanted(cfg, seams) -> tuple:
    """Why a reboot is wanted; each read is guarded and silent on failure (the
    blocking probes already fail closed on the same seams)."""
    out = []
    try:
        days = float(seams.uptime_s()) / 86400.0
        if days > float(cfg["max_uptime_days"]):
            out.append(f"uptime {days:.1f} days exceeds max_uptime_days {cfg['max_uptime_days']}")
    except Exception:                                            # noqa: BLE001
        pass
    try:
        gb = seams.pool_gb()
        if gb is not None and float(gb) >= float(cfg["pool_warn_gb"]):
            out.append(f"kernel pool {float(gb):.1f} GB at or above {cfg['pool_warn_gb']} GB")
    except Exception:                                            # noqa: BLE001
        pass
    try:
        if seams.update_pending():
            out.append("a Windows update is pending a reboot")
    except Exception:                                            # noqa: BLE001
        pass
    return tuple(out)


class _Guard:
    """Wraps the seams so any failure names the seam: a missing one, or one that
    raises, becomes `<seam>: probe error ...` (HOLD), never a silent pass."""

    def __init__(self, seams):
        self._seams = seams

    def __getattr__(self, name):
        def call(*args):
            try:
                return getattr(self._seams, name)(*args)
            except Exception as exc:                             # noqa: BLE001
                raise _ProbeError(f"{name}: probe error {type(exc).__name__}: {exc}") from exc
        return call


class _ProbeError(Exception):
    pass


def evaluate(settings, seams, now: float) -> Verdict:
    if settings is None or seams is None:
        return Verdict(HOLD, ("no settings: cannot judge",))
    seams = _Guard(seams)
    cfg = _cfg(settings)
    findings = []
    for name, probe in PROBES:
        try:
            findings.extend(probe(cfg, seams, now))
        except Exception as exc:                                 # noqa: BLE001
            text = (str(exc) if isinstance(exc, _ProbeError)
                    else f"{name}: probe error {type(exc).__name__}: {exc}")
            findings.append((HOLD, text, None))
    # pool_gb has no blocking verdict, but an unreadable read must still be visible
    try:
        seams.pool_gb()
    except Exception as exc:                                     # noqa: BLE001
        findings.append((HOLD, str(exc), None))
    try:
        seams.is_laptop()
    except Exception as exc:                                     # noqa: BLE001
        findings.append((HOLD, str(exc), None))
    reasons = tuple(r for _, r, _ in findings)
    wanted = _wanted(cfg, seams)
    if not findings:
        return Verdict(READY, (), None, wanted)
    if any(level == HOLD for level, _, _ in findings):
        return Verdict(HOLD, reasons, None, wanted)
    retries = [r for _, _, r in findings if r is not None]
    return Verdict(DEFER, reasons, max(retries) if retries else RETRY_CAP_S, wanted)


def render(verdict: Verdict) -> str:
    lines = [f"reboot plan: {verdict.state}"]
    lines += [f"  - {r}" for r in verdict.reasons]
    if verdict.retry_after is not None:
        lines.append(f"  retry after {verdict.retry_after / 60:.0f} min")
    lines += [f"  wanted: {w}" for w in verdict.wanted]
    if verdict.state == READY and not verdict.wanted:
        lines.append("  (safe now; no reason to reboot yet)")
    return "\n".join(lines)


# -- the real, read-only seams -----------------------------------------------------


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def live_claims(state_dir, now: float) -> list:
    """The live claims.json keys (leases.py's store), read-only. Liveness is
    leases.live_entries - the same `expires_at` filter leases.load applies - but
    the read itself is not leases.load: load() rewrites the file to drop expired
    entries (this plan writes nothing) and reads a corrupt file as empty (this
    plan fails closed). Missing file: no claims. Unreadable or not a map: raises."""
    from agentflow_loop import leases
    data = _read_json(leases.claims_path(Path(state_dir)))
    if data is None:
        return []
    if not isinstance(data, dict):
        raise TypeError(f"{leases.CLAIMS_FILE} is not a map")
    return sorted(leases.live_entries(data, now))


def worktree_unpushed(tree, run=None) -> bool:
    """True when a worktree holds work that is not on any remote. Fails closed:
    a git command that fails (or times out) raises, so the probe HOLDs as
    unknown - never 'pushed'.

    Dirty (status --porcelain non-empty) is unpushed. With an upstream, commits
    in @{upstream}..HEAD are unpushed. With no upstream (a branch never pushed,
    or a detached HEAD), any commit reachable from HEAD but from no remote ref
    is unpushed."""
    import subprocess
    run = run or subprocess.run

    def git(*a):
        try:
            res = run(["git", "-C", str(tree), *a], capture_output=True, text=True,
                      timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            raise OSError(f"git {a[0]} failed in {Path(tree).name}: {exc}") from exc
        return res

    def must(*a) -> str:
        res = git(*a)
        if res.returncode != 0:
            raise OSError(f"git {a[0]} failed in {Path(tree).name} "
                          f"(rc {res.returncode}): {(res.stderr or '').strip()[:200]}")
        return res.stdout

    if must("status", "--porcelain").strip():
        return True
    has_upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name",
                       "@{upstream}").returncode == 0
    if has_upstream:
        ahead = must("rev-list", "--count", "@{upstream}..HEAD")
    else:
        ahead = must("rev-list", "--count", "HEAD", "--not", "--remotes")
    try:
        return int(ahead.strip()) > 0
    except ValueError as exc:
        raise OSError(f"git rev-list gave no count in {Path(tree).name}: {ahead!r}") from exc


def real_seams(settings) -> SimpleNamespace:
    """Read-only platform reads. Anything unprovable raises, which evaluate()
    turns into HOLD - a probe is never guessed 'safe'."""
    state_dir = Path(settings.state_dir)

    def runner():
        from directive_queue_mcp import runner as r
        return r

    def uptime_s() -> float:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            return k32.GetTickCount64() / 1000.0
        return float(Path("/proc/uptime").read_text().split()[0])

    def boot_times() -> list:
        path = state_dir / LEDGER_FILE
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("kind") == "boot":
                out.append(float(rec["boot_at"]))
        return out

    def live_runs() -> list:
        r = runner()
        protected = {str(p).lower() for p in getattr(r.config, "PROTECTED_REPOS", ())}
        out = []
        for (repo, file), rec in r.last_runs().items():
            if rec.get("state") != "running":
                continue
            out.append({"name": f"{repo}/{file}", "pid": rec.get("pid"),
                        "proc_started": rec.get("proc_started"),
                        "protected": str(repo).lower() in protected})
        return out

    def lease(kind: str):
        from agentflow_loop import heavy_lease
        rec = heavy_lease.read(state_dir) if kind == "verify" else heavy_lease.read_devin(state_dir)
        if rec is None:
            return []
        alive = lambda pid: runner().pid_alive(pid)                 # noqa: E731
        return [rec] if heavy_lease.live(rec, time.time(), alive, 6 * 3600) else []

    def claims() -> list:
        return live_claims(state_dir, time.time())

    def unpushed_worktrees() -> list:
        from agentflow_loop import kill
        root = Path(kill._worktrees_root(settings))
        if not root.is_dir():
            return []
        return [tree.name for tree in sorted(p for p in root.iterdir() if (p / ".git").exists())
                if worktree_unpushed(tree)]

    def online() -> bool:
        try:
            socket.create_connection(("1.1.1.1", 443), timeout=3).close()
            return True
        except OSError:
            return False

    def held_orders() -> list:
        from agentflow_loop import harness_freeze
        freeze = harness_freeze.current()
        return [f"harness freeze: {freeze}"] if freeze else []

    def interactive_idle_min():
        from datetime import datetime, timezone
        from agentflow_loop import session_ledger as sl
        now = datetime.now(timezone.utc)
        best = None
        for sid, rec in sl.sessions(state_dir).items():
            if rec.get("ended"):
                continue
            if sl.state(state_dir, sid, now=now) != "live":
                continue
            seen = sl._last_seen(rec)
            if seen is None:
                return 0.0
            idle = (now - sl._norm_now(seen)).total_seconds() / 60.0
            best = idle if best is None else min(best, idle)
        return best

    def on_battery() -> bool:
        if os.name == "nt":
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                            ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                            ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
            st = Status()
            if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
                raise OSError("GetSystemPowerStatus failed")
            return st.ACLineStatus == 0
        return False

    def is_laptop() -> bool:
        if os.name == "nt":
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                            ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                            ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
            st = Status()
            if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
                raise OSError("GetSystemPowerStatus failed")
            return st.BatteryFlag not in (128, 255)        # 128 = no battery, 255 = unknown
        return Path("/sys/class/power_supply/BAT0").exists()

    def update_pending() -> bool:
        if os.name == "nt":
            import winreg
            key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired"
            try:
                winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key))
                return True
            except FileNotFoundError:
                return False
        return Path("/var/run/reboot-required").exists()

    def pool_gb():
        from agentflow_loop import reclaim_auto
        return reclaim_auto.kernel_pool_gb()

    def power_mode() -> str:
        from agentflow_loop import power
        return power.current(settings)

    def expected_end(item):
        end = item.get("expected_end") if isinstance(item, dict) else None
        return float(end) if end is not None else None

    return SimpleNamespace(
        uptime_s=uptime_s, boot_times=boot_times, live_runs=live_runs,
        pid_alive=lambda pid: runner().pid_alive(pid),
        proc_started=lambda pid: runner()._proc_started(pid),
        expected_end=expected_end, gates=lambda: lease("devin"),
        verifies=lambda: lease("verify"),
        heavy_slot=lambda: next(iter(lease("devin") + lease("verify")), None),
        claims=claims, unpushed_worktrees=unpushed_worktrees, online=online,
        held_orders=held_orders, interactive_idle_min=interactive_idle_min,
        power_mode=power_mode, on_battery=on_battery, is_laptop=is_laptop,
        update_pending=update_pending, pool_gb=pool_gb,
    )
