"""Smart kill protocols - evidence-tiered termination of live dispatch runs.

The deliberate counterpart to the spawn-death watchdog: a run that is ALIVE but
should die - orphaned by its own status, stalled with evidence, or holding a
slot the box cannot afford - ended safely, with its work saved first. Every
kill is autosave, then terminate, then audit: never silent, never losing work.
Deterministic rules only - no model call anywhere in this path.

evaluate() sorts every live recorded pid into exactly one tier:

- A orphan (kill): the directive's queue status is no longer In progress
  (Review/Blocked/Superseded/Done - the run ended or was ended and its process
  lingers). The directive's status is left alone: it already moved; the
  process is what's wrong.
- B stalled-live (kill): still In progress, pid alive, and ALL of - dispatch
  log mtime older than [kill] stalled_minutes, no new commits on the recorded
  branch, no file writes in the worktree in the window. The directive moves to
  Blocked through the watchdog's own path.
- C ambiguous (never kill, escalate): some legs hold but not all - a long test
  run or a deep read looks exactly like this. A "possibly stalled" line goes
  out once per run naming the pid, the directive and the missing legs; a
  human decides.
- D pressure triage (kill lowest-value): live count exceeds
  limits.max_concurrent_agents AND the resource gate reports saturation.
  Killable runs are ranked by [kill] kill_order (first kind dies first,
  oldest first within a kind) and killed from the bottom until the count fits.

Never killed: a pid not recorded in runs.jsonl (invisible by construction), a
record naming a different install, a run younger than stalled_minutes, a
protected repo's run, and anything ambiguous - never a kill on a guess.

The opt-in second half ([kill] cleanup_worktrees, default off) is bounded
cleanup: a killed run's worktree is unlinked and `git worktree remove`d after
the audit (the directive branch stays - it IS the saved work), and a
`<repo>--<slug>` shell under WORKTREES_ROOT whose directive is not In
progress/Approved is reaped when clean, autosaved-then-reaped when a dead
recorded run left it dirty, and reported - never deleted - when ambiguous.

The same opt-in also reaps what the shells leave behind, per repo under the
workspace: `git worktree prune` clears registrations whose directories are
gone, and a `directive/*` branch is `git branch -d` deleted only when every
directive claiming it is Done AND merge_evidence's verdict proves the work
landed - measured on the claiming row's recorded Head commit, never a bare
ancestor check and never a delete on an `unknown`. Origin's copy goes only
on the same verdict AND when origin's own tip is the recorded head or itself
merged - later unmerged pushes are never destroyed. Anything unproven is kept
and reported
with the reason: a branch is work in progress until proven saved.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import collective, handoff, messages, pushing, resources
from agentflow_loop.messages import Message

DEFAULT_STALLED_MINUTES = 20
DEFAULT_GRACE_SECONDS = 30
#: Pressure-triage order, lowest value first: backlog-generated (Auto_*) and
#: web/UI work dies first, framework/devin-harness work dies last.
DEFAULT_KILL_ORDER = ("auto", "web", "generic", "framework")
AUTOSAVE_MESSAGE = "wip: smart-kill autosave"
STATE_FILE = "smart-kill.json"
#: The Tier D saturation check - the tick's own go/no-go hardware gate. If a
#: composite Resource_Aware_Gate seam lands later it slots in here instead.
RESOURCE_SEAM = "agentflow_loop.resources.resources_ok"
#: Folders the worktree walk never descends into: git internals and the
#: junctions link_shared_dirs points at the main checkout - their mtimes are
#: another checkout's activity, not this run's.
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv"})
#: Refname punctuation git's check-ref-format already forbids - the same
#: cheap pre-check worktree_refs._REF_NEVER runs before spending a
#: subprocess. The autosave refspec is built by hand from a queue-row
#: Branch value, so a hostile or malformed name must never reach the push
#: seam at all (2026-10-26 verify: 'directive/bad..x' was handed to push).
_BAD_REFNAME = re.compile(r"\.\.|@\{|[\x00-\x20\x7f:~^*?\[\\]")


@dataclasses.dataclass(frozen=True)
class Decision:
    """What one live recorded pid gets this sweep. `tier` is A/B/C/D, "ok"
    (alive and healthy), "exempt" (on the never-kill list, with the reason
    in evidence), or "M" - manual: a human confirmed the kill from the TUI
    runs pane. evaluate() never produces "M"; only manual_kill builds it."""
    tier: str
    run: dict
    kill: bool = False
    escalate: bool = False
    evidence: str = ""
    missing: tuple[str, ...] = ()
    branch: str | None = None


# --- the machine-touching defaults; tests replace this whole namespace ---------


def _git(repo, *args) -> tuple[int, str]:
    return collective._git(repo, *args)


def _log_mtime(path) -> float | None:
    try:
        return Path(path).stat().st_mtime
    except (OSError, TypeError):
        return None


def _read_records(runs_path) -> list[dict]:
    """Every line of this install's runs.jsonl - the launch records the sweep
    evaluates. A malformed line is skipped, never fatal."""
    try:
        text = Path(runs_path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _mark_run(runs_path, run: dict, tier: str, evidence: str, now: datetime) -> None:
    """Append the kill marker to runs.jsonl: the same line shape as
    runner.record_run plus `ended`/`smart_kill`/`evidence`. Deliberately no
    `started` - a marker is not a new run, and the budget reader only counts
    records it can date."""
    record = {
        "repo": run.get("repo"), "file": run.get("file"), "agent": run.get("agent"),
        "pid": run.get("pid"), "log": run.get("log"),
        "ended": now.isoformat(timespec="seconds"),
        "smart_kill": f"tier {tier}", "evidence": evidence[:200],
    }
    with open(runs_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _worktree_activity(path, cutoff: float) -> bool | None:
    """True when any file under the worktree was written at/after cutoff,
    False when the walk found none, None when the tree cannot be read - an
    unreadable tree is missing evidence, not quiet."""
    path = Path(path)
    try:
        if not path.is_dir():
            return None
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
            for name in files:
                try:
                    if (Path(root) / name).stat().st_mtime >= cutoff:
                        return True
                except OSError:
                    continue
        return False
    except OSError:
        return None


def _worktrees_root(settings) -> Path:
    """Where dispatch worktrees live: the queue's WORKTREES_ROOT (the same source
    handoff uses), never a recomputed guess - an env override pointing elsewhere
    would silently orphan the autosave and a kill would lose the work."""
    try:
        from directive_queue_mcp import config as queue_config
        return queue_config.WORKTREES_ROOT
    except Exception:
        return Path(settings.workspace) / ".worktrees"


def _default_worktree_for(settings, run: dict, directive) -> Path | None:
    branch = _branch(directive)
    if not branch:
        return None
    slug = str(branch).split("/", 1)[-1]
    worktree = _worktrees_root(settings) / f"{run.get('repo')}--{slug}"
    return worktree if worktree.is_dir() else None


def _directive_map(deps) -> dict:
    try:
        directives = deps.directives()
    except Exception:
        return {}
    out = {}
    try:
        from directive_queue_mcp import scanner as _scanner
        _qname = _scanner.queue_name
    except Exception:                                            # noqa: BLE001
        _qname = lambda p: p.name                    # standalone: basename rows
    for d in directives:
        path = getattr(d, "path", None)
        if path is not None:
            # Run records carry the queue name - 'rebuild/Foo.md', not the
            # bare basename two twins would collide under.
            out[(str(getattr(d, "repo", "") or "").lower(),
                _qname(path).lower())] = d
    return out


def _shell_index(directives) -> dict:
    """'<repo>--<slug>' (lowercased) -> directive, the reverse lookup the shell
    sweep needs. A worktree dir carries the slug of the branch it was cut for;
    both slugs a dispatch can leave behind are indexed - the branch recorded on
    the directive's queue block, and the one branch_name would cut today (slug
    rules drift; the recorded branch is authoritative)."""
    out = {}
    try:
        from directive_queue_mcp import scanner, worktree
    except Exception:
        scanner = worktree = None
    for d in directives:
        repo = str(getattr(d, "repo", "") or "")
        if not repo:
            continue
        slugs = set()
        branch = _branch(d)
        if branch:
            slugs.add(str(branch).split("/", 1)[-1])
        path = getattr(d, "path", None)
        if worktree is not None and path is not None:
            try:
                slugs.add(worktree.branch_name(
                    repo, scanner.queue_name(path)).split("/", 1)[-1])
            except Exception:
                pass
        for slug in slugs:
            if slug:
                out.setdefault(f"{repo}--{slug}".lower(), d)
    return out


def _default_unlink_dirs(path) -> list[str]:
    """worktree.unlink_shared_dirs - the junction-drop half of removal, kept
    lazy like every directive_queue_mcp import (that package reads its config
    from the environment at import time)."""
    from directive_queue_mcp import worktree
    return worktree.unlink_shared_dirs(Path(path))


def _default_repos(settings) -> list[str]:
    """Every repo dir under the workspace - the branch sweep's universe, the
    same discovery the queue's own scan uses. Lazy like every
    directive_queue_mcp import in this module."""
    from directive_queue_mcp import scanner
    return [p.name for p in scanner.discover_repos(Path(settings.workspace))]


def _default_verdict(repo_root, d, into: str):
    """service.merge_verdict on the claiming directive's own queue row - the
    Done row's recorded Head commit is the judged object, measured on the
    row's Base branch (the same target `into` names), never a tip invented
    from the branch name. agentflow_loop reads the verdict through
    service.merge_verdict - the pinned edge - never by importing the queue
    package's verdict module. A delete is destructive: only a real `merged`
    verdict may authorize it; None (a row that cannot be read) is a keep."""
    from directive_queue_mcp import scanner, service
    path = getattr(d, "path", None)
    if path is None:
        return None
    return service.merge_verdict(str(getattr(d, "repo", "") or ""),
                                 scanner.queue_name(path))


def _default_merged(repo_root, branch: str, into: str, base_commit=None) -> bool:
    """worktree.merged - the real-work merge test, kept for the one ref the
    row's verdict cannot speak for: origin's own tip. The canonical remote,
    when the repo has one, is the evidence (Canonical_Remote)."""
    from directive_queue_mcp import config, worktree
    root = Path(repo_root)
    return worktree.merged(root, branch, into, base_commit,
                           canonical=config.canonical_remote_name(root, root.name))


def _default_recorded_head(d) -> str | None:
    """The claiming row's recorded Head commit - the object the verdict was
    computed on. None when the row cannot be read."""
    try:
        from directive_queue_mcp import queue_block
        state = queue_block.parse(
            Path(d.path).read_text(encoding="utf-8", errors="replace"))
        return getattr(state, "head_commit", None) or None
    except Exception:                                   # noqa: BLE001
        return None


def _default_branch(repo_root) -> str:
    """The repo's default branch - the merge target when the directive's
    queue block names no Base branch."""
    from directive_queue_mcp import store
    return store.default_branch(Path(repo_root))


def _default_status_log(d) -> tuple:
    """The directive's queue status-log entries through store.read_state -
    lazy like every directive_queue_mcp import in this module. An unreadable
    row reads as no log: missing evidence, never a probe failure."""
    try:
        from directive_queue_mcp import store
        path = getattr(d, "path", None)
        if path is None:
            return ()
        return tuple(getattr(store.read_state(Path(path)), "log", ()) or ())
    except Exception:                                            # noqa: BLE001
        return ()


def default_seams(settings, deps, now: datetime, cfg: dict) -> SimpleNamespace:
    """The real seams the sweep uses; tests replace this whole namespace."""
    dmap = _directive_map(deps)
    shell_index = _shell_index(dmap.values())
    # (repo, branch) -> every directive whose queue block records that branch.
    # A list, not one: a stacked dispatch can share a branch name, and the
    # branch is a reap candidate only when EVERY claimant is Done.
    branch_index: dict[tuple[str, str], list] = {}
    for d in dmap.values():
        b = _branch(d)
        if b:
            branch_index.setdefault(
                (str(getattr(d, "repo", "") or "").lower(), str(b)), []).append(d)

    def _tip_ts(repo: str, branch: str | None) -> float | None:
        if not branch:
            return None
        code, out = _git(Path(settings.workspace) / repo, "log", "-1",
                         "--format=%ct", branch)
        if code != 0:
            return None
        try:
            return float(out.strip())
        except ValueError:
            return None

    return SimpleNamespace(
        run_records=lambda: _read_records(settings.dispatch_logs / "runs.jsonl"),
        pid_alive=deps.pid_alive,
        directive=lambda repo, file: dmap.get((repo.lower(), file.lower())),
        install_name=lambda: settings.name,
        is_protected=lambda repo: repo in getattr(settings, "protected", ()),
        log_mtime=_log_mtime,
        branch_tip_ts=_tip_ts,
        worktree_for=lambda run, d: _default_worktree_for(settings, run, d),
        worktree_activity=_worktree_activity,
        resources_ok=lambda: resources.resources_ok(settings, now),
        stalled_minutes=cfg["stalled_minutes"],
        max_concurrent=settings.limits.max_concurrent_agents,
        kill_order=cfg["kill_order"],
        git=_git,
        worktrees_root=lambda: _worktrees_root(settings),
        unlink_dirs=_default_unlink_dirs,
        directive_for_shell=lambda repo, slug: shell_index.get(
            f"{repo}--{slug}".lower()),
        repos=lambda: _default_repos(settings),
        directive_for_branch=lambda repo, branch: list(
            branch_index.get((str(repo).lower(), str(branch)), ())),
        verdict=_default_verdict,
        merged=_default_merged,
        recorded_head=_default_recorded_head,
        default_branch=_default_branch,
        status_log=_default_status_log,
        push=pushing.push,
        terminate=_default_terminate,
        kill=_default_kill,
        sleep=time.sleep,
        set_status=deps.set_status,
        mark_run=lambda run, tier, evidence, at: _mark_run(
            settings.dispatch_logs / "runs.jsonl", run, tier, evidence, at),
    )


def _default_terminate(pid: int) -> bool:
    from devin_cli_mcp import process
    return process.terminate_tree(pid)


def _default_kill(pid: int) -> bool:
    from devin_cli_mcp import process
    return process.kill_tree(pid)


# --- evaluate ------------------------------------------------------------------


def _pid_of(run: dict) -> int:
    try:
        return int(run.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _started_ts(run: dict) -> float | None:
    try:
        return datetime.fromisoformat(str(run["started"])).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _status_of(d) -> str:
    if d is None:
        return ""
    return (getattr(d, "queue_label", "") or getattr(d, "explicit_status", "") or "").strip()


def _branch(d) -> str | None:
    if d is None:
        return None
    return getattr(d, "branch", None) or getattr(d, "queue_branch", None)


def _stall_legs(run: dict, directive, cutoff: float, seams) -> dict[str, bool]:
    """name -> True when that leg shows NO life (the stall evidence holds).
    A leg that cannot be proven quiet does NOT hold - its name lands in
    `missing`, which is what keeps ambiguity alive rather than killing."""
    legs = {}
    mtime = seams.log_mtime(run.get("log"))
    # A missing log file was never written: nothing proves life from it.
    legs["quiet log"] = mtime is None or mtime < cutoff
    tip = seams.branch_tip_ts(str(run.get("repo") or ""), _branch(directive))
    # An unreadable branch cannot prove "no new commits": the leg fails.
    legs["no new commits"] = tip is not None and tip < cutoff
    worktree = seams.worktree_for(run, directive)
    # No worktree at all can hold no writes; an unreadable one is None from
    # worktree_activity, which is missing evidence, not quiet - the leg fails.
    activity = seams.worktree_activity(worktree, cutoff) if worktree is not None else False
    legs["quiet worktree"] = activity is not True
    return legs


def _dispatcher_launch_pid(seams, d) -> int | None:
    """The pid on the status log's newest `dispatcher` entry when that entry
    is the dispatch's own `launched pid=` write - else None. A stale-marker
    rollback that landed mid-setup leaves exactly this: an Approved row whose
    last dispatcher word is the launch line naming this run's pid."""
    try:
        reader = getattr(seams, "status_log", None)
        entries = tuple(reader(d)) if reader is not None else ()
    except Exception:                                            # noqa: BLE001
        return None
    for e in reversed(entries):
        entry = str(e)
        if "· dispatcher ·" not in entry:
            continue
        m = re.search(r"launched pid=(\d+)", entry)
        return int(m.group(1)) if m else None
    return None


