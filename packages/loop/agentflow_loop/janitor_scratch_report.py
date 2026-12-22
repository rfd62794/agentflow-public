"""The `scratch_dirs` size walker and report writer (Review_Worktree_Reaper
child 1).

Report-first is the kind's contract: every pass builds the full candidate
table, and a real pass writes ``<state_dir>/janitor/scratch/report.json`` and
``report.md`` - largest first, totals on top - so the operator sees what the
gate saw before anything is ever deleted. ``bounded_size`` measures a
directory under a wall-clock budget and never follows a link; a size the
budget cut off is flagged ``truncated`` rather than guessed.

A row is ``{path, bytes, set, class, reason, age_days, truncated}`` with
class in ``reapable | keep | not_allowlisted``; ``undeleted`` rows are
``{path, error, remaining}``. This module writes nowhere else.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

REPORT_JSON = "report.json"
REPORT_MD = "report.md"
DEFAULT_BUDGET_S = 20.0


def _report_dir(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / "scratch"


def _entry_is_link(e) -> bool:
    """A symlink or junction DirEntry - never descended into, never counted."""
    try:
        if e.is_symlink():
            return True
        is_junction = getattr(e, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True                       # unprovable: treat it as a link


def bounded_size(path, budget_s=DEFAULT_BUDGET_S, clock=time.monotonic) -> dict:
    """{bytes, truncated}: a junction-skipping os.scandir walk of `path` under
    a wall-clock budget (the clock is injectable so tests never sleep). A size
    the budget cut off comes back flagged `truncated: True`, never guessed."""
    start = clock()
    total, truncated = 0, False
    stack = [Path(path)]
    while stack and not truncated:
        if clock() - start > budget_s:
            truncated = True
            break
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for e in entries:
            if clock() - start > budget_s:
                truncated = True
                break
            try:
                if _entry_is_link(e):
                    continue
                if e.is_dir(follow_symlinks=False):
                    stack.append(Path(e.path))
                elif e.is_file(follow_symlinks=False):
                    total += e.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return {"bytes": total, "truncated": truncated}


def _human(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def _totals(rows) -> dict:
    return {"dirs": len(rows),
            "bytes": sum(int(r.get("bytes") or 0) for r in rows),
            "reapable_dirs": sum(1 for r in rows if r.get("class") == "reapable"),
            "reapable_bytes": sum(int(r.get("bytes") or 0) for r in rows
                                  if r.get("class") == "reapable")}


def _report_md(payload: dict) -> str:
    t = payload["totals"]
    lines = [f"# scratch janitor report - {payload['generated']}", "",
             f"- candidates: {t['dirs']} dirs, {_human(t['bytes'])}",
             f"- reapable: {t['reapable_dirs']} dirs, {_human(t['reapable_bytes'])}",
             "",
             "| bytes | class | set | age_days | truncated | reason | path |",
             "| ---: | --- | --- | ---: | --- | --- | --- |"]
    for r in payload["rows"]:
        lines.append(f"| {_human(r.get('bytes'))} | {r.get('class')} | "
                     f"{r.get('set')} | {r.get('age_days')} | "
                     f"{r.get('truncated')} | {r.get('reason')} | {r.get('path')} |")
    if payload["undeleted"]:
        lines += ["", "## undeleted", "",
                  "| path | error | remaining |", "| --- | --- | --- |"]
        for u in payload["undeleted"]:
            remaining = ", ".join(str(x) for x in u.get("remaining") or ())
            lines.append(f"| {u.get('path')} | {u.get('error')} | {remaining} |")
    return "\n".join(lines) + "\n"


def _atomic_write(target: Path, text: str) -> None:
    """Write `text` to a temp file beside `target` and os.replace it in, so a
    reader never sees a partial report; the temp file is removed on failure."""
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_report(settings, rows, now, undeleted=()) -> Path:
    """Write report.json + report.md under <state_dir>/janitor/scratch/ - the
    only place the scratch kind writes. Rows land largest-first with totals on
    top. Returns the report directory."""
    rows = sorted((dict(r) for r in rows),
                  key=lambda r: -int(r.get("bytes") or 0))
    ts = now.isoformat(timespec="seconds") if hasattr(now, "isoformat") else str(now)
    payload = {"generated": ts, "totals": _totals(rows), "rows": rows,
               "undeleted": [dict(u) for u in undeleted]}
    outdir = _report_dir(settings)
    outdir.mkdir(parents=True, exist_ok=True)
    _atomic_write(outdir / REPORT_JSON, json.dumps(payload, indent=1, default=str))
    _atomic_write(outdir / REPORT_MD, _report_md(payload))
    return outdir


def summary_line(rows, apply) -> str:
    """The one-line headline, e.g. `scratch janitor: 23 dirs reclaimable,
    11.4 GB (report: <state_dir>/janitor/scratch/report.md); apply=false`."""
    t = _totals(rows)
    return (f"scratch janitor: {t['reapable_dirs']} dirs reclaimable, "
            f"{t['reapable_bytes'] / 2 ** 30:.1f} GB "
            f"(report: <state_dir>/janitor/scratch/{REPORT_MD}); "
            f"apply={'true' if apply else 'false'}")


def load_report(settings) -> "dict | None":
    """The last pass's report.json as a dict; None when absent or corrupt."""
    try:
        data = json.loads((_report_dir(settings) / REPORT_JSON)
                          .read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
