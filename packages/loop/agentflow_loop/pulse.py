"""A 5-minute heartbeat: fetch, compare `main` to each remote, find dead dispatches.

No model calls, no merges, no queue writes. The pulse only looks, and when something
needs a human's eye it says so once through the install's notifier. A clean pulse (main
even with every remote, no dead runs) stays silent - 5-minute noise would defeat it.

What was already reported lives in `state_dir / "pulse-seen.json"`:

    {"dead":   {"<repo>/<filename>": "<pid already reported>"},
     "behind": {"<remote>": <behind count already reported>},
     "doctor": {"<finding text>": true},
     "worktrees": {"<worktree path>": "<branch reported>"},
     "divergence": {"<directive stem>": "<origin status reported>"},
     "peer_main": {"<peer-ahead line>": true}}

so a dead dispatch nobody has acted on is announced once, not every pulse - announced
again only when a NEW dispatch of the same directive (a different pid) dies too - and a
behind-upstream count is announced when it changes, including the change back to 0. The
checks.py entries work the same way: a doctor finding, a stale worktree or a queue-status
divergence is announced once, and again only when it clears and comes back different.

A peer's announced `main_advanced` sha this repo does not hold (peer_events, recorded by
collective-serve's /announce) means the counts were taken off a stale fetch: the pulse
then names the peer's sha and the remote to fetch instead of reporting a count.

Under `budget_s` (the flow level's [pulse] watch_budget_s) the deferrable
phases - dead_dispatches, doctor_findings, stale_worktrees, and the
behind-triggered queue_divergence - run oldest-last-run first
(`state_dir / "pulse-phases.json"`); a phase the budget cannot reach is named
in summary["deferred"], keeps its seen state, and sorts first next pass.
doctor_findings, the one unbounded phase, finishes detached past its share and
leaves `state_dir / "pulse-doctor-findings.json"` for the pass that reads next.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from agentflow_loop import checks, hard_stop, liveness, messages, peer_events, \
    plugins, repo_env, stale_worktree_sweep, tick, tick_watchdog
from agentflow_loop.cloud_agents import ledger as cloud_ledger
from agentflow_loop.messages import Message
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.run_alive import run_alive

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

SEEN_FILE = "pulse-seen.json"
REMOTES = ("origin", "upstream")

#: {phase: epoch it last completed} - the deferral rotation cursor under
#: budget_s: the pass's unreached phases sort first next pass, so a tight
#: budget rotates through the work instead of starving the same tail forever.
PHASES_FILE = "pulse-phases.json"

#: {"at": iso, "findings": [...]} - what a detached doctor worker left behind.
#: It is also the last-known stand-in while a worker is still running.
DOCTOR_FILE = "pulse-doctor-findings.json"

#: The deferrable phases of one watch pass, canonical order (behind and
#: peer_events always run - they are the freshness evidence the flow level's
#: dispatch gate reads).
_PHASES = ("dead_dispatches", "doctor_findings", "stale_worktrees")

#: pass -> the detached doctor worker still in flight. doctor_findings is the
#: one unbounded phase (a full doctor.checks can outlast the whole watch
#: budget); a worker that outlives its share keeps its slot so the next pass
#: reads what it wrote instead of stacking a second run.
_LIVE_DOCTOR: dict = {}


def _git(repo: Path, *args: str) -> tuple[int, str]:
    """One read-only git call; (-1, "") when git itself cannot run or its tree overruns."""
    try:
        # A fetch gets bounded ssh unless the user set their own (repo_env.bounded_ssh).
        env = repo_env.bounded_ssh(dict(os.environ), args, repo)
        r = hard_stop.run_process(["git", "-C", str(repo), *args], timeout_s=120,
                                  text=True, encoding="utf-8", errors="replace",
                                  creationflags=_NO_WINDOW, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, r.stdout.strip()


def _behind(repo: Path) -> tuple[dict[str, int], dict[str, int], list[str]]:
    """ahead/behind counts for `main` against each configured remote; the rest come back unknown."""
    code, out = _git(repo, "remote")
    if code != 0:
        return {}, {}, list(REMOTES)
    ahead, behind, unknown = {}, {}, []
    for remote in REMOTES:
        if remote not in out.split():
            continue  # a missing upstream is not an error - the laptop install may not have one
        if _git(repo, "fetch", remote)[0] != 0:
            unknown.append(remote)
            continue
        code, counts = _git(repo, "rev-list", "--left-right", "--count", f"main...{remote}/main")
        parts = counts.split()
        if code != 0 or len(parts) != 2:
            unknown.append(remote)
            continue
        try:
            ahead[remote], behind[remote] = int(parts[0]), int(parts[1])
        except ValueError:
            unknown.append(remote)
    return ahead, behind, unknown


def _dead_dispatches(settings, *, scan, last_runs, pid_alive,
                     now: datetime | None = None) -> list[tuple[str, dict, str]]:
    """In-progress directives whose run is gone - reported, never touched.

    For a devin-assigned directive the supervisor's record is the verdict: a run
    it still owns (running, or recoverable with resumes left) is not dead even
    when the queue's recorded pid is gone - a resume relaunches on a new pid and
    writes <session>-resume*.log, not the dispatch log. A terminal record is
    dead; no record falls back to the pid check plus silence in every log the
    run could be writing. Returns (key, run record, why) triples.
    """
    out = []
    runs = last_runs()
    now = now or datetime.now()
    from directive_queue_mcp import runner, scanner
    for d in scan(settings.workspace):
        if getattr(d, "queue_label", None) != "In progress":
            continue
        repo, path = getattr(d, "repo", None), getattr(d, "path", None)
        if not repo or path is None:
            continue
        qname = scanner.queue_name(path)
        rec = runs.get((str(repo).lower(), qname.lower()))
        if not rec:
            continue
        if cloud_ledger.is_cloud_record(rec):
            continue                     # the cloud poll owns a cloud row's liveness
        key = f"{repo}/{qname}"
        # an opencode run keeps the row's devin assignee: its pid is the verdict
        if str(getattr(d, "assigned_to", "") or "").startswith("devin") \
                and rec.get("agent") not in runner.OPENCODE_AGENTS:
            verdict = liveness.devin_record_verdict(
                repo, qname, now=now, log_path=rec.get("log"))
            if verdict is not None:
                owned, note = verdict
                if not owned:
                    out.append((key, rec, note or "the supervisor's run record is terminal"))
                continue
            try:
                alive = run_alive(rec, pid_check=pid_alive)
            except (TypeError, ValueError):
                alive = False
            if not alive and not liveness.recently_active(
                    rec.get("log"), repo, qname, now, tick.RUN_SILENT_MIN):
                out.append((key, rec, f"run pid {rec.get('pid')} is gone and the logs are silent"))
            continue
        if not run_alive(rec, pid_check=pid_alive):
            out.append((key, rec, f"run pid {rec.get('pid')} is gone"))
    return out


def _load_seen(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {key: (dict(data[key]) if isinstance(data.get(key), dict) else {})
            for key in ("dead", "behind", "doctor", "worktrees", "divergence",
                        "peer_main")}


def _save_seen(path: Path, seen: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(seen, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def load_phase_state(state_dir: Path) -> dict:
    """{phase: epoch of its last completed pass} from PHASES_FILE."""
    try:
        data = json.loads((Path(state_dir) / PHASES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): float(v) for k, v in data.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)}


_load_phase_state = load_phase_state            # old private name


def _save_phase_state(state_dir: Path, last_ran: dict) -> None:
    try:
        fd, tmp = tempfile.mkstemp(dir=Path(state_dir), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(last_ran, indent=1, sort_keys=True) + "\n")
        os.replace(tmp, Path(state_dir) / PHASES_FILE)
    except OSError:
        pass


def _load_doctor_file(state_dir: Path) -> list[str]:
    """Last-known doctor findings - what a detached worker most recently wrote."""
    try:
        data = json.loads((Path(state_dir) / DOCTOR_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("findings") if isinstance(data, dict) else None
    return [str(m) for m in rows] if isinstance(rows, list) else []


def _doctor_file_fresh_since(state_dir: Path, since: float) -> list[str] | None:
    """The detached worker's findings when DOCTOR_FILE was written after its
    spawn (`since`) - fresh work worth consuming, never a re-run. None when
    the file is absent, unreadable or older: a worker that died without
    writing earns the respawn below. The write's own `epoch` stamp is the
    clock both sides read - file mtime granularity can round a write a
    fraction below the spawn stamp and lose a finished worker's findings."""
    try:
        data = json.loads(
            (Path(state_dir) / DOCTOR_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        written = float(data.get("epoch") or 0.0)
    except (TypeError, ValueError):
        return None
    if written < since:
        return None
    rows = data.get("findings")
    return [str(m) for m in rows] if isinstance(rows, list) else []


def _save_doctor_file(state_dir: Path, findings) -> None:
    try:
        fd, tmp = tempfile.mkstemp(dir=Path(state_dir), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(
                {"at": datetime.now().isoformat(timespec="seconds"),
                 "epoch": time.time(),
                 "findings": list(findings)}, indent=1, sort_keys=True) + "\n")
        os.replace(tmp, Path(state_dir) / DOCTOR_FILE)
    except OSError:
        pass


def _worker_alive(worker) -> bool:
    try:
        return not worker.wait(0)
    except Exception:                                                    # noqa: BLE001
        return False


def _doctor_findings(settings, *, scan, share_s, spawn) -> tuple[list[str], str | None]:
    """(findings, defer_reason | None) for one doctor_findings phase.

    The one unbounded watch phase (a full doctor.checks can outlast the whole
    watch budget) runs inside a nested hard-stop bound: at share_s it detaches
    and keeps finishing off-lane, writing DOCTOR_FILE for the pass that reads
    next. A pass never piles a second worker onto a still-running one, and a
    pass that cannot wait returns last-known findings with the reason. A
    worker that died since the last pass is not blindly re-run: if it lived
    long enough to write DOCTOR_FILE, those findings ARE this pass's - only
    a worker that never wrote spawns a replacement (the review's nit).
    """
    prev = _LIVE_DOCTOR.get("worker")
    if prev is not None:
        if _worker_alive(prev):
            return _load_doctor_file(settings.state_dir), "previous pass still running"
        _LIVE_DOCTOR.pop("worker", None)
        started = _LIVE_DOCTOR.pop("started", 0.0)
        fresh = _doctor_file_fresh_since(settings.state_dir, started)
        if fresh is not None:
            return fresh, None
    box: dict = {}

    def work():
        rows = checks.doctor_findings(settings, scan=scan)
        _save_doctor_file(settings.state_dir, rows)
        box["rows"] = rows

    # The spawn epoch the next pass compares DOCTOR_FILE's mtime against:
    # stamped before the worker starts so a worker that finished writing even
    # before the share expired still counts as fresh, not stale.
    started = time.time()
    # reap_children=False: the detach contract (Hard_Stop_Step_Tree_Kill 3.5).
    # Past its share the doctor keeps finishing off-lane, so its children keep
    # their own timeouts - no grace wait inside the watch share, no tree-kill,
    # and no enclosing step or level worker reaps them either.
    outcome = hard_stop.run_level(work, timeout_s=share_s, spawn=spawn,
                                  reap_children=False)
    if outcome.timed_out:
        _LIVE_DOCTOR["worker"] = outcome.worker
        _LIVE_DOCTOR["started"] = started
        return _load_doctor_file(settings.state_dir), \
            f"over its {share_s:.0f}s share - finishing detached"
    if outcome.error is not None:
        # run_level boxes BaseException: KeyboardInterrupt/SystemExit propagate
        # the way the inline call did (the pulse dies at 'doctor_findings');
        # ordinary errors are a log line and an empty finding, as before.
        if not isinstance(outcome.error, Exception):
            raise outcome.error
        tick._log(settings, f"pulse: doctor check failed: {outcome.error}")
    return box.get("rows", _load_doctor_file(settings.state_dir)), None


def run(settings, *, notifier=None, repo: Path = REPO_ROOT,
        scan=None, last_runs=None, pid_alive=None,
        budget_s=None, clock=time.monotonic, spawn=None) -> dict:
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    if notifier is None:
        notifier = plugins.build_notifier(settings)
    seen_path = settings.state_dir / SEEN_FILE
    seen = _load_seen(seen_path)

    # The cooperative budget (Flow_Watch_Step_Budget): [pulse] watch_budget_s
    # of wall clock for one pass, consulted at each phase boundary. behind and
    # peer_events always run - they are the freshness evidence the flow level's
    # dispatch gate reads. The deferrable phases run oldest-last-run first
    # (pulse-phases.json); a phase the budget cannot reach is named in
    # summary["deferred"], keeps its seen state, and sorts first next pass.
    t0 = clock()

    def _left() -> float | None:
        return None if budget_s is None else budget_s - (clock() - t0)

    def _over() -> bool:
        left = _left()
        return left is not None and left <= 0

    # Per-phase step names (Pulse_Watch_Stall WP0): each internal phase notes
    # its boundary so a hard stop at "watch" names the guilty phase instead
    # of the whole pulse, and the slowest-steps line says where the time went.
    tick_watchdog.note_step("behind")
    ahead, behind, unknown = _behind(repo)

    # A recorded peer main_advanced this repo does not hold means every count
    # above was taken off a stale fetch (the 24-behind false red, 2026-09-23):
    # name the peer's sha and the remote to fetch instead of judging local main.
    tick_watchdog.note_step("peer_events")
    peer_ahead = []
    try:
        peer_ahead = peer_events.ahead_lines(repo, settings.state_dir, git=_git)
    except Exception as exc:
        tick._log(settings, f"pulse: peer-events check failed: {exc}")

    deferred: list[dict] = []
    dead: list = []
    findings: list[str] = []
    stale: list = []
    stale_stats: dict = {}
    last_ran = load_phase_state(settings.state_dir) if budget_s else {}

    def _scan_seams():
        nonlocal scan, last_runs, pid_alive
        if scan is None or last_runs is None or pid_alive is None:
            # Imported here, not at module top: the queue package reads its config from the
            # environment at import time, and cli._export_for_queue sets it first.
            from directive_queue_mcp import runner, scanner
            # One workspace walk per pulse pass (WP6): the dead-dispatch scan
            # and every scanner call inside doctor_findings share the memo.
            scan = scan or scanner.memoized_scan()
            last_runs = last_runs or runner.last_runs
            pid_alive = pid_alive or runner.pid_alive
        return scan, last_runs, pid_alive

    def _dead_phase():
        nonlocal dead
        tick_watchdog.note_step("dead_dispatches")
        try:
            sc, lr, pa = _scan_seams()
            dead = _dead_dispatches(settings, scan=sc, last_runs=lr, pid_alive=pa)
        except Exception as exc:
            tick._log(settings, f"pulse: dispatch check failed: {exc}")

    def _doctor_phase():
        nonlocal findings
        tick_watchdog.note_step("doctor_findings")
        try:
            scan_ = _scan_seams()[0]
        except Exception:
            scan_ = None
        findings, why = _doctor_findings(settings, scan=scan_, share_s=_left(),
                                         spawn=spawn)
        if why is not None:
            deferred.append({"phase": "doctor_findings", "reason": why})

    def _stale_phase():
        nonlocal stale, stale_stats
        tick_watchdog.note_step("stale_worktrees")
        left = _left()
        cap = stale_worktree_sweep.DEFAULT_BUDGET_S if left is None \
            else min(stale_worktree_sweep.DEFAULT_BUDGET_S, max(left, 0.0))
        try:
            stale = checks.stale_worktrees(repo, state_dir=settings.state_dir,
                                           budget_s=cap, stats=stale_stats)
        except Exception as exc:
            tick._log(settings, f"pulse: worktree check failed: {exc}")

    phases = {"dead_dispatches": _dead_phase, "doctor_findings": _doctor_phase,
              "stale_worktrees": _stale_phase}
    order = list(_PHASES)
    if budget_s:
        order.sort(key=lambda name: last_ran.get(name, 0.0))
    for name in order:
        if _over():
            deferred.append({"phase": name, "reason": "watch budget spent"})
            continue
        phases[name]()
        if budget_s:
            last_ran[name] = time.time()
    if budget_s:
        _save_phase_state(settings.state_dir, last_ran)
    deferred_names = {row["phase"] for row in deferred}

    # The OpenCode lane (default OFF): a cheap pre-check, the run itself is detached.
    try:
        from agentflow_loop.pulse_steps import opencode_lane_step
        opencode_lane_step.opencode_lane_step(settings, datetime.now(), budget_s, clock() - t0)
    except Exception as exc:
        tick._log(settings, f"pulse: opencode lane step failed: {exc}")

    # Debounce. A remote's count is reported when it changes from what was last reported -
    # a first sighting is only recorded, so a clean first pulse says nothing. A dead
    # dispatch is reported once per pid; the same record is never announced twice.
    lines: list[str] = []
    next_behind = dict(seen["behind"])
    next_peer = {}
    behind_fired = False
    for line in peer_ahead:
        next_peer[line] = True
        if line not in seen["peer_main"]:
            lines.append(line)
            behind_fired = True
    for remote, count in behind.items():
        if peer_ahead:
            continue                     # the count judges a stale main; keep the last one
        last = seen["behind"].get(remote)
        next_behind[remote] = count
        if last is None:
            if count > 0:
                lines.append(f"{repo.name}: main is {count} behind {remote}/main")
                behind_fired = True
        elif last != count:
            lines.append(f"{repo.name}: main is even with {remote}/main again (was {last} behind)"
                         if count == 0 else
                         f"{repo.name}: main is {count} behind {remote}/main (was {last})")
            behind_fired = True

    # Behind-upstream detail: which directives' queue-block status the two machines
    # disagree on - the actionable part of "main is behind". Computed only when the
    # behind check just emitted a line (the comparison is always against origin/main,
    # whatever remote the count is for); capped so a large divergence stays readable.
    next_divergence = dict(seen["divergence"])
    if behind_fired:
        if _over():
            deferred.append({"phase": "queue_divergence",
                             "reason": "watch budget spent"})
        else:
            tick_watchdog.note_step("queue_divergence")
            try:
                divs = checks.queue_divergence(repo)
            except Exception as exc:
                tick._log(settings, f"pulse: divergence check failed: {exc}")
                divs = None
            if divs is not None:
                next_divergence = {stem: remote for stem, _, remote in divs}
                fresh = [(stem, local, remote) for stem, local, remote in divs
                         if seen["divergence"].get(stem) != remote]
                for stem, local, remote in fresh[:checks.DIVERGENCE_CAP]:
                    lines.append(f"queue divergence: {stem}: local {local or 'none'}, origin {remote or 'none'}")
                if len(fresh) > checks.DIVERGENCE_CAP:
                    lines.append(f"queue divergence: ...and {len(fresh) - checks.DIVERGENCE_CAP} more")

    # A deferred phase keeps the seen state its last completed pass left: its
    # findings are not dropped (and re-announced) just because this pass's
    # budget did not reach it.
    next_dead = dict(seen["dead"]) if "dead_dispatches" in deferred_names else {}
    for key, rec, why in dead:
        pid = str(rec.get("pid", ""))
        next_dead[key] = pid
        if seen["dead"].get(key) != pid:
            lines.append(f"dead dispatch: {key} is still In progress but {why}")

    next_doctor = dict(seen["doctor"]) if "doctor_findings" in deferred_names else {}
    for msg in findings:
        next_doctor[msg] = True
        if msg not in seen["doctor"]:
            lines.append(f"doctor: {msg}")

    next_worktrees = (dict(seen["worktrees"])
                      if "stale_worktrees" in deferred_names else {})
    # A partial pass did not re-check its deferred worktrees: keep what was already
    # reported for them so they are not announced a second time when a later pass
    # reaches them (their entries clear as soon as a pass does check them).
    for path in stale_stats.get("deferred_paths", ()):
        if path in seen["worktrees"]:
            next_worktrees[path] = seen["worktrees"][path]
    for path, branch in stale:
        next_worktrees[path] = branch
        if seen["worktrees"].get(path) != branch:
            lines.append(f"stale worktree: {Path(path).name} ({branch or 'detached HEAD'})"
                         " is merged into main and clean")

    tick_watchdog.note_step("notify")
    notified = False
    if lines:
        # Behind/even-with lines alone are fyi (auto-update self-heals them); a dead
        # dispatch, doctor finding, stale worktree or queue divergence is an alert.
        noisy = any((" behind " not in ln or "/main" not in ln) and "even with" not in ln
                    for ln in lines)
        auto_heals = bool(getattr(getattr(settings, "pulse", None), "auto_update", False))
        # Behind-only lines self-heal under auto-update (and _QuietBehind drops them
        # anyway); without it the stale checkout is a thing Robert must fix.
        if noisy:
            category, reply = ("alert",
                               "self-heals where it can; a dead dispatch waits for a requeue")
        elif auto_heals:
            category, reply = "fyi", ""
        else:
            category, reply = ("alert",
                               "auto-update is off on this install - catch main up by hand")
        msg = Message(sender=messages.sender_of(settings),
                      category=category,
                      what=f"{repo.name} pulse needs a look" if noisy
                           else f"{repo.name} is behind upstream",
                      affects="\n".join(lines),
                      reply=reply)
        try:
            notified = messages.deliver(notifier.notify, msg) == "sent"
        except Exception as exc:
            tick._log(settings, f"pulse: notify failed: {exc}")
    if notified or not lines:
        # Only mark reports as seen once they actually left; a failed notify is retried
        # next pulse rather than swallowed. Silent bookkeeping is saved either way.
        next_seen = {"dead": next_dead, "behind": next_behind, "doctor": next_doctor,
                     "worktrees": next_worktrees, "divergence": next_divergence,
                     "peer_main": next_peer}
        if next_seen != seen:
            _save_seen(seen_path, next_seen)

    tick_watchdog.note_step("summary")
    summary = {"ahead": ahead, "behind": behind, "dead": [key for key, _, _ in dead], "notified": notified}
    if peer_ahead:
        summary["peer_ahead"] = peer_ahead
    if findings:
        summary["doctor"] = findings
    if stale:
        summary["stale_worktrees"] = [path for path, _ in stale]
    if stale_stats.get("partial"):
        summary["stale_worktrees_partial"] = stale_worktree_sweep.partial_text(stale_stats)
    if deferred:
        summary["deferred"] = deferred
    if unknown:
        summary["unknown"] = unknown
    tick._log(settings, f"pulse {json.dumps(summary)}")
    return summary