def _kind(run: dict) -> str:
    """The kill_order bucket a run falls in. Auto_* is the backlog generator's
    own output, web/UI work is cosmetic, and AgentFlow/devin-harness work is
    the tooling everything else rides on - the default order's last to die."""
    name = str(run.get("file") or "").lower()
    if name.startswith("auto_"):
        return "auto"
    if "web" in name or "_ui" in name or "ui_" in name or name.startswith("ui"):
        return "web"
    if (str(run.get("repo") or "").lower() == "agentflow"
            or "devin" in name or "harness" in name or "framework" in name):
        return "framework"
    return "generic"


def evaluate(now: datetime, runs, seams) -> list[Decision]:
    """Sort every live recorded pid into exactly one tier.

    `runs` is the install's runs.jsonl records; `seams` supplies every read:
    pid_alive, directive(repo, file), status_log(directive), install_name,
    is_protected, log_mtime, branch_tip_ts, worktree_for, worktree_activity,
    resources_ok and the knobs stalled_minutes / max_concurrent / kill_order.
    Dead pids are the watchdog's business and never reach a tier."""
    cutoff = now.timestamp() - float(seams.stalled_minutes) * 60
    decisions: list[Decision] = []
    live: list[dict] = []           # our live runs, for the Tier D headcount
    seen = set()
    for run in runs:
        pid = _pid_of(run)
        key = (str(run.get("repo") or "").lower(),
               str(run.get("file") or "").lower(), pid)
        if key in seen:
            continue
        seen.add(key)
        if pid <= 0 or not seams.pid_alive(pid, run.get("proc_started")):
            continue
        install = str(run.get("install") or run.get("install_name") or "")
        if install and install.lower() != str(seams.install_name() or "").lower():
            decisions.append(Decision("exempt", run,
                                      evidence=f"recorded by install {install}; peer installs reap their own"))
            continue
        if seams.is_protected(str(run.get("repo") or "")):
            decisions.append(Decision("exempt", run, evidence="protected repo"))
            continue
        started = _started_ts(run)
        young = started is not None and started > cutoff
        if young:
            # Younger than stalled_minutes: a run that just reported may still
            # be shutting itself down; it gets the whole window before any tier.
            decisions.append(Decision("exempt", run,
                                      evidence="younger than stalled_minutes"))
            live.append(run)        # it still holds a real slot
            continue
        d = seams.directive(str(run.get("repo") or ""), str(run.get("file") or ""))
        status = _status_of(d)
        if status != "In progress":
            live.append(run)
            if status == "Approved" and _dispatcher_launch_pid(seams, d) == pid:
                # The stale-marker sweep rolled the claim back to Approved
                # while the dispatch still launched: a live run its own
                # launch line names - rollback-stranded, not an orphan
                # (the 2026-10-26 shape tier A used to shoot).
                decisions.append(Decision(
                    "C", run, escalate=True, branch=_branch(d),
                    evidence="Approved row with a live dispatcher-launched "
                             "run (rollback-stranded)"))
            elif status:
                decisions.append(Decision(
                    "A", run, kill=True, branch=_branch(d),
                    evidence=f"directive is {status}; pid {pid} still alive"))
            else:
                decisions.append(Decision(
                    "C", run, escalate=True, branch=_branch(d),
                    evidence="directive not found or has no status; cannot prove it ended",
                    missing=("directive status",)))
            continue
        legs = _stall_legs(run, d, cutoff, seams)
        missing = tuple(name for name, holds in legs.items() if not holds)
        live.append(run)
        if not missing:
            decisions.append(Decision(
                "B", run, kill=True, branch=_branch(d),
                evidence=f"pid {pid} alive; quiet log, no new commits, "
                         "quiet worktree all hold"))
        elif len(missing) < len(legs):
            held = ", ".join(name for name, holds in legs.items() if holds)
            decisions.append(Decision(
                "C", run, escalate=True, branch=_branch(d),
                evidence=f"some stall legs hold ({held}); missing: {', '.join(missing)}",
                missing=missing))
        else:
            decisions.append(Decision("ok", run))

    # Tier D - pressure triage. A and B kills free their slots first; the box
    # is triaged only when live runs STILL exceed the cap under saturation.
    kills = sum(1 for dec in decisions if dec.kill)
    remaining = len(live) - kills
    cap = int(seams.max_concurrent)
    if remaining > cap:
        ok, why = seams.resources_ok()
        if not ok:
            rank = {kind: i for i, kind in enumerate(seams.kill_order or DEFAULT_KILL_ORDER)}
            pool = sorted((dec for dec in decisions if dec.tier == "ok"),
                          key=lambda dec: (rank.get(_kind(dec.run), len(rank)),
                                           _started_ts(dec.run) or 0.0))
            for dec in pool[:remaining - cap]:
                decisions[decisions.index(dec)] = dataclasses.replace(
                    dec, tier="D", kill=True,
                    evidence=f"over cap ({remaining} live > {cap}); "
                             f"{RESOURCE_SEAM}: {why}")
    return decisions


