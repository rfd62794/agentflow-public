"""Smart loop timers: a pulse level comes due when what it waits on is expected to be done.

docs/directives/Smart_Loop_Timers_Directive.md (Robert, 2026-09-24: "less reliance on exactly 5
minutes, and try to pace and queue based on expected completion or response time"). The
scheduled task still fires `agentflow pulse` every minute; this only changes which levels are
due on a given minute.

- **Off unless `[pulse] pace = true`.** Without it every level keeps its fixed
  `<level>_minutes` interval exactly as before - same numbers, same random draw.
- **In flight -> due at its expected end.** A running verify, a live dispatched run, an
  overseer run, a mailbox question awaiting its answer: each is expected to end at its start
  plus the median of the last 20 recorded durations of that kind and key (of the kind, when
  the key has fewer than 3; the stated default when the kind has fewer than 3). The level is
  due at the earliest expected end, held between `min_minutes` and `max_minutes`.
- **Nothing in flight -> back off.** Each quiet reschedule doubles the level's base interval,
  up to `max_minutes`. Any event - a start or end recorded, a run appearing or finishing, a
  fast-path announce - resets it to the base, and makes the level due at once.
- **Learned in `<state_dir>/timings.jsonl`**: `{kind, key, started, ended, seconds}` per
  completed thing, plus `{kind, key, started, event: "start"}` while it runs.

Liveness is never paced: it is the health check, and its 2 minutes are the point.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

TIMINGS = "timings.jsonl"
PEER_EVENTS = "peer-events.jsonl"         # written by the fast path's POST /announce
DEFAULT_SECONDS = {"verify": 600, "dispatch": 1800, "mailbox": 300, "overseer": 900}
WINDOW = 20
MIN_HISTORY = 3
PACED = ("flow", "attention", "full", "overseer", "cloud")


def _iso(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return _aware(dt)


def _aware(dt: datetime) -> datetime:
    """Naive times in levels.json and runs.jsonl are this machine's local time."""
    return dt if dt.tzinfo else dt.astimezone()


def _stamp(dt: datetime) -> str:
    return _aware(dt).isoformat(timespec="seconds")


# ---- timings.jsonl --------------------------------------------------------------------------

def _append(state_dir, rec: dict) -> None:
    path = Path(state_dir) / TIMINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(rec, sort_keys=True) + "\n")


def start(state_dir, kind: str, key: str, started: datetime) -> None:
    _append(state_dir, {"kind": kind, "key": key, "started": _stamp(started), "event": "start"})


def record(state_dir, kind: str, key: str, started: datetime, ended: datetime) -> None:
    _append(state_dir, {"kind": kind, "key": key, "started": _stamp(started),
                        "ended": _stamp(ended),
                        "seconds": round(max(0.0, (ended - started).total_seconds()), 1)})


def recorder(state_dir, kind: str, key: str):
    """A `timing(event, started, ended)` callback for verify(): never raises into the caller."""
    def timing(event, started, ended=None):
        try:
            if event == "start":
                start(state_dir, kind, key, started)
            else:
                record(state_dir, kind, key, started, ended)
        except OSError:
            pass
    return timing


def history(state_dir) -> list[dict]:
    try:
        lines = (Path(state_dir) / TIMINGS).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("kind") and _iso(rec.get("started")):
            out.append(rec)
    return out


def expected_seconds(recs: list[dict], kind: str, key: str) -> tuple[float, str]:
    """(seconds, where the number came from): median of the last WINDOW of (kind, key), else
    of the kind, else DEFAULT_SECONDS - a first day is not skewed by one slow outlier."""
    done = [r for r in recs if r.get("kind") == kind and "seconds" in r]
    for pool, source in (([r for r in done if r.get("key") == key], f"p50 of {kind} {key}"),
                         (done, f"p50 of {kind}")):
        if len(pool) >= MIN_HISTORY:
            return float(statistics.median(r["seconds"] for r in pool[-WINDOW:])), source
    return float(DEFAULT_SECONDS.get(kind, 600)), "no history"


def open_starts(recs: list[dict]) -> list[dict]:
    """Starts with no end recorded for the same kind and key at or after them."""
    ends: dict = {}
    for r in recs:
        if "ended" in r:
            k = (r["kind"], r.get("key"))
            ends[k] = max(ends.get(k, ""), r["started"])
    return [r for r in recs if r.get("event") == "start"
            and ends.get((r["kind"], r.get("key")), "") < r["started"]]


