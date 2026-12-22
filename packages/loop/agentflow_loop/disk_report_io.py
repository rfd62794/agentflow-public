"""disk_report's IO half - every world touch the daily disk report needs,
behind one `seams` namespace (Disk_Report_Doctor_Directive).

- read_volumes():      hardware_health_io's [{"drive","free_gb"}] table for
                       fixed volumes - a free-space read, never a walk.
- dir_size(path):      {"bytes","truncated"} - an iterative os.scandir walk
                       that never descends a symlink/junction/reparse point
                       and stops at a 20 s wall-clock budget; what it counted
                       so far is the (flagged) partial result.
- jsonl_bytes(root):   {"bytes","truncated"} for the *.jsonl files directly
                       under `root` - the ledgers live at the state_dir top
                       level, not in a subfolder.
- run(argv, timeout):  janitor_caches' captured, windowless subprocess - used
                       for `uv cache dir` only.
- temp_root():         tempfile.gettempdir() - %TEMP%.
- worktrees_root(s):   <settings.workspace>/.worktrees - where dispatch
                       worktrees live, derived from the install config,
                       never a hard-coded drive letter.

The state-file readers also live here: load_json/save_json (the daily
disk_top.json cache), age_s/last_pass/last_janitor (the janitor's own
disk_pressure.json + janitor.jsonl record).

Every reader is fail-soft (None/{} on any error) and tests replace the whole
namespace - nothing here runs at import time.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

#: dir_size's wall-clock ceiling: a walk that cannot finish inside this
#: returns what it counted, flagged truncated - the report never stalls a
#: pulse level on a deep tree.
WALK_BUDGET_S = 20.0

_GB = 1024 ** 3


def _isjunction(path) -> bool:
    fn = getattr(os.path, "isjunction", None)
    try:
        return bool(fn and fn(str(path)))
    except OSError:
        return True          # unprovable: treat as a reparse point, never descend


def _is_link(path) -> bool:
    """A junction is not a symlink to is_symlink(); both have to be checked."""
    try:
        return Path(path).is_symlink() or _isjunction(path)
    except OSError:
        return True


def dir_size(path, *, budget_s: float = WALK_BUDGET_S,
             clock=time.monotonic) -> dict:
    """{"bytes","truncated"} for `path`: an iterative os.scandir walk, never
    following symlinks/junctions/reparse points (a link dir is not counted
    and not descended), stopping at `budget_s` of wall clock. `clock` is
    injectable so tests can spend the budget instantly."""
    t0 = clock()
    total, truncated = 0, False
    stack = [Path(path)]
    while stack:
        if clock() - t0 >= budget_s:
            truncated = True
            break
        node = stack.pop()
        try:
            with os.scandir(node) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            if clock() - t0 >= budget_s:
                truncated = True
                break
            try:
                if entry.is_symlink() or _isjunction(entry.path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                else:
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
        if truncated:
            break
    return {"bytes": total, "truncated": truncated}


def jsonl_bytes(root) -> dict:
    """{"bytes","truncated"} for the *.jsonl files directly under `root` -
    the state_dir ledgers (janitor.jsonl, disk-report.jsonl, ...) that no
    subfolder owns. Reads file sizes only, never contents."""
    total = 0
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_file(follow_symlinks=False) \
                            and entry.name.endswith(".jsonl"):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        pass
    return {"bytes": total, "truncated": False}


def _worktrees_root(settings):
    """<workspace>/.worktrees - config-free, derived from the install's own
    workspace. None when settings carries no workspace."""
    ws = getattr(settings, "workspace", None)
    return Path(ws) / ".worktrees" if ws else None


# --- state-file readers (the daily cache + the janitor's own record) --------------


def load_json(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path, data: dict) -> None:
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def age_s(now, value) -> float | None:
    """Seconds between now and an iso timestamp (None when unreadable);
    aware/naive pairs compare naive-local."""
    then = _parse_dt(value)
    if then is None:
        return None
    try:
        return (now - then).total_seconds()
    except TypeError:
        return (now.replace(tzinfo=None) - then.replace(tzinfo=None)).total_seconds()


def _last_pass(log_path: Path) -> dict | None:
    """The last janitor pass's tally from <state_dir>/janitor.jsonl: its pass
    row's ts + reaped count, and the sum of `bytes` over the action rows
    logged between the previous pass and it (what the pass moved, or would
    have on a dry run)."""
    try:
        rows = [json.loads(l) for l in log_path.read_text(encoding="utf-8").splitlines()
                if l.strip()]
    except (OSError, ValueError):
        return None
    last_idx = prev_idx = None
    for i, row in enumerate(rows):
        if isinstance(row, dict) and row.get("kind") == "pass":
            prev_idx, last_idx = last_idx, i
    if last_idx is None:
        return None
    start = (prev_idx + 1) if prev_idx is not None else 0
    would = 0
    for row in rows[start:last_idx]:
        if isinstance(row, dict):
            try:
                would += int(row.get("bytes") or 0)
            except (TypeError, ValueError):
                continue
    last = rows[last_idx]
    try:
        reaped = int(last.get("reaped") or 0)
    except (TypeError, ValueError):
        reaped = 0
    return {"ts": last.get("ts"), "reaped": reaped, "would_free": would}


def last_janitor(settings) -> dict | None:
    """{ts, tier, reaped, would_free_gb} for the last janitor pass - the
    disk_pressure kind's own <state_dir>/janitor/disk_pressure.json supplies
    the tier/reading, the janitor log the tally. None when neither records a
    pass."""
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return None
    state = load_json(Path(state_dir) / "janitor" / "disk_pressure.json")
    summary = _last_pass(Path(state_dir) / "janitor.jsonl")
    if not state and summary is None:
        return None
    return {"ts": (summary or {}).get("ts") or state.get("ts"),
            "tier": state.get("tier"),
            "reaped": (summary or {}).get("reaped", 0),
            "would_free_gb": (summary or {}).get("would_free", 0) / _GB}


def default_seams() -> SimpleNamespace:
    """The real seams; tests inject their own. Lazy imports so a non-Windows
    install (or a test namespace) never loads the readers."""
    from agentflow_loop import hardware_health_io, janitor_caches
    return SimpleNamespace(
        read_volumes=hardware_health_io.read_volumes,
        dir_size=dir_size,
        jsonl_bytes=jsonl_bytes,
        run=janitor_caches.run_argv,
        temp_root=lambda: Path(tempfile.gettempdir()),
        worktrees_root=_worktrees_root)