# --- the kill sequence: autosave, terminate, audit - same for every tier ------


def _autosave_remote(repo_root: Path, repo: str) -> str:
    """The remote an autosave push targets: the repo's canonical remote when
    it has one (Canonical_Remote - on the Tower that is not 'origin'), else
    'origin'. Lazy like every directive_queue_mcp import in this module."""
    try:
        from directive_queue_mcp import config as queue_config
        return queue_config.canonical_remote_name(repo_root, repo) or "origin"
    except Exception:                                            # noqa: BLE001
        return "origin"


def _push_existing(settings, repo: str, branch: str, seams) -> str:
    """'pushed' when the remote accepts the autosave; otherwise a short reason.
    The push targets the canonical remote and MAY create the ref for a
    `directive/` branch: a fresh dispatch branch the remote never saw was
    exactly the WIP-loss shape - 'committed' locally, force-killed anyway
    (2026-10-26). A non-dispatch branch is still never created remotely, and
    the push is never a force."""
    branch = str(branch or "")
    if (not branch or branch.startswith("-") or branch.startswith("/")
            or branch.endswith(("/", ".")) or branch.endswith(".lock")
            or _BAD_REFNAME.search(branch)):
        return "committed"
    repo_root = Path(settings.workspace) / repo
    remote = _autosave_remote(repo_root, repo)
    code, out = seams.git(repo_root, "ls-remote", remote, f"refs/heads/{branch}")
    if code != 0 or not out.strip():
        if not str(branch).startswith("directive/"):
            return "committed"
    ok, detail = seams.push(repo_root, remote,
                            f"refs/heads/{branch}:refs/heads/{branch}", None)
    if ok:
        return "pushed"
    return f"commit-only (push failed: {str(detail)[:80]})"


