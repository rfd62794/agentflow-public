"""The verify lane's `started` markers: proof a suite run began, so a lane
that dies mid-run leaves something the next pass can settle - instead of
leaving a claimed request without an outcome (or re-picking the same sha
forever).

A marker is a sibling of the stored report,
<state_dir>/verify/<repo>/<branch>@<sha>.started.json, carrying {pid, at,
limit_s}; it is written just before the suite starts and removed once the
outcome lands. The scan path and the request path share the naming - both
mean "a verify for this sha is in flight on this install". (The worktree's
own .janitor.json marker in verify.py is a different mechanism: it exists so
the janitor can clean up a dead run's tree, not so the lane can close an
outcome.)

The next pass converts a stale marker - older than its limit plus
STARTED_GRACE_S AND whose pid no longer lives - into `died: no outcome
recorded`. For a claimed request that is a ledger result plus verdict mail.
For a scan candidate it is NOT a stored report: the death lands in a
`<branch>@<sha>.died.json` sidecar, the dead marker comes down, and the head
is re-run on a later pass (`died, not stored` in the lane log). A `died`
report used to stand at the report path and park the sha forever - every
full verify before the 7200s recipe fix recorded exactly that, and the
overseer cleared seven heads by hand (Tower A, 2026-10-17). Now the head
gets `died_retries` re-runs ([janitor.main_red], default 2), then the
sidecar turns terminal - the head is parked for good and the install
overseer is mailed once. A fresh marker or a live pid means a run is in
flight: skipped, never converted. The pid check is what makes conversion
safe - a marker's `at` alone can never prove a run died. The pid is paired
with the process START time, so a recycled Windows pid does not read as the
old run.

A wedged run is the case conversion cannot reach: the suite's own timeout
kill can fail to surface (2026-10-23 - communicate(timeout) starved by
grandchildren holding the pipes on Windows), and then the marker stands
past at + limit_s + grace with the pid STILL LIVE, so it is never stale.
sweep_overdue is the outside watchdog for that gap: each lane pass scans
every marker and kills the whole tree of one whose deadline passed while
its pid is still the recorded process - the same (pid, proc_started) pair
conversion checks, so a live-but-reused pid is never touched and a marker
without a usable start time is never killed on a guess. The marker itself
stays: the pass's own conversion writes `died` once the pid is gone.

A request claim is swept only when (1) the claim is THIS install's, (2) it
has no result, and (3) the marker is LATER than the claim (marker.at >
claim.at - a marker older than the claim belongs to an earlier run of the
same sha, never to the run this claim started). Markers are keyed by sha per
local state_dir, so (1)-(3) are what stop a foreign live claim, or a fresh
re-claim, from being closed by a stale marker. Every doubt (unparseable
timestamp, unreadable marker, failed write) leaves the claim open and logs a
one-line reason: the sweep fails closed, it never invents a `died`.

A run that raises is settled by `run_guarded` into an explicit
`runner crashed: <ExceptionClass>` not-safe outcome; a failure AFTER that
(the result write itself) deliberately leaves the marker standing, so the
next pass closes the claim as `died`.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from types import SimpleNamespace

from agentflow_loop.verify_reports import report_path, stored_report

STARTED_SUFFIX = ".started.json"
#: The limit written into a marker is the suite's own ceiling (a recipe's
#: timeout_s, the measured default, or 1800s); the grace on top covers the
#: runner's own kill-and-report window. A run legitimately still going keeps
#: its pid alive, so a long recipe is never cut by this bound - only a dead
#: one converts.
STARTED_GRACE_S = 600
#: How many tick-kills one (repo, branch, sha) marker may absorb before the
#: head matures to `died` instead of retrying forever: a suite that
#: deterministically overruns its own limit would otherwise burn
#: limit + grace (~3 h) per tick kill without bound. `[verify]
#: tick_kill_max` overrides; the marker's `tick_killed.count` is the
#: attempt counter mark_tick_killed stamps.
DEFAULT_TICK_KILL_MAX = 3


def tick_kill_max(settings) -> int:
    """[verify] tick_kill_max: tick-kills a head may take before `died`
    (default DEFAULT_TICK_KILL_MAX; <= 0 falls back to the default - a
    negative bound would retire every retry)."""
    try:
        n = int((getattr(settings, "verify", None) or {}).get(
            "tick_kill_max", DEFAULT_TICK_KILL_MAX))
    except (TypeError, ValueError):
        n = DEFAULT_TICK_KILL_MAX
    return n if n > 0 else DEFAULT_TICK_KILL_MAX


def _killed_count(data: dict) -> int:
    """The tick_killed stamp's attempt count; stamps written before the
    counter existed (or a hand-edited one) read as the first kill."""
    try:
        return int((data.get("tick_killed") or {}).get("count") or 1)
    except (TypeError, ValueError, AttributeError):
        return 1


def _kills_path(marker_path) -> Path:
    """The tick-kill attempt counter for a marker: a sibling file that
    survives the marker's own remove/rewrite cycle, so kills accumulate
    across retries of the same (repo, branch, sha) instead of resetting
    with every fresh marker."""
    name = Path(marker_path).name
    suffix = ".tick-kills.json"
    stem = name[:-len(STARTED_SUFFIX)] if name.endswith(STARTED_SUFFIX) \
        else name[: -len(".json")] if name.endswith(".json") else name
    return Path(marker_path).with_name(stem + suffix)


def _read_kills(marker_path) -> int:
    try:
        return int(json.loads(_kills_path(marker_path).read_text(
            encoding="utf-8")).get("count") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def _bump_kills(marker_path, *, log=None) -> int:
    """Increment and persist the kill counter; returns the new count. Best
    effort like the stamp itself - a failed write is logged, never raised."""
    count = _read_kills(marker_path) + 1
    path = _kills_path(marker_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"count": count}) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        _say(log, f"tick-kill counter on {path.name} failed: {exc}")
    return count


def _clear_kills(marker_path) -> None:
    """Reset the counter once the lifecycle it guarded has ended (an outcome
    landed, or the head matured to `died`) - a later fresh run of the same
    sha starts with a full kill budget again."""
    try:
        _kills_path(marker_path).unlink(missing_ok=True)
    except OSError:
        pass


def _kill_count(marker_path, data: dict) -> int:
    """The attempt count for THIS marker's tick_killed stamp: the sibling
    counter when it exists (it spans marker rewrites), else the stamp's own
    count, else 1 - an old-shape stamp means killed at least once."""
    return max(_read_kills(marker_path), _killed_count(data))


def path_for(state_dir, repo: str, branch: str, sha: str) -> Path:
    """The marker file for a (repo, branch, sha) run, next to its report."""
    rep = report_path(state_dir, repo, branch, sha)
    return rep.with_name(rep.stem + STARTED_SUFFIX)


def iter_started(state_dir):
    """Yield (path, data) for every live `started` marker under
    <state_dir>/verify/<repo>/ - the shared inventory the tick watchdog's
    lane exemption and the tick-killed teardown both walk. A corrupt marker
    still yields its path with data=None: its owner may depend on it."""
    root = Path(state_dir) / "verify"
    try:
        paths = sorted(root.glob(f"*/*{STARTED_SUFFIX}"))
    except OSError:
        return
    for path in paths:
        yield path, _read(path)


def _mark_tick_killed(data: dict, step: str, now: float) -> dict:
    out = dict(data or {})
    prev = data.get("tick_killed") if isinstance(data, dict) else None
    count = 1
    if isinstance(prev, dict):
        try:
            # a stamp already on the marker means this is at least the second
            # kill of this incarnation; an old-shape stamp (no count) is one
            count = int(prev.get("count") or 1) + 1
        except (TypeError, ValueError):
            count = 2
    elif prev:
        count = 2                     # an older stamp shape: already killed once
    out["tick_killed"] = {"step": step, "at": float(now), "count": count}
    return out


def mark_tick_killed(state_dir, *, pid: int, step: str, now: float | None = None,
                     log=None) -> int:
    """Stamp `tick_killed` on every `started` marker `pid` owns - the watchdog's
    teardown record written right before it exits the process, so the next
    pass can tell teardown-by-owner from death-by-process. The marker stays a
    marker (never a report): the head it guards is retried, not buried.
    Returns the count marked; best effort - a marker that refuses the rewrite
    keeps its started->died path."""
    now = float(now if now is not None else time.time())
    marked = 0
    for path, data in iter_started(state_dir):
        try:
            if int((data or {}).get("pid")) != int(pid):
                continue
        except (TypeError, ValueError):
            continue
        try:
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(_mark_tick_killed(data, step, now),
                                      indent=1, sort_keys=True) + "\n",
                           encoding="utf-8")
            os.replace(tmp, path)
            _bump_kills(path, log=log)
            marked += 1
        except OSError as exc:
            _say(log, f"tick-killed stamp on {path.name} failed: {exc}")
    return marked


def lane_budget_remaining(state_dir, *, pid: int | None = None,
                          now: float | None = None) -> float:
    """Seconds of the verify lane's own budget left for a run `pid` started:
    the newest live marker's `at + limit_s + STARTED_GRACE_S - now`. 0 when no
    marker this pid wrote is inside its bound - a lane that overran its real
    ceiling has no exemption to claim (the wedged lane still dies)."""
    now = float(now if now is not None else time.time())
    best = 0.0
    for _path, data in iter_started(state_dir):
        try:
            if pid is not None and int((data or {}).get("pid")) != int(pid):
                continue
            if (data or {}).get("tick_killed"):
                continue        # teardown already happened: no live budget left
            left = float(data["at"]) + float(data.get("limit_s") or 0) \
                + STARTED_GRACE_S - now
        except (KeyError, TypeError, ValueError):
            continue
        best = max(best, left)
    return best


def _say(log, line: str) -> None:
    try:
        (log or (lambda _l: None))(line)
    except Exception:                                            # noqa: BLE001
        pass


def _own_start(pid: int):
    """This process's creation time (epoch float), or None when unreadable."""
    try:
        from directive_queue_mcp import runner
        return runner._proc_started(pid)
    except Exception:                                            # noqa: BLE001
        return None


