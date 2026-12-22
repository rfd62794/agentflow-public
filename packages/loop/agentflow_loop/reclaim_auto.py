"""The automatic half of `agentflow reclaim` (docs/RECLAIM.md): when the
shared heavy-start gate would refuse for free RAM it gets one shot at
freeing some first - trim every openable working set (non-destructive, so
AgentFlow/MCP/Claude/Devin included), then the opt-in Explorer restart,
then opt-in `auto_ok` catalog closes (`leave`/`ask` still win), measured
between steps with an early stop at the floor. One run per
reclaim_auto_cooldown_s (stamped before the ladder); every real attempt
appends a ledger line. All probes and effects come through `seams`, and a
bare attempt() under pytest is a no-op so a test cannot trim the box.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import gate_log
from agentflow_loop.heavy_gate import _float_key, _harness, _int_key

DEFAULT_COOLDOWN_S = 600           # reclaim_auto_cooldown_s
DEFAULT_KERNEL_POOL_WARN_GB = 3.0  # kernel_pool_warn_gb
TRIM_SETTLE_S = 1.5                # the measured effect lands within 3 s
STATE_FILE = "reclaim_auto_state.json"
LEDGER_FILE = "reclaim_auto.jsonl"
_ST = ctypes.c_size_t
_UL = ctypes.c_ulong


@dataclass(frozen=True)
class Result:
    freed_gb: float
    before: float
    after: float
    steps: list
    note: str


class _PerformanceInfo(ctypes.Structure):
    """cb is a DWORD, the counts are SIZE_T page counts, last three DWORDs."""
    _fields_ = [("cb", _UL)] + [(n, _ST) for n in (
        "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal",
        "PhysicalAvailable", "SystemCache", "KernelTotal", "KernelPaged",
        "KernelNonpaged", "PageSize")] + [(n, _UL) for n in (
        "HandleCount", "ProcessCount", "ThreadCount")]


def kernel_pool_gb() -> float | None:
    """Paged + nonpaged kernel pool in GB; None off Windows or on failure."""
    if os.name != "nt":
        return None
    try:
        info = _PerformanceInfo()
        info.cb = ctypes.sizeof(_PerformanceInfo)
        if not ctypes.windll.psapi.GetPerformanceInfo(
                ctypes.byref(info), info.cb):
            return None
        return (info.KernelPaged + info.KernelNonpaged) * info.PageSize / 1024**3
    except Exception:                                               # noqa: BLE001
        return None


def _trim_all() -> tuple[int, int]:
    """(trimmed, skipped): EmptyWorkingSet on every process OpenProcess lets
    us touch - ctypes only, argtypes/restype pinned for 64-bit HANDLEs."""
    if os.name != "nt":
        return 0, 0
    k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
    for fn, argtypes in ((k32.OpenProcess, [_UL, ctypes.c_int, _UL]),
                         (k32.K32EmptyWorkingSet, [ctypes.c_void_p]),
                         (k32.CloseHandle, [ctypes.c_void_p]),
                         (psapi.EnumProcesses,
                          [ctypes.c_void_p, _UL, ctypes.c_void_p])):
        fn.argtypes = argtypes
        fn.restype = ctypes.c_int
    k32.OpenProcess.restype = ctypes.c_void_p
    size, count = 1024, 0
    for _ in range(4):
        buf = (_UL * size)()
        needed = _UL(0)
        if not psapi.EnumProcesses(buf, ctypes.sizeof(buf),
                                   ctypes.byref(needed)):
            return 0, 0
        count = needed.value // ctypes.sizeof(_UL)
        if count <= size:
            break
        size = count + 64
    else:
        return 0, 0
    trimmed = skipped = 0
    for pid in buf[:count]:
        handle = pid and k32.OpenProcess(0x1000 | 0x0100, False, int(pid))
        if not handle:
            skipped += 1                                     # access denied
            continue
        try:
            ok = bool(k32.K32EmptyWorkingSet(handle))
        finally:
            k32.CloseHandle(handle)
        trimmed, skipped = trimmed + ok, skipped + (not ok)
    return trimmed, skipped


def default_seams() -> SimpleNamespace:
    """The real probes and effects; the close/Explorer helpers live in
    cli_commands/reclaim.py, imported lazily."""
    from agentflow_loop import resources

    def _cli():
        from agentflow_loop.cli_commands import reclaim as reclaim_cli
        return reclaim_cli

    return SimpleNamespace(free_gb=resources.free_ram_gb, trim_all=_trim_all,
                           restart_explorer=lambda: _cli()._restart_explorer(),
                           close_apps=lambda s: _cli().auto_close_apps(s),
                           kernel_pool_gb=kernel_pool_gb, now=time.time,
                           sleep=time.sleep, log=print)


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _call(fn, *args):
    try:
        return fn(*args)
    except Exception:                                               # noqa: BLE001
        return None


def _free_gb(seams) -> float:
    return _num(_call(seams.free_gb)) or 0.0


def _is_windows() -> bool:
    return os.name == "nt"


def _state_data(state_dir) -> dict:
    if state_dir is None:
        return {}
    try:
        data = json.loads((Path(state_dir) / STATE_FILE).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _last_attempt(state_dir) -> float | None:
    """Epoch of the last real attempt; missing or corrupt means no cooldown."""
    return _num(_state_data(state_dir).get("last_attempt"))


def _stamp(state_dir, when: float, key: str = "last_attempt") -> bool:
    """Atomic stamp write BEFORE the ladder, keeping the sibling stamp."""
    if state_dir is None:
        return False
    tmp = None
    try:
        path = Path(state_dir) / STATE_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        data = _state_data(state_dir)
        data[key] = when
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".ra-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data))
        os.replace(tmp, path)
        return True
    except Exception:                                               # noqa: BLE001
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


def _append_ledger(state_dir, record: dict) -> None:
    """One JSON line per real attempt - never a cooldown skip or dry run."""
    if state_dir is None:
        return
    try:
        path = Path(state_dir) / LEDGER_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception:                                               # noqa: BLE001
        pass


def attempt(settings, need_gb, *, seams=None, dry_run=False) -> Result:
    """One automatic reclaim run toward `need_gb` free GB."""
    if seams is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return Result(0.0, 0.0, 0.0, [], "pytest: real reclaim skipped")
    seams = seams or default_seams()
    need = float(need_gb)
    state_dir = getattr(settings, "state_dir", None)
    harness = _harness(settings)
    if not dry_run:
        now = _num(_call(seams.now))
        last = _last_attempt(state_dir)
        cooldown = _int_key(settings, "reclaim_auto_cooldown_s",
                            DEFAULT_COOLDOWN_S)
        if now is not None and last is not None and now - last < cooldown:
            free = _free_gb(seams)
            return Result(0.0, free, free, [],
                          f"cooldown: last attempt {int(now - last)}s ago")
        if now is not None:
            _stamp(state_dir, now)
    before = _free_gb(seams)
    steps, trimmed, skipped = [], 0, 0
    if dry_run:
        steps.append("would trim")
        if before < need:
            if harness.get("reclaim_auto_restart_explorer") is True:
                steps.append("would restart explorer")
            try:
                from agentflow_loop import reclaim_classify
                catalog = reclaim_classify.load_catalog()
            except Exception:                                       # noqa: BLE001
                catalog = []
            steps += [f"would close {e.get('id')}" for e in catalog
                      if e.get("auto_ok") is True]
        after = before
    else:
        trimmed, skipped = _call(seams.trim_all) or (0, 0)
        steps.append(f"trim: {trimmed} trimmed, {skipped} skipped")
        seams.sleep(TRIM_SETTLE_S)
        after = _free_gb(seams)
        if after < need and \
                harness.get("reclaim_auto_restart_explorer") is True:
            try:
                seams.restart_explorer()
                steps.append("explorer: restarted")
            except Exception:                                       # noqa: BLE001
                steps.append("explorer: restart failed")
            after = _free_gb(seams)
        if after < need:
            closed = list(_call(seams.close_apps, settings) or [])
            steps += [f"closed {app_id}" for app_id in closed]
            after = _free_gb(seams)
    pool = _num(_call(seams.kernel_pool_gb))
    note = ""
    if pool is not None \
            and pool > _float_key(settings, "kernel_pool_warn_gb",
                                  DEFAULT_KERNEL_POOL_WARN_GB):
        note = f"kernel pool {pool:.1f} GB - only a reboot reclaims it"
        if not dry_run:
            gate_log.note(state_dir, "heavy-gate:kernel-pool", note, seams.log)
    if not dry_run:
        _append_ledger(state_dir, {
            "at": datetime.now().isoformat(timespec="seconds"),
            "need_gb": need, "before": before, "after": after,
            "steps": steps, "trimmed": trimmed, "skipped": skipped,
            "kernel_pool_gb": pool})
    return Result(round(after - before, 2), before, after, steps, note)


def watch(settings, *, seams=None) -> Result | None:
    """Trim working sets once when the free-RAM reading is below the watch floor."""
    if seams is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    if not _is_windows():
        return None
    seams = seams or default_seams()
    threshold = _float_key(settings, "low_ram_watch_gb", 2.0)
    if not math.isfinite(threshold) or threshold <= 0:
        return None
    before = _num(_call(seams.free_gb))
    if before is None or not math.isfinite(before) or before <= 0:
        return None
    if before >= threshold:
        return None
    now = _num(_call(seams.now))
    if now is None or not math.isfinite(now):
        return None
    state_dir = getattr(settings, "state_dir", None)
    cooldown = _int_key(settings, "reclaim_auto_cooldown_s", DEFAULT_COOLDOWN_S)
    stamps = _state_data(state_dir)
    for key in ("last_attempt", "last_watch"):
        stamp = _num(stamps.get(key))
        if stamp is not None and math.isfinite(stamp) \
                and now - stamp < cooldown:
            return None
    if not _stamp(state_dir, now, key="last_watch"):
        return None
    trimmed, skipped = _call(seams.trim_all) or (0, 0)
    steps = [f"trim: {trimmed} trimmed, {skipped} skipped"]
    seams.sleep(TRIM_SETTLE_S)
    after = _free_gb(seams)
    pool = _num(_call(seams.kernel_pool_gb))
    note = ""
    if pool is not None \
            and pool > _float_key(settings, "kernel_pool_warn_gb",
                                  DEFAULT_KERNEL_POOL_WARN_GB):
        note = f"kernel pool {pool:.1f} GB - only a reboot reclaims it"
    _append_ledger(state_dir, {
        "at": datetime.now().isoformat(timespec="seconds"),
        "need_gb": threshold, "before": before, "after": after,
        "steps": steps, "trimmed": trimmed, "skipped": skipped,
        "kernel_pool_gb": pool, "trigger": "low-ram-watch"})
    return Result(round(after - before, 2), before, after, steps, note)