def _terminate(pid: int, grace_seconds: float, seams, *, force: bool = True, started=None) -> str:
    """'already-dead' | 'graceful' | 'held' | 'forced'. Graceful first - the
    recorded pid's tree gets grace_seconds to exit, then the force kill.
    force=False keeps seams.kill holstered: a live pid answers 'held'.
    `started` is the run's recorded process start time: every look, and the one
    right before the terminate and the force kill, checks pid AND start time, so a
    pid Windows reuses while the grace wait runs is 'gone', never killed. A legacy
    record without one keeps the pid-only look."""
    def alive() -> bool:
        return seams.pid_alive(pid) if started is None else seams.pid_alive(pid, started)

    if pid <= 0 or not alive():
        return "already-dead"
    seams.terminate(pid)
    waited = 0.0
    while waited < grace_seconds:
        step = min(1.0, grace_seconds - waited)
        seams.sleep(step)
        waited += step
        if not alive():
            return "graceful"
    if not alive():
        return "graceful"
    if not force:
        return "held"
    seams.kill(pid)
    return "forced"


def _unlink_and_remove(repo_root: Path, path: Path, seams) -> str:
    """remove_worktree's own removal sequence minus its branch delete:
    unlink_shared_dirs first (git will not remove a directory still holding the
    junctions), then `git worktree remove`, then the empty-dir backstop. The
    directive branch stays - it IS the saved work; only the checkout goes."""
    seams.unlink_dirs(path)
    code, out = seams.git(repo_root, "worktree", "remove", "--force", str(path))
    if code != 0:
        return f"kept (worktree remove failed: {str(out)[:80]})"
    try:
        os.rmdir(path)
    except OSError:
        pass                        # non-empty leftover: something to look at
    return "reaped"


def _reap(settings, repo: str, branch: str, seams) -> str:
    """Remove one ended run's worktree checkout. Never the main checkout and
    never a missing tree - a resolved path that IS the repo's own checkout is
    the one shape a removal must not touch."""
    path = Path(seams.worktrees_root()) / f"{repo}--{str(branch).split('/', 1)[-1]}"
    repo_root = Path(settings.workspace) / repo
    try:
        resolved, main = path.resolve(), repo_root.resolve()
    except OSError:
        return "kept (path unresolvable)"
    if resolved == main or resolved in main.parents:
        return "kept (the main checkout is never a candidate)"
    if not path.is_dir():
        return "no worktree"
    return _unlink_and_remove(repo_root, path, seams)


