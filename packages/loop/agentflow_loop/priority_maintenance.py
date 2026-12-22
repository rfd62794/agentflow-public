"""Recurring death classes escalate their own fix directives to Priority high.

docs/directives/Death_Class_Priority_Escalation_Directive.md. beat.py writes
one death_events.jsonl line per classified death (death_classifier.record_death)
- and a signature that keeps killing different directives is the strongest
urgency signal the queue has, yet nothing read it: on 2026-10-02 the
refused_confirmation class killed four dispatches across two installs in one
day while every Approved row sorted `normal`, pure age-FIFO. This module is
the sweep that closes the loop: a recurring signature stamps
`| Priority | high |` on the directive that fixes it (found through the
FIX_HINTS alias map), or drafts a skeletal fix directive when none exists.
Escalation is a queue-block write through the same service channel the tick's
other maintenance writes use - it never approves, never dispatches, never
touches a status.

Pure functions on precheck.py's seam pattern: recurring(), find_fix() and
escalate() take every input as an argument - the parsed events, the scanned
directives, the write callables - so the policy half runs without a
filesystem. The small I/O half (read_events, draft_fix, record_escalation,
sweep) is what tick.queue_maintenance calls; it owns paths and the service
lookup.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

#: The actor the sweep's stamps wear - the same identity the tick's other
#: queue writes carry (beat.ACTOR, deps.ACTOR).
ACTOR = "agentflow-tick"

WINDOW_S = 86400.0
MIN_DIRECTIVES = 2
#: At most this many `| Priority |` stamps per call - one bad sweep can never
#: rewrite half the queue.
MAX_STAMPS = 3
#: The `action` the sweep's own ledger records carry, so recurring() never
#: counts a stamp as another death and doctor can count escalations.
ESCALATION_ACTION = "priority_escalation"
#: Auto-drafted fix directives, named so a scan recognises them on sight -
#: the same convention tick.BACKLOG_PREFIX ("Auto_") follows.
DRAFT_PREFIX = "Auto_death-class-"
#: The statuses a stamp may land on: a Review row's gate is verification, not
#: order; a Draft has not been admitted; Done/Superseded never move.
STAMP_STATUSES = ("Queued", "Approved", "Blocked")

#: signature name -> lowercase substrings a fix directive's filename or title
#: should contain. A signature with no row takes the auto-draft path.
FIX_HINTS: dict[str, tuple[str, ...]] = {
    "refused_confirmation": ("refusal", "unattended", "death"),
    "stale_base_conflict": ("stale", "base_commit", "head_remote"),
    "stale_tracking_branch": ("stale", "base_commit", "head_remote"),
    "prepush_hook_death": ("prepush", "hook"),
    "daily_quota": ("quota", "budget", "spend"),
    "sandbox_denied_merge": ("sandbox",),
    "uncommitted_at_death": ("salvage", "wip"),
    "precheck_timeout": ("precheck", "timeout", "capacity"),
}


def _event_at(event: dict) -> datetime | None:
    """The record's `at` as a naive datetime; None when it cannot be read."""
    try:
        when = datetime.fromisoformat(str(event.get("at") or ""))
    except (TypeError, ValueError):
        return None
    return when.replace(tzinfo=None)


def _counts(events, now, window_s: float) -> dict[str, set]:
    """signature -> the distinct `directive` values it killed inside window_s."""
    cutoff = now.timestamp() - window_s
    out: dict[str, set] = {}
    for ev in events or ():
        if not isinstance(ev, dict) or ev.get("action") == ESCALATION_ACTION:
            continue
        when = _event_at(ev)
        if when is None or when.timestamp() < cutoff:
            continue
        sig = str(ev.get("signature") or "")
        directive = str(ev.get("directive") or "")
        if not sig or not directive:
            continue
        out.setdefault(sig, set()).add(directive)
    return out


