"""`agentflow reclaim` - which memory is safe to give back (docs/RECLAIM.md).

`agentflow reclaim suggest` is the read-only report; `agentflow reclaim close
<app>` is the person-invoked ladder for one catalog app; `agentflow reclaim
auto` runs the automatic ladder the heavy-start gate shares. The real seams
(PowerShell process reads, CloseMainWindow, Stop-Process, the Explorer
restart) live here and nowhere else - nothing else in the loop may call
reclaim_close/reclaim_suggest.
"""

import json
import os
import subprocess
import time
from types import SimpleNamespace

from ._shared import load_settings

NAME = "reclaim"

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def add_parser(sub) -> None:
    rp = sub.add_parser("reclaim",
                        help="suggest and safely close memory-hog apps")
    verbs = rp.add_subparsers(dest="reclaim_cmd", required=True)
    sg = verbs.add_parser("suggest",
                          help="report memory by app tree (read-only)")
    sg.add_argument("--json", action="store_true",
                    help="emit the report as one JSON object")
    sg.add_argument("--min-mb", type=float, default=50.0, metavar="N",
                    help="hide groups under N MB (default 50)")
    cl = verbs.add_parser("close",
                          help="gracefully close one catalog app")
    cl.add_argument("app", metavar="APP",
                    help="a reclaim catalog id (chrome, spotify, discord, "
                         "teams, onedrive)")
    cl.add_argument("--dry-run", action="store_true",
                    help="print the plan, change nothing")
    cl.add_argument("--yes", action="store_true",
                    help="run the plan (without it, the plan only prints)")
    cl.add_argument("--force", action="store_true",
                    help="allow the catalog force-stop for force_ok apps")
    cl.add_argument("--wait-s", type=float, default=15.0, metavar="N",
                    help="seconds to wait for exit (default 15)")
    au = verbs.add_parser("auto",
                          help="run the automatic reclaim ladder once")
    au.add_argument("--dry-run", action="store_true",
                    help="print what the ladder would do, change nothing")
    au.add_argument("--need-gb", type=float, default=None, metavar="N",
                    help="free RAM to reach (default: the heavy-start floor)")


def _self_chain(rows) -> set:
    """This process's pid plus its ancestors - the chain leave rule 1 guards."""
    from agentflow_loop import reclaim_classify as rc
    index = rc.build_index(rows)
    pid = os.getpid()
    return {pid, *rc.ancestors(pid, index)}


