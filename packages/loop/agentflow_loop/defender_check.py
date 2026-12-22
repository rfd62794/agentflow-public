"""Defender_Exclusions_Doctor: a read-only check that the four hot AgentFlow
paths sit under Microsoft Defender exclusions, and the opt-in `--av-bench`
measurement so before/after is comparable.

This module never changes Defender - adding exclusions needs an admin and
weakens the machine's security posture, which is Robert's call. The doctor
only reports and points at `agentflow defender fix` (defender_fix.py), a dry
run by default whose --apply goes through the Windows UAC prompt.
"""
from __future__ import annotations

import ctypes
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

QUERY_SCRIPT = ("Get-MpPreference | Select-Object ExclusionPath, "
                "ExclusionProcess | ConvertTo-Json -Compress")
PS_TIMEOUT = 15
BENCH_FILE = "packages/core/tests_core/test_architecture.py"
BENCH_LOG = "av-bench.jsonl"
FIX_PREFIX = ("Run in an elevated PowerShell on this machine, only if you "
              "accept the security trade-off:")

FIX_HINT = ("run `agentflow defender fix` (dry run prints the exact Add-MpPreference "
            "and its undo per path; `--apply` needs a terminal, a y/N and your UAC "
            "click; `--remove` undoes it)")

_LAST: dict = {}
_LAST_EXCLUSIONS: list = []   # internal only - raw entries never reach --json
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _run_no_window(cmd, **kwargs):
    """The default `run` seam: subprocess.run plus CREATE_NO_WINDOW so a
    pulse running under pythonw never flashes a conhost window per child."""
    return subprocess.run(cmd, creationflags=_NO_WINDOW, **kwargs)


def powershell_exe() -> str:
    """The ONE absolute Windows PowerShell path used everywhere in this feature
    (never the bare name, which a planted powershell.exe in the cwd or earlier on
    PATH could shadow - even for the elevated child). '' when it does not exist."""
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or ""
    if not root:
        return ""
    exe = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return exe if os.path.isfile(exe) else ""


def _run_powershell(script: str, timeout: int = PS_TIMEOUT) -> str:
    exe = powershell_exe()
    if not exe:
        raise FileNotFoundError("powershell.exe not found under SystemRoot\\System32")
    r = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, stdin=subprocess.DEVNULL,
        creationflags=_NO_WINDOW)
    return r.stdout or ""


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                                # noqa: BLE001
        return False


def _uv_cache_dir(run=None) -> str:
    try:
        r = (run or _run_no_window)(["uv", "cache", "dir"], capture_output=True,
                                    text=True, timeout=15)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:                                                # noqa: BLE001
        pass
    return str(Path(os.environ.get("LOCALAPPDATA", "")) / "uv" / "cache")


def _seams() -> SimpleNamespace:
    return SimpleNamespace(
        platform=lambda: sys.platform,
        run_powershell=_run_powershell,
        run=_run_no_window,
        uv_cache_dir=_uv_cache_dir,
        is_admin=_is_admin,
        now=lambda: datetime.now().astimezone(),
        temp_root=lambda: Path(tempfile.gettempdir()),
        perf_counter=time.perf_counter,
    )


def _norm(path) -> str:
    """Case-insensitive, slash-normalised, `\\?\\`- and trailing-separator-stripped."""
    p = str(path).strip().strip('"').replace("\\", "/")
    if p.lower().startswith("//?/"):
        p = p[4:]
    return p.rstrip("/").lower()


def parse_exclusions(text: str) -> list[str]:
    """ExclusionPath entries from the Get-MpPreference JSON; [] on any bad
    shape. Process exclusions are never returned - they are read only because
    the query shape asks for them (privacy: they never print)."""
    data = json.loads(text)
    raw = (data or {}).get("ExclusionPath")
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    out = [str(p) for p in raw]
    # An unelevated Get-MpPreference answers with a literal placeholder such as
    # 'N/A: Must be an administrator to view exclusions' instead of a list.
    # That is "cannot read", never a real exclusion entry.
    # Only the exact placeholder prefix counts: C:\Users\Administrator\... is a
    # legitimate exclusion path.
    if any(p.strip().lower().startswith("n/a:") for p in out):
        return []
    return out