def write_started(state_dir, repo: str, branch: str, sha: str, *,
                  limit_s=None, now=None, log=None) -> Path | None:
    """The marker for a suite run about to start; its path, or None when this
    install has no state_dir (a bare verify has nowhere to leave one). Best
    effort - the run itself is never gated on the write - but a marker that
    never landed is logged: the run is then unprotected. Written atomically
    (tmp + os.replace) so a reader never sees a torn marker."""
    if state_dir is None:
        return None
    if limit_s is None:
        from agentflow_loop import verify
        limit_s = verify.DEFAULT_TIMEOUT_S
    path = path_for(state_dir, repo, branch, sha)
    pid = os.getpid()
    body = json.dumps(
        {"pid": pid, "proc_started": _own_start(pid), "limit_s": float(limit_s),
         "at": float(now if now is not None else time.time())},
        indent=1, sort_keys=True) + "\n"
    tmp = path.with_name(path.name + f".{pid}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        _say(log, f"started marker not written for {repo}/{branch} @ {sha[:7]}: "
                  f"{type(exc).__name__} - this run is unprotected")
    return path


def run_limit_s(repo_root, settings=None, tier: str = "full") -> float:
    """The REAL ceiling of a suite run for `repo_root`: the limit verify()
    will apply (recipe timeout_s, measured default or the tier's flat
    default) or a longer recipe per-step timeout. Unresolvable -> the 7200s
    cap, so the staleness bound errs long, never short."""
    try:
        from agentflow_loop import verify, verify_recipe
        recipe = verify_recipe.recipe_for(repo_root)
        settings = verify._load_settings() if settings is None else settings
        default = verify._tier_timeout_default(settings, tier)
        limit, _ = verify_recipe.suite_limit(
            recipe, default, Path(repo_root).resolve().name, settings, default)
        steps = list((getattr(recipe, "timeouts", None) or {}).values())
        return float(max([limit] + steps))
    except Exception:                                            # noqa: BLE001
        return float(7200)