def recurring(events: list[dict], now, window_s: float = WINDOW_S,
              min_directives: int = MIN_DIRECTIVES) -> list[str]:
    """Sorted signature names recurring inside window_s.

    "Recurring" means deaths on at least `min_directives` distinct `directive`
    values: a single row dying twice of the same deterministic cause is a row
    problem - the overseer rule already handles it - not a harness class.
    """
    counts = _counts(events, now, window_s)
    return sorted(sig for sig, ds in counts.items() if len(ds) >= min_directives)


def _newest_event_repo(events, signature: str, now, window_s: float) -> str:
    """The repo of the newest in-window death for `signature` - the repo the
    skeletal fix directive lands in when no hint matches."""
    cutoff = now.timestamp() - window_s
    best_ts, best_repo = None, ""
    for ev in events or ():
        if not isinstance(ev, dict) or ev.get("action") == ESCALATION_ACTION:
            continue
        if str(ev.get("signature") or "") != signature:
            continue
        when = _event_at(ev)
        if when is None or when.timestamp() < cutoff:
            continue
        if best_ts is None or when.timestamp() > best_ts:
            best_ts, best_repo = when.timestamp(), str(ev.get("repo") or "")
    return best_repo


def _label(d) -> str | None:
    return getattr(d, "queue_label", None) or getattr(d, "explicit_status", None)


def _is_done(d) -> bool:
    label = _label(d) or ""
    return label == "Superseded" or label.startswith("Done")


def _hint_matches(d, hints: tuple[str, ...]) -> bool:
    name = str(getattr(getattr(d, "path", None), "name", "") or "").lower()
    title = str(getattr(d, "title", "") or "").lower()
    return any(h in name or h in title for h in hints)


def _created_stamp(d) -> float:
    """queue_log[0]'s stamp - the directive's creation write - as epoch
    seconds; the file mtime as the fallback, priority.age_seconds' own order."""
    log = getattr(d, "queue_log", ()) or ()
    if log:
        stamp = str(log[0]).lstrip("- ").split(" · ", 1)[0].strip()
        try:
            return datetime.strptime(stamp, "%Y-%m-%d %H:%M").timestamp()
        except ValueError:
            pass
    return float(getattr(d, "last_modified", 0) or 0)


def find_fix(directives, signature: str):
    """The directive that fixes `signature`: the first non-Done/non-Superseded
    row whose filename or title carries any of the signature's hints - newest
    by queue_log[0] stamp when several match. None when nothing matches, which
    is the auto-draft path (a new signature with no hint row included)."""
    hints = FIX_HINTS.get(signature, ())
    if not hints:
        return None
    hits = [d for d in directives if not _is_done(d) and _hint_matches(d, hints)]
    if not hits:
        return None
    return max(hits, key=_created_stamp)