def _announce_once(settings, key: str, line: str, now: datetime,
                   notify_fn) -> None:
    """One tier-C waiting line per run, deduped by the state file's own 'held'
    map - _escalate rewrites 'escalated' wholesale every sweep, so a held
    force kill needs its own ledger or a 5-minute tick would re-announce it."""
    path = Path(settings.state_dir) / STATE_FILE
    data = _read_state(path)
    known = data.get("held", {})
    if not isinstance(known, dict):
        known = {}
    state = dict(known)
    first = key not in state
    state[key] = now.isoformat(timespec="seconds")
    data["held"] = state
    _write_state(path, data)
    if not first:
        return
    from agentflow_loop import tick
    tick._log(settings, line)
    if notify_fn:
        messages.deliver(notify_fn, Message(
            sender=messages.sender_of(settings), category="alert",
            what=f"smart-kill tier C: {key}",
            affects=line,
            reply="watching only - the force kill stays holstered while the "
                  "autosave exists only as a local commit"))


def _kill_one(settings, dec: Decision, now: datetime, seams, notify_fn, cfg: dict):
    run = dec.run
    repo, file = str(run.get("repo") or ""), str(run.get("file") or "")
    pid = _pid_of(run)
    label = f"{repo}/{file}"

    # 1. Autosave - handoff's mechanism, never duplicated git calls. A WIP
    # commit lands on the run's own branch before anything is terminated.
    # For a tier-A orphan the autosave must be PUSHED before any force kill:
    # an unpushed local commit in a worktree this function may then reap is
    # the 2026-10-26 WIP-loss shape - so a 'clean' tree on tier A is pushed
    # too, since earlier unpushed commits are the same exposure.
    save = "no-branch"
    unpushed = False
    if dec.branch:
        save = handoff._commit_wip(repo, dec.branch, now, seams,
                                   message=AUTOSAVE_MESSAGE)
        if save == "committed":
            save = _push_existing(settings, repo, dec.branch, seams)
            unpushed = save != "pushed"
        elif save == "clean" and dec.tier == "A":
            unpushed = _push_existing(settings, repo, dec.branch, seams) != "pushed"
    held = dec.tier == "A" and unpushed

    # 2. Terminate - the recorded pid and its children only. A held tier A
    # may still ask gracefully; the force half stays holstered.
    how = _terminate(pid, cfg["grace_seconds"], seams, force=not held, started=run.get("proc_started"))

    # 3. Audit - the status-log line, the runs.jsonl mark, the notify. Never silent.
    evidence = f"smart-kill tier {dec.tier}: {dec.evidence}; autosave {save}; ended {how}"
    from agentflow_loop import tick
    tick._log(settings, f"{label}: {evidence}")
    try:
        seams.mark_run(run, dec.tier, evidence, now)
    except OSError as exc:
        tick._log(settings, f"smart-kill: could not mark runs.jsonl for {label}: {exc}")
    blocked = False
    if dec.tier in ("B", "D", "M"):
        # The watchdog's own path and actor: a stalled, triaged or
        # human-confirmed run Blocks its directive; a Tier A orphan's status
        # already moved and stays alone.
        result = seams.set_status(repo, file, "Blocked", "In progress",
                                  note=evidence[:300])
        if "error" in result:
            tick._log(settings, f"smart-kill: Blocked refused for {label}: {result['error']}")
        else:
            blocked = True
    if notify_fn:
        verb = "held" if held else "killed"
        messages.deliver(notify_fn, Message(
            sender=messages.sender_of(settings), category="alert",
            what=f"smart-kill tier {dec.tier}: {verb} {label} (pid {pid})",
            affects=f"{dec.evidence}; autosave {save}; ended {how}",
            reply=("the force kill stays holstered while the autosave is a "
                   "local commit - push the branch, then it dies on its own")
            if held else
            "its directive is Blocked - retry it from the decisions digest"))
    if held:
        _announce_once(
            settings, f"{label}@{pid}",
            f"smart-kill tier C: {label}@{pid}: tier A force kill held - "
            f"autosave {save}; {dec.evidence}", now, notify_fn)

    # 4. Reap - [kill] cleanup_worktrees opt-in. A run whose directive is
    # terminal (Tier A) or was just Blocked (B/D) leaves a worktree shell:
    # junctions unlinked, checkout removed, branch kept. Never on a failed WIP
    # commit and never while the pid is still alive - an unsaved or occupied
    # tree is evidence, not a shell.
    reap = None
    if cfg["cleanup_worktrees"] and dec.branch and save != "failed" \
            and (dec.tier == "A" or blocked) and not held \
            and not seams.pid_alive(pid):
        reap = _reap(settings, repo, dec.branch, seams)
        tick._log(settings, f"{label}: worktree {reap}")
    return label, reap, held


def manual_kill(settings, deps, run: dict, *, now: datetime | None = None,
                notify_fn=None, seams=None) -> str:
    """One human-confirmed kill - the TUI runs pane's `k`, one row at a time.

    Not a second path: this only builds the Decision - tier "M" for manual,
    with evidence saying a person asked, never that a stall or pressure rule
    fired - and hands it to the same _kill_one the sweep drives: autosave,
    terminate, audit, the queue-Blocked write. cfg is the install's [kill]
    table with cleanup_worktrees forced off - a pane kill never triggers the
    opt-in worktree-reap side effects, which stay a sweep-only behaviour.
    Returns the one-line outcome the caller can show.
    """
    now = now or datetime.now().astimezone()
    cfg = dict(_kill_cfg(settings), cleanup_worktrees=False)
    if seams is None:
        if deps is None:
            from agentflow_loop import deps as deps_mod
            deps = deps_mod.default(settings, None)
        seams = default_seams(settings, deps, now, cfg)
    repo, file = str(run.get("repo") or ""), str(run.get("file") or "")
    pid = _pid_of(run)
    label = f"{repo}/{file}"
    if seams.is_protected(repo):
        return f"{label}: not killed - a protected repo's run is never a target"
    proc_started = run.get("proc_started")
    if pid > 0 and proc_started is not None and seams.pid_alive(pid) \
            and not seams.pid_alive(pid, proc_started):
        # A live pid that provably is not the recorded process - a reused or
        # another machine's pid - is never killed on a human's click either.
        return (f"{label}: not killed - pid {pid} is alive but is not the "
                "recorded process")
    directive = seams.directive(repo, file)
    dec = Decision("M", dict(run), kill=True, branch=_branch(directive),
                   evidence=f"a human pressed k on this run in the TUI runs "
                            f"pane (pid {pid})")
    _kill_one(settings, dec, now, seams, notify_fn, cfg)
    return f"{label}: killed pid {pid} - autosave, terminate and audit ran"