def begin(seams, settings, state_dir, repo_root, repo: str, branch: str, sha: str,
          *, tier: str = "full"):
    """write_started with the run's real limit and the lane's log line."""
    from agentflow_loop.verify_lane import _lane_log
    return write_started(state_dir, repo, branch, sha,
                         limit_s=run_limit_s(repo_root, settings, tier),
                         log=lambda line: _lane_log(seams, settings, line))


def run_guarded(run, branch: str, sha: str):
    """run() -> Report; an exception becomes an explicit not-safe Report whose
    reason names the exception class - never a lane that dies silently."""
    try:
        return run()
    except Exception as exc:                                     # noqa: BLE001
        from agentflow_loop import verify
        return verify.Report(branch=branch, head=sha, safe=False, reasons=[
            f"runner crashed: {type(exc).__name__}"])


def remove_started(path, *, reset_kills: bool = False) -> None:
    """Take the marker down once the outcome it guarded has landed.
    `reset_kills` also clears the tick-kill counter - pass it when the
    lifecycle ended (an outcome or a `died`), never on a tick-killed retry,
    whose whole point is carrying the count into the next attempt."""
    if path is None:
        return
    try:
        Path(path).unlink()
    except OSError:
        pass
    if reset_kills:
        _clear_kills(path)


def _read(path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _pid_alive():
    from directive_queue_mcp import runner
    return runner.pid_alive


def _alive(pid_alive, pid, proc_started=None) -> bool:
    """Is this pid - and, when the marker stored one, this process START time
    - running? An unreadable answer counts as alive - a marker converts only
    on proof of death, never on doubt. A seam that takes only the pid is
    called with the pid alone."""
    try:
        fn, pid = (pid_alive or _pid_alive()), int(pid)
        try:
            return bool(fn(pid, proc_started))
        except TypeError:
            return bool(fn(pid))
    except Exception:                                            # noqa: BLE001
        return True


def _stale(data: dict, now_ts: float, pid_alive=None) -> bool:
    """Older than limit + grace AND its pid gone - a marker that cannot prove
    both is not stale (a corrupt or young one proves nothing)."""
    try:
        age = float(now_ts) - float(data["at"])
        limit = float(data.get("limit_s") or 0)
    except (KeyError, TypeError, ValueError):
        return False
    return age > limit + STARTED_GRACE_S and not _alive(
        pid_alive, data.get("pid"), data.get("proc_started"))


def _died_sidecar(state_dir, repo: str, branch: str, sha: str) -> Path:
    """The `<branch>@<sha>.died.json` file a settled death lands in - next to
    the report it deliberately never becomes."""
    rep = report_path(state_dir, repo, branch, sha)
    return rep.with_name(rep.stem + ".died.json")


def _died_payload(c, died_count: int = 1, exhausted: bool = False) -> dict:
    """The `died` outcome record a settled marker lands as - the run began
    and recorded no outcome, so `safe` stays False and `line` stays empty.
    Returned to the lane as evidence, never written to the report path."""
    payload = {"repo": c.repo, "branch": c.branch, "file": c.file, "sha": c.sha,
               "sha_source": c.sha_source, "outcome": "died", "safe": False,
               # the run died before the classifier ever saw it - "none",
               # never a guess off a marker alone
               "smell": "none",
               "line": "", "reasons": ["died: no outcome recorded"],
               "conflicts": [], "counts": {}, "new_failures": [], "integrity": [],
               "tier": "full", "files_checked": 0, "died_count": died_count,
               "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if exhausted:
        payload["retries_exhausted"] = True
    return payload


def _count(data: dict) -> int:
    try:
        return max(0, int((data or {}).get("count") or 0))
    except (TypeError, ValueError):
        return 0


def _died_count(state_dir, c) -> int:
    """Settled `died` outcomes this head already collected: the sidecar's
    count, or a legacy report stored before `died` stopped landing there
    (counts once, at least)."""
    n = _count(_read(_died_sidecar(state_dir, c.repo, c.branch, c.sha)) or {})
    rep = stored_report(state_dir, c.repo, c.branch, c.sha)
    if rep is not None and rep.get("outcome") == "died":
        try:
            n = max(n, int(rep.get("died_count") or 1))
        except (TypeError, ValueError):
            n = max(n, 1)
    return n


def _write_sidecar(state_dir, c, count: int, exhausted: bool, now_ts) -> None:
    path = _died_sidecar(state_dir, c.repo, c.branch, c.sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"repo": c.repo, "branch": c.branch, "sha": c.sha, "count": count,
         "exhausted": exhausted, "at": float(now_ts)},
        indent=1, sort_keys=True) + "\n", encoding="utf-8")


