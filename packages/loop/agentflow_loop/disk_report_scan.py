"""disk_report's daily walk, under one wall-clock cap (Disk_Report_Doctor_Directive).

top_consumers() runs inside the pulse tick, so it must be bounded as a whole,
not just per directory: every dir_size call (and the per-venv sizing of the
~168 private worktree .venvs) draws on ONE shared deadline. A call that finds
the deadline spent is skipped and its row flagged truncated; a partial result
is a flagged result, never a stall. Private-venv totals are computed here with
the bounded dir_size on each <wt>/.venv (links/junctions skipped) - the queue
package's unbounded venv_pool.weight_report is deliberately not used.

A scan that raises stamps disk_top_fail.json and is not retried for
FAIL_COOLDOWN_S, distinct from the daily success stamp inside disk_top.json.
Read-only: nothing here deletes, moves or prunes.
"""

from __future__ import annotations

import inspect
import logging
import time
from datetime import datetime
from pathlib import Path

from agentflow_loop import disk_report_io

_log = logging.getLogger(__name__)

TOP_GAP_HOURS = 24             # top_consumers() runs at most once a day
TOP_FILE = "disk_top.json"     # <state_dir>/janitor/disk_top.json
FAIL_FILE = "disk_top_fail.json"
FAIL_COOLDOWN_S = 3600         # a raising scan is not retried for an hour
TOTAL_BUDGET_S = 90.0          # wall-clock cap for top_consumers as a whole
_UV_TIMEOUT_S = 20

_REGEN_COST = {
    "worktrees": ("a merged+clean worktree regenerates via re-dispatch; "
                  "janitor's done_worktrees proofs decide, never this report"),
    "uv cache": "uv refills it on the next resolve",
    "dispatch_logs": "run history - not regenerable",
    "janitor/trash": "the janitor's own purge owns it (7-day retention)",
    "ledgers": "the ledgers janitor kind owns retention",
    "temp": "apps rewrite what they need",
}


def call(seams, name, *args):
    """One seam call, fail-soft: a missing seam or a raising reader is None."""
    fn = getattr(seams, name, None)
    if fn is None:
        return None
    try:
        return fn(*args)
    except Exception:                                                    # noqa: BLE001
        return None


class Sizer:
    """dir_size through the seam under one shared deadline."""

    def __init__(self, seams, budget_s=TOTAL_BUDGET_S, clock=time.monotonic):
        self.seams, self.clock = seams, clock
        self.deadline = clock() + budget_s

    def expired(self) -> bool:
        return self.clock() >= self.deadline

    def size(self, path) -> dict:
        fn = getattr(self.seams, "dir_size", None)
        if fn is None:
            return {"bytes": 0, "truncated": False}
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            return {"bytes": 0, "truncated": True}
        try:
            try:
                takes_budget = "budget_s" in inspect.signature(fn).parameters
            except (TypeError, ValueError):
                takes_budget = False
            out = (fn(path, budget_s=min(remaining, disk_report_io.WALK_BUDGET_S))
                   if takes_budget else fn(path))
        except Exception:                                                # noqa: BLE001
            return {"bytes": 0, "truncated": True}
        if not isinstance(out, dict):
            return {"bytes": 0, "truncated": False}
        try:
            bts = int(out.get("bytes") or 0)
        except (TypeError, ValueError):
            bts = 0
        # a call that ran the deadline out is partial even if it did not say so
        return {"bytes": bts,
                "truncated": bool(out.get("truncated")) or self.expired()}


def _has_torch(venv: Path) -> bool:
    """Cheap existence probe - no walk, no glob."""
    try:
        if (venv / "Lib" / "site-packages" / "torch").is_dir():
            return True
        lib = venv / "lib"
        return lib.is_dir() and any(
            (d / "site-packages" / "torch").is_dir()
            for d in lib.iterdir() if d.name.startswith("python"))
    except OSError:
        return False


def _venv_totals(sizer, root):
    """(private .venv count, their bytes, torch count, truncated) - each
    <wt>/.venv sized with the bounded dir_size under the shared deadline; a
    link/junction .venv is the pool's bytes, never this worktree's."""
    count = bts = torch = 0
    truncated = False
    try:
        for wt in sorted(Path(root).iterdir()):
            venv = wt / ".venv"
            if disk_report_io._is_link(venv) or not venv.is_dir():
                continue
            if sizer.expired():
                return count, bts, torch, True
            size = sizer.size(venv)
            count += 1
            bts += size["bytes"]
            truncated = truncated or size["truncated"]
            torch += _has_torch(venv)
    except OSError:
        pass
    return count, bts, torch, truncated


def _row(category, size, safe, **detail):
    return {"category": category, "bytes": size["bytes"],
            "safe": safe, "cost": _REGEN_COST[category],
            "truncated": bool(size.get("truncated")), **detail}


