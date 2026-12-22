"""The overseer beat: a fifth pulse level that wakes a delegated Devin on a cadence.

An interactive Devin overseer only acts while Robert is driving a session; on
2026-09-22 that meant approvals sat unreachable when the Tower Claude's budget ran
out and dead dispatches went unnoticed. A heartbeat overseer closes the loop:
periodic triage with delegate authority, inside the existing gates.

Two things make a beat an overseer rather than just another dispatch, both
deliberate omissions:

- **No MCP config is written.** `runner.write_mcp_config` is for Claude dispatches;
  a Devin process reads the machine's user-level MCP config, whose directive-queue
  server already carries `DQ_ACTOR=devin-overseer`. A plain `devin` is an overseer
  by default.
- **`AGENTFLOW_DISPATCHED` is not set.** `service.current_actor()` downgrades a
  delegate actor to plain `devin` when that variable is present; the dispatcher
  sets it, the beat must not.

The beat never blocks the minute pulse: the spawn is detached, each beat is a fresh
session (no `--resume`), and a signal check keeps a fast cadence from burning runs
when nothing is waiting.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_loop import brief, context, liveness, spend, tick
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.run_alive import run_alive
from directive_queue_mcp import config as dq_config
from directive_queue_mcp import granted

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
# DETACHED_PROCESS is deliberately absent: it strips the console entirely, and
# devin's agent child then dies with 0xc000013a (console-close) on spawn. A new
# process group still shields the beat from the parent's Ctrl+C.
_DETACH = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0

PID_FILE = "overseer.pid"
EFFECTIVE_PROMPT = "overseer_prompt.effective.md"


def _pidfile(settings) -> Path:
    return settings.state_dir / PID_FILE


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _run_dead(d, deps, pid_alive, now: datetime | None = None, install: str = "") -> bool:
    """A directive In progress whose run is gone died in place.

    For a devin-assigned directive the supervisor's record is the verdict: a run
    it still owns (running, or recoverable with resumes left) is alive even when
    the recorded pid is gone - a resume relaunches on a new pid - and a terminal
    record is dead. No record falls back to the pid check plus silence in every
    log the run could be writing (a resumed run writes <session>-resume*.log,
    not the dispatch log). runner.last_runs keys are lowercase, so the lookup
    lowercases too - a verbatim lookup silently matched nothing on any
    mixed-case name."""
    repo = str(getattr(d, "repo", "") or "")
    path = getattr(d, "path", None)
    from directive_queue_mcp import scanner
    name = scanner.queue_name(path) if path is not None else ""
    try:
        rec = (deps.last_runs() or {}).get((repo.lower(), name.lower()))
    except Exception:
        return False
    # Another install's claim is not ours to call dead: our records only hold our
    # own older runs of it (tick._foreign_claim).
    if tick._foreign_claim(getattr(d, "queue_log", ()) or (), rec, install):
        return False
    # an opencode run keeps the row's devin assignee: its pid is the verdict
    from directive_queue_mcp import runner
    if str(getattr(d, "assigned_to", "") or "").startswith("devin") \
            and (rec or {}).get("agent") not in runner.OPENCODE_AGENTS:
        verdict = liveness.devin_record_verdict(repo, name)
        if verdict is not None:
            return not verdict[0]
        if rec is None:
            return False
        if run_alive(rec, pid_check=pid_alive):
            return False
        return not liveness.recently_active(rec.get("log"), repo, name,
                                            now or datetime.now(), tick.RUN_SILENT_MIN)
    return rec is not None and not run_alive(rec, pid_check=pid_alive)


def _row(d) -> dict:
    """The fields a beat's decision turns on - and nothing else. Status-log text,
    notes, titles and timestamps stay out, so bookkeeping edits never read as change."""
    path = getattr(d, "path", None)
    if path is not None:
        from directive_queue_mcp import scanner
        qname = scanner.queue_name(path)
    else:
        qname = ""
    return {"repo": str(getattr(d, "repo", "") or ""),
            "file": qname,
            "status": (getattr(d, "queue_label", "") or "").strip(),
            "assigned_to": str(getattr(d, "assigned_to", "") or "").strip().lower(),
            "branch": str(getattr(d, "branch", "") or "")}


def _fingerprint(rows) -> str:
    """Stable identity of a set of rows by (repo, file, status, assignee, branch),
    sorted. Same set -> same string, whatever order the scan produced."""
    keys = sorted((r.get("repo", ""), r.get("file", ""), r.get("status", ""),
                   r.get("assigned_to", ""), r.get("branch", "") or "") for r in rows)
    return hashlib.sha256(repr(keys).encode("utf-8")).hexdigest()[:16]


def _delegate_on(settings) -> bool:
    return bool((getattr(settings, "queue", None) or {}).get("delegate"))


def _held(d, unmet) -> bool:
    """Does a `Depends on` gate still hold this directive? Unknown counts as held."""
    if not (getattr(d, "depends_on", None) or ()) or unmet is None:
        return False
    try:
        from directive_queue_mcp import scanner
        return bool(unmet(getattr(d, "repo", ""), scanner.queue_name(d.path)))
    except Exception:
        return True


def actionable(settings, directives, unmet=None) -> list[dict]:
    """The decision rows a beat can actually move under delegate authority.

    - Queued: approvable when the install opted in (`[queue] delegate = true`), the
      row names an assignee `approve` accepts, and no dependency gate holds it.
    - Blocked with a branch: Blocked -> Review is open to any actor, so a beat can
      put finished work back up. A delegate may not requeue (Blocked -> Queued is
      Robert's or the tick's one auto-retry), so a Blocked row with no branch is his.
    - Review: never. Merge and Done are Robert's; the beat is not granted mark_done.
    Rows assigned to robert and Drafts are never beat material.
    """
    from directive_queue_mcp import queue_block as qb
    out = []
    for d in directives:
        if getattr(d, "path", None) is None:
            continue
        row = _row(d)
        if row["assigned_to"] == "robert":
            continue
        if row["status"] == "Queued":
            if (_delegate_on(settings) and row["assigned_to"] in qb.ASSIGNEES
                    and not _held(d, unmet)):
                out.append(row)
        elif row["status"] == "Blocked" and row["branch"] and row["branch"] != "-":
            out.append(row)
    return out


def review_waiting(directives) -> list[dict]:
    """Review rows: finished work waiting on Robert's merge. Attention material."""
    return [_row(d) for d in directives
            if getattr(d, "path", None) is not None
            and (getattr(d, "queue_label", "") or "").strip() == "Review"]