def _retries(settings) -> int:
    try:
        from agentflow_loop import main_red
        return main_red.died_retries(settings)
    except Exception:                                                    # noqa: BLE001
        return 2


def _mail_seam(seams):
    """send_mail(settings, to, text, topic) as disk_guard._mail_once wants it:
    a send_mail attr verbatim, else the lane's `mail` seam (to, kind, text)."""
    send = getattr(seams, "send_mail", None)
    if send is not None:
        return send
    mail = getattr(seams, "mail", None)
    if mail is not None:
        return lambda _s, to, text, topic: mail(to, "main-red", text)
    return None


def _mail_died_out(settings, seams, c, now_ts, retries) -> None:
    """One alert mail to the install overseer per head whose re-run budget
    ran out - disk_guard's stamped send_mail seam, [janitor.main_red]
    mail_cooldown_min. Never raises."""
    if settings is None or seams is None:
        return
    try:
        from agentflow_loop import disk_guard, main_red
        send = _mail_seam(seams)
        if send is None:
            return
        disk_guard._mail_once(
            settings, f"verify-died-{c.repo}-{c.branch}-{str(c.sha)[:12]}",
            f"verify lane: {c.repo}/{c.branch} @ {str(c.sha)[:7]} died with no "
            f"outcome {retries + 1}x - re-run budget spent; head parked",
            f"verify-died-{c.repo}",
            datetime.fromtimestamp(float(now_ts), timezone.utc),
            SimpleNamespace(send_mail=send),
            cooldown_min=main_red.cfg(settings)["mail_cooldown_min"],
            state_name="main_red_mail.json")
    except Exception:                                                    # noqa: BLE001
        pass


