"""The independent watchdog's checks (split out of independent_watchdog to
stay under the 600-line architecture limit). Each check reads only through
the injected `seams` and returns ci.Finding rows; independent_watchdog.collect
runs them. See independent_watchdog's module docstring for the contract."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from agentflow_loop import core_invariants as ci


def _mtime(settings, seams, path) -> float | None:
    try:
        return seams.stat_mtime(path)
    except Exception:                                            # noqa: BLE001
        return None


def _marks(settings, seams) -> dict[str, float]:
    """Every epoch the pulse is known to have produced work at: levels.json's
    own write (the pass's final act, so its mtime starts a pass), the watch
    phases' completion stamps, a tick's step beat, and the log line every
    phase writes. The supervisor heartbeat is deliberately absent: its beat
    thread survives a wedged main thread, so its freshness proves nothing
    about progress (G11)."""
    out = {}
    state_dir = Path(settings.state_dir)
    for name, path in (("levels.json", state_dir / "levels.json"),
                       ("agentflow.log", Path(settings.log_file))):
        mtime = _mtime(settings, seams, path)
        if mtime is not None:
            out[name] = mtime
    beat = seams.read_json(state_dir / "tick.heartbeat.json") or {}
    try:
        out["tick.heartbeat.json"] = float(beat.get("beat_at"))
    except (TypeError, ValueError):
        pass
    try:
        stamps = {k: float(v) for k, v in
                  (seams.read_json(state_dir / "pulse-phases.json") or {}).items()
                  if isinstance(v, (int, float)) and not isinstance(v, bool)}
        if stamps:
            out["pulse-phases.json"] = max(stamps.values())
    except Exception:                                            # noqa: BLE001
        pass
    return out


def pulse_verdict(settings, seams, cfg, now: float) -> dict:
    """The wedge read, pure facts: the live pulse-verb processes, the progress
    marks, and which procs have nothing newer than pulse_stale_s.

    A live proc's own clock starts at its recorded `started` plus the marks at
    or after it (a mark predating its birth is a leftover, not its progress);
    a proc with no start time is counted stale-but-unproven - the kill pass
    refuses it."""
    stale_s = float(cfg["pulse_stale_s"])
    procs = []
    for proc in seams.pulse_procs() or []:
        try:
            pid = int(proc.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        started = proc.get("started")
        try:
            started = float(started) if started is not None else None
        except (TypeError, ValueError):
            started = None
        if not seams.pid_alive(pid, started):
            continue
        procs.append({"pid": pid, "started": started,
                      "ppid": proc.get("ppid"),
                      "cmdline": str(proc.get("cmdline") or "")})
    marks = _marks(settings, seams)
    last = max(marks.values()) if marks else None
    for proc in procs:
        started = proc["started"]
        refs = [m for m in marks.values() if started is not None and m >= started]
        if started is not None:
            refs.append(started)
        proc["ref"] = max(refs) if refs else None
        proc["stale"] = proc["ref"] is None or now - proc["ref"] > stale_s
    marks_stale = last is None or now - last > stale_s
    wedged = marks_stale and bool(procs) and all(p["stale"] for p in procs)
    return {"procs": procs, "marks": marks, "last_mark": last,
            "marks_stale": marks_stale,
            "stale_procs": [p for p in procs if p["stale"]],
            "wedged": wedged, "stale_s": stale_s}


def check_pulse_wedge(settings, seams, cfg, state, now) -> ci.Finding:
    """The restart-carrying verdict: heartbeat stale beyond threshold AND no
    live pulse worker making progress."""
    v = pulse_verdict(settings, seams, cfg, now)
    stale_s = int(v["stale_s"])
    if not v["procs"]:
        age = None if v["last_mark"] is None else int(now - v["last_mark"])
        detail = "no marks on disk" if age is None else f"marks {age}s old"
        return ci.Finding("pulse-wedged", True,
                          f"watchdog pulse: no pulse process running ({detail})")
    if not v["wedged"]:
        quiet = v["stale_procs"]
        if quiet:
            text = (f"watchdog pulse: {len(quiet)} proc(s) quiet but others are "
                    "progressing" if len(quiet) < len(v["procs"])
                    else f"watchdog pulse: {len(v['procs'])} live proc(s), "
                         f"last progress {int(now - v['last_mark'])}s ago")
        else:
            age = None if v["last_mark"] is None else int(now - v["last_mark"])
            text = (f"watchdog pulse: {len(v['procs'])} live proc(s), last "
                    f"progress {age}s ago" if age is not None
                    else f"watchdog pulse: {len(v['procs'])} live proc(s) "
                         "(just started, no marks yet)")
        return ci.Finding("pulse-wedged", True, text)
    pids = ", ".join(str(p["pid"]) for p in v["stale_procs"])
    oldest = max(now - (p["ref"] or p["started"] or now) for p in v["stale_procs"])
    return ci.Finding("pulse-wedged", False,
                      f"watchdog pulse: wedged - {len(v['stale_procs'])} live "
                      f"proc(s) ({pids}) with no progress in {int(oldest)}s "
                      f"(> {stale_s}s)",
                      fix=f"the watchdog kills the tree after "
                          f"{int(cfg['restart_wedge_passes'])} consecutive wedged "
                          "passes; 'AgentFlow Pulse' relaunches it",
                      restart={"kind": "pulse", "at": v["last_mark"]})


def check_levels(settings, seams, cfg, state, now) -> ci.Finding:
    """(a) levels.json - the pulse pass's own write - is fresh."""
    stale = float(cfg["levels_stale_s"])
    age = _mtime(settings, seams, Path(settings.state_dir) / "levels.json")
    if age is None:
        return ci.Finding("levels", False,
                          "watchdog pulse: levels.json missing - the pulse has "
                          "never run here",
                          fix="check `agentflow install-task pulse` - the task "
                              "writes it every pass")
    age_s = now - age
    if age_s <= stale:
        return ci.Finding("levels", True,
                          f"watchdog pulse: levels.json {int(age_s)}s old "
                          f"(under {int(stale)}s)")
    return ci.Finding("levels", False,
                      f"watchdog pulse: levels.json is {int(age_s)}s old "
                      f"(stale after {int(stale)}s)",
                      fix="the pulse stopped writing - see the wedge verdict "
                          "and the pulse-task rows")


def check_tick(settings, seams, cfg, state, now) -> ci.Finding:
    """(b) tick.heartbeat.json's beat freshness vs the lane lock - the same
    read the pulse's own takeover makes (a live lock holder that stopped
    beating inside tick_hard_budget_s, the verify lane's started-marker
    budget exempted). Reported only: the takeover stays liveness's job; the
    watchdog's value is that this still reports while the pulse is down."""
    from agentflow_loop import tick_watchdog
    report = tick_watchdog.hung_tick_report(settings, now=now,
                                          pid_alive=seams.pid_alive)
    if report is None:
        return ci.Finding("tick", True,
                          "watchdog tick: heartbeat fresh or no tick running")
    return ci.Finding("tick", False, f"watchdog tick: {report}",
                      fix="the pulse's lock takeover reaps it on the next flow "
                          "pass - if the pulse itself is wedged, see the wedge "
                          "verdict")


def _cursor_ages(settings, seams, now) -> dict[str, float]:
    """The overseer family's mail cursors, name -> seconds since the file last
    moved. A cursor carries no stamp, so mtime is the age; and a cursor only
    moves when mail is read, so a quiet mailbox legitimately leaves one old -
    these are corroboration for the heartbeat verdict, never findings alone."""
    suffix = str(getattr(settings, "name", "") or "")
    try:
        from directive_queue_mcp import queue_block as qb
        suffix = qb.INSTALL_SUFFIXES.get(suffix, suffix)
    except Exception:                                            # noqa: BLE001
        pass
    # Both overseer-actor orderings exist (mailbox_identity's install-derived
    # devin-overseer-<suffix> and the legacy devin-<suffix>-overseer); the
    # sessions' recorded cursor_names are the primary source - these are the
    # defaults when no session.json names one yet.
    names = {f"robert-claude-{suffix}", f"devin-{suffix}-overseer",
             f"devin-overseer-{suffix}"}
    try:
        for sess in (seams.sessions() or {}).values():
            cname = (sess or {}).get("cursor_name") if isinstance(sess, dict) else None
            if cname:
                names.add(str(cname))
    except Exception:                                            # noqa: BLE001
        pass
    out = {}
    for name in sorted(names):
        try:
            mtime = _mtime(settings, seams, seams.cursor_path(name))
        except Exception:                                        # noqa: BLE001
            mtime = None
        if mtime is not None:
            out[name] = now - mtime
    mtime = _mtime(settings, seams, Path(settings.state_dir) / "wait-mail-cursor.json")
    if mtime is not None:
        out["wait-mail"] = now - mtime
    return out


def check_overseer(settings, seams, cfg, state, now) -> ci.Finding:
    """(c) Plan G5: the Claude overseer's heartbeat - the file nothing else
    reads - plus mail-cursor age as corroboration. The heartbeat is the
    verdict; stale cursors alone are not (a quiet mailbox is legitimate)."""
    stale = float(cfg["overseer_stale_s"])
    now_dt = datetime.fromtimestamp(now)
    age = seams.claude_age(now_dt)
    cursors = _cursor_ages(settings, seams, now)
    detail = ("; mail cursors: "
              + ", ".join(f"{name} {int(age_ // 60)}m"
                          for name, age_ in sorted(cursors.items()))) if cursors else ""
    if age is None:
        return ci.Finding("overseer", True,
                          "watchdog overseer: no claude heartbeat yet - no "
                          "claude overseer beat has run on this install" + detail)
    if age <= stale:
        return ci.Finding("overseer", True,
                          f"watchdog overseer: claude heartbeat {int(age)}s ago{detail}")
    return ci.Finding("overseer", False,
                      f"watchdog overseer: claude heartbeat stale "
                      f"{int(age // 60)}m (> {int(stale) // 60}m){detail}",
                      fix="the claude overseer pane is dead; relaunch it by "
                          "restarting the 'AgentFlow Overseer Terminal' task or "
                          "opening scripts/overseer_terminal.ps1")


def check_dead_rows(settings, seams, cfg, state, now) -> list[ci.Finding]:
    """(d) Plan G6: an In-progress row whose recorded run's child has been
    gone for dead_row_min minutes. The detection is the pulse's own
    _dead_dispatches read; the watchdog keeps its own first-seen clock in the
    state file so the age is counted even while the pulse is down. Report-only
    - the queue maintenance sweep owns the lost-spawn requeue."""
    from agentflow_loop import pulse
    dead = {key: (rec, why) for key, rec, why in
            pulse._dead_dispatches(settings, scan=seams.scan,
                                   last_runs=seams.last_runs,
                                   pid_alive=seams.pid_alive,
                                   now=datetime.fromtimestamp(now))}
    rows = state.setdefault("dead_rows", {})
    for key in list(rows):
        if key not in dead:
            del rows[key]                    # came alive or left In progress
    stale_s = float(cfg["dead_row_min"]) * 60
    out = []
    for key, (rec, why) in sorted(dead.items()):
        first = ci._parse_iso(rows.get(key))
        if first is None:
            rows[key] = datetime.fromtimestamp(now).isoformat(timespec="seconds")
            first = now
        age = now - first
        if age < stale_s:
            out.append(ci.Finding(f"dead:{key}", True,
                                  f"watchdog dead row {key}: child gone "
                                  f"{int(age // 60)}m ({why}) - under "
                                  f"{int(stale_s) // 60}m"))
        else:
            out.append(ci.Finding(f"dead:{key}", False,
                                  f"watchdog dead row {key}: In progress but "
                                  f"the child is dead {int(age // 60)}m - {why}",
                                  fix="the queue maintenance sweep requeues it "
                                      "as lost-spawn; or requeue the row by hand"))
    return out


def check_hard_stops(settings, seams, cfg, state, now) -> list[ci.Finding]:
    """(e) Flow hard-stop streaks from the pulse's own bookkeeping
    (levels.json's hard_stops and skipped maps) - a level abandoned
    FINDING_STREAK times running, or skipped SKIP_FINDING passes while its
    abandoned worker still runs."""
    from agentflow_loop import hard_stop
    out = []
    for level, rec in sorted(hard_stop.streaks(settings).items()):
        try:
            streak = int(rec.get("streak") or 0) if isinstance(rec, dict) else 0
        except (TypeError, ValueError):
            streak = 0
        if streak >= hard_stop.FINDING_STREAK:
            step = rec.get("step") if isinstance(rec, dict) else None
            out.append(ci.Finding(
                f"hardstop:{level}", False,
                f"watchdog hard stops: level {level} hard-stopped {streak} "
                f"times in a row at step {step or 'unknown'}",
                fix="a repeating hang inside the pulse - the wedge verdict "
                    "says whether the pulse itself is stuck"))
    for level, rec in sorted(hard_stop.skipped(settings).items()):
        try:
            count = int(rec.get("count") or 0) if isinstance(rec, dict) else 0
        except (TypeError, ValueError):
            count = 0
        if count >= hard_stop.SKIP_FINDING:
            out.append(ci.Finding(
                f"skipped:{level}", False,
                f"watchdog hard stops: level {level} skipped {count} passes "
                "in a row - previous worker still running",
                fix="an abandoned worker that never exits - the wedge verdict "
                    "says whether the pulse itself is stuck"))
    if not out:
        out.append(ci.Finding("hardstops", True,
                              "watchdog hard stops: no streaks"))
    return out


def _task_key(text: str) -> str:
    """A stable condition key per doctor pulse-task row - the streak count in
    the text must not mint a new condition each pass."""
    if "already running" in text:
        return "task:refused"
    if "levels.json" in text:
        return "task:quiet"
    if "unreadable" in text:
        return "task:schtasks"
    return "task:last-result"


def check_pulse_task(settings, seams, cfg, state, now, *, save=True) -> list[ci.Finding]:
    """(f) The scheduler's view of the pulse: the "instance already running"
    refusal streak and Running-but-quiet - the wedge kill's relaunch path is
    this same task, so its evidence is the watchdog's too. `save=False` is the
    read-only `agentflow watchdog` path: it must not advance the stored refusal
    streak (a manual read is not a real refusal)."""
    from agentflow_loop import doctor
    rows = doctor.pulse_task_checks(settings, task_info=seams.task_info,
                                    now=datetime.fromtimestamp(now), save=save)
    out = []
    for ok, text in rows:
        out.append(ci.Finding(_task_key(text), bool(ok), f"watchdog {text}",
                              fix="" if ok else
                              "a hung pulse holds the task - the wedge verdict "
                              "decides the kill"))
    return out


def check_resources(settings, seams, cfg, state, now) -> list[ci.Finding]:
    """(g) Free RAM against the tick's own go/no-go floor and free disk on the
    state volume against the pressure profile's critical line. Report-only -
    the power/disk machinery owns the response."""
    out = []
    free_ram = seams.free_ram_gb()
    ram_floor = seams.ram_floor_gb()
    if free_ram is None:
        out.append(ci.Finding("ram", True,
                              "watchdog resources: free RAM unreadable"))
    elif free_ram < ram_floor:
        out.append(ci.Finding("ram", False,
                              f"watchdog resources: {free_ram:.1f} GB free RAM "
                              f"under the tick's floor {ram_floor} GB",
                              fix="the tick skips on a starved machine - "
                                  "`agentflow reclaim` names what to close"))
    else:
        out.append(ci.Finding("ram", True,
                              f"watchdog resources: {free_ram:.1f} GB free RAM "
                              f"(floor {ram_floor})"))
    free_disk = seams.state_free_gb()
    disk_crit = seams.disk_floor_gb()
    if free_disk is None:
        out.append(ci.Finding("disk", True,
                              "watchdog resources: state-volume free space "
                              "unreadable"))
    elif free_disk < disk_crit:
        out.append(ci.Finding("disk", False,
                              f"watchdog resources: {free_disk:.1f} GB free on "
                              f"the state volume (critical {disk_crit} GB)",
                              fix="disk pressure starves the whole loop - "
                                  "free space on the state volume"))
    else:
        out.append(ci.Finding("disk", True,
                              f"watchdog resources: {free_disk:.1f} GB free on "
                              f"the state volume (critical {disk_crit})"))
    return out