def _kill_one_refusal(dec: Decision) -> str:
    """The verb's own words for a run evaluate() cleared: not stale, healthy or
    ambiguous. A tier "ok" and even a tier-D pressure verdict both read as
    healthy here - the sweep's headcount call is never a single button's."""
    if dec.tier == "C":
        return f"ambiguous: {dec.evidence}"
    if dec.tier == "exempt":
        return f"not stale: {dec.evidence}"
    if dec.tier == "D":
        return f"healthy: pressure triage is the sweep's call, not a button's ({dec.evidence})"
    return "healthy: the run still shows life"


def kill_one(settings, repo, file, now: datetime | None = None,
             notify_fn=None, seams=None) -> str:
    """The smart-kill aimed at one recorded run - the chat verb's and the /runs
    Kill button's target.

    Not a second path: the latest runs.jsonl record for <repo>/<file> goes
    through evaluate() exactly as the sweep sees it, and only a per-run kill
    verdict - a tier A orphan or a tier B stall - reaches _kill_one: autosave,
    terminate, audit. Everything else is a refusal in the verb's own words:
    not recorded, not stale (a dead pid, a young run, a peer install's or a
    protected repo's), healthy, ambiguous - never a kill on a guess and never
    a bare-pid path. cleanup_worktrees stays off, as in the TUI's manual_kill:
    the opt-in reaping is sweep business. Returns the one-line outcome the
    caller answers with verbatim.
    """
    now = now or datetime.now().astimezone()
    cfg = dict(_kill_cfg(settings), cleanup_worktrees=False)
    if seams is None:
        from agentflow_loop import deps as deps_mod
        deps = deps_mod.default(settings, None)
        seams = default_seams(settings, deps, now, cfg)
    label = f"{repo}/{file}"
    key = (str(repo).lower(), str(file).lower())
    try:
        records = seams.run_records()
    except Exception as exc:
        return f"{label}: not killed - runs.jsonl unreadable: {exc}"
    run = next((r for r in reversed(records)
                if (str(r.get("repo") or "").lower(),
                    str(r.get("file") or "").lower()) == key), None)
    if run is None:
        return f"{label}: not killed - not recorded in runs.jsonl"
    pid = _pid_of(run)
    decisions = evaluate(now, [run], seams)
    if not decisions:
        # evaluate() silently drops a dead or non-recorded pid: the verb is for
        # live pids only - a dead run is the requeue path's case, never a kill's.
        return f"{label}: not killed - not stale: recorded pid {pid} is not alive"
    dec = decisions[0]
    if not (dec.kill and dec.tier in ("A", "B")):
        return f"{label}: not killed - {_kill_one_refusal(dec)}"
    # The audit names who aimed: the evidence stays evaluate()'s, plus the note
    # that a human asked for this one run rather than the sweep finding it.
    dec = dataclasses.replace(
        dec, evidence=f"{dec.evidence}; a human asked for this run by name")
    _kill_one(settings, dec, now, seams, notify_fn, cfg)
    return (f"{label}: killed pid {pid} (smart-kill tier {dec.tier}) - "
            "autosave, terminate and audit ran")


# --- the sweep ------------------------------------------------------------------