def escalate(events, directives, *, now, set_priority, draft, protected=(),
             window_s: float = WINDOW_S, min_directives: int = MIN_DIRECTIVES,
             max_stamps: int = MAX_STAMPS) -> dict:
    """The orchestration: read the events (already parsed), find each
    recurring signature's fix row, stamp it - or draft a fix when none exists.

    `set_priority(repo, file, band, expected_status=..., note=...)` and
    `draft(repo, signature, events)` are the caller's I/O. Returns
    {"stamps": [{"repo", "file", "signature", "note"}],
     "drafts": [{"repo", "file", "signature"}], "errors": [str]}.

    Fail closed: only Queued/Approved/Blocked rows stamp, `urgent` is never
    written and an already-high/urgent row is left alone (idempotent: no
    write, no log line), protected repos are skipped, and the whole pass is
    bounded - at most max_stamps stamps or one draft per call.
    """
    counts = _counts(events, now, window_s)
    protected = {str(r).lower() for r in protected or ()}
    stamps, drafts, errors = [], [], []
    hours = max(1, int(round(window_s / 3600)))
    for sig in recurring(events, now, window_s, min_directives):
        if len(stamps) >= max_stamps:
            break
        info = find_fix(directives, sig)
        if info is None:
            repo = _newest_event_repo(events, sig, now, window_s)
            if repo and repo.lower() not in protected:
                try:
                    path = draft(repo, sig, events)
                except Exception as exc:                            # noqa: BLE001
                    errors.append(f"{sig}: draft failed: {exc}")
                else:
                    if path is not None:
                        drafts.append({"repo": repo, "file": Path(path).name,
                                       "signature": sig})
                break                                    # one draft per sweep
            continue
        repo = str(getattr(info, "repo", "") or "")
        file = str(getattr(getattr(info, "path", None), "name", "") or "")
        label = _label(info)
        if not repo or not file:
            continue
        ref = f"{repo}/{file}"
        if repo.lower() in protected:
            continue
        if label not in STAMP_STATUSES:
            continue
        if getattr(info, "priority", None) in ("high", "urgent"):
            continue                                     # already escalated
        note = (f"death-class escalation: {sig} seen on "
                f"{len(counts.get(sig) or ())} directives in {hours}h")
        try:
            res = set_priority(repo, file, "high", expected_status=label, note=note)
        except Exception as exc:                                        # noqa: BLE001
            errors.append(f"{ref}: set_priority raised: {exc}")
            continue
        if isinstance(res, dict) and "error" in res:
            errors.append(f"{ref}: {res['error']}")
            continue
        stamps.append({"repo": repo, "file": file, "signature": sig, "note": note})
    return {"stamps": stamps, "drafts": drafts, "errors": errors}


# --- the I/O half: the file reads and writes tick.queue_maintenance needs -----


def read_events(path) -> list[dict]:
    """death_events.jsonl parsed - [] on a missing file, with malformed lines
    skipped. The sweep fails soft: an unreadable ledger means zero
    escalations, never a crashed tick."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def count_escalations(events, now, window_s: float = WINDOW_S) -> int:
    """How many `priority_escalation` records landed inside the window -
    doctor's "N death-class escalations in 24h" number."""
    cutoff = now.timestamp() - window_s
    n = 0
    for ev in events or ():
        if not isinstance(ev, dict) or ev.get("action") != ESCALATION_ACTION:
            continue
        when = _event_at(ev)
        if when is not None and when.timestamp() >= cutoff:
            n += 1
    return n


def record_escalation(path, *, repo: str, directive: str, signature: str,
                      note: str, at=None) -> dict:
    """The sweep's own ledger line beside the deaths it escalated - the
    record doctor counts. Same file and shape record_death writes, with
    action="priority_escalation" so recurring() never counts its own stamps
    as fresh deaths."""
    from agentflow_loop import death_classifier
    return death_classifier._append(Path(path), "dispatch_logs/death_events", {
        "at": (at or datetime.now()).isoformat(timespec="seconds"),
        "repo": repo, "directive": directive, "signature": signature,
        "cause": signature, "action": ESCALATION_ACTION, "note": note,
    })


def skeletal_directive(signature: str, events, *, now=None, events_path=None) -> str:
    """The `Auto_death-class-<signature>.md` body: `## 1. Why this exists`
    seeded with the last three event notes and the file/line pointers a fix
    run needs; `| Status | Draft |`, `| Priority | high |`, `| Policy | fix |`
    so the derived band already reads high."""
    from directive_queue_mcp import queue_block as qb
    notes = [str(ev.get("note") or "").strip() for ev in events or ()
             if isinstance(ev, dict)
             and str(ev.get("signature") or "") == signature
             and ev.get("action") != ESCALATION_ACTION]
    notes = [n for n in notes if n]
    bullets = "\n".join(f"- {n}" for n in notes[-3:]) or "- (no notes recorded)"
    ledger = str(events_path) if events_path else "<dispatch-log-dir>/death_events.jsonl"
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M")
    block = qb.render(qb.QueueState(
        status="Draft", assigned_to="devin", priority="high", policy="fix",
        log=(f"{stamp} · {ACTOR} · none → Draft — auto-drafted by the death-class "
             f"escalation sweep: {signature} recurred",)))
    return f"""# Fix the {signature} death class

Auto-drafted by the tick's death-class escalation sweep - a skeleton for a
human or agent to scope, not a ready dispatch.

## 1. Why this exists

`{signature}` recurred across dispatch deaths inside one window (the sweep's
distinct-directives bound), so its fix is `| Priority | high |`. The newest
death notes:

{bullets}

Pointers a fix run needs: the signature and its policy live in
`packages/loop/agentflow_loop/death_classifier.py` (the `SIGNATURES` and
`POLICIES` tables); the fix-directive hint map lives in
`packages/loop/agentflow_loop/priority_maintenance.py` (`FIX_HINTS`); the
death ledger itself is `{ledger}`.

## 2. Scope

<name the change that makes this death class stop killing runs>

## 3. Verification

<the command that proves it>

{block}
"""


