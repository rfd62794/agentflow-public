"""The trash-purge half of the janitor pass: drops quarantined dirs older than
TRASH_RETENTION_DAYS, honestly.

Split out of janitor.py (the 600-line ratchet) and following the same lazy
back-import pattern as janitor_worktrees: this module needs janitor._log,
janitor._unlink_links and the retention constants, and janitor.janitor_pass
calls in here - neither side imports the other at module load.

Honest accounting (docs/notes/2026-11-11-janitor-trash-purge-silent-failure.md):
the old code ran `shutil.rmtree(d, ignore_errors=True)` then logged a
trash_purge line unconditionally, so a partially-locked verify venv (~90k
files) stayed on disk while the log claimed success - and every tick re-paid
the ~40min delete. Now: rmtree without ignore_errors (errors collected via
onexc), every trash_purge line carries removed:true|false + an error count,
a dir lands in `purged` only when it is actually gone, each expired day is
renamed aside before the recursive delete (a locked tree fails the cheap
rename instead of grinding into residue), and after TRASH_PURGE_MAX_ATTEMPTS
failed attempts the day is left alone and surfaced as needing attention -
logged once per day-state, not re-announced every tick. The onexc handler
also retries a failed remove once after adding the owner's write bit:
Windows read-only files (.git pack files, copies out of a read-only dir)
fail every pass otherwise for a fixable reason, and a successful
chmod-retry is not an error.

Budgeted and resumable (Tick_Flow_Watch WP2, the 2026-11-07 tick hang: ~5 min
per dated folder x 15 folders, no yield point, all under tick.lock): the pass
stops at [janitor] purge_max_folders folders or purge_budget_s seconds,
whichever trips first, logs trash_purge_deferred with the remaining count, and
the next pass resumes. janitor_pass also folds the whole-pass deadline in
(`deadline`) so a pass whose budget is already spent defers the purge instead
of paying the 7-day delete on top of an overrun
(Janitor_Pass_Budget_Inner_Directive item 2). A single folder is deleted
file-by-file with the clock re-checked between files (_unlink_files_budgeted)
before the honest rmtree sweeps up the now-cheap remainder; a budget stop is a
deferral, never a failed attempt.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path


def _trash_day(name: str):
    """The day a trash entry belongs to, or None: a bare <YYYY-MM-DD> day dir, or
    a <YYYY-MM-DD>.deleting-<ts> rename-aside leftover from an earlier purge
    attempt (the suffix is how a locked tree is retried without re-paying the
    recursive walk on the live name)."""
    if ".deleting-" in name:
        name = name.split(".deleting-", 1)[0]
    try:
        return datetime.strptime(name, "%Y-%m-%d").date()
    except ValueError:
        return None                    # not a day dir - leave it


def _purge_attempts_path(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / "purge_attempts.json"


def _load_purge_attempts(settings) -> dict:
    """{day: {"attempts": n, "last_error": str, "stuck_reported": bool}} - the
    per-day failed-purge counter that stops a permanently-undeletable dir
    being retried forever. Keyed by the day, not the dir name, so a
    rename-aside residue keeps the count its original day dir earned.
    `stuck_reported` dedupes the needs-attention log row: a stuck day is
    logged once, not re-logged every tick. Missing/corrupt -> empty (fail open
    on the counter only: the dir is still purge-attempted, never
    auto-trusted)."""
    try:
        data = json.loads(_purge_attempts_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_purge_attempts(settings, attempts: dict) -> None:
    """Atomic-ish sidecar write; never raises - bookkeeping must not break a pass."""
    try:
        path = _purge_attempts_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(attempts, indent=1, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


#: The syscalls an onexc retry may re-run: removals only. os.open/os.scandir
#: failures are never retried - a retried open would leak the fd it returns,
#: and a retried scandir cannot resume the traversal anyway.
_REMOVE_FUNCS = frozenset({os.unlink, os.remove, os.rmdir})


def _chmod_then_retry(func, fpath) -> bool:
    """The Windows read-only fix-up: add the owner's write bit (what the
    read-only attribute on .git pack files and copies out of a read-only dir
    makes DeleteFile refuse every pass), then run the failed remove once more.
    True when the retry cleared the entry - a successful chmod-retry is not an
    error."""
    try:
        mode = stat.S_IMODE(os.stat(fpath).st_mode)
    except OSError:
        mode = stat.S_IREAD | stat.S_IEXEC      # stat failed: still try chmod
    try:
        os.chmod(fpath, mode | stat.S_IWRITE)
        func(fpath)
    except OSError:
        return False
    return True


def _rmtree_collect(path: Path) -> tuple[int, list[str]]:
    """shutil.rmtree that reports instead of silently swallowing: returns
    (error_count, first-few error strings). onexc (3.12) keeps deleting past a
    locked file instead of aborting at the first one, so `errors` counts every
    failure, not just the first. With onexc set every failure is routed there -
    including a root that is already gone - so the handler, not an except
    clause, is where "not an error" is decided."""
    errors: list[str] = []

    def onexc(func, fpath, excinfo):
        # onexc passes the exception instance; onerror's tuple form is handled
        # too so the collector stays correct either way.
        exc = excinfo[1] if isinstance(excinfo, tuple) else excinfo
        if isinstance(exc, FileNotFoundError):
            return                    # already gone: that IS removed
        if (isinstance(exc, OSError) and func in _REMOVE_FUNCS
                and _chmod_then_retry(func, fpath)):
            return                    # read-only bit fixed; removed on retry
        errors.append(f"{Path(fpath).name}: {exc}")

    try:
        shutil.rmtree(path, onexc=onexc)
    except OSError as exc:
        errors.append(str(exc))
    return len(errors), errors[:3]


def _unlink_files_budgeted(root: Path, alive) -> bool:
    """Delete the FILES under `root` one at a time with `alive()` consulted
    between each, so a folder that takes minutes to delete cannot hold the whole
    pass. Directories are left to the honest `_rmtree_collect` that follows (an
    empty tree is cheap); a locked file is skipped here and counted there.
    Returns False when the budget ran out mid-folder.

    Never traverses or deletes through a link: the walk is top-down and every
    symlink OR junction dir (a junction is not a symlink to `is_symlink()` on
    Windows, so a bottom-up walk descends into it and deletes the LIVE target's
    files) is pruned from `dirnames` and treated as a leaf, removable only by
    rmdir/unlink of the link entry itself. A link that cannot be removed stays
    as residue for `_rmtree_collect` to count - nothing beneath it is touched."""
    from directive_queue_mcp.worktree import _is_link
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        keep = []
        for name in dirnames:
            p = Path(dirpath) / name
            if not _is_link(p):
                keep.append(name)
                continue
            try:
                os.rmdir(p)
            except OSError:
                try:
                    os.unlink(p)
                except OSError:
                    pass                # locked: residue, never walked into
        dirnames[:] = keep
        for name in filenames:
            if not alive():
                return False
            fpath = Path(dirpath) / name
            try:
                os.unlink(fpath)        # a link file: only the entry goes
            except OSError:
                if not _is_link(fpath):     # chmod follows links: never on one
                    _chmod_then_retry(os.unlink, fpath)
    return True


def _purge_trash(settings, now: datetime, *, cfg=None, clock=None,
                 deadline=None) -> list[str]:
    """purge_trash, purged paths only (the budgeted-purge entry point the
    tests and tools call directly)."""
    return purge_trash(settings, now, cfg=cfg, clock=clock,
                       deadline=deadline)[0]


def purge_trash(settings, now: datetime, *, cfg=None,
                clock=None, deadline=None) -> tuple[list[str], list[str]]:
    """Drop quarantined dirs older than TRASH_RETENTION_DAYS - by the
    <YYYY-MM-DD> in the trash path, not mtime, so a partial move cannot make a
    fresh dir look old. Runs at the end of a live pass only (never a dry run,
    never a preview).

    Returns (purged_paths, attention_lines): a path is purged only when the
    dir is actually gone afterwards; attention lines name expired days that
    hit the failed-attempt cap. Every attempt writes one trash_purge line to
    janitor.jsonl with removed:true|false, an errors count and the attempt
    number, so `agentflow janitor --report` can surface what needs a human.

    Bounded per pass by cfg purge_max_folders / purge_budget_s (see the module
    docstring); `deadline` is the janitor pass's own cap folded into alive()
    alongside them. `clock` is an injectable monotonic clock for tests."""
    from agentflow_loop import janitor          # lazy: it imports this module back
    log = janitor._log
    unlink_links = janitor._unlink_links
    if cfg is None:
        cfg = janitor._cfg(settings)
    clock = clock or time.monotonic
    budget_s = max(0, int(cfg.get("purge_budget_s", 30)))
    max_folders = max(0, int(cfg.get("purge_max_folders", 1)))
    cutoff = (now - timedelta(days=janitor.TRASH_RETENTION_DAYS)).date()
    max_attempts = janitor.TRASH_PURGE_MAX_ATTEMPTS
    root = Path(settings.state_dir) / "janitor" / "trash"
    try:
        entries = [d for d in root.iterdir() if d.is_dir()] if root.is_dir() else []
    except OSError:
        return [], []
    attempts = _load_purge_attempts(settings)
    purged: list[str] = []
    attention: list[str] = []
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
    present_days = {day.isoformat() for day in
                    (_trash_day(d.name) for d in entries) if day is not None}
    due = []
    for d in sorted(entries, key=lambda p: p.name):
        day = _trash_day(d.name)
        if day is not None and day < cutoff:
            due.append((d, day))        # not a day dir / inside retention: left alone
    started = clock()

    def alive() -> bool:
        if deadline is not None and clock() >= deadline:
            return False                # the pass's own cap is spent
        return clock() - started < budget_s
    attempted = 0
    for i, (d, day) in enumerate(due):
        key = day.isoformat()
        fails = int((attempts.get(key) or {}).get("attempts") or 0)
        if fails >= max_attempts:
            # Given up on: do not re-pay the delete every tick, and do not
            # re-log it every tick either - the stuck row and attention line
            # are written once per day-state (the flag persists in the same
            # file as the attempt counter), then later ticks skip quietly;
            # --report still names it from the row already in janitor.jsonl.
            record = attempts.setdefault(key, {"attempts": fails})
            if not record.get("stuck_reported"):
                record["stuck_reported"] = True
                _save_purge_attempts(settings, attempts)
                attention.append(
                    f"trash_purge: {d} - {fails} failed purge attempts; "
                    "needs attention (likely locked)")
                log(settings, {"kind": "trash_purge", "path": str(d),
                               "removed": False, "attempts": fails,
                               "stuck": True})
            continue
        if attempted >= max_folders or not alive():
            log(settings, {"kind": "trash_purge_deferred",
                           "remaining": len(due) - i})
            break                       # the rest resumes next pass, oldest first
        attempted += 1
        target = d
        renamed_aside = ".deleting-" in d.name
        if not renamed_aside:
            aside = d.with_name(f"{d.name}.deleting-{stamp}")
            try:
                unlink_links(d)
                os.rename(d, aside)
                target, renamed_aside = aside, True
            except OSError as exc:
                fails += 1
                attempts[key] = {"attempts": fails,
                                 "last_error": f"rename-aside: {exc}"}
                _save_purge_attempts(settings, attempts)   # durable mid-pass
                log(settings, {"kind": "trash_purge", "path": str(d),
                               "removed": False, "errors": 1, "attempts": fails,
                               "stage": "rename-aside",
                               "error": str(exc)})
                continue
        unlink_links(target)
        if not _unlink_files_budgeted(target, alive):
            # Out of budget mid-folder: a deferral, not a failed attempt - the
            # half-emptied aside is itself the next pass's first candidate.
            log(settings, {"kind": "trash_purge_deferred",
                           "remaining": len(due) - i, "partial": str(target)})
            break
        nerr, err_sample = _rmtree_collect(target)
        if not target.exists():
            purged.append(str(d))
            attempts.pop(key, None)     # success clears the counter
            log(settings, {"kind": "trash_purge", "path": str(d),
                           "removed": True, "errors": nerr,
                           "renamed_aside": renamed_aside})
        else:
            fails += 1
            attempts[key] = {"attempts": fails,
                             "last_error": "; ".join(err_sample) or "rmtree left residue"}
            if fails >= max_attempts:
                # This pass's failure just hit the cap: the row below plus this
                # attention line are the day's one announcement - mark it so
                # later ticks do not re-log the same stuck state.
                attempts[key]["stuck_reported"] = True
            _save_purge_attempts(settings, attempts)       # durable mid-pass
            entry = {"kind": "trash_purge", "path": str(d), "removed": False,
                     "errors": nerr, "attempts": fails,
                     "renamed_aside": renamed_aside}
            if fails >= max_attempts:
                entry["stuck"] = True     # --report tags it "stuck", not "attempt N"
            if err_sample:
                entry["error_sample"] = err_sample
            log(settings, entry)
            if fails >= max_attempts:
                attention.append(
                    f"trash_purge: {d} - {fails} failed purge attempts; "
                    "needs attention (likely locked)")
    # Drop counters for days no longer in trash at all (purged or removed by
    # hand); a counter survives the rename-aside name change because it is
    # keyed by day, not dir name.
    attempts = {k: v for k, v in attempts.items() if k in present_days}
    _save_purge_attempts(settings, attempts)
    return purged, attention