def signal(settings, seams) -> dict | None:
    """What a beat could act on, or None when the queue cannot be read.

    {"actionable": rows, "dead": rows, "awaiting": int, "review": rows,
     "reason": str | None, "fingerprint": str | None}

    At a 5-minute cadence an unconditional spawn would burn hundreds of Devin runs a
    day, and even a signal of "something is waiting" burned one every beat on a
    standing Review backlog only Robert can clear (2026-09-24 22:41: 23 items). So
    the signal is the *actionable* set - dead dispatches plus `actionable()` - and
    `reason` is None when that set is empty. `awaiting` counts the decisions left
    to Robert so a beat can still say so; the fingerprint hashes only the
    actionable set, so churn on anything else never defeats `beat`'s dedup.
    """
    try:
        deps = seams.deps(settings)
        directives = deps.directives()
    except Exception:
        return None
    from agentflow_loop import decisions
    unmet = getattr(deps, "unmet", None)
    act = actionable(settings, directives, unmet)
    dead = [_row(d) for d in directives
            if (getattr(d, "queue_label", "") or "") == "In progress"
            and _run_dead(d, deps, deps.pid_alive, install=getattr(settings, "name", ""))]
    moved = {(r["repo"], r["file"]) for r in act}
    awaiting = sum(1 for w in decisions.pending(directives, unmet=unmet)
                   if (w.get("repo", ""), w.get("file", "")) not in moved)
    parts = []
    if dead:
        parts.append(f"{len(dead)} dispatched run(s) died in place")
    if act:
        parts.append(f"{len(act)} decision(s) waiting on a delegate move")
    reason = None
    if parts:
        if awaiting:
            parts.append(f"{awaiting} await Robert")
        reason = "; ".join(parts)
    return {"actionable": act, "dead": dead, "awaiting": awaiting,
            "review": review_waiting(directives), "reason": reason,
            "fingerprint": _fingerprint(act + dead) if parts else None}