def draft_fix(workspace, repo: str, signature: str, events, *, now=None,
              events_path=None) -> Path | None:
    """Write `Auto_death-class-<signature>.md` under
    `<workspace>/<repo>/docs/directives/`; None when the file already exists
    or `repo` is empty - never an overwrite, refill's own create-only rule."""
    if not repo:
        return None
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", signature).strip("-")
    path = (Path(workspace) / repo / "docs" / "directives"
            / f"{DRAFT_PREFIX}{slug}.md")
    if path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(skeletal_directive(signature, events, now=now,
                                       events_path=events_path),
                    encoding="utf-8")
    return path


def _protected_repos() -> set:
    """config.PROTECTED_REPOS as a set; empty when the queue package cannot be
    asked - escalate's own check still applies whatever the caller passed."""
    try:
        from directive_queue_mcp import config as queue_config
        return set(queue_config.PROTECTED_REPOS or ())
    except Exception:                                                   # noqa: BLE001
        return set()


def sweep(settings, deps, now, directives) -> dict:
    """One bounded escalation pass for tick.queue_maintenance: read the
    events ledger, escalate, record each stamp back beside the deaths.

    Never raises - a missing ledger or an unwritable queue file reports, it
    does not crash a tick. `directives` is the candidate list the tick
    already scanned and sorted.
    """
    out = {"stamps": [], "drafts": [], "errors": []}
    logs = getattr(settings, "dispatch_logs", None)
    if logs is None:
        from agentflow_loop import headless
        logs = headless._death_dir()
    events_path = Path(logs) / "death_events.jsonl"
    events = read_events(events_path)
    if not events:
        return out
    set_priority = getattr(deps, "set_priority", None)
    if set_priority is None:
        svc_fn = getattr(getattr(deps, "service", None), "set_priority", None)
        if svc_fn is None:
            out["errors"].append("priority: no set_priority seam")
            return out
        set_priority = lambda repo, file, band, expected_status=None, note=None: \
            svc_fn(repo, file, band, expected_status, note=note, actor=ACTOR)
    workspace = getattr(settings, "workspace", ".") or "."
    protected = set(getattr(settings, "protected", ()) or ()) | _protected_repos()
    result = escalate(
        events, directives, now=now, set_priority=set_priority,
        draft=lambda repo, sig, evs: draft_fix(
            workspace, repo, sig, evs, now=now, events_path=events_path),
        protected=protected)
    out["stamps"] = [f"{s['repo']}/{s['file']}" for s in result["stamps"]]
    out["drafts"] = [f"{d['repo']}/{d['file']}" for d in result["drafts"]]
    out["errors"] = list(result["errors"])
    for rec in result["stamps"] + result["drafts"]:
        try:
            record_escalation(events_path, repo=rec["repo"], directive=rec["file"],
                              signature=rec["signature"],
                              note=rec.get("note") or "auto-drafted fix directive",
                              at=now)
        except Exception as exc:                                        # noqa: BLE001
            out["errors"].append(f"{rec['file']}: escalation record failed: {exc}")
    return out
