"""This install's live status, published on its own branch (spec C1, C2, C3).

`build` fills the shared status document (`docs/superpowers/specs/2026-09-21-collective-status-design.md`)
from the install's own state - every machine-touching read goes through `seams` so
tests fake them. `publish_if_changed` commits the document as the only file
(`status.json`) on `refs/heads/status/<install>` with git plumbing - the checkout is
never touched - and pushes it to each `[collective] publish_remotes` entry. It runs
only when the document (minus `updated_at`) changed or the heartbeat is due, so a
quiet install stays quiet.

Privacy (C2): AgentFlow's own directives appear by file name; every other repo is
counts only - no project names cross. A directive counts as this install's when its
last run record is in this install's runs.jsonl.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import balance, hard_stop, messages, news, os_file_lock, peers, power, \
    pushing, repo_env, self_work, spend, status_schema, tick
from agentflow_loop.collective_peers import HEARTBEAT_DEFAULT_MIN, PEER_ERROR_HINTS, \
    PEER_ERRORS, peer_entry, peer_statuses
from agentflow_loop.messages import Message
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.collective_publish import _commit, _gh_token, _remote_ref, \
    _status_tree, _push_status_remote

LEVELS = ("liveness", "flow", "attention", "full")
QUEUE_LABELS = ("Approved", "In progress", "Review", "Blocked")
# The statuses the `pending` block counts per repo (Queue_Pickup_Janitor WP4):
# everything still waiting on someone, whoever dispatched it - Queued included,
# which the `queue` block never carries.
PENDING_LABELS = ("Queued", "Approved", "In progress", "Review", "Blocked")
# Every repo but AgentFlow is summed under this key: the document never names one (C2).
PENDING_OTHER = "other repos"
STATE_FILE = "collective.json"
PUBLISH_LOCK_FILE = "collective-status-publish.lock"
PUBLISH_LOCK_TIMEOUT_S = 30.0
NOTIFY_GAP = timedelta(hours=1)          # a failed push is announced once per remote per hour
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


# --- the machine-touching defaults; tests replace this whole namespace ---------


def _git(repo, *args, input_text: str | None = None) -> tuple[int, str]:
    """One git call; (-1, "") when git cannot run. `input_text` feeds stdin (mktree) as
    bytes - text-mode input would rewrite its \\n as \\r\\n on Windows and corrupt
    the tree entry's filename. This signature IS the Git port (seams.git -> Git.run);
    calls that need extra child environment go through _git_env, never here."""
    return _git_env(repo, *args, input_text=input_text)


def _git_env(repo, *args, input_text: str | None = None,
             env_extra: dict | None = None) -> tuple[int, str]:
    """_git plus child-environment overrides - a non-port seam for the authenticated
    ls-remote/fetch probes that carry GH_TOKEN (collective_publish._remote_tip).
    The token rides the child env only: never an argv entry, never the URL.
    hard_stop.run_process kills the whole child tree on expiry (Hard_Stop_Step_Tree_Kill)."""
    input_data = input_text.encode("utf-8") if input_text is not None else None
    try:
        # clean_env: this seam pushes into hook-enabled repos; a hook's bare
        # python/pytest must not see the caller's .venv (2026-10-12 leak).
        env = repo_env.clean_env(repo)
        if env_extra:
            env.update(env_extra)
        env = repo_env.bounded_ssh(env, args, repo)   # never over the user's own ssh
        r = hard_stop.run_process(["git", "-C", str(repo), *args], timeout_s=120,
                                  input_data=input_data, creationflags=_NO_WINDOW,
                                  env=env)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).decode("utf-8", errors="replace").strip()


def _budget_lines(settings) -> list[str]:
    from agentflow_budget import report
    return report.render_text(spend.current(settings)).splitlines()


def _scan(workspace):
    # Imported lazily like deps does: the queue package reads its config from the
    # environment at import time, and cli._export_for_queue sets it first.
    from directive_queue_mcp import scanner
    return scanner.scan_workspace(workspace)


def _last_runs():
    from directive_queue_mcp import runner
    return runner.last_runs()


def _pid_alive(pid, proc_started=None):
    from directive_queue_mcp import runner
    return runner.pid_alive(pid, proc_started)


def _free_ram_gb():
    from agentflow_loop import resources
    return resources.free_ram_gb()


def _cpu_pct():
    from agentflow_loop import resources
    return resources.cpu_load_pct()


def _spend_current(settings):
    return spend.current(settings)


def _publish_lock(settings):
    """The same-install cross-process publish lock.

    The lock is OS-held (os_file_lock), so a crashed publisher releases it; tests
    replace this seam with a small context manager when they need to observe or
    avoid real locking.
    """
    coll = getattr(settings, "collective", None) or {}
    try:
        timeout = float(coll.get("publish_lock_timeout_s") or PUBLISH_LOCK_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout = PUBLISH_LOCK_TIMEOUT_S
    return os_file_lock.held(Path(settings.state_dir) / PUBLISH_LOCK_FILE, timeout,
                             label="collective status publish lock")


def default_seams() -> SimpleNamespace:
    from agentflow_loop import levels, plugins
    return SimpleNamespace(
        git=_git, task_state=levels._task_state, scan=_scan, last_runs=_last_runs,
        pid_alive=_pid_alive, push=pushing.push, budget_lines=_budget_lines,
        notifier=lambda settings: plugins.build_notifier(settings),
        free_ram=_free_ram_gb, cpu_pct=_cpu_pct, spend_current=_spend_current,
        publish_lock=_publish_lock, gh_token=_gh_token, git_env=_git_env)


def _all_seams(seams) -> SimpleNamespace:
    """The caller's seams over the defaults: levels.default_seams() lacks the collective
    members on a custom build, so anything missing falls back to the real thing."""
    merged = dict(vars(default_seams()))
    if seams is not None:
        merged.update(vars(seams))
    return SimpleNamespace(**merged)


# --- build ---------------------------------------------------------------------


def _levels_last(settings) -> dict:
    """state_dir/levels.json's "last" map: when each level last ran (written by levels.run)."""
    try:
        data = json.loads((settings.state_dir / "levels.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    last = data.get("last") if isinstance(data, dict) else None
    return dict(last) if isinstance(last, dict) else {}


def _last_error(settings, now: datetime) -> str:
    """The last agentflow.log line containing "failed" or "error" in the past hour."""
    try:
        lines = settings.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    cutoff, found = now - timedelta(hours=1), ""
    for line in lines:
        low = line.lower()
        if "failed" not in low and "error" not in low:
            continue
        try:
            stamp = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if stamp >= cutoff:
            found = line
    return found


def _runs_and_queue(settings, seams, now: datetime | None = None,
                    pending: dict | None = None) -> tuple[dict, dict]:
    """Live dispatches this install started, and its queue standing - AgentFlow directives
    by file name, every other repo by count only (C2).

    `pending`, when given, is filled from the same scan with counts of every
    non-protected row in PENDING_LABELS, whoever dispatched it - AgentFlow under
    its own name, every other repo summed under PENDING_OTHER so the document
    still never names one (C2). A peer can tell "down" from "not picking up" (WP4)."""
    runs = {"agentflow": [], "other_count": 0}
    queue = {"agentflow": {label: [] for label in QUEUE_LABELS},
             "other": {label: 0 for label in QUEUE_LABELS}}
    last = seams.last_runs() or {}
    from directive_queue_mcp import scanner
    for d in seams.scan(settings.workspace) or []:
        repo = getattr(d, "repo", "") or ""
        path = getattr(d, "path", None)
        if repo in settings.protected or path is None:
            continue
        label = getattr(d, "queue_label", None)
        if pending is not None and repo and label in PENDING_LABELS:
            key = repo if repo.lower() == "agentflow" else PENDING_OTHER
            counts = pending.setdefault(key, {})
            counts[label] = counts.get(label, 0) + 1
        qname = scanner.queue_name(path)
        rec = last.get((repo.lower(), qname.lower()))
        mine = repo.lower() == "agentflow"
        if rec is None:
            # A directive handed OFF by this install without ever running it
            # (capacity balancing) has no run record - but the receiving
            # install's takeover scans this list for work marked "handoff:",
            # so it still lists under Blocked.
            if mine and label == "Blocked" and _handed_off(d):
                queue["agentflow"][label].append(qname)
            continue                       # nobody here dispatched it: not this install's
        try:
            # record_alive over raw pid_alive: a reused pid number on an old
            # record without proc_started must not list as a live run forever
            # (2026-10-01 ghost-run finding - dead-agents reported 8). The
            # install's own pid_alive seam is the check it delegates to.
            from directive_queue_mcp import runner
            alive = runner.record_alive(rec, seams.pid_alive, now)
        except (TypeError, ValueError):
            alive = False
        if alive:
            if mine:
                # repo/file, not just the name: the peer install sees which
                # directive this install claimed within one heartbeat (C2 scope:
                # other repos stay counts only).
                runs["agentflow"].append({"repo": repo, "file": qname,
                                          "since": rec.get("started"),
                                          "agent": rec.get("agent"),
                                          "lane": rec.get("lane"),
                                          "model": rec.get("model")})
            else:
                runs["other_count"] += 1
        if label in QUEUE_LABELS:
            if mine:
                queue["agentflow"][label].append(qname)
            else:
                queue["other"][label] += 1
    return runs, queue


def _handed_off(d) -> bool:
    """Did this directive's last queue write hand it to a peer? The Blocked +
    'handoff:' note is the record the receiving install's takeover recognises.
    The scan already carries the queue block's log (DirectiveInfo.queue_log)."""
    log = getattr(d, "queue_log", None) or ()
    return bool(log) and "handoff:" in str(log[-1])


def _capacity(settings, now: datetime, seams) -> dict:
    """The capacity block (docs/superpowers/specs/2026-09-23-capacity-sharing.md):
    how much room this install has, as numbers and lane names only - no repo
    names, no paths (C2). Every field comes through seams, and a probe that
    cannot run leaves its field out rather than fabricating a number."""
    coll = getattr(settings, "collective", None) or {}
    measured = balance.local_capacity(settings, now, seams)
    out = {}
    if measured["free_ram_mb"] is not None:
        out["free_ram_mb"] = measured["free_ram_mb"]
    if measured["agents_running"] is not None:
        out["agents_running"] = measured["agents_running"]
    if measured["agents_max"] is not None:
        out["agents_max"] = measured["agents_max"]
    floor_gb = getattr(getattr(settings, "limits", None), "min_free_ram_gb", None)
    if floor_gb is not None:
        try:
            out["min_free_ram_mb"] = int(round(float(floor_gb) * 1024))
        except (TypeError, ValueError):
            pass
    accepts = coll.get("accepts")
    out["accepts"] = ([str(a) for a in accepts]
                      if isinstance(accepts, (list, tuple))
                      else list(balance.DEFAULT_ACCEPTS))
    headroom = balance.budget_headroom(settings, seams)
    if headroom:
        out["budget_headroom"] = headroom
    # A peer may act on this document until it goes stale, so the publish window
    # busy_until covers is the document's own freshness horizon.
    try:
        horizon = timedelta(minutes=float(
            coll.get("stale_minutes") or peers.DEFAULT_STALE_MINUTES))
    except (TypeError, ValueError):
        horizon = timedelta(minutes=peers.DEFAULT_STALE_MINUTES)
    busy = balance.busy_until(settings, now, horizon)
    if busy is not None:
        out["busy_until"] = busy.isoformat()
    notes = coll.get("capacity_notes")
    if notes:
        out["notes"] = str(notes)
    return out


def build(settings, now: datetime | None = None, seams=None) -> dict:
    """The status document: the contract directive B reads."""
    now = now or datetime.now()
    if now.tzinfo is not None:
        # Every stamp this reads (the log, levels.json, the power file) is naive local, as the
        # pulse writes them; an aware now (swarm_status passes one) is made the same local time.
        now = now.astimezone().replace(tzinfo=None)
    seams = _all_seams(seams)
    coll = getattr(settings, "collective", None) or {}
    label = coll.get("label") or settings.name

    head_code, head = seams.git(REPO_ROOT, "rev-parse", "--short", "HEAD")
    behind_code, behind_out = seams.git(REPO_ROOT, "rev-list", "--count", "HEAD..origin/main")
    try:
        behind = int(behind_out.strip()) if behind_code == 0 else None
    except (AttributeError, ValueError):
        behind = None

    last = _levels_last(settings)
    pending: dict = {}
    runs, queue = _runs_and_queue(settings, seams, now, pending)
    rec = power.read(settings, now)
    status_code, status_md = seams.git(REPO_ROOT, "show", "HEAD:STATUS.md")
    inflight = [row for row in news.inflight_rows(status_md if status_code == 0 else "")
                if label.lower() in row.rsplit(" - ", 1)[-1].lower()]

    mode = power.current(settings, now)
    power_doc = {"mode": mode,
                 "until": (rec or {}).get("until"),
                 "set_by": (rec or {}).get("set_by"),
                 "reason": (rec or {}).get("reason"),
                 # The overseer cadence peers and local overseers pace on:
                 # 3 under max, 5 otherwise (power.beat_minutes).
                 "beat_minutes": power.beat_minutes(settings, now)}
    if mode == "adaptive":
        power_doc["effective"] = power.effective_mode(settings, now)

    return {
        "schema_version": status_schema.STATUS_SCHEMA_VERSION,
        "install": settings.name,
        "label": label,
        "updated_at": now.isoformat(),
        "head": head.strip() if head_code == 0 else "",
        "behind": behind,
        "pulse": {level: last.get(level) for level in LEVELS},
        "power": power_doc,
        "servers": {name: seams.task_state(name)
                    for name in getattr(getattr(settings, "pulse", None), "tasks", ())},
        "runs": runs,
        "queue": queue,
        # Counts of rows still waiting, by status: AgentFlow by name, the rest
        # summed (additive; readers that predate it ignore it). Absent on an
        # older publisher = no data.
        "pending": {repo: dict(sorted(c.items())) for repo, c in sorted(pending.items())},
        "focus": _focus_doc(settings, now),
        # The install-knob matrix block (docs/schemas/install-knob-matrix.json):
        # effective values or digests only, and it rides the fingerprint so a
        # knob edit republishes the document on the next build.
        "config": _config_doc(settings),
        "budget": seams.budget_lines(settings) if getattr(settings, "budget", None) else [],
        # This install's OWN local picture only - a peer summing everyone else's
        # peers' aggregates would double-count (work-prioritization spec §6).
        "self_work": _self_work_doc(settings, now),
        "capacity": _capacity(settings, now, seams),
        # Per-agent resource telemetry (Agent_Resource_Tracking item 4): the
        # sampler's live samples and per-kind measured costs. Advisory like
        # capacity - it drifts on every sample, so it rides the fingerprint
        # exclusion below rather than forcing a republish.
        "resources": _resources_doc(settings),
        "inflight": inflight,
        "last_error": _last_error(settings, now),
        "identity": _identity(settings),
    }


def _focus_doc(settings, now) -> dict | None:
    """This install's focus record for the document (`{project, level, until,
    set_by}` or None) - what a peer's [collective] follow_focus adopts
    (hyper-focus spec §2.1). Never breaks the build: an unreadable board or
    state file is None."""
    try:
        from agentflow_loop import focus_state
        return focus_state.published(settings, now)
    except Exception:                                                    # noqa: BLE001
        return None


def _resources_doc(settings) -> dict | None:
    """The sampler's publish block ({agents: live samples, typical: per-kind
    costs}) for the document. Peers read it tolerantly: a block that cannot be
    built is None, not a build failure - the same posture as _focus_doc."""
    try:
        from agentflow_loop import resource_sampler
        limits = getattr(settings, "limits", None)
        return resource_sampler.publish_block(
            settings.state_dir,
            min_samples=getattr(limits, "typical_cost_min_samples",
                                resource_sampler.DEFAULT_MIN_SAMPLES),
            n_runs=getattr(limits, "typical_cost_runs",
                           resource_sampler.DEFAULT_TYPICAL_RUNS))
    except Exception:                                                    # noqa: BLE001
        return None


def _config_doc(settings) -> dict | None:
    """The published config block for the document ({matrix_version, knobs} or
    None) - what a peer's `agentflow doctor` install-config row compares against
    this install. Never breaks the build: an unbuildable block is None, the same
    posture as _focus_doc."""
    try:
        from agentflow_loop import config_matrix
        return config_matrix.build_block(settings)
    except Exception:                                                    # noqa: BLE001
        return None


def _self_work_doc(settings, now) -> dict | None:
    """This install's self-work ledger totals for the document: {self_minutes,
    total_minutes} over [harness].self_work_window_days - what a peer's
    _self_work_hold sums into the harness-wide share. Never breaks the build:
    an unreadable ledger is None, same posture as _focus_doc."""
    try:
        p = self_work.local_picture(settings, now)
    except Exception:                                                    # noqa: BLE001
        return None
    return {"self_minutes": p.self_minutes, "total_minutes": p.total_minutes}


def _identity(settings) -> dict | None:
    """This install's public key (identity step 2), so a peer reading /status or the git
    status document can seal a secret to it. None until `agentflow identity init`."""
    try:
        from directive_queue_mcp import identity
        p = identity.paths(settings.state_dir, settings.name)
        if not p.pub.exists():
            return None
        raw, _ = identity.load_public(p.pub)
        return {"pub": p.pub.read_text(encoding="ascii").strip(),
                "fingerprint": identity.fingerprint(raw)}
    except Exception:                                                    # noqa: BLE001
        return None


# --- publish --------------------------------------------------------------------


def _fingerprint(doc: dict) -> str:
    # capacity drifts continuously (free RAM moves on every build) and so does
    # resources (every sample); a quiet install stays quiet, so the advisory
    # blocks never decide a republish - they ride the next real change or the
    # heartbeat. `pending` (peer-facing counts, Queued included) is advisory too:
    # fingerprinted, every queue edit would push a commit to the shared branch.
    payload = {k: v for k, v in doc.items()
               if k not in ("updated_at", "capacity", "resources", "pending")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    failed = data.get("push_failed")
    return {"fingerprint": data.get("fingerprint"), "published_at": data.get("published_at"),
            "push_failed": dict(failed) if isinstance(failed, dict) else {}}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True, default=str) + "\n")
    os.replace(tmp, path)


def publish_if_changed(settings, now: datetime | None = None, seams=None) -> dict:
    """Commit + push the document when its fingerprint moved or the heartbeat is due."""
    now = now or datetime.now()
    seams = _all_seams(seams)
    coll = getattr(settings, "collective", None) or {}
    doc = build(settings, now, seams)
    problem = status_schema.validate_status(doc)
    if problem:
        tick._log(settings, f"collective: status document invalid, not published - {problem}")
        return {"published": False, "pushed": [], "failed": ["schema: " + problem]}
    fingerprint = _fingerprint(doc)
    path = settings.state_dir / STATE_FILE
    heartbeat = timedelta(minutes=float(coll.get("heartbeat_minutes", HEARTBEAT_DEFAULT_MIN)))

    def due(state: dict) -> bool:
        published_at = _parse_dt(state.get("published_at"))
        return not (state.get("fingerprint") == fingerprint and published_at is not None
                    and now - published_at < heartbeat)

    if not due(_load_state(path)):
        return {"published": False, "pushed": [], "failed": []}

    install = settings.name
    ref = _remote_ref(install)
    git = SimpleNamespace(run=seams.git)
    with ExitStack() as stack:
        try:
            stack.enter_context(seams.publish_lock(settings))
        except OSError as exc:
            tick._log(settings, f"collective: publish lock unavailable: {exc}")
            return {"published": False, "pushed": [], "failed": ["publish lock"]}

        state = _load_state(path)
        if not due(state):
            # The publisher we waited on already wrote this document; a second
            # same-parent commit would be waste and used to be the race's seed.
            return {"published": False, "pushed": [], "failed": []}

        tree = _status_tree(REPO_ROOT, doc, git)
        if not tree or _commit(REPO_ROOT, install, doc, git, tree=tree) is None:
            tick._log(settings, "collective: could not commit status.json")
            return {"published": False, "pushed": [], "failed": [ref]}

        pushed, failed = [], []
        notified, notifier = state["push_failed"], None
        for remote in coll.get("publish_remotes") or []:
            url = remote.get("url") if isinstance(remote, dict) else remote
            gh_user = remote.get("gh_user") if isinstance(remote, dict) else None
            if not url:
                continue
            ok, detail = _push_status_remote(REPO_ROOT, url, gh_user, install,
                                             tree, doc, git, seams.push,
                                             seams.gh_token, git_env=seams.git_env)
            if ok:
                pushed.append(url)
                continue
            failed.append(url)
            tick._log(settings, f"collective: push to {url} failed: {detail}")
            sent = _parse_dt(notified.get(url))
            if sent is None or now - sent >= NOTIFY_GAP:
                if notifier is None:
                    notifier = seams.notifier(settings)
                try:
                    messages.deliver(notifier.notify, Message(
                        sender=messages.sender_of(settings), category="alert",
                        what="the status document could not be published",
                        affects=f"push to {url} failed: {detail}",
                        reply="peers see a stale doc; the next publish retries the push"))
                    notified[url] = now.isoformat()  # marked only once the notify left
                except Exception as exc:
                    tick._log(settings, f"collective: notify failed: {exc}")

        state["fingerprint"] = fingerprint
        state["published_at"] = now.isoformat()
        state["doc"] = doc       # the /collective page shows this install's own last
                               # published document (its headroom line) from here
        state["push_failed"] = notified
        _save_state(path, state)                      # the local commit stands either way
        return {"published": True, "pushed": pushed, "failed": failed}