# ---- what is in flight, and what just happened ----------------------------------------------

@dataclass(frozen=True)
class Expect:
    at: datetime
    label: str


def _live_runs(seams, now: datetime | None = None) -> dict[str, dict]:
    last_runs, alive = getattr(seams, "last_runs", None), getattr(seams, "pid_alive", None)
    if last_runs is None or alive is None:
        return {}
    now = _aware(now) if now else _aware(datetime.now())
    out = {}
    try:
        for (repo, name), rec in (last_runs() or {}).items():
            try:
                if alive(int(rec.get("pid", 0)), rec.get("proc_started")):
                    # For records without proc_started (unverified), require the record
                    # to be younger than UNVERIFIED_MAX_HOURS to avoid counting reused
                    # pids as live forever.
                    if rec.get("proc_started") is None:
                        if not _is_unverified_within_bound(rec.get("started"), now):
                            continue
                    out[f"{repo}/{name}"] = {"repo": repo, "started": rec.get("started")}
            except (TypeError, ValueError):
                continue
    except Exception:                                                    # noqa: BLE001
        return {}
    return out


def _is_unverified_within_bound(started_iso: str | None, now: datetime) -> bool:
    """A record without proc_started (unverified) is only considered live if its
    started timestamp is younger than UNVERIFIED_MAX_HOURS. This prevents counting
    reused pids as live forever."""
    from directive_queue_mcp import runner
    try:
        started = _iso(started_iso)
        if started is None:
            return False
        return (now - started) < timedelta(hours=runner.UNVERIFIED_MAX_HOURS)
    except Exception:                                                    # noqa: BLE001
        return False


def peek(settings, state: dict, now: datetime, seams) -> dict:
    """observe() that records nothing - for `agentflow pulse --why`."""
    return observe(settings, state, now, seams, write=False)


def observe(settings, state: dict, now: datetime, seams, *, write: bool = True) -> dict:
    """Bring timings up to date and say what is in flight and when anything last happened.

    Dispatch runs have no end record of their own, so a run seen live on one pulse and gone on
    a later one is recorded as ended then (to within a minute). Returns
    {"inflight": [Expect], "last_event": datetime | None}.
    """
    sd = Path(settings.state_dir)
    now = _aware(now)
    pace = state.setdefault("pace", {})
    seen = pace.get("runs") if isinstance(pace.get("runs"), dict) else {}
    live = _live_runs(seams, now)
    last_event = _iso(pace.get("last_event"))
    for run_key, info in seen.items():
        if run_key not in live and _iso(info.get("started")):
            if write:
                record(sd, "dispatch", info.get("repo", ""), _iso(info["started"]), now)
            last_event = now
    for run_key in live:
        if run_key not in seen:
            last_event = now
    pace["runs"] = live
    last_event = _overseer_run(settings, pace, now, seams, last_event, write)

    recs = history(sd)
    inflight = []
    for r in open_starts(recs):
        began = _iso(r["started"])
        secs, source = expected_seconds(recs, r["kind"], r.get("key", ""))
        if now - began > timedelta(seconds=3 * secs):
            continue                                       # a start whose end was never written
        end = began + timedelta(seconds=secs)
        inflight.append(Expect(end, f"{r['kind']} {r.get('key', '')} expected to end "
                                    f"{end.astimezone(now.tzinfo):%H:%M} ({source})".replace("  ", " ")))
    for info in live.values():
        began = _iso(info.get("started"))
        if began is None:
            continue
        secs, source = expected_seconds(recs, "dispatch", info["repo"])
        end = began + timedelta(seconds=secs)
        inflight.append(Expect(end, f"{info['repo']} run expected to end "
                                    f"{end.astimezone(now.tzinfo):%H:%M} ({source})"))
    for r in recs:
        for field in ("started", "ended"):
            t = _iso(r.get(field))
            if t and (last_event is None or t > last_event):
                last_event = t
    for t in _peer_event_times(sd):
        if last_event is None or t > last_event:
            last_event = t
    if last_event:
        pace["last_event"] = _stamp(last_event)
    return {"inflight": inflight, "last_event": last_event}