# --- pace: the beat's own state under levels.json "overseer" -------------------


def _pace(state: dict, now: datetime) -> dict:
    """state["overseer"], with the day's beat count reset at local midnight and
    the hour's beat times trimmed to the last 60 minutes."""
    ov = state.get("overseer")
    if not isinstance(ov, dict):
        ov = state["overseer"] = {}
    today = now.date().isoformat()
    if ov.get("day") != today:
        ov["day"], ov["beats_today"] = today, 0
    recent = []
    for t in ov.get("hour_beats") or []:
        try:
            if now - datetime.fromisoformat(t) < timedelta(hours=1):
                recent.append(t)
        except (TypeError, ValueError):
            continue
    ov["hour_beats"] = recent
    return ov


def _quiet(ov: dict) -> None:
    ov["escalate"] = False
    ov["quiet_streak"] = int(ov.get("quiet_streak") or 0) + 1


def cadence(settings, state: dict) -> tuple[float, float]:
    """The overseer level's next-check interval, in minutes.

    Right after a beat that spawned: `overseer_escalate_minutes` - a beat that acted
    changes the set, and the follow-through should not wait half an hour. After
    `overseer_quiet_threshold` quiet checks in a row: `overseer_quiet_minutes`.
    Otherwise the `overseer_minutes` baseline. The sensor itself (the flow level)
    keeps its own 5-minute cadence; this only paces the level that can spend a run.
    """
    p = settings.pulse
    ov = state.get("overseer") if isinstance(state.get("overseer"), dict) else {}
    if ov.get("escalate"):
        return (p.overseer_escalate_minutes, p.overseer_escalate_minutes)
    if int(ov.get("quiet_streak") or 0) >= p.overseer_quiet_threshold:
        return (p.overseer_quiet_minutes, p.overseer_quiet_minutes)
    return p.overseer_minutes


def review_nudge(settings, state: dict, directives, notify_fn, digest_sent: bool = False) -> dict:
    """The Review backlog, told to Robert once per change of the set - never per beat.

    Rides the attention level's notify seam. When the attention digest went out in
    the same pass it already lists these rows, so the set is recorded as told
    without a second message.
    """
    from agentflow_loop import messages
    from agentflow_loop.messages import Message
    rows = review_waiting(directives)
    ov = state.get("overseer")
    if not isinstance(ov, dict):
        ov = state["overseer"] = {}
    fp = _fingerprint(rows) if rows else ""
    if fp == (ov.get("review_fp") or ""):
        return {"review": len(rows), "nudged": False}
    if not rows or digest_sent:
        ov["review_fp"] = fp
        return {"review": len(rows), "nudged": False}
    listed = [f"{r['repo']}/{r['file']}" for r in sorted(rows, key=lambda r: (r["repo"], r["file"]))]
    more = len(listed) - 10
    result = messages.deliver(notify_fn, Message(
        sender=messages.sender_of(settings), category="fyi",
        what=f"{len(rows)} await your merge",
        affects="\n".join(listed[:10] + ([f"... and {more} more"] if more > 0 else [])),
        reply="the overseer beat leaves Review alone - merge, then mark Done"))
    if result == "sent":
        ov["review_fp"] = fp
    return {"review": len(rows), "nudged": result == "sent"}


def _write_prompt(settings, reason: str) -> Path:
    """The standing triage prompt, with the shared brief prepended (each beat is a
    fresh session - the brief is its continuity) and the beat's signal appended."""
    parts = []
    try:
        bp = brief.for_prompt(settings.brief_file)
    except Exception:
        bp = ""
    if bp:
        parts.append(bp)
    standing = Path(settings.pulse.overseer_prompt)
    if not standing.is_absolute():
        standing = REPO_ROOT / standing
    try:
        parts.append(standing.read_text(encoding="utf-8"))
    except OSError:
        parts.append("You are the overseer beat. Triage decisions, dead dispatches and "
                     "remote drift within delegate authority; never mark Done, never merge.")
    parts.append(granted.granted_surface(list(dq_config.load_devin_rules()[0]) + list(_overseer_allow(settings))))
    parts.append(f"Signal for this beat: {reason}\n")
    out = settings.state_dir / EFFECTIVE_PROMPT
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n\n".join(p.strip() for p in parts if p.strip()), encoding="utf-8")
    return out


