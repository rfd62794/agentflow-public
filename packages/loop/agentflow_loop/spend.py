"""Budget glue: build the install's budget picture, gate unattended work on it, announce changes.

The measuring lives in agentflow_budget; this module only knows where an install keeps things.
Only the unattended loop is gated (spec B2): chat answers Robert asked for, and his own
sessions, are measured and never stopped.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import devin_meter, messages, power
from agentflow_loop.messages import Message
from agentflow_loop.spend_free import _free_lane_row
# The agent-totals rollup views (inputs, budgets/accrued/remaining, anomalies,
# rollup_picture, the tree/directives/types/remaining text views) live in
# spend_rollup.py (split when this file reached the size ratchet); the names
# are re-imported here so spend.rollup_inputs/spend._inputs/spend.rollup_picture
# and friends keep working for callers and monkeypatching tests.
from agentflow_loop.spend_rollup import (
    TREE_SPANS, accrued, anomaly_rows, budgets, directives_text,
    remaining_lines, remaining_text, rollup_inputs, rollup_picture, tree_text,
    types_text, _devin_credits, _devin_runs, _directive_index, _inputs,
    _prices, _resolve_work, _scorecard_inputs, _workspace_index)

STATUS_MAX_AGE = timedelta(minutes=5)
OBSERVED_CAPACITY_TTL = timedelta(days=7)
# The dispatch path's picture bound (Dispatch_Per_Row_Cost): a picture inside
# this age answers the admission gates directly instead of costing an inline
# refresh (~10 min of core per row, py-spy 2026-11-23). Configurable through
# [budget] dispatch_picture_max_age_minutes; NOT the 60 the review warned
# against - past it the picture is "no measurement", never silently trusted.
DISPATCH_MAX_AGE = timedelta(minutes=15)


def _path(value) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(value))))


def observed_capacity(settings, now: datetime | None = None,
                      pool: str = "devin") -> dict | None:
    """The pool's day capacity a real billing Limit revealed, while it is fresh.

    The tick writes {at, minutes, runs} to state.json's observed_capacity when
    the budget reader reports a devin Limit: the day's consumption at that
    moment IS the true ceiling. pool="claude" reads observed_capacity_claude
    instead - the wake ledger's minutes at a claude limit. It applies for a
    week after the hit - a clean week with no new limit lets it decay back to
    the configured ceilings.
    """
    try:
        from agentflow_loop import state as st
        state = st.load(settings.state_file)
        raw = state.observed_capacity if pool == "devin" \
            else state.observed_capacity_claude
    except Exception:                                        # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    try:
        at = datetime.fromisoformat(str(raw["at"]))
    except (KeyError, TypeError, ValueError):
        return None
    now = now or datetime.now().astimezone()
    try:
        age = now - at
    except TypeError:                  # one side aware, one naive: compare naive local
        age = now.replace(tzinfo=None) - at.replace(tzinfo=None)
    return None if age > OBSERVED_CAPACITY_TTL else raw


def cfg(settings) -> dict:
    b = settings.budget or {}
    db = _path(b.get("openclaw_db", "~/.openclaw/watchdog/modelcatalog.db"))
    # Budget gating is on by default: an absent [budget] section applies the example
    # file's ceilings, not no ceilings. Only `enabled = false` turns gating off.
    enabled = bool(b.get("enabled", True))
    if enabled:
        # Robert 2026-09-24: "Devin daily limits need to be far higher, we can start at 50"
        # (runs; minutes keep the old 30-min-per-run ratio so they do not bind first).
        ceilings = {"max_runs_per_day": b.get("max_runs_per_day", 50),
                    "max_minutes_per_day": b.get("max_minutes_per_day", 1500),
                    "max_runs_per_week": b.get("max_runs_per_week"),
                    "max_minutes_per_week": b.get("max_minutes_per_week"),
                    # Spend_Ceiling metered gates; a stale devin-usage.jsonl
                    # line falls back to the run/minute ceilings above.
                    "max_credits_per_day": b.get("max_credits_per_day"),
                    "max_credits_per_week": b.get("max_credits_per_week")}
        obs = observed_capacity(settings)
        # Calibration only trusts a genuine devin_sessions read (role=error, or a
        # role=system notice whose phrase leads the message) - never a bare run-log
        # tail match (devin.py's Limits carry source="") and never an unvalidated
        # record already sitting in state.json from before this check existed
        # (2026-09-25: a continuation-summary false positive tightened
        # max_runs_per_day to 22 for a week; see Why this exists).
        genuine = bool(obs) and obs.get("source") in ("error", "runtime")
        tightened = False
        if genuine:
            # Self-calibration: effective ceilings are min(configured, observed) - this
            # only ever tightens, never loosens past the install's configured numbers.
            for key, field in (("max_minutes_per_day", "minutes"), ("max_runs_per_day", "runs")):
                seen = obs.get(field)
                if seen is not None:
                    cur = ceilings.get(key)
                    new = seen if cur is None else min(cur, seen)
                    if new != cur:
                        tightened = True
                    ceilings[key] = new
        claude_reserve = float(b.get("claude_reserve", 0.7))
    else:
        # Opt-out: exactly the pre-flip absent-config shape - no ceilings at all,
        # and a reserve pct cannot realistically reach (policy.claude stays a float).
        ceilings = {k: None for k in ("max_runs_per_day", "max_minutes_per_day",
                                      "max_runs_per_week", "max_minutes_per_week",
                                      "max_credits_per_day", "max_credits_per_week")}
        claude_reserve = 1.0
        tightened = False
    # The power mode's overlay only ever tightens the configured budget -
    # and every ceiling it tightened is attributed, so a pause reason can name
    # `power mode 'low'` instead of reading like provider quota (laptop #1479:
    # "max_runs_per_day reached (9/0)" sent triage hunting a quota that was
    # really the overlay's deliberate zero).
    ceiling_sources = {}
    ov = power.overlay(settings)
    if ov.max_runs_per_day is not None:
        cur = ceilings.get("max_runs_per_day")
        if cur is None or cur > ov.max_runs_per_day:
            ceilings["max_runs_per_day"] = ov.max_runs_per_day
            # adaptive names its band: "power mode 'adaptive(low)'", not 'adaptive'
            ceiling_sources["max_runs_per_day"] = power.mode_label(settings)
    if ov.claude_reserve is not None:
        claude_reserve = ov.claude_reserve
    out = {
        "install": settings.name,              # the loop:<install>:<task> work bucket
        "claude_roots": [_path(p) for p in b.get("claude_roots", ["~/.claude/projects"])],
        "claude_reserve": claude_reserve,
        "weekly_reserve": float(b.get("weekly_reserve", 0.8)),
        "opus_ceiling": float(b.get("opus_ceiling", 0.6)),
        "claude_default_capacity": b.get("claude_default_capacity"),
        "weights": b.get("weights") or None,
        "plan_usage_file": settings.state_dir / "plan-usage.jsonl",
        "devin_runs_file": settings.dispatch_logs / "runs.jsonl",
        "devin_usage_file": settings.state_dir / "devin-usage.jsonl",
        "lane_blocks_dir": settings.state_dir,
        "devin_ceilings": ceilings,
        "devin_ceiling_sources": ceiling_sources,
        "devin_quota_reserve": float(b.get("devin_quota_reserve", 0.8)) if enabled else 1.0,
        "devin_free_models": devin_meter.free_patterns(b),   # [] restores the model-blind pause
        "devin_calibrated": tightened,
        "openclaw_db": db if db.exists() else None,
    }
    sessions_db = devin_meter.sessions_db(b)
    if sessions_db is not None:
        out["devin_sessions_db"] = sessions_db
    return out


def _seams() -> SimpleNamespace:
    from directive_queue_mcp import runner

    def log_mtime(log):
        try:
            return datetime.fromtimestamp(Path(log).stat().st_mtime).astimezone()
        except (OSError, TypeError, ValueError):
            return None

    def read_tail(log):
        try:
            with open(log, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 2000))
                return handle.read().decode("utf-8", errors="replace")
        except (OSError, TypeError, ValueError):
            return ""

    def pid_alive(pid):
        try:
            return runner.pid_alive(int(pid))
        except (TypeError, ValueError):
            return False

    return SimpleNamespace(pid_alive=pid_alive, log_mtime=log_mtime,
                           read_tail=read_tail, devin_quota=devin_meter.quota)


def status_file(settings) -> Path:
    return settings.state_dir / "budget-status.json"


def refresh(settings, now: datetime | None = None, *, seams=None) -> dict:
    """Scan every source, save the state, write budget-status.json and return the picture."""
    from agentflow_budget import context, report, store
    now = now or datetime.now().astimezone()
    seams = seams or _seams()
    devin_meter.snapshot(settings, now, seams)
    state_path = settings.state_dir / "budget.json"
    state = store.load(state_path)
    picture = report.build(cfg(settings), state, now, seams)
    free_row = _free_lane_row(settings)   # the free lane's own counters, its own row
    if free_row:
        picture["agents"].append(free_row)
    store.save(state_path, state)
    try:
        # The statusline ctx block and the prompt-hook nudge read this small
        # sidecar, never the multi-MB ledger itself.
        context.write_latest(settings.state_dir / context.LATEST_NAME, state)
    except Exception:                                        # noqa: BLE001
        pass
    try:
        picture["rollup"] = rollup_picture(settings, now, seams=seams)
    except Exception as exc:                                 # noqa: BLE001
        # The totals are a view; a bad input must never cost the pause picture.
        picture["rollup"] = {"error": str(exc)}
    try:
        # Per-agent resource telemetry beside the budget picture
        # (Agent_Resource_Tracking item 4) - additive; readers that predate it
        # simply never look.
        from agentflow_loop import resource_sampler
        limits = getattr(settings, "limits", None)
        picture["resources"] = resource_sampler.publish_block(
            settings.state_dir,
            min_samples=getattr(limits, "typical_cost_min_samples",
                                resource_sampler.DEFAULT_MIN_SAMPLES),
            n_runs=getattr(limits, "typical_cost_runs",
                           resource_sampler.DEFAULT_TYPICAL_RUNS))
    except Exception:                                        # noqa: BLE001
        pass
    status_file(settings).parent.mkdir(parents=True, exist_ok=True)
    store.save(status_file(settings), picture)
    return picture


def cached(settings, now: datetime | None = None) -> dict | None:
    """The saved picture while it is fresh - a read, never a refresh.

    For readers that must not write (health): refresh() appends
    devin-usage.jsonl, rewrites budget.json/budget-status.json and republishes
    the resource block. None when the file is missing, unreadable or older
    than STATUS_MAX_AGE."""
    now = now or datetime.now().astimezone()
    try:
        picture = json.loads(status_file(settings).read_text(encoding="utf-8"))
        made = datetime.fromisoformat(picture["generated_at"])
        return picture if now - made < STATUS_MAX_AGE else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _written_by_current_code(picture: dict) -> bool:
    """The picture's `code` stamp matches the pause-rule code on disk now.

    2026-12-03 11:57: `agentflow budget` served "Claude: PAUSED - window ~238%
    used" from a picture a long-running process wrote with pre-#1248 policy
    still in memory (a `pulse --serve` from the day before; a tick that
    imported while the live checkout sat mid-rebase on the fork, which
    lacked #1248). A missing stamp is older code by construction.

    A stamp matching THIS process's own loaded code also passes: recomputing
    with the same code would change nothing and only rescan every call."""
    from agentflow_budget import code_version
    code = picture.get("code")
    return bool(code) and code in (code_version.on_disk(), code_version.LOADED)


def current(settings, now: datetime | None = None, *, seams=None) -> dict:
    """The latest picture, refreshed when older than a few minutes - or when
    another process wrote it with different pause-rule code than the files on
    disk now (_written_by_current_code): its verdicts are that code's."""
    now = now or datetime.now().astimezone()
    picture = cached(settings, now)
    if picture is not None and _written_by_current_code(picture):
        return picture
    return refresh(settings, now, seams=seams)


def _dispatch_max_age(settings) -> timedelta:
    """[budget] dispatch_picture_max_age_minutes, defaulting to DISPATCH_MAX_AGE."""
    try:
        minutes = float((getattr(settings, "budget", None) or {}).get(
            "dispatch_picture_max_age_minutes", DISPATCH_MAX_AGE.total_seconds() / 60))
        return timedelta(minutes=max(0.0, minutes))
    except (TypeError, ValueError):
        return DISPATCH_MAX_AGE


def latest(settings, now: datetime | None = None, *, max_age=None) -> dict | None:
    """The saved picture for the dispatch path: a read, never a refresh.

    Only the pulse budget step and explicit `agentflow spend` commands refresh
    now; every admission/dispatch caller reads this. None on a missing,
    unreadable or older-than-`max_age` picture - the callers' shared
    "no measurement" answer, which the gates degrade to allowed (the same
    never-pause-on-a-gap posture verdict() takes). `max_age` defaults to
    [budget] dispatch_picture_max_age_minutes, then DISPATCH_MAX_AGE (15 min).

    Stale-picture safety (review finding 2026-11-23): a picture inside the
    bound must not hide a limit the pulse recorded after it was generated.
    The tick persists limit hits in state.json's observed_capacity* records,
    stamped when the limit fired - one newer than the picture marks that lane
    paused (a hold) regardless of what the stale row says."""
    now = now or datetime.now().astimezone()
    bound = max_age if max_age is not None else _dispatch_max_age(settings)
    try:
        picture = json.loads(status_file(settings).read_text(encoding="utf-8"))
        made = datetime.fromisoformat(picture["generated_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        stale = now - made >= bound
    except TypeError:                    # one side aware, one naive: compare naive
        stale = now.replace(tzinfo=None) - made.replace(tzinfo=None) >= bound
    if stale:
        return None
    for pool, lane in (("devin", "devin"), ("claude", "claude")):
        obs = observed_capacity(settings, now, pool)
        if not obs:
            continue
        try:
            at = datetime.fromisoformat(str(obs["at"]))
            try:
                newer = at > made
            except TypeError:
                newer = at.replace(tzinfo=None) > made.replace(tzinfo=None)
        except (KeyError, TypeError, ValueError):
            continue
        if not newer:
            continue
        row = next((r for r in picture.get("agents") or []
                    if isinstance(r, dict) and r.get("agent") == lane), None)
        if row is None:
            row = {"agent": lane}
            picture.setdefault("agents", []).append(row)
        # A picture generated before this hit cannot already say the pause.
        row.update(ok=False,
                   reason=f"{lane} limit hit recorded after this picture was generated",
                   back_at=None)
    return picture


def verdict(picture: dict, agent: str) -> dict:
    """The agent's row; an agent the picture does not know is allowed (never pause on a gap)."""
    for row in picture.get("agents", []):
        if row.get("agent") == agent:
            return row
    return {"agent": agent, "ok": True, "reason": "not tracked", "back_at": None}


def announce(settings, picture: dict, notify_fn) -> list[str]:
    """One message when an agent pauses and one when it is back; never the same one twice."""
    path = settings.state_dir / "budget-announced.json"
    try:
        last = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {}
    sent = []
    for row in picture.get("agents", []):
        agent, ok = row.get("agent"), bool(row.get("ok", True))
        # First sighting: say nothing when all is well, but a pause is news even the first time.
        if last.get(agent, True) == ok:
            last[agent] = ok
            continue
        back = _clock(row.get("back_at"))
        if ok:
            msg = Message(sender=messages.sender_of(settings), category="fyi",
                          what=f"{agent.capitalize()} is back",
                          affects="unattended work resumes")
        elif agent == "devin" and row.get("free_ok") and not row.get("free_blocked"):
            msg = devin_meter.paid_pause_message(settings, row)
        else:
            msg = Message(sender=messages.sender_of(settings), category="alert",
                          what=f"{agent.capitalize()} paused: {row.get('reason', '')}",
                          affects=f"unattended {agent} work waits"
                                  + (f"; back at {back}" if back else ""),
                          reply="it resumes itself when the budget window resets")
        messages.deliver(notify_fn, msg)
        sent.append(messages.render(msg))
        last[agent] = ok
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(last), encoding="utf-8")
    return sent


def clear_observed(settings) -> str:
    """`agentflow budget clear-observed`: drop a stuck self-calibration record.

    So a false limit's day-capacity reading never again has to be cleared by
    hand-editing state.json (2026-09-25: Robert did exactly that after a
    continuation-summary node was misread as a real Devin limit and kept
    max_runs_per_day tightened to 22 for a week)."""
    from agentflow_loop import state as st
    state = st.load(settings.state_file)
    had = {pool: rec for pool, rec in (("devin", state.observed_capacity),
                                     ("claude", state.observed_capacity_claude)) if rec}
    if not had:
        return "budget: no observed_capacity to clear"
    state.observed_capacity = {}
    state.observed_capacity_claude = {}
    st.save(state, settings.state_file)
    line = f"budget: cleared observed_capacity {had}"
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    with open(settings.log_file, "a", encoding="utf-8") as handle:
        handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
    return line


def plan_notices(settings, picture: dict, notify_fn) -> list[str]:
    """The L8 one-each-per-window notices at 50% and 80% of the 7-day window.

    Deduped on (threshold, resets_at) in the same budget-announced.json file as
    the pause/resume notices, so a window that rolled over can notify again and
    one that hasn't never repeats."""
    row = next((a for a in (picture or {}).get("agents", [])
                if a.get("agent") == "claude"), None) or {}
    week = (row.get("ledgers") or {}).get("seven_day") or {}
    pct = week.get("pct")
    if pct is None:
        return []
    resets = str(week.get("resets_at") or "?")
    path = settings.state_dir / "budget-announced.json"
    try:
        last = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = {}
    marks = last.setdefault("plan_notices", {})
    if not isinstance(marks, dict):
        marks = last["plan_notices"] = {}
    tops = ", ".join(f"{s.get('session_id', '?')[:8]} {round(s.get('share', 0) * 100)}%"
                     for s in week.get("top_sessions") or [])
    sent = []
    for thr in (0.5, 0.8):
        key = f"{thr:g}"
        if pct >= thr * 100 and marks.get(key) != resets:
            text = (f"Claude 7-day window at {pct:.0f}%"
                    + (f" - resets {_clock(resets)}" if resets != "?" else "")
                    + (f"; top sessions: {tops}" if tops else ""))
            notify_fn(text)
            sent.append(text)
            marks[key] = resets
    if sent:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(last), encoding="utf-8")
    return sent


def _clock(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    today = datetime.now().astimezone().date()
    return when.strftime("%H:%M") if when.date() == today else when.strftime("%a %d %b %H:%M")


def text(settings, now: datetime | None = None) -> str:
    from agentflow_budget import report
    picture = current(settings, now)
    text = report.render_text(picture)
    remaining = (picture.get("rollup") or {}).get("remaining") or []
    return "\n".join([text, "remaining budgets:", *remaining]) if remaining else text


def sessions_text(settings, span: str = "24h", now: datetime | None = None) -> str:
    """`agentflow budget sessions [24h|7d]`: refresh, then roll sessions up."""
    from agentflow_budget import report, store
    now = now or datetime.now().astimezone()
    state_path = settings.state_dir / "budget.json"
    refresh(settings, now)
    state = store.load(state_path)
    return report.render_sessions(report.sessions(state, now, span), span)


def _agent_registry(settings) -> dict:
    """agents.jsonl: {agent id: spawn record}; a beat's record is keyed by its
    transcript's session id, which is how `budget context` labels it."""
    try:
        from directive_queue_mcp import ids
        return ids.registry(settings.state_dir)
    except Exception:                                        # noqa: BLE001
        return {}


def context_text(settings, *, session: str | None = None, smart: bool = False,
                 as_json: bool = False, now: datetime | None = None) -> str:
    """`agentflow budget context [--session <id>] [--smart] [--json]`: the context
    ledger - per-session turns' context totals from the transcripts (3.1)."""
    from agentflow_budget import context, store
    now = now or datetime.now().astimezone()
    refresh(settings, now)
    state = store.load(settings.state_dir / "budget.json")
    registry = _agent_registry(settings)
    if smart:
        return context.render_smart(context.smart_ceilings(state, registry=registry))
    rows = context.session_rows(state, registry=registry)
    if session:
        rows = [r for r in rows if r["session"] == session]
    if as_json:
        return json.dumps(rows, indent=2, default=str)
    policy = getattr(settings, "context", None)
    return context.render(
        rows,
        soft=int(getattr(policy, "session_soft", 0) or context.DEFAULT_SOFT),
        hard=int(getattr(policy, "session_hard", 0) or context.DEFAULT_HARD))