def _overseer_run(settings, pace: dict, now: datetime, seams, last_event, write: bool = True):
    """The overseer's spawned run, timed from the pulse it was first seen live to the pulse it
    was gone - its pidfile is the only record it leaves."""
    alive = getattr(seams, "pid_alive", None)
    if alive is None:
        return last_event
    try:
        from agentflow_loop import overseer
        pid = overseer._read_pid(overseer._pidfile(settings))
        running = pid is not None and bool(alive(pid))
    except Exception:                                                    # noqa: BLE001
        return last_event
    was = pace.get("overseer_run") if isinstance(pace.get("overseer_run"), dict) else None
    if running and (was is None or was.get("pid") != pid):
        pace["overseer_run"] = {"pid": pid, "started": _stamp(now)}
        if write:
            start(settings.state_dir, "overseer", "beat", now)
        return now
    if not running and was is not None:
        if write:
            record(settings.state_dir, "overseer", "beat", _iso(was["started"]), now)
        pace.pop("overseer_run", None)
        return now
    return last_event


def _peer_event_times(state_dir: Path) -> list[datetime]:
    try:
        lines = (state_dir / PEER_EVENTS).read_text(encoding="utf-8").splitlines()[-50:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            t = _iso(json.loads(line).get("received_at"))
        except (ValueError, AttributeError):
            continue
        if t:
            out.append(t)
    return out


# ---- the one computation --------------------------------------------------------------------

def paced(settings, level: str) -> bool:
    return bool(getattr(settings.pulse, "pace", False)) and level in PACED


def fresh(settings, state: dict, level: str, last_event: datetime | None) -> bool:
    """An event after this level last ran makes it due now (paced levels only)."""
    if not paced(settings, level) or last_event is None:
        return False
    ran = _iso((state.get("last") or {}).get(level))
    return ran is None or last_event > ran


def next_due(settings, state: dict, level: str, now: datetime, base: tuple[float, float],
             rand, seen: dict | None) -> tuple[datetime, str]:
    """(when the level is next due, the one-line reason). Unpaced: now + rand(lo, hi), exactly
    as before. Paced: the earliest expected end in flight, else the backed-off base."""
    lo, hi = base
    if not paced(settings, level) or seen is None:
        return now + timedelta(minutes=rand(lo, hi)), (
            f"every {lo:g} min" if lo == hi else f"every {lo:g}-{hi:g} min")
    p = settings.pulse
    floor, ceiling = float(p.min_minutes), float(p.max_minutes)
    mine = state.setdefault("pace", {}).setdefault("levels", {}).setdefault(level, {})
    ran = _iso((state.get("last") or {}).get(level))
    if seen.get("last_event") and (ran is None or seen["last_event"] > ran):
        mine["quiet"] = 0
    tz_now = _aware(now)
    if seen.get("inflight"):
        first = min(seen["inflight"], key=lambda e: e.at)
        mine["quiet"] = 0
        wait = (first.at - tz_now).total_seconds() / 60
        wait = min(max(wait, floor), ceiling)
        return now + timedelta(minutes=wait), first.label
    streak = int(mine.get("quiet") or 0)
    start_at = rand(lo, hi)
    wait = min(max(start_at * (2 ** streak), floor), max(ceiling, floor))
    mine["quiet"] = streak + 1
    if streak == 0:
        return now + timedelta(minutes=wait), f"nothing in flight, base {start_at:g} min"
    return now + timedelta(minutes=wait), (f"nothing in flight, backed off to {wait:g} min "
                                           f"(base {start_at:g}, ceiling {ceiling:g})")


def why_lines(settings, state: dict, now: datetime, seen: dict | None) -> list[str]:
    """`agentflow pulse --why`: each enabled level's next time and the reason it was given."""
    from agentflow_loop import levels
    enabled = set(settings.pulse.levels)
    reasons = state.get("why") or {}
    out = []
    for level in levels.LEVELS:
        if level not in enabled:
            continue
        nxt = _iso((state.get("next") or {}).get(level))
        if nxt is None:
            out.append(f"{level}: due now (never run)")
            continue
        tz_now = _aware(now)
        if seen and fresh(settings, state, level, seen.get("last_event")):
            out.append(f"{level}: due now (something happened since it last ran)")
            continue
        when = "due now" if nxt <= tz_now else f"{nxt.astimezone(tz_now.tzinfo):%H:%M}"
        out.append(f"{level}: {when} ({reasons.get(level) or 'scheduled'})")
    if seen and seen.get("inflight"):
        out.append("in flight: " + "; ".join(e.label for e in sorted(seen["inflight"],
                                                                      key=lambda e: e.at)))
    elif paced(settings, "flow") or any(paced(settings, lv) for lv in PACED):
        out.append("in flight: nothing")
    else:
        out.append("pacing is off ([pulse] pace = false): fixed intervals")
    return out