def beat(settings, state: dict, now: datetime, seams, budget=None) -> dict:
    """One overseer beat. Returns {"spawned": bool, "reason": str}.

    Skips - with a reason and no notification - when the devin budget is paused, when
    the previous beat is still alive, when nothing is beat-actionable (a Review
    backlog is Robert's, told by the attention level), when the actionable set is
    the same one the last spawned beat already triaged, or when the daily/hourly
    beat cap is reached. Quiet checks count toward the backoff `cadence` reads;
    a spawn arms the escalated follow-up. `tick.budget_gates` is reused for the
    budget read (same package, no cycle); its notify is swallowed because the
    attention level already owns talking to Robert.
    """
    if budget is not None and budget.over():
        return {"spawned": False, "reason": "level budget spent", "overrun": "beat gates"}
    ov = _pace(state, now)
    try:
        _, devin_ok = tick.budget_gates(settings, now, lambda *a, **k: "noted")
    except Exception:
        devin_ok = True                     # an unreadable budget never stops the loop
    try:
        # The beat spawns on the account default model - that is PAID, so it
        # keeps gating on the paid verdict even while free_ok opens the
        # swe-2-* dispatch lane for the queue.
        paid_ok = bool(spend.verdict(
            spend.current(settings), "devin").get("ok", True))
    except Exception:
        paid_ok = True                      # same fail-open posture
    if not devin_ok or not paid_ok:
        return {"spawned": False, "reason": "devin budget is paused"}

    pid = _read_pid(_pidfile(settings))
    if pid is not None and seams.pid_alive(pid):
        return {"spawned": False, "reason": f"previous beat still running (pid {pid})"}

    sig = signal(settings, seams)
    if sig is None or sig["reason"] is None:
        _quiet(ov)
        waiting = f" ({sig['awaiting']} await Robert)" if sig and sig["awaiting"] else ""
        return {"spawned": False, "reason": f"quiet - nothing actionable{waiting}"}
    reason, fingerprint = sig["reason"], sig["fingerprint"]
    if fingerprint == ov.get("fingerprint"):
        _quiet(ov)
        return {"spawned": False, "reason": "unchanged since last beat"}

    p = settings.pulse
    if int(ov.get("beats_today") or 0) >= p.overseer_max_beats_per_day:
        _quiet(ov)
        return {"spawned": False, "reason": f"daily beat cap reached ({p.overseer_max_beats_per_day})"}
    if len(ov["hour_beats"]) >= p.overseer_max_beats_per_hour:
        return {"spawned": False, "reason": f"hourly beat cap reached ({p.overseer_max_beats_per_hour})"}

    prompt = _write_prompt(settings, reason)
    out = dict(seams.spawn_overseer(settings, prompt, reason) or {})
    out.setdefault("spawned", True)
    out["reason"] = reason
    if out["spawned"]:
        ov.update(fingerprint=fingerprint, escalate=True, quiet_streak=0,
                  last_beat=now.isoformat(),
                  beats_today=int(ov.get("beats_today") or 0) + 1)
        ov["hour_beats"].append(now.isoformat())
        # The devin launcher takes no --max-turns; the context cap is reported,
        # not enforced (Context_Subagent_Caps_Directive: a bound, not a kill switch).
        cap = context.subagent_turns(settings)
        tick._log(settings, f"overseer beat {ov['beats_today']}/{p.overseer_max_beats_per_day} "
                            f"today, fingerprint {fingerprint}: {reason} "
                            f"(context cap {cap} turns - reported, not enforced)")
    return out