def _settle_died(state_dir, c, now_ts, log, settings, seams,
                 *, kill_limited: bool = False, kill_limit=None) -> object:
    """The shared `died` settlement for a marker that can no longer produce
    an outcome - a stale one, or a tick-killed one whose kill budget is
    spent. `died` is never a stored report: the sidecar carries the count,
    the marker comes down (its tick-kill counter resets with the lifecycle),
    and the head re-runs until the re-run budget ([janitor.main_red]
    died_retries) runs out, when it parks and the overseer is mailed once.
    Returns the `died` payload, or "running" when the sidecar write failed
    (nothing recorded: the marker stands for the next pass)."""
    path = path_for(state_dir, c.repo, c.branch, c.sha)
    retries = _retries(settings)
    count = _died_count(state_dir, c) + 1
    exhausted = count > retries
    try:
        _write_sidecar(state_dir, c, count, exhausted, now_ts)
    except OSError as exc:
        _say(log, f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: died record not "
                  f"saved ({type(exc).__name__}); marker stands, retry next pass")
        return "running"                    # nothing saved: never claim a died
    remove_started(path, reset_kills=True)
    why = (f"tick-killed retry limit ({kill_limit}) reached"
           if kill_limited else "no outcome recorded")
    if exhausted:
        _say(log, f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: died, not stored - "
                  f"re-run budget spent ({retries}); {why}")
        _mail_died_out(settings, seams, c, now_ts, retries)
    elif kill_limited:
        _say(log, f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: died, not stored - "
                  f"{why} (re-run {count} of {retries})")
    else:
        _say(log, f"died, not stored: {c.repo}/{c.branch} @ {c.sha[:7]} "
                  f"(re-run {count} of {retries})")
    return _died_payload(c, count, exhausted=exhausted)