def _uv_cache(seams, sizer):
    """The `uv cache` row via `uv cache dir` through the injected runner;
    None when uv is missing or cannot answer."""
    run = getattr(seams, "run", None)
    if not callable(run):
        return None
    try:
        proc = run(["uv", "cache", "dir"], timeout=_UV_TIMEOUT_S)
    except Exception:                                                    # noqa: BLE001
        return None
    rc = getattr(proc, "returncode", None)
    if rc is None and isinstance(proc, (tuple, list)) and proc:
        rc = proc[0]
    try:
        rc = int(rc)
    except (TypeError, ValueError):
        rc = None
    if rc != 0:
        return None
    text = getattr(proc, "stdout", None)
    if text is None and isinstance(proc, (tuple, list)) and len(proc) > 1:
        text = proc[1]
    lines = str(text or "").strip().splitlines()
    if not lines:
        return None
    return _row("uv cache", sizer.size(Path(lines[0].strip())), "SAFE")


def top_consumers(settings, seams, *, budget_s=TOTAL_BUDGET_S,
                  clock=time.monotonic) -> list[dict]:
    """The fixed category table, sorted by bytes desc: worktrees root plus its
    .worktrees-tmp sibling (with private .venv count/bytes as detail), the uv
    cache, the state dir by subfolder (dispatch_logs, janitor/trash, the
    top-level ledger *.jsonl files) and %TEMP% with its claude subfolder.
    The whole walk shares one `budget_s` deadline; categories it could not
    reach (or finish) are flagged truncated. Every path derives from
    settings.workspace/settings.state_dir or an injected seam - never a
    hard-coded drive, never Steam, Videos, Downloads, the Recycle Bin or
    WSL/Docker disks."""
    sizer = Sizer(seams, budget_s, clock)
    out = []
    root = call(seams, "worktrees_root", settings)
    if root is not None:
        size = sizer.size(root)
        tmp = sizer.size(Path(root).with_name(".worktrees-tmp"))
        vcount, vbytes, vtorch, vtrunc = _venv_totals(sizer, root)
        merged = {"bytes": size["bytes"] + tmp["bytes"],
                  "truncated": size["truncated"] or tmp["truncated"] or vtrunc}
        out.append(_row("worktrees", merged, "REVIEW", venv_count=vcount,
                        venv_bytes=vbytes, torch_venvs=vtorch))
    uv = _uv_cache(seams, sizer)
    if uv is not None:
        out.append(uv)
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is not None:
        sd = Path(state_dir)
        out.append(_row("dispatch_logs", sizer.size(sd / "dispatch_logs"),
                        "REVIEW"))
        out.append(_row("janitor/trash", sizer.size(sd / "janitor" / "trash"),
                        "SAFE"))
        res = call(seams, "jsonl_bytes", sd)
        ledgers_size = {"bytes": 0, "truncated": False}
        if isinstance(res, dict):
            try:
                ledgers_size = {"bytes": int(res.get("bytes") or 0),
                                "truncated": bool(res.get("truncated"))}
            except (TypeError, ValueError):
                pass
        out.append(_row("ledgers", ledgers_size, "REVIEW"))
    temp = call(seams, "temp_root")
    if temp is not None:
        size = sizer.size(temp)
        claude = sizer.size(Path(temp) / "claude")
        out.append(_row("temp", {"bytes": size["bytes"],
                                 "truncated": size["truncated"] or claude["truncated"]},
                        "SAFE", claude_bytes=claude["bytes"]))
    out.sort(key=lambda r: -r["bytes"])
    return out


def maybe_refresh_top(settings, seams, now: datetime, **kw) -> None:
    """top_consumers() at most once per TOP_GAP_HOURS, stamped inside the
    daily file itself (the cache the doctor reads). A scan that raises leaves
    the old file standing and stamps FAIL_FILE, so it is not retried before
    FAIL_COOLDOWN_S - a persistent failure never rescans every sample."""
    jdir = Path(settings.state_dir) / "janitor"
    data = disk_report_io.load_json(jdir / TOP_FILE)
    age = disk_report_io.age_s(now, data.get("ts"))
    if age is not None and age < TOP_GAP_HOURS * 3600:
        return
    fail_age = disk_report_io.age_s(
        now, disk_report_io.load_json(jdir / FAIL_FILE).get("ts"))
    if fail_age is not None and fail_age < FAIL_COOLDOWN_S:
        return
    try:
        rows = top_consumers(settings, seams, **kw)
    except Exception as exc:                                             # noqa: BLE001
        _log.warning("disk-report: top_consumers failed: %s", exc)
        disk_report_io.save_json(jdir / FAIL_FILE, {
            "ts": now.isoformat(timespec="seconds"), "reason": str(exc)[:200]})
        return
    disk_report_io.save_json(jdir / TOP_FILE, {
        "ts": now.isoformat(timespec="seconds"), "rows": rows,
        "truncated": any(r.get("truncated") for r in rows)})