# The shared devin_rules.json stays narrow for code-writing dispatches; a triage
# beat needs the queue's full read/route surface (everything except mark_done -
# that stays Robert's by rule AND by permission) plus the read-only agentflow
# commands. Keeping these grants here means tightening the dispatch set never
# quietly breaks the beat.
OVERSEER_EXTRA_ALLOW = (
    "mcp__directive-queue__whoami",
    "mcp__directive-queue__list_pending_directives",
    "mcp__directive-queue__scan_workspace_directives",
    "mcp__directive-queue__approve_directive",
    "mcp__directive-queue__dispatch_directive",
    "Exec(uv run agentflow)",
    # Git reads beats reach for when triaging "did that branch land" - push/add/
    # commit/fetch are already in the shared tier.
    "Exec(git branch)",
    "Exec(git merge-base)",
    "Exec(git ls-remote)",
)


def _overseer_allow(settings) -> list[str]:
    """The static tier plus reads on the install's own state - a beat tails dead
    dispatch logs and its own files, all outside the repo checkout."""
    extra = list(OVERSEER_EXTRA_ALLOW)
    for d in (settings.state_dir, settings.dispatch_logs):
        extra += [f"Read({d})", f"Read({d}/**)"]
    # Dispatch worktrees sit outside the checkout; a beat triaging "did the
    # branch land" reads files there. Read-only - `git -C` stays ungranted on
    # purpose, since it would reach protected repos' checkouts too.
    extra += [f"Read({d})" for d in REPO_ROOT.parent.glob(".worktrees/*")]
    extra.append(f"Read({REPO_ROOT.parent / '.worktrees'}/**)")
    return extra


def _overseer_config(settings) -> Path:
    """write_devin_config output plus the overseer-only allow tier."""
    import json

    from directive_queue_mcp import runner
    cfg = runner.write_devin_config(settings.state_dir / "overseer" / "devin-config.json")
    try:
        payload = json.loads(cfg.read_text(encoding="utf-8"))
        allow = payload["permissions"]["allow"]
        allow += [r for r in _overseer_allow(settings) if r not in allow]
        cfg.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError):
        pass                            # the base config still stands
    return cfg


def spawn_overseer(settings, prompt_path: Path, reason: str = "") -> dict:
    """The default spawn: `devin -p` detached and hidden, fresh session (no resume),
    overseer permissions config, logging under dispatch_logs. The environment is the
    dispatch-clean one minus AGENTFLOW_DISPATCHED - see the module docstring."""
    from directive_queue_mcp import runner
    cfg = _overseer_config(settings)
    log_path = Path(settings.dispatch_logs) / f"overseer_{datetime.now():%Y%m%d-%H%M%S}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    argv = [settings.devin_cli, "--permission-mode", "auto",
            "--respect-workspace-trust", "false",
            "--config", str(cfg), "--prompt-file", str(prompt_path), "-p"]
    env = runner.clean_env()
    env.pop("AGENTFLOW_DISPATCHED", None)
    # Beats died retrying `agentflow status` behind an $env:PYTHONIOENCODING prefix,
    # which no allow rule can grant - set it here so the CLI never cp1252-crashes.
    env["PYTHONIOENCODING"] = "utf-8"
    # The beat reads and answers its mail as devin-overseer (the mailbox is the default
    # channel for every agent); nothing is added when the install has no [mailbox].
    from directive_queue_mcp import mailbox_client
    env.update(mailbox_client.run_env("devin-overseer"))
    # Its own name for every CLI call it makes too, not just its MCP server's: the CLI's
    # --as default reads DQ_ACTOR (service.cli_actor), and without it the overseer's
    # `agentflow` commands acted as robert-claude-<install> (2026-09-24, Tower).
    env["DQ_ACTOR"] = "devin-overseer"
    with open(log_path, "w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(argv, cwd=str(REPO_ROOT), stdout=log_file,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                env=env, creationflags=_NO_WINDOW | _DETACH,
                                startupinfo=runner.hidden_startupinfo())
    _pidfile(settings).write_text(str(proc.pid), encoding="utf-8")
    return {"spawned": True, "pid": proc.pid, "log": str(log_path)}