def _kill_cfg(settings) -> dict:
    """[kill] from agentflow.toml (a Kill dataclass on Settings, or a plain
    dict in tests). Absent/disabled short-circuits everything."""
    raw = getattr(settings, "kill", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    return {
        "enabled": bool(get("enabled", False)),
        "stalled_minutes": float(get("stalled_minutes", DEFAULT_STALLED_MINUTES)
                                 or DEFAULT_STALLED_MINUTES),
        "grace_seconds": float(get("grace_seconds", DEFAULT_GRACE_SECONDS)
                               or DEFAULT_GRACE_SECONDS),
        "kill_order": tuple(get("kill_order", ()) or DEFAULT_KILL_ORDER),
        "cleanup_worktrees": bool(get("cleanup_worktrees", False)),
    }


def _read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    except OSError:
        pass


def _escalate(settings, decisions: list[Decision], now: datetime, notify_fn) -> list[str]:
    """The Tier C waiting lines, once per run: a 'possibly stalled' report
    names the pid, the directive and the missing legs, then goes quiet - the
    state file is what stops a 5-minute tick from re-announcing it forever."""
    path = Path(settings.state_dir) / STATE_FILE
    data = _read_state(path)
    known = data.get("escalated", {})
    if not isinstance(known, dict):
        known = {}
    out, state = [], {}
    from agentflow_loop import tick
    for dec in decisions:
        if not dec.escalate:
            continue
        run = dec.run
        key = f"{run.get('repo')}/{run.get('file')}@{run.get('pid')}"
        state[key] = now.isoformat(timespec="seconds")
        out.append(key)
        if key in known:
            continue
        missing = ", ".join(dec.missing) or "none named"
        tick._log(settings, f"smart-kill tier C: {key}: {dec.evidence}")
        if notify_fn:
            messages.deliver(notify_fn, Message(
                sender=messages.sender_of(settings), category="alert",
                what=f"possibly stalled: {run.get('repo')}/{run.get('file')} (pid {run.get('pid')})",
                affects=f"{dec.evidence} (missing legs: {missing})",
                reply="watching only - it is announced once and never killed on a guess"))
    data["escalated"] = state
    _write_state(path, data)       # preserve sibling keys (the shell reports)
    return out


def _report_shells(settings, shells: list[str], now: datetime, notify_fn) -> None:
    """The Tier-C-style waiting line for shells the sweep refuses to guess
    about: one 'possibly orphaned worktree' announce per shell, held by the
    state file's 'shells' map so a 5-minute tick does not re-announce it."""
    path = Path(settings.state_dir) / STATE_FILE
    data = _read_state(path)
    known = data.get("shells", {})
    if not isinstance(known, dict):
        known = {}
    state = {}
    from agentflow_loop import tick
    for line in shells:
        name = line.split(":", 1)[0]
        state[name] = now.isoformat(timespec="seconds")
        if name in known:
            continue
        tick._log(settings, f"kill-sweep: possibly orphaned worktree {line}")
        if notify_fn:
            messages.deliver(notify_fn, Message(
                sender=messages.sender_of(settings), category="alert",
                what=f"possibly orphaned worktree: {name}",
                affects=line,
                reply="reported, never deleted on a guess - a human decides"))
    data["shells"] = state
    _write_state(path, data)


def _sweep_shells(settings, seams, records, now: datetime, notify_fn) -> dict:
    """The orphan-shell pass over WORKTREES_ROOT, gated on cleanup_worktrees.

    A '<repo>--<slug>' directory whose directive is not In progress/Approved
    and that holds no uncommitted changes - or whose changes the autosave just
    committed - is a shell: its junctions are unlinked and the checkout removed
    while the branch stays. A dirty shell with no run record and no live pid
    gets a waiting line, never a delete: the same never-on-a-guess rule as
    Tier C."""
    out = {"removed": [], "reported": [], "errors": []}
    try:
        root = Path(seams.worktrees_root())
        entries = sorted(root.iterdir()) if root.is_dir() else []
    except (OSError, TypeError):
        return out
    recorded, live = set(), set()
    for run in records:
        key = (str(run.get("repo") or "").lower(), str(run.get("file") or "").lower())
        recorded.add(key)
        if _pid_of(run) > 0 and seams.pid_alive(_pid_of(run)):
            live.add(key)
    # The prewarm pool's slots are dispatcher infrastructure, never dispatch
    # residue: nested under _prewarm/ they already win the `--` rule below
    # (the _orphans/ precedent), and the marker covers a slot parked at top
    # level. Lazy like every directive_queue_mcp import in this module.
    try:
        from directive_queue_mcp import prewarm as _prewarm
        pool_dirname, slot_marker = _prewarm.POOL_DIRNAME, _prewarm.SLOT_MARKER
    except Exception:                                                # noqa: BLE001
        pool_dirname, slot_marker = "_prewarm", ".agentflow-prewarm"
    reported = []
    for path in entries:
        if not path.is_dir() or "--" not in path.name:
            continue
        if path.parent.name == pool_dirname or (path / slot_marker).exists():
            continue                    # a parked pool slot is not a shell
        repo_name, _, slug = path.name.partition("--")
        if seams.is_protected(repo_name):
            continue                    # protected repos are never dispatched
        d = seams.directive_for_shell(repo_name, slug)
        if _status_of(d) in ("In progress", "Approved"):
            continue                    # live or next-up: not a shell
        repo_root = Path(settings.workspace) / repo_name
        try:
            resolved, main = path.resolve(), repo_root.resolve()
        except OSError:
            continue                    # cannot prove it is not the checkout
        if resolved == main or resolved in main.parents:
            continue                    # the main checkout is never a candidate
        path_dir = getattr(d, "path", None)
        key = (repo_name.lower(), path_dir.name.lower()) if path_dir is not None else None
        if key is not None and key in live:
            continue                    # a live run owns it - evaluate's business
        label = path.name
        code, gitout = seams.git(path, "status", "--porcelain")
        if code != 0:
            # Git cannot read it - the 2026-09-21 shape: junctions and no .git.
            # Drop the links; only a truly empty dir is then removed.
            seams.unlink_dirs(path)
            try:
                os.rmdir(path)
                out["removed"].append(label)
            except OSError:
                reported.append(f"{label}: not a readable worktree, "
                                "not empty after unlinking")
            continue
        if gitout.strip():
            # Dirty: only a dead recorded run's shell gets the autosave; a dirty
            # shell with no run record and no live pid is reported, never deleted.
            if key is None or key not in recorded:
                reported.append(f"{label}: dirty, no run record, no live pid")
                continue
            branch = _branch(d)
            if not branch:
                reported.append(f"{label}: dirty, no recorded branch to save to")
                continue
            save = handoff._commit_wip(repo_name, branch, now, seams,
                                       message=AUTOSAVE_MESSAGE)
            if save == "committed":
                save = _push_existing(settings, repo_name, branch, seams)
            if save not in ("committed", "pushed", "clean") \
                    and not save.startswith("commit-only"):
                reported.append(f"{label}: dirty; autosave {save}")
                continue
            from agentflow_loop import tick
            tick._log(settings, f"kill-sweep: {label}: autosave {save} before removal")
        verdict = _unlink_and_remove(repo_root, path, seams)
        if verdict == "reaped":
            out["removed"].append(label)
        else:
            out["errors"].append(f"{label}: {verdict}")
    if reported:
        _report_shells(settings, reported, now, notify_fn)
    out["reported"] = reported
    return out


def _verdict(seams, repo_root: Path, d, base: str):
    """The claiming directive's merge verdict through the seam - the
    three-kind merge_evidence answer on the row's own recorded evidence. A
    seam that throws answers None - a keep, never a delete."""
    try:
        return seams.verdict(repo_root, d, base)
    except Exception:
        return None


def _origin_tip_check(seams, repo_root: Path, branch: str, d,
                      base: str) -> str | None:
    """None when origin's copy may be deleted, else the reason to keep it.
    The verdict was computed on the recorded head, which says nothing about
    pushes that landed on origin afterwards - so origin's own tip must be
    KNOWN and either be the recorded head the verdict judged, or itself be
    merged (the real-work test). Unreadable anything is a keep."""
    ref = f"origin/{branch}"
    try:
        code, text = seams.git(repo_root, "rev-parse", "--verify", "--quiet",
                               f"{ref}^{{commit}}")
        tip = (text or "").strip().splitlines()[0].strip().lower()             if code == 0 and (text or "").strip() else ""
    except Exception:
        tip = ""
    if not tip:
        return "origin tip unresolvable"
    try:
        head = str(seams.recorded_head(d) or "").strip().lower()
    except Exception:
        head = ""
    if head and len(head) >= 7 and tip.startswith(head):
        return None
    try:
        merged = bool(seams.merged(repo_root, ref, base,
                                   getattr(d, "base_commit", None)))
    except Exception:
        return "merge state of origin tip unreadable"
    if merged:
        return None
    return f"origin tip {tip[:8]} is not the recorded head and not merged into {base}"


def _reap_branch(settings, seams, repo: str, repo_root: Path, branch: str,
                 out: dict, *, local: bool, remote: bool) -> None:
    """One directive/* branch, on local and/or origin. Deletion needs the two
    proofs the directive demands - every claiming directive Done AND a
    `merged` verdict (merge_evidence on the claimant's recorded state and
    text, never a bare ancestor check) against the directive's Base branch
    (or the repo default). `unmerged` keeps with the existing line, `unknown`
    keeps and names the reason - an unverifiable merge state can never
    authorize a delete. The local delete is `git branch -d` - the safe delete
    that itself refuses unmerged work, the backstop rather than the plan.
    Origin's copy goes only when the local ref is gone (reaped now, or never
    fetched) AND origin's own tip is known and is the recorded head or is
    merged (_origin_tip_check) - `git push origin :ref` through the push seam, never a force.
    Anything unproven is kept with the reason."""
    from agentflow_loop import tick
    claimants = list(seams.directive_for_branch(repo, branch) or ())
    if not claimants:
        out["kept"].append(f"{repo}/{branch}: no directive claims it")
        return
    open_ones = [d for d in claimants if _status_of(d) != "Done"]
    if open_ones:
        names = ", ".join(
            f"{getattr(getattr(d, 'path', None), 'name', '?')} is "
            f"{_status_of(d) or 'unreadable'}" for d in open_ones)
        out["kept"].append(f"{repo}/{branch}: {names}")
        return
    d = claimants[0]
    base = getattr(d, "base_branch", None) or seams.default_branch(repo_root)
    verdict = _verdict(seams, repo_root, d, base)
    if verdict is None or getattr(verdict, "kind", None) is None:
        out["kept"].append(f"{repo}/{branch}: merge state unreadable")
        return
    if verdict.kind == "unknown":
        out["kept"].append(f"{repo}/{branch}: cannot verify merge state: "
                           f"{verdict.reason}")
        return
    if verdict.kind != "merged":
        out["kept"].append(f"{repo}/{branch}: not merged into {base}")
        return
    if local:
        code, text = seams.git(repo_root, "branch", "-d", branch)
        if code != 0:
            out["kept"].append(f"{repo}/{branch}: branch -d refused: {text[:80]}")
            return
        out["deleted"].append(f"{repo}/{branch}")
        tick._log(settings, f"branch-reap: {repo}/{branch} deleted "
                            f"(Done, merged into {base})")
    if remote:
        ref = f"origin/{branch}"
        why = _origin_tip_check(seams, repo_root, branch, d, base)
        if why is not None:
            out["kept"].append(f"{repo}/{ref}: {why}")
            tick._log(settings, f"branch-reap: {repo}/{ref} kept ({why})")
            return
        ok, detail = seams.push(repo_root, "origin",
                                f":refs/heads/{branch}", None)
        if ok:
            out["deleted"].append(f"{repo}/{ref}")
            tick._log(settings, f"branch-reap: {repo}/{ref} deleted")
        else:
            out["kept"].append(f"{repo}/{ref}: push failed: {str(detail)[:80]}")


def _sweep_branches(settings, seams) -> dict:
    """The merged-branch + stale-registration pass, gated on cleanup_worktrees
    by the caller. Per repo under the workspace, `git worktree prune` first -
    git's own cleanup for registrations whose directories are gone - then
    every directive/* branch on local or origin gets _reap_branch's two
    proofs. Protected repos are never touched: nothing here is dispatched
    into them."""
    out = {"deleted": [], "kept": [], "pruned": [], "errors": []}
    try:
        repos = [str(r) for r in seams.repos()]
    except Exception as exc:
        out["errors"].append(f"repo list failed: {exc}")
        return out
    from agentflow_loop import tick
    for repo in repos:
        if seams.is_protected(repo):
            continue
        repo_root = Path(settings.workspace) / repo
        code, text = seams.git(repo_root, "worktree", "prune", "-v")
        if code != 0:
            out["errors"].append(f"{repo}: worktree prune failed: {text[:80]}")
        else:
            for line in text.splitlines():
                line = line.strip()
                if line:
                    out["pruned"].append(f"{repo}: {line}")
                    tick._log(settings, f"branch-reap: {repo}: {line}")
        code, text = seams.git(repo_root, "branch", "--list", "directive/*",
                               "--format=%(refname:short)")
        if code != 0:
            out["errors"].append(f"{repo}: branch list failed: {text[:80]}")
            continue
        local = set(text.split())
        rcode, rtext = seams.git(repo_root, "branch", "-r", "--list",
                                 "origin/directive/*",
                                 "--format=%(refname:short)")
        remote = ({name.split("/", 1)[1] for name in rtext.split()
                   if name.startswith("origin/")} if rcode == 0 else set())
        for branch in sorted(local | remote):
            try:
                _reap_branch(settings, seams, repo, repo_root, branch, out,
                             local=branch in local, remote=branch in remote)
            except Exception as exc:
                out["kept"].append(f"{repo}/{branch}: reap check failed: {exc}")
    return out


def sweep(settings, deps, now: datetime, notify_fn=None, seams=None) -> dict:
    """One smart-kill pass, called from the tick's maintenance sweep under the
    tick lock. [kill] enabled=false (the default) short-circuits everything;
    [kill] cleanup_worktrees=false (also the default) adds the post-kill reap,
    the orphan-shell sweep and the merged-branch/registration reap - no
    cleanup at all without it."""
    empty = {"killed": [], "escalated": [], "errors": [], "reaped": [],
             "reported": [], "branches_deleted": [], "branches_kept": [],
             "pruned": []}
    cfg = _kill_cfg(settings)
    if not cfg["enabled"]:
        return empty
    seams = seams or default_seams(settings, deps, now, cfg)
    try:
        records = seams.run_records()
    except Exception as exc:
        empty["errors"] = [f"runs.jsonl unreadable: {exc}"]
        return empty
    decisions = evaluate(now, records, seams)
    out = {k: list(v) for k, v in empty.items()}
    held: list[str] = []
    for dec in decisions:
        if not dec.kill:
            continue
        try:
            label, reap, is_held = _kill_one(settings, dec, now, seams,
                                             notify_fn, cfg)
            if is_held:
                held.append(f"{label}@{_pid_of(dec.run)}")
            else:
                out["killed"].append(label)
            if reap:
                out["reaped"].append(f"{label}: {reap}")
        except Exception as exc:
            label = f"{dec.run.get('repo')}/{dec.run.get('file')}"
            out["errors"].append(f"{label}: kill failed: {exc}")
    out["escalated"] = _escalate(settings, decisions, now, notify_fn) + held
    if cfg["cleanup_worktrees"]:
        try:
            shells = _sweep_shells(settings, seams, records, now, notify_fn)
            out["reaped"] += shells["removed"]
            out["reported"] = shells["reported"]
            out["errors"] += shells["errors"]
        except Exception as exc:
            out["errors"].append(f"shell sweep failed: {exc}")
        try:
            branches = _sweep_branches(settings, seams)
            out["branches_deleted"] = branches["deleted"]
            out["branches_kept"] = branches["kept"]
            out["pruned"] = branches["pruned"]
            out["errors"] += branches["errors"]
        except Exception as exc:
            out["errors"].append(f"branch sweep failed: {exc}")
    return out