def _covered(target: str, exclusions: list[str]) -> bool:
    """target equals an exclusion or sits under one; wildcard entries match
    via fnmatch on the normalised string, never as cover-everything."""
    t = _norm(target)
    for ex in exclusions:
        e = _norm(ex)
        if not e:
            continue
        if any(ch in e for ch in "*?"):
            if fnmatch.fnmatch(t, e) or fnmatch.fnmatch(t + "/", e):
                return True
            continue
        if t == e or t.startswith(e + "/"):
            return True
    return False


def _targets(settings, seams) -> list[tuple[str, str]]:
    from agentflow_loop import kill
    try:
        worktrees = str(kill._worktrees_root(settings))
    except Exception:                                                # noqa: BLE001
        worktrees = str(Path(getattr(settings, "workspace", ".")) / ".worktrees")
    return [("workspace", str(settings.workspace)),
            ("worktrees", worktrees),
            ("uv-cache", seams.uv_cache_dir()),
            ("state", str(settings.state_dir))]


def check(settings, seams=None) -> dict:
    """{"state": "ok"|"uncovered"|"unknown", "uncovered": [labels],
    "reason": ..., "fix": "..."} - unknown on anything unreadable, never bad."""
    global _LAST, _LAST_EXCLUSIONS
    s = seams or _seams()
    try:
        if s.platform() != "win32":
            _LAST = {"state": "unknown", "uncovered": [], "reason": "not Windows"}
            return _LAST
        try:
            out = s.run_powershell(QUERY_SCRIPT, PS_TIMEOUT)
        except FileNotFoundError:
            _LAST = {"state": "unknown", "uncovered": [], "reason": "powershell absent"}
            return _LAST
        except subprocess.TimeoutExpired:
            _LAST = {"state": "unknown", "uncovered": [], "reason": "powershell timed out"}
            return _LAST
        if not out or not out.strip():
            _LAST = {"state": "unknown", "uncovered": [], "reason": "no answer"}
            return _LAST
        try:
            exclusions = parse_exclusions(out)
            _LAST_EXCLUSIONS = exclusions
        except (ValueError, TypeError):
            _LAST = {"state": "unknown", "uncovered": [], "reason": "unreadable answer"}
            return _LAST
        if not exclusions and not s.is_admin():
            _LAST = {"state": "unknown", "uncovered": [],
                     "reason": "cannot read exclusions without admin"}
            return _LAST
        targets = _targets(settings, s)
        uncovered = [label for label, path in targets
                     if not _covered(path, exclusions)]
        fix = ""
        if uncovered:
            paths = [p for l, p in targets if l in uncovered]
            quoted = ",".join(f"'{p.replace(chr(39), chr(39)*2)}'" for p in paths)
            fix = f"{FIX_PREFIX} Add-MpPreference -ExclusionPath {quoted}"
        _LAST = {"state": "uncovered" if uncovered else "ok",
                 "uncovered": uncovered, "reason": "", "fix": fix}
        return _LAST
    except Exception as exc:                                         # noqa: BLE001
        _LAST = {"state": "unknown", "uncovered": [], "reason": str(exc) or "unreadable"}
        return _LAST


def last_result() -> dict:
    """The most recent check() result - findings() attaches it to the
    defender row so `--json` carries state/uncovered/reason."""
    return _LAST


def lines(settings, seams=None) -> list[tuple[bool, str]]:
    """The doctor rows: one verdict line, and one printed-fix line when
    something is uncovered (always ok=True so it is not a second failure)."""
    r = check(settings, seams)
    if r["state"] == "unknown":
        return [(True, f"defender: unknown ({r['reason']})")]
    if r["state"] == "ok":
        return [(True, "defender: all 4 AgentFlow hot paths excluded")]
    return [(False, f"defender: NOT excluded: {', '.join(r['uncovered'])}"),
            (True, f"defender fix: {FIX_HINT}")]