def _ps(script: str) -> None:
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        script], capture_output=True, text=True, timeout=15,
                       stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run_quit(argv) -> None:
    try:
        subprocess.run([str(a) for a in argv], capture_output=True, timeout=30,
                       stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _close_windows(pids) -> None:
    """One CloseMainWindow request per pid - a window-close message, never
    keystrokes or SendInput."""
    for pid in pids:
        _ps("$null = (Get-Process -Id "
            f"{int(pid)} -ErrorAction SilentlyContinue).CloseMainWindow()")


def _stop_pids(pids) -> None:
    for pid in pids:
        _ps(f"Stop-Process -Id {int(pid)} -Force -ErrorAction SilentlyContinue")


def _seams(self_chain) -> SimpleNamespace:
    from agentflow_loop import reclaim_snapshot, resources
    return SimpleNamespace(
        snapshot=reclaim_snapshot.snapshot,
        free_gb=resources.free_ram_gb,
        run_quit=_run_quit,
        close_windows=_close_windows,
        stop_pids=_stop_pids,
        sleep=time.sleep,
        self_chain=set(self_chain))


def _restart_explorer() -> None:
    """Step B of the automatic ladder: a fresh Explorer is ~60 MB versus the
    ~292 MB a long-lived one leaks with thousands of handles. taskkill then
    a detached relaunch - only ever explorer.exe; anything else goes through
    the close ladder."""
    if os.name != "nt":
        return
    try:
        subprocess.run(["taskkill", "/F", "/IM", "explorer.exe"],
                       capture_output=True, timeout=15,
                       stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        subprocess.Popen(["explorer.exe"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=(subprocess.DETACHED_PROCESS
                                        | subprocess.CREATE_NEW_PROCESS_GROUP))
    except OSError:
        pass


def auto_close_apps(settings) -> list:
    """Step C of the automatic ladder: every catalog entry marked auto_ok
    whose groups are ALL closeable gets the ordinary graceful close
    (yes=True, force=False) - a leave or ask group skips the app entirely,
    and reclaim_close's own leave refusal backstops it."""
    if os.name != "nt":
        return []
    from agentflow_loop import reclaim_classify as rc
    from agentflow_loop import reclaim_close, reclaim_snapshot
    rows = reclaim_snapshot.snapshot()
    if not rows:
        return []
    catalog = rc.load_catalog()
    chain = _self_chain(rows)
    by_app = {}
    for g in rc.classify(rows, catalog, chain):
        if g.get("app"):
            by_app.setdefault(g["app"], []).append(g["verdict"])
    closed = []
    for entry in catalog:
        if entry.get("auto_ok") is not True:
            continue
        verdicts = by_app.get(entry["id"])
        if not verdicts or any(v != "closeable" for v in verdicts):
            continue
        if reclaim_close.close_app(entry["id"], seams=_seams(chain),
                                   yes=True, force=False) == 0:
            closed.append(entry["id"])
    return closed


def _suggest(args) -> int:
    if os.name != "nt":
        print("reclaim: not supported on this platform")
        return 0
    from agentflow_loop import reclaim_snapshot, reclaim_suggest
    rows = reclaim_snapshot.snapshot()
    if not rows:
        print("reclaim: could not read the process table")
        return 0
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import power, resources, verify_ledger
    limits = power.mode_limits(settings)
    floors = {"verify full": verify_ledger.tier_floor_gb("full"),
              "verify scoped": verify_ledger.tier_floor_gb("scoped"),
              "admission": float(getattr(limits, "min_free_ram_gb", 4.0) or 4.0)}
    report = reclaim_suggest.build_report(rows, resources.free_ram_gb(), floors,
                                          _self_chain(rows), float(args.min_mb))
    if args.json:
        print(reclaim_suggest.render_json(report))
    else:
        for line in reclaim_suggest.render_text(report):
            print(line)
    return 0


def _close(args) -> int:
    if os.name != "nt":
        print("reclaim: not supported on this platform")
        return 1
    from agentflow_loop import reclaim_classify as rc
    from agentflow_loop import reclaim_close, reclaim_snapshot
    if args.app not in {a["id"] for a in rc.load_catalog()}:
        print("refused: not in the reclaim catalog")
        return 1
    rows = reclaim_snapshot.snapshot()
    if not rows:
        print("reclaim: could not read the process table")
        return 1
    return reclaim_close.close_app(args.app, seams=_seams(_self_chain(rows)),
                                   yes=args.yes, dry_run=args.dry_run,
                                   force=args.force, wait_s=args.wait_s)


def _auto(args) -> int:
    if os.name != "nt":
        print("reclaim: not supported on this platform")
        return 1
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import heavy_gate, reclaim_auto
    need = float(args.need_gb) if args.need_gb is not None \
        else heavy_gate.ram_floor(settings)
    result = reclaim_auto.attempt(settings, need,
                                  seams=reclaim_auto.default_seams(),
                                  dry_run=args.dry_run)
    print(f"before: {result.before:.1f} GB")
    print(f"after: {result.after:.1f} GB")
    print(f"freed: {result.freed_gb:.1f} GB")
    for step in result.steps:
        print(step)
    if result.note:
        print(result.note)
    return 0 if args.dry_run or result.after >= need else 1


def dispatch(args) -> int:
    if args.reclaim_cmd == "suggest":
        return _suggest(args)
    if args.reclaim_cmd == "close":
        return _close(args)
    if args.reclaim_cmd == "auto":
        return _auto(args)
    return 2
