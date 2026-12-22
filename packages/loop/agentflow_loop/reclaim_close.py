"""reclaim_close.py: `agentflow reclaim close <app>` - the graceful,
allowlisted, person-invoked ladder. Every effect goes through a seam (snapshot, free_gb, run_quit,
close_windows, stop_pids, sleep); there is no pid, exe or "all" addressing,
no keys sent, no SendInput - a packaged quit command when the catalog has one,
a CloseMainWindow request otherwise, a wait, a re-measure.

The same classifier as `suggest` guards it: any `leave` group for the app
refuses the whole close (that is how a chromedriver-owned Chrome stays
protected even though plain Chrome is in the catalog).
"""

from __future__ import annotations

from agentflow_loop import reclaim_classify as rc

DEFAULT_WAIT_S = 15


def _exe_from_cmdline(cmdline) -> str | None:
    """The executable path a command line was launched with (quotes handled),
    or None when it cannot be told."""
    cmd = (cmdline or "").strip()
    if not cmd:
        return None
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        return cmd[1:end] if end > 1 else None
    return cmd.split(" ", 1)[0] or None


def _quit_argv(entry: dict, groups: list, by_pid: dict) -> list | None:
    """The catalog quit_cmd as an argv list, argv[0] replaced by the exe path
    seen in the app's own running root process when that command line is
    readable (OneDrive's /shutdown needs the installed path), else the bare
    name the catalog ships."""
    quit_cmd = entry.get("quit_cmd") or None
    if not quit_cmd:
        return None
    argv = [str(a) for a in quit_cmd]
    for g in groups:
        exe = _exe_from_cmdline((by_pid.get(g["root_pid"]) or {}).get("cmdline"))
        if exe:
            argv[0] = exe
            break
    return argv


def _wait_out(pids, seams, wait_s) -> set:
    """Poll a fresh snapshot once a second until every pid is gone or wait_s
    seconds ran out; returns the pids still alive."""
    remaining = set(pids)
    for _ in range(int(wait_s)):
        if not remaining:
            break
        seams.sleep(1)
        remaining &= {r["pid"] for r in seams.snapshot()}
    if remaining:
        remaining &= {r["pid"] for r in seams.snapshot()}
    return remaining


def _survivors(remaining, before_rows, fresh_rows) -> list:
    """The still-alive pids whose (pid, created) pair matches the earlier
    snapshot - a pid the OS already recycled belongs to somebody else and is
    never stopped."""
    created = {r["pid"]: r.get("created") for r in before_rows}
    live = {r["pid"]: r.get("created") for r in fresh_rows}
    return sorted(p for p in remaining
                  if p in live and live[p] == created.get(p))


def close_app(app_id: str, *, seams, yes: bool = False, dry_run: bool = False,
              force: bool = False, wait_s: float = DEFAULT_WAIT_S) -> int:
    """The close ladder for one catalog app. 0 = exited (or nothing to do),
    1 = refused or something still running."""
    catalog = {a["id"]: a for a in rc.load_catalog()}
    entry = catalog.get(app_id)
    if entry is None:
        print("refused: not in the reclaim catalog")
        return 1
    rows = seams.snapshot()
    if not rows:
        print("reclaim: could not read the process table")
        return 1
    index = rc.build_index(rows)
    groups = rc.classify(rows, list(catalog.values()), seams.self_chain)
    mine = [g for g in groups if g["app"] == app_id]
    for g in mine:
        if g["verdict"] == "leave":
            print(f"refused: {g['reason']}")
            return 1
    if not mine:
        print(f"{app_id} is not running")
        return 0
    before_gb = seams.free_gb()
    pids = sorted(p for g in mine for p in g["pids"])
    total_mb = sum(g["mb"] for g in mine)
    argv = _quit_argv(entry, mine, index["by_pid"])
    ask = any(g["verdict"] == "ask" for g in mine)
    if dry_run or not yes:
        if argv:
            print(f"would run: {' '.join(argv)}")
        else:
            print(f"would close the main window of {len(pids)} processes "
                  f"({total_mb:.0f} MB)")
        if ask:
            print("may prompt to save")
        print(f"would wait {wait_s:g}s")
        print("would re-measure")
        return 0
    if argv:
        seams.run_quit(argv)
    else:
        seams.close_windows(pids)
    remaining = _wait_out(pids, seams, wait_s)
    after_gb = seams.free_gb()
    print(f"freed {(after_gb - before_gb) * 1024:.0f} MB "
          f"({before_gb:.1f} -> {after_gb:.1f} GB)")
    if not remaining:
        return 0
    print(f"still running, may be waiting on a prompt: {sorted(remaining)}")
    if not force:
        return 1
    if not entry.get("force_ok"):
        print(f"--force ignored: {app_id} is not marked force_ok")
        return 1
    fresh = seams.snapshot()
    fresh_groups = rc.classify(fresh, list(catalog.values()), seams.self_chain)
    for g in fresh_groups:
        if g["app"] == app_id and g["verdict"] == "leave":
            print(f"--force refused: {g['reason']}")
            return 1
    keep = _survivors(remaining, rows, fresh)
    owner = {p: g for g in fresh_groups for p in g["pids"]}
    for p in keep:
        g = owner.get(p)
        if g is None:
            print(f"--force refused: pid {p} is in no group of the fresh snapshot")
            return 1
        if g["verdict"] == "leave":
            print(f"--force refused: pid {p} now sits in a leave group: {g['reason']}")
            return 1
    if keep:
        seams.stop_pids(keep)
    live = {r["pid"] for r in seams.snapshot()}
    remaining = sorted(p for p in remaining if p in live)
    if remaining:
        return 1
    after_gb = seams.free_gb()
    print(f"freed {(after_gb - before_gb) * 1024:.0f} MB "
          f"({before_gb:.1f} -> {after_gb:.1f} GB)")
    return 0
