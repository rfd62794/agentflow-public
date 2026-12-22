"""The starvation smell: a timed-out suite told apart from a hung one.

2026-11-19 (devin-tower-overseer beat, Robert): "starvation is a recognizable
smell for a watchdog or janitor or checker." That night's ledger proved the
gap - `#1102` recorded `not_safe - timed out after 7200s at ~15% progress`
while three full suites contended for the box, and an earlier pass recorded
the same shape at ~21% under the same contention. A starved suite, a
genuinely hung suite and a real test failure all land in the ledger as the
same `not_safe`; telling them apart took manual process archaeology.

smell_for() classifies a finished run AFTER the suite ended and before its
result record is written, reusing signals the lane already emits - the
`[ NN%]` progress markers verify_recipe parses, the box `busy` reading
resources.cpu_load_pct samples (the same probe the workers: preamble line
carries), and the suite clones the lane can already count (verify/<repo>/
`started` markers, heavy-test slot `.info` sidecars, `agentflow-verify-*`
worktrees). The verdict is never touched: `smell` annotates a `not_safe`,
it never passes one.

    [verify.starvation]
    progress_floor_pct = 50    # progress under this at kill reads "low"
    busy_floor_pct = 60        # box busy under this near kill reads "idle"

Posture is advisory everywhere: an unreadable probe or a missing state_dir
never fails a run - the smell just stays "none".
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

STARVED_PROGRESS_PCT = 50
BUSY_FLOOR_PCT = 60.0
#: The one-line hint a starved timeout's tail carries (part (c) - a starved
#: suite may simply have lost the box to a sibling suite, so a solo re-run is
#: worth more than a second contended one).
STARVED_HINT = "starved: retried solo may pass"
HUNG_HINT = "hung: flat progress on a busy box"
_CLONE_PREFIX = "agentflow-verify-"
_MARKS_RE = re.compile(r"\[\s*(\d+)%\]")
_TIMED_OUT = "<timed out>"


def _cfg(settings) -> dict:
    """[verify.starvation] as a dict; the permissive [verify] section
    tolerates the sub-table on any install."""
    raw = getattr(settings, "verify", None)
    cfg = raw.get("starvation") if isinstance(raw, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def progress_floor_pct(settings) -> float:
    """Progress under this at kill time counts as low (default 50%)."""
    try:
        return float(_cfg(settings).get("progress_floor_pct",
                                       STARVED_PROGRESS_PCT))
    except (TypeError, ValueError):
        return float(STARVED_PROGRESS_PCT)


def busy_floor_pct(settings) -> float:
    """Box busy under this near kill time counts as idle (default 60%)."""
    try:
        return float(_cfg(settings).get("busy_floor_pct", BUSY_FLOOR_PCT))
    except (TypeError, ValueError):
        return float(BUSY_FLOOR_PCT)


def _sample_busy() -> float | None:
    """The box's current CPU busy 0-100, or None when the probe cannot be
    read - sampled at classify time, i.e. near the kill. None adds no
    signal: starved then needs a clone count, hung stays unprovable."""
    try:
        from agentflow_loop import resources
        return float(resources.cpu_load_pct())
    except Exception:                                                    # noqa: BLE001
        return None


def _marks(tail) -> list[int]:
    """Every `[ NN%]` marker in the tail, in order - only lines before the
    `<timed out>` kill line (verify_recipe.progress_of's own rule)."""
    lines = list(tail or [])
    if _TIMED_OUT in lines:
        lines = lines[:len(lines) - 1 - lines[::-1].index(_TIMED_OUT)]
    out = []
    for line in lines:
        m = _MARKS_RE.search(str(line))
        if m:
            out.append(int(m.group(1)))
    return out


def classify(rep, *, busy_pct=None, clones=(), settings=None) -> str:
    """"starved" | "hung" | "none" for a finished run.

    Only a suite the runner killed (`rep.timed_out` - the `<timed out>`
    marker in its output) can smell; every other outcome is `none`,
    unchanged.

    - `starved`: low progress (progress_pct under the floor - None reads as
      low, a run killed before its first marker never got anywhere) AND at
      least one contention signal: the box reads idle near kill time, or at
      least one OTHER live suite clone shares the box (>=2 concurrent).
      "progress delta ~0 while the CPU is idle" collapses into the idle
      signal - flat progress is not required once the box itself reads
      under-loaded.
    - `hung`: progress delta ~0 across the tail's markers (fewer than two
      markers means the run never measurably advanced - the same ~0 delta)
      AND a busy box (workers spinning, no output) - the liveness /
      tick-kill path's real target.
    - `none`: everything else, including a run that progressed past the
      floor (a too-tight limit is not starvation) and every unprovable
      reading.

    `starved` is checked first: a live second clone is positive contention
    evidence, where a busy box alone can only suspect a hang.
    """
    if not getattr(rep, "timed_out", False):
        return "none"
    pct = getattr(rep, "progress_pct", None)
    low = pct is None or float(pct) < progress_floor_pct(settings)
    idle = busy_pct is not None and float(busy_pct) < busy_floor_pct(settings)
    busy = busy_pct is not None and float(busy_pct) >= busy_floor_pct(settings)
    marks = _marks(getattr(rep, "tail", None))
    stalled = marks[-1] == marks[0] if len(marks) >= 2 else True
    if low and (idle or len(clones or ()) >= 1):
        return "starved"
    if stalled and busy:
        return "hung"
    return "none"


# --- live suite clones (the contention count) -----------------------------------


def _default_pid_alive():
    try:
        from directive_queue_mcp import runner
        return runner.pid_alive
    except Exception:                                                    # noqa: BLE001
        return lambda _pid: True          # unprovable reads as live


def _alive(pid_alive, pid) -> bool:
    """Is `pid` running? An unreadable answer counts as live - the smell is
    advisory, never a kill decision (the identity-checked kills stay with
    liveness/watchdog)."""
    try:
        fn = pid_alive if pid_alive is not None else _default_pid_alive()
        return bool(fn(int(pid)))
    except Exception:                                                    # noqa: BLE001
        return True


def _state_dir(settings, state_dir):
    if state_dir:
        return Path(state_dir)
    configured = getattr(settings, "state_dir", None)
    return Path(configured) if configured else None


def _marker_clones(sd, pid_alive, self_pid) -> list[dict]:
    """The lane's `started` markers that still belong to a LIVE pid."""
    from agentflow_loop import verify_lane_started
    out = []
    for path, data in verify_lane_started.iter_started(sd):
        if not isinstance(data, dict):
            continue
        try:
            pid = int(data.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid == self_pid or (pid > 0 and not _alive(pid_alive, pid)):
            continue                        # this run's own marker, or a dead run's
        repo = path.parent.name
        name = path.name[:-len(verify_lane_started.STARTED_SUFFIX)]
        out.append({"kind": "marker", "name": f"{repo}/{name}", "pid": pid})
    return out


def _slot_clones(settings, sd, pid_alive, self_pid) -> list[dict]:
    """Live heavy-test slot holders, read off the `.info` sidecars
    (heavy_slot_watch's same advisory posture: mid-write or gone is skipped,
    never an error)."""
    from agentflow_loop import heavy_test_slot, os_file_lock
    out = []
    if sd is None:
        return out
    try:
        enabled, slots, _wait = heavy_test_slot.config_of(settings)
    except Exception:                                                    # noqa: BLE001
        return out
    if not enabled:
        return out
    for i in range(slots):
        try:
            info = json.loads(os_file_lock.info_path(
                heavy_test_slot.slot_path(Path(sd), i)).read_text(
                    encoding="utf-8"))
            pid = int(info["pid"])
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if pid == self_pid or not _alive(pid_alive, pid):
            continue
        out.append({"kind": "slot", "pid": pid,
                    "name": str(info.get("verb") or "a test suite")})
    return out


def _janitor_pid(d: Path):
    """The pid a clone's `.janitor.json` sibling recorded, or None."""
    try:
        data = json.loads(d.with_name(d.name + ".janitor.json").read_text(
            encoding="utf-8"))
        return int(data["pid"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _clone_dirs(beside, pid_alive, self_pid) -> list[dict]:
    """`agentflow-verify-*` worktree dirs under each `beside` parent. A dead
    recorded pid is the janitor's leftover, not a contender; a markerless
    dir counts - the marker write is best effort and the dir is the clone;
    and this run's own clone (self_pid) never contends with itself."""
    out = []
    for base in beside or []:
        try:
            found = sorted(Path(base).glob(f"{_CLONE_PREFIX}*"))
        except OSError:
            continue
        for d in found:
            try:
                if not d.is_dir():
                    continue
            except OSError:
                continue
            pid = _janitor_pid(d)
            if pid == self_pid:
                continue
            if pid is not None and not _alive(pid_alive, pid):
                continue
            out.append({"kind": "clone", "name": d.name, "pid": pid,
                        "path": str(d)})
    return out


def live_clones(settings=None, state_dir=None, *, pid_alive=None, self_pid=None,
                beside=()) -> list[dict]:
    """Live verify-suite clones on this box, deduped by pid: lane `started`
    markers, heavy-test slot `.info` holders and `agentflow-verify-*`
    worktrees - each a {kind, name, pid} the doctor row can name. `self_pid`
    drops THIS run's own artifacts (its pid is in all three at classify
    time); one suite otherwise shows as marker + slot + dir at once. A clone
    whose pid is dead is skipped (leftovers are the janitor's, not
    contenders); an unprovable pid reads as live."""
    sd = _state_dir(settings, state_dir)
    self_pid = os.getpid() if self_pid is None else self_pid
    out = []
    if sd is not None:
        out += _marker_clones(sd, pid_alive, self_pid)
        out += _slot_clones(settings, sd, pid_alive, self_pid)
    out += _clone_dirs(beside, pid_alive, self_pid)
    seen, deduped = set(), []
    for c in out:
        pid = c.get("pid")
        if pid is not None:
            if pid in seen:
                continue
            seen.add(pid)
        deduped.append(c)
    return deduped


# --- the post-mortem stamp --------------------------------------------------------


def stamp(rep, settings=None, state_dir=None, *, busy=None, clones=None,
          pid_alive=None, self_pid=None, beside=()) -> str:
    """Classify and annotate a finished run: `rep.smell` is set
    (starved|hung|none - "" reads as unclassified, so a lane path that
    skipped verify() still gets a verdict on its rep) and a `starved` run's
    `rep.tail` gains the solo-rerun hint. Idempotent and never raises: a
    smell annotates, it can never change or block the verdict."""
    try:
        existing = getattr(rep, "smell", "") or ""
        if existing:
            return existing
        rep.smell = "none"
        if not getattr(rep, "timed_out", False):
            return rep.smell
        busy_pct = busy() if callable(busy) else busy
        if busy_pct is None:
            busy_pct = _sample_busy()
        if clones is None:
            clones = live_clones(settings, state_dir, pid_alive=pid_alive,
                                 self_pid=self_pid, beside=beside)
        rep.smell = classify(rep, busy_pct=busy_pct, clones=clones,
                             settings=settings)
        if rep.smell == "starved" and STARVED_HINT not in (rep.tail or []):
            rep.tail = list(rep.tail or []) + [STARVED_HINT]
    except Exception:                                                    # noqa: BLE001
        try:
            rep.smell = getattr(rep, "smell", "") or "none"
        except Exception:                                                # noqa: BLE001
            pass
    return getattr(rep, "smell", "none") or "none"


def of(rep) -> str:
    """The smell field for a result record built from `rep`: its stamped
    value, else "none" (a faked or crashed-run Report simply has none)."""
    return str(getattr(rep, "smell", "") or "none")


# --- the bounded retry hint (part c) ------------------------------------------


def stamp_tail(result: dict) -> None:
    """Append STARVED_HINT to a starved result's tail, once."""
    if result.get("smell") == "starved" \
            and STARVED_HINT not in (result.get("tail") or ""):
        result["tail"] = (result.get("tail") or "") \
            + ("\n" if result.get("tail") else "") + STARVED_HINT


def maybe_requeue(ledger, req, result, settings, *, log=None):
    """The ONE urgent requeue a `starved` timeout earns - the new request
    record, or None. It fires only on a `not_safe`/`inconclusive` + `starved` result, never
    on a request stamped `starved_requeue` (a second starved timeout stores
    the final result), and only while the SAME `[verify] request_requeues`
    budget the expiry requeue draws on still stands - never a free pass.
    Never raises: a failed append logs and the recorded result stands."""
    # a timed-out suite records `inconclusive` since the adaptive-limits merge
    if result.get("outcome") not in ("not_safe", "inconclusive") \
            or result.get("smell") != "starved" \
            or req.get("starved_requeue"):
        return None
    try:
        from agentflow_loop import verify_lane_requests
        if int(req.get("requeues") or 0) >= \
                verify_lane_requests._request_requeues(settings):
            return None
        from agentflow_loop import verify_lane_expiry
        new = verify_lane_expiry.starved_requeue(req)
        ledger.append(new, f"verify: {req['id']} starved - "
                           f"requeued at front as {new['id']}")
        (log or (lambda _l: None))(
            f"request {req['id']} starved timeout - requeued at front "
            f"as {new['id']} (urgent, budgeted)")
        return new
    except Exception as exc:                                         # noqa: BLE001
        try:
            (log or (lambda _l: None))(
                f"request {req['id']} starved requeue failed: {exc}")
        except Exception:                                            # noqa: BLE001
            pass
        return None


# --- the `verify-smell:` doctor row ----------------------------------------


def _workspace(settings):
    ws = getattr(settings, "workspace", None)
    return Path(ws) if ws else None


def _beside_dirs(settings) -> list[Path]:
    """Where verify clones can live for a doctor read: beside the workspace's
    checkouts, and beside `.worktrees/` (a dispatched run's clone lands
    there, next to its worktree checkout)."""
    out = []
    ws = _workspace(settings)
    if ws is not None:
        out.append(ws)
        wt = ws / ".worktrees"
        try:
            if wt.is_dir():
                out.append(wt)
        except OSError:
            pass
    return out


def _stalls(sd, clone_count: int, now_ts: float, pid_alive) -> list[str]:
    """"<repo>/<branch>@<sha> <age>s into a <limit>s limit" per started
    marker past its own suite ceiling while peers run - the live stall read:
    a suite whose own kill already failed to surface is not progressing."""
    from agentflow_loop import verify_lane_started
    out = []
    if sd is None or clone_count < 2:
        return out
    for path, data in verify_lane_started.iter_started(sd):
        try:
            age = float(now_ts) - float(data["at"])
            limit = float(data.get("limit_s") or 0)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        pid = int(data.get("pid") or 0)
        if age <= limit or (pid > 0 and not _alive(pid_alive, pid)):
            continue                        # inside its budget, or already dead
        repo = path.parent.name
        name = path.name[:-len(verify_lane_started.STARTED_SUFFIX)]
        out.append(f"{repo}/{name} {int(age)}s into a {int(limit)}s limit")
    return out


def doctor_checks(settings, *, now=None, busy=None, pid_alive=None
                  ) -> list[tuple[bool, str]]:
    """`verify-smell:` advisory rows, same posture as
    heavy_slot_watch.doctor_checks (read-only, warn never gates):

    - >=2 heavy suites share the box while `busy` reads under the floor -
      the live starvation signature, naming the contender worktrees/markers;
    - one suite's started marker sits past its own limit while peers run -
      stalled progress on a contended box.

    [] when no signature holds, no state_dir/workspace resolves, or every
    probe reads empty."""
    sd = _state_dir(settings, None)
    if sd is None and _workspace(settings) is None:
        return []
    now_ts = float(now() if callable(now) else
                   (now if now is not None else time.time()))
    busy_pct = busy() if callable(busy) else busy
    if busy_pct is None:
        busy_pct = _sample_busy()
    floor = busy_floor_pct(settings)
    clones = live_clones(settings, sd, pid_alive=pid_alive,
                         beside=_beside_dirs(settings))
    out = []
    if len(clones) >= 2 and busy_pct is not None and busy_pct < floor:
        names = ", ".join(str(c["name"]) for c in clones[:6])
        more = f" (+{len(clones) - 6} more)" if len(clones) > 6 else ""
        out.append((False, f"verify-smell: {len(clones)} suite clones share "
                           f"the box while busy is {busy_pct:g}% (floor "
                           f"{floor:g}%): {names}{more}"))
    for stall in _stalls(sd, len(clones), now_ts, pid_alive):
        out.append((False, f"verify-smell: {stall} while peers run - "
                           "stalled progress on a contended box"))
    return out