def _median(times: list[float]) -> float:
    return sorted(times)[len(times) // 2]


def _time3(run, cmd, cwd, clock) -> float:
    return _median([_timed(run, cmd, cwd, clock) for _ in range(3)])


def _timed(run, cmd, cwd, clock) -> float:
    t0 = clock()
    run(cmd, cwd=str(cwd), capture_output=True, timeout=600)
    return clock() - t0


def _classify_path(path, excluded) -> str:
    return "excluded path" if _covered(path, excluded) else "unexcluded path"


def bench(settings, seams=None) -> tuple[list[str], int]:
    """Time `git status` and `pytest --collect-only` on a scratch worktree in
    the system temp dir, and again on one under the .worktrees root. Records
    to <state_dir>/av-bench.jsonl; nonzero exit if a scratch is left behind."""
    from agentflow_loop import kill
    from agentflow_loop.config import REPO_ROOT
    s = seams or _seams()
    out, leftover = [], False
    try:
        res = check(settings, s)
        out.append(f"defender: {_line_for(res)}")
    except Exception:                                                # noqa: BLE001
        pass
    exclusions = list(_LAST_EXCLUSIONS)
    spots = [("temp", s.temp_root())]
    try:
        wt_root = kill._worktrees_root(settings)
        if Path(wt_root).exists():
            spots.append(("worktrees", wt_root))
    except Exception:                                                # noqa: BLE001
        pass
    for label, root in spots:
        scratch = Path(root) / f"agentflow-av-bench-{os.getpid()}-{label}"
        try:
            s.run(["git", "worktree", "add", "--detach", str(scratch), "HEAD"],
                  cwd=str(REPO_ROOT), capture_output=True, timeout=120)
            gs = _time3(s.run, ["git", "status", "--porcelain"], scratch, s.perf_counter)
            py = _time3(s.run, ["uv", "run", "pytest", "--collect-only", "-q",
                                BENCH_FILE], scratch, s.perf_counter)
            out.append(f"av-bench: git status {gs:.2f} s, pytest collect {py:.2f} s "
                       f"(median of 3) on {_classify_path(scratch, exclusions)} "
                       f"[{label}]")
            _record(settings, label, gs, py, s)
        except Exception as exc:                                     # noqa: BLE001
            out.append(f"av-bench: {label} run failed ({exc})")
        finally:
            try:
                s.run(["git", "worktree", "remove", "--force", str(scratch)],
                      cwd=str(REPO_ROOT), capture_output=True, timeout=120)
                s.run(["git", "worktree", "prune"],
                      cwd=str(REPO_ROOT), capture_output=True, timeout=60)
                shutil.rmtree(scratch, ignore_errors=True)
                if scratch.exists():
                    leftover = True
                    out.append(f"av-bench: cleanup failed - {scratch} still exists")
            except Exception as exc:                                 # noqa: BLE001
                leftover = True
                out.append(f"av-bench: cleanup failed ({exc})")
    prev = _previous(settings, s)
    if prev is not None:
        out.append(f"av-bench: previous {prev['pytest']:.2f} s ({prev['ts'][:10]})")
    return out, (1 if leftover else 0)


def _line_for(res: dict) -> str:
    if res["state"] == "ok":
        return "all 4 AgentFlow hot paths excluded"
    if res["state"] == "uncovered":
        return f"NOT excluded: {', '.join(res['uncovered'])}"
    return f"unknown ({res['reason']})"


def _record(settings, label, gs, py, s) -> None:
    path = Path(settings.state_dir) / BENCH_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": s.now().isoformat(), "spot": label,
                             "git_status": round(gs, 3), "pytest": round(py, 3)})
                 + "\n")


def _previous(settings, s) -> dict | None:
    path = Path(settings.state_dir) / BENCH_LOG
    try:
        rows = [json.loads(l) for l in
                path.read_text(encoding="utf-8").splitlines() if l.strip()]
        for row in reversed(rows[:-1] if len(rows) > 1 else []):
            if row.get("pytest"):
                return row
    except Exception:                                                # noqa: BLE001
        pass
    return None


def bench_main(settings, seams=None) -> int:
    lines, code = bench(settings, seams)
    print("\n".join(lines))
    return code