def started_outcome(state_dir, c, now_ts: float, pid_alive=None, log=None,
                    settings=None, seams=None, tick_kill_max=None):
    """What a candidate's `started` marker settled into: "running" while a
    fresh/live marker stands; a `died` payload when a stale marker settles,
    a tick-killed head's kill budget is spent, or an exhausted re-run budget
    parks the head; None when nothing stands in the way of a normal scan.
    `died` is never a stored report - the sidecar carries it and the marker
    comes down, so the head re-runs later. A tick-killed marker retries the
    head - until its kill count reaches `tick_kill_max`, when it settles
    through the same bounded `died` path (a deterministically-overrunning
    suite must not burn limit + grace forever)."""
    data = _read(path_for(state_dir, c.repo, c.branch, c.sha))
    if data is None:
        settled = _read(_died_sidecar(state_dir, c.repo, c.branch, c.sha))
        if isinstance(settled, dict) and settled.get("exhausted"):
            return _died_payload(c, _count(settled), exhausted=True)
        return None
    kill_limited = False
    kill_limit = None
    if isinstance(data, dict) and data.get("tick_killed"):
        limit = (DEFAULT_TICK_KILL_MAX if tick_kill_max is None
                 else int(tick_kill_max))
        if _kill_count(path_for(state_dir, c.repo, c.branch, c.sha),
                       data) < limit:
            # The watchdog's teardown record: the run was killed by its own
            # tick, not by silence inside the suite - no report, the head is
            # retried (the sibling counter carries the attempt count).
            remove_started(path_for(state_dir, c.repo, c.branch, c.sha))
            (log or (lambda line: None))(
                f"tick-killed: {c.repo}/{c.branch} @ {c.sha[:7]} - retrying "
                "next pass (owner teardown, no report)")
            return None
        # Kill budget spent: this head deterministically overruns - settle
        # it as `died` now rather than after another full suite attempt.
        kill_limited, kill_limit = True, limit
    elif not _stale(data, now_ts, pid_alive):
        (log or (lambda line: None))(
            f"skip {c.repo}/{c.branch} @ {c.sha[:7]}: run in progress")
        return "running"
    return _settle_died(state_dir, c, now_ts, log, settings, seams,
                        kill_limited=kill_limited, kill_limit=kill_limit)


# The overdue-sweep watchdog (_kill_tree/_kill_overdue/sweep_overdue) lives in
# verify_lane_overdue.py and the request-claim died-sweep (_claim_swept/
# sweep_requests/_sweep) in verify_lane_started_sweep.py - both split out when
# this file reached the architecture size ratchet
# (docs/architecture/violations-baseline.txt's 600-line guard, the same move
# verify_lane_requests.py was). Re-exported so
# verify_lane_started.sweep_overdue/_kill_overdue/_kill_tree and
# verify_lane_started.sweep_requests/_sweep/_claim_swept keep working for
# callers and monkeypatching tests.
from agentflow_loop.verify_lane_overdue import (  # noqa: E402,F401
    _kill_overdue, _kill_tree, sweep_overdue)
from agentflow_loop.verify_lane_started_sweep import (  # noqa: E402,F401
    _claim_swept, _sweep, sweep_requests)
