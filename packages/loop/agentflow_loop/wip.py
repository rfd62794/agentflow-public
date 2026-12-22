"""Per-repo work-in-progress caps: Review piles, running dispatches, stale Blocked rows.

The queue already gates machine-wide concurrency (directive_queue_mcp.admission's
`hold`/`effective_limit` - RAM/CPU headroom, solo_hours, the budget reserve) but
nothing gated per-repo WIP: one repo could pile up Review items faster than
Robert reads them, or hold every dispatch slot the machine has while other repos
starve. This module is the per-repo half (WIP_Limits_Directive.md):

  counts                  (review_count, in_progress_count) for one repo, now
  caps / Caps             both ceilings and the reason each is what it is -
                          review_cap can carry a short-window reactive boost
                          (_review_cap_boost) on top of the stored daily value
  review_durations_hours  time-in-Review measurements feeding the smart cap
  smart_review_cap        the once-a-day, one-step-at-a-time adjuster
  review_pile_hold        the Queued -> Approved refusal (service.approve)
  in_progress_hold        the dispatch refusal (service._dispatch)
  stale_blocked           Blocked rows untouched for blocked_days, each with a
                          named suggestion - surfaced, never acted on (acting
                          on it is Robert's call, per the directive's own §6)

Every function takes a `seams` namespace the way gates/admission do: tests inject
fakes, production uses default_seams(). The clock is always the caller's `now` -
nothing here reads datetime.now() itself, so the caps are testable off a fake date.
"""

from __future__ import annotations

import json
import os
import re
import statistics
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import scorecard

# The [wip] keys override these defaults; each comment names its key. The
# FAST/SLOW band is the hysteresis: a repo whose median sits inside it never
# adjusts, so the cap cannot oscillate cap-up-cap-down between daily checks.
# Widening or narrowing the band is the one knob tuned by hand later.
FAST_HOURS = 12        # review_fast_hours: a median at or under raises the cap
SLOW_HOURS = 48        # review_slow_hours: a median at or over lowers it
MIN_SAMPLES = 3        # review_cap_min_samples: the same floor scorecard's own
                       # MIN_MERGED applies before trusting a week's numbers
STEP = 1               # one cap unit per adjustment, never a jump to a bound
MIN_REVIEW_CAP = 1     # min_review_cap: never zero - a repo that can never hold a
                       # Review item is not "capped", it is disabled, and disabling
                       # is Robert's call (PROTECTED_REPOS / assigning no work),
                       # not a side effect of this adjuster
MAX_REVIEW_CAP = 6     # max_review_cap
BLOCKED_DAYS = 3       # blocked_days: a Blocked row this old is stale

# The reactive boost's own short window - deliberately far shorter than the
# weekly median the daily adjuster reads, so a reviewer draining Reviews *right
# now* is visible to caps() today instead of after tomorrow's +1.
BOOST_WINDOW_HOURS = 24  # review_boost_window_hours
BOOST_MAX_CLOSES = 6     # review_boost_max_closes: only the newest few closes count
BOOST_MIN_SAMPLES = 2    # review_boost_min_samples: one fast close is luck, two
                         # is a pattern

_STATE_FILE = "wip.json"


def _wip_cfg(settings) -> dict:
    """The install's [wip] table; an older Settings or none at all reads as {}."""
    return getattr(settings, "wip", None) or {}


def _live_runs() -> dict:
    """runs.jsonl's newest record per (repo, file) filtered to provably-live
    pids through the shared run_alive seam - the cap counts a live run, never
    a bare In progress row. An unreadable store reads empty (fail-soft)."""
    try:
        from agentflow_loop.run_alive import run_alive
        from directive_queue_mcp import runner
        return {k: r for k, r in runner.last_runs().items() if run_alive(r)}
    except Exception:                                        # noqa: BLE001
        return {}


def default_seams() -> SimpleNamespace:
    """The real workspace scan plus the admission gate's own seams namespace -
    injectable so tests never touch a live workspace or the box's probes."""
    from directive_queue_mcp import admission, scanner, store
    return SimpleNamespace(
        scan=lambda root: scanner.scan_workspace(Path(root)),
        directive_files=lambda repo_path: scanner.discover_directive_files(Path(repo_path)),
        read_state=lambda path: store.read_state(Path(path)),
        admission_seams=admission.default_seams(),
        install_name=lambda: "",    # real install name from settings.name when in_progress_hold is called
        live_runs=_live_runs,       # live run records keyed by (repo, directive_file)
    )


def _assignee_to_install(assignee: str) -> str | None:
    """Map an assignee name to its install, or None for generic agents.

    The install is whichever queue_block.INSTALL_SUFFIXES row's suffix is the
    assignee's last `-`-separated part:
      'devin-tower' -> 'tower-b', 'claude-laptop' -> 'personal-laptop',
      'devin-cleanroom' -> 'cleanroom'
      None for generic 'devin', 'claude', 'tobor', 'robert', etc.
    """
    if not assignee:
        return None
    from directive_queue_mcp import queue_block
    suffix = str(assignee).lower().strip().rsplit("-", 1)[-1]
    for install, install_suffix in queue_block.INSTALL_SUFFIXES.items():
        if suffix == install_suffix:
            return install
    return None


def _should_count_row(d, install_name: str, seams) -> bool:
    """Return True if this directive's In-progress assignment counts for this install.

    A row counts for THIS install when:
      1. It is assigned to this install's agent (e.g., devin-laptop when install_name="personal-laptop")
      2. It is assigned to a generic agent (devin, claude) AND there is a live run
         recorded for this install in runs.jsonl (via seams.live_runs()).
    """
    assigned_to = str(getattr(d, "assigned_to", "") or "").strip().lower()
    if not assigned_to:
        return False

    row_install = _assignee_to_install(assigned_to)

    # If the row is assigned to a specific install, count only if it's this one
    if row_install is not None:
        return row_install == install_name

    # Generic assignee (devin, claude, etc.): count only if there's a live run for this install
    live = seams.live_runs()
    if not isinstance(live, dict):
        return False

    # Check if there's any live run in the live_runs dict for this install
    # The live_runs dict should have entries indicating active runs
    for run_key, run_info in live.items():
        # run_key might be (repo, file) tuple or similar
        # run_info should indicate if it belongs to this install
        run_install = run_info.get("install") if isinstance(run_info, dict) else None
        if run_install and str(run_install).lower() == str(install_name).lower():
            return True

    return False


def counts(repo: str, workspace_root: Path, seams=None, install_name: str = "") -> tuple[int, int]:
    """(review_count, in_progress_count) for this repo and install, right now.

    Only queue directives count: a legacy file whose `| Status |` row says
    Review or In progress but which carries no queue block is not work the
    dispatch queue gates on.

    For In-progress count, only rows assigned to this install's agent or with
    a live run on this install are counted. Rows assigned to another install's
    agent (e.g., devin-tower when this is personal-laptop) are not counted,
    preventing a busy peer install from blocking this one.
    """
    seams = seams or default_seams()
    review = running = 0
    for d in seams.scan(workspace_root):
        if getattr(d, "repo", None) != repo or not getattr(d, "has_queue_block", False):
            continue
        if d.status == "Review":
            review += 1
        elif d.status == "In progress":
            # Only count in-progress rows that belong to this install
            if not install_name or _should_count_row(d, install_name, seams):
                running += 1
    return review, running


def review_durations_hours(repo: str, workspace_root, since: datetime, seams=None,
                           limit: int | None = None) -> list[float]:
    """Hours between a `-> Review` transition and the next transition out of Review
    (`-> Done`, `-> Blocked`, `-> Queued`, `-> Approved`), for every such pair
    closing on or after `since`. A directive still IN Review contributes nothing
    here - an open interval is not a measured duration, and counting "hours so
    far" would bias the median toward whatever is presently stuck, which is
    exactly the case the stale-Blocked scan catches by a different, more honest
    measure.

    `limit` (None = every close in the window, the weekly-median call's shape)
    keeps only the `limit` most recently *closed* intervals - the short-window
    boost's "what did the last few drains take" read, where one stale week-old
    close must not dilute a reviewer who is draining right now."""
    seams = seams or default_seams()
    out: list[tuple[datetime, float]] = []
    for path in seams.directive_files(Path(workspace_root) / repo):
        try:
            state = seams.read_state(path)
        except Exception:                                        # noqa: BLE001
            continue
        opened: datetime | None = None
        for raw in getattr(state, "log", ()) or ():
            m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
            if not m:
                continue
            if m.group("new").strip() == "Review":
                opened = scorecard._when(m.group("at"))
                continue
            if m.group("old").strip() == "Review" and opened is not None:
                end = scorecard._when(m.group("at"))
                if end is not None and end >= since:
                    out.append((end, (end - opened).total_seconds() / 3600))
                opened = None
    if limit is not None:
        out.sort(key=lambda pair: pair[0], reverse=True)
        out = out[:limit]
    return [hours for _, hours in out]


# --- the persisted cap: state_dir/wip.json ------------------------------------


def _path(settings) -> Path:
    return Path(settings.state_dir) / _STATE_FILE


def _load(settings) -> dict:
    """{<repo>: {"cap": N, "last_adjusted": "YYYY-MM-DD"}}; anything unreadable
    or malformed is {} - a state file must never stop the loop."""
    try:
        data = json.loads(_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(settings, state: dict) -> None:
    """The same tempfile.mkstemp + os.replace atomic shape levels._save and
    followups._write use - a third writer would just be a third place to drift."""
    path = _path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def smart_review_cap(repo: str, settings, now: datetime, seams=None,
                     persist: bool = True) -> tuple[int, str]:
    """(new cap, reason). Reads yesterday's cap from state (wip.json under
    settings.state_dir, the same on-disk convention as levels.json), adjusts it
    by at most STEP today, and never adjusts twice on the same calendar date -
    checked and adjusted at most once/day even if this is called from every
    `flow` pulse tick, matching attention_gap_minutes' own "at most once" gate
    (levels.py) in spirit.

    persist=False computes the same value without writing wip.json - the
    read-only digest's use; the gates keep the default and stay the writer.

    A repo with no stored cap starts at min_review_cap: a bigger Review pile is
    earned by clearing Reviews fast, not granted up front.
    """
    seams = seams or default_seams()
    cfg = _wip_cfg(settings)
    lo = int(cfg.get("min_review_cap", MIN_REVIEW_CAP))
    hi = int(cfg.get("max_review_cap", MAX_REVIEW_CAP))
    state = _load(settings)
    rec = state.get(repo) if isinstance(state.get(repo), dict) else {}
    try:
        prior = int(rec.get("cap"))
    except (TypeError, ValueError):
        prior = lo
    prior = min(max(prior, lo), hi)
    today = now.date().isoformat()
    if rec.get("last_adjusted") == today:
        return prior, f"cap already checked today ({today}); stays {prior}"
    durations = review_durations_hours(repo, getattr(settings, "workspace", "."),
                                       since=now - timedelta(days=7), seams=seams)
    min_samples = int(cfg.get("review_cap_min_samples", MIN_SAMPLES))
    if len(durations) < min_samples:
        state[repo] = {"cap": prior, "last_adjusted": today}
        if persist:
            _save(settings, state)
        return prior, (f"not enough closed Reviews this week to judge "
                       f"({len(durations)} < {min_samples}); cap stays {prior}")
    median = statistics.median(durations)
    fast = float(cfg.get("review_fast_hours", FAST_HOURS))
    slow = float(cfg.get("review_slow_hours", SLOW_HOURS))
    if median <= fast:
        new_cap = min(prior + STEP, hi)
        reason = (f"reviews clearing in {median:.1f}h median (< {fast:g}h) - "
                  f"raising cap to {new_cap}")
    elif median >= slow:
        new_cap = max(prior - STEP, lo)
        reason = (f"reviews clearing in {median:.1f}h median (>= {slow:g}h) - "
                  f"lowering cap to {new_cap}")
    else:
        # The hysteresis band: a repo hovering near the thresholds never
        # oscillates cap-up-cap-down across successive daily checks, because
        # "hovering" is exactly the zone neither trigger fires in.
        new_cap = prior
        reason = (f"reviews clearing in {median:.1f}h median - inside the "
                  f"{fast:g}-{slow:g}h hysteresis band, cap stays {prior}")
    state[repo] = {"cap": new_cap, "last_adjusted": today}
    if persist:
        _save(settings, state)
    return new_cap, reason


@dataclass(frozen=True)
class Caps:
    review_cap: int
    in_progress_cap: int | None          # None = ungated (effective_limit's own "0")
    review_cap_why: str
    in_progress_cap_why: str


def _review_cap_boost(repo: str, settings, now: datetime, base_cap: int,
                      seams) -> tuple[int, str]:
    """(extra cap units, reason): the reactive half of the Review cap.

    The daily adjuster reads a 7-day median and moves one step a day - it cannot
    see a reviewer who is draining Reviews *right now* (the 2026-09-26 live
    failure: the cap sat at 2, sanctioned approvals were refused, while every
    close took minutes). When the pile is already at/over the base cap AND the
    newest few closes ran under review_fast_hours, this adds one bounded bump -
    +1, or +2 under power mode `max`, never past max_review_cap. It is
    stateless: recomputed on every caps() call, gone the moment the drains stop
    being fast or the pile drops. Bump-only on purpose - the daily adjuster
    already owns tightening on slow medians.
    """
    cfg = _wip_cfg(settings)
    workspace = getattr(settings, "workspace", ".")
    review_count, _ = counts(repo, workspace, seams)
    if review_count < base_cap:
        return 0, ""                      # no pile pressing on the cap: nothing to relieve
    window = float(cfg.get("review_boost_window_hours", BOOST_WINDOW_HOURS))
    limit = int(cfg.get("review_boost_max_closes", BOOST_MAX_CLOSES))
    recent = review_durations_hours(repo, workspace,
                                    since=now - timedelta(hours=window),
                                    seams=seams, limit=limit)
    min_samples = int(cfg.get("review_boost_min_samples", BOOST_MIN_SAMPLES))
    if len(recent) < min_samples:
        return 0, ""                      # too few recent closes to call it a pattern
    median = statistics.median(recent)
    fast = float(cfg.get("review_fast_hours", FAST_HOURS))
    if median > fast:
        return 0, ""                      # recent drains are not fast; the cap stands
    try:
        from agentflow_loop import power
        step = 2 if power.current(settings, now) == "max" else 1
    except Exception:                                        # noqa: BLE001
        step = 1                          # an unreadable mode store boosts by +1
    hi = int(cfg.get("max_review_cap", MAX_REVIEW_CAP))
    boosted = min(base_cap + step, hi)
    if boosted <= base_cap:
        return 0, ""                      # already at max_review_cap: no headroom to lend
    bump = boosted - base_cap
    return bump, (f"cap {base_cap} +{bump} boost (recent drains {median:.1f}h "
                  f"median <= {fast:g}h, pile {review_count} >= cap)")


def caps(repo: str, settings, now: datetime, seams=None,
         persist: bool = True) -> Caps:
    """Both ceilings and their provenance. persist=False computes the same
    numbers without writing wip.json - the read-only digest's use.

    `review_cap`: an explicit `[wip] review_cap` always wins - an explicit
    config value is never second-guessed by a "smart" computation, the same
    posture dispatch.get("max_behind")/cheap_model already take. Otherwise the
    smart adjuster's value, floored at min_review_cap and capped at
    max_review_cap - plus _review_cap_boost's reactive bump when the pile is at
    the cap and the newest few drains ran fast. The boost is recomputed here on
    every call (never persisted), so it cannot ratchet the stored cap.

    `in_progress_cap`: an explicit `[wip] in_progress_cap` wins; otherwise
    admission.effective_limit's answer - deliberately the SAME number the whole
    machine's concurrency gate already computes, not a per-repo fraction of it.
    admission.hold already caps the machine's total running agents at that
    number; pinning each repo's own in-progress ceiling to the identical value
    means no single repo can be the one that fills every slot the machine has,
    while a quiet repo with real capacity available is never blocked by an
    arbitrary fixed per-repo number. effective_limit's 0 ("no concurrency gate")
    stays ungated here - None, not 0, which would forbid all work.
    """
    seams = seams or default_seams()
    cfg = _wip_cfg(settings)
    explicit = cfg.get("review_cap")
    if explicit is not None:
        cap_r = int(explicit)
        why_r = f"[wip] review_cap={explicit} (explicit override)"
    else:
        smart, why_r = smart_review_cap(repo, settings, now, seams, persist=persist)
        cap_r = min(max(smart, int(cfg.get("min_review_cap", MIN_REVIEW_CAP))),
                    int(cfg.get("max_review_cap", MAX_REVIEW_CAP)))
        boost, boost_why = _review_cap_boost(repo, settings, now, cap_r, seams)
        if boost:
            cap_r += boost
            why_r = boost_why
    explicit = cfg.get("in_progress_cap")
    if explicit is not None:
        cap_i = int(explicit)
        why_i = f"[wip] in_progress_cap={explicit} (explicit override)"
    else:
        from directive_queue_mcp import admission
        limit, why_i = admission.effective_limit(settings, now, seams.admission_seams)
        cap_i = limit if limit > 0 else None
    return Caps(cap_r, cap_i, why_r, why_i)


# --- the two holds: different edges, independently testable, both refusable
#     only by approve()'s force=<reason> ----------------------------------------


def review_pile_hold(repo: str, workspace_root, settings, now: datetime,
                     seams=None) -> str | None:
    """The Queued -> Approved edge's refusal: the repo's Review pile is already
    over its cap, so new work waits for the pile to clear. None = proceed."""
    review_count, _ = counts(repo, workspace_root, seams)
    cap = caps(repo, settings, now, seams).review_cap
    if review_count > cap:
        return (f"{repo}'s Review pile is {review_count} (cap {cap}); "
                "clear Reviews or approve with --force and a reason")
    return None


def in_progress_hold(repo: str, workspace_root, settings, now: datetime,
                     seams=None) -> str | None:
    """The dispatch edge's refusal: the repo already fills its in-progress cap on THIS install.
    None = proceed - an unset cap (effective_limit's 0 = ungated) holds nothing.

    The count is dispatch_txn.running_count: live run records plus fresh
    pending-dispatch markers from this install's own state dir - never a bare
    In progress row (a phantom left by a killed dispatch holds no slot) and
    never a peer install's claim (its runs and markers live in ITS state)."""
    seams = seams or default_seams()
    cap = caps(repo, settings, now, seams).in_progress_cap
    if cap is None:
        return None
    try:
        from directive_queue_mcp import dispatch_txn
        running = dispatch_txn.running_count(
            repo, getattr(settings, "state_dir", None), seams.live_runs() or {},
            now=now)
    except Exception:                                        # noqa: BLE001
        _, running = counts(repo, workspace_root, seams,
                            install_name=getattr(settings, "name", "") or "")
    if running >= cap:
        return (f"{repo} already runs {running} directive(s) on this install (cap {cap}); "
                "wait for one to close or approve with --force and a reason")
    return None


# --- stale Blocked rows --------------------------------------------------------

# The suggestion buckets reuse scorecard.CAUSES' own patterns - never a second
# cause taxonomy. "stale" is the one word no CAUSES pattern carries, so it gets
# a literal check beside them.
_STALE_RE = re.compile(r"\bstale\b", re.I)


def _cause_pattern(name: str):
    for cause, pattern in scorecard.CAUSES:
        if cause == name:
            return pattern
    return None


def _suggestion(note: str) -> str:
    """requeue (a redo-from-main case) | rewrite (the sandbox will never grant
    what the directive's own text asked) | drop needed (Robert's call whether to
    Supersede). Named, never acted on."""
    conflict = _cause_pattern("conflict")
    if _STALE_RE.search(note) or (conflict is not None and conflict.search(note)):
        return "requeue"
    for name in ("refused", "unverified_report"):
        pattern = _cause_pattern(name)
        if pattern is not None and pattern.search(note):
            return "rewrite"
    return "drop needed"


def stale_blocked(workspace_root, protected, now: datetime, *,
                  blocked_days: int = BLOCKED_DAYS, seams=None) -> list[dict]:
    """Every Blocked directive whose most recent `-> Blocked` transition is older
    than blocked_days, oldest first: {repo, file, since, days, note, suggestion}.
    `suggestion` is always one of "requeue", "rewrite", or "drop needed" - never
    acted on here, only named, per Robert's instruction: no auto-drop."""
    seams = seams or default_seams()
    horizon = timedelta(days=blocked_days)
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for d in seams.scan(workspace_root):
        if getattr(d, "repo", None) in protected or not getattr(d, "has_queue_block", False):
            continue
        if d.status != "Blocked":
            continue
        key = (d.repo, getattr(d, "queue_name", "") or d.path.name)
        if key in seen:
            continue
        seen.add(key)
        since_at: datetime | None = None
        note = ""
        for raw in getattr(d, "queue_log", ()) or ():
            m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
            if not m or m.group("new").strip() != "Blocked":
                continue
            when = scorecard._when(m.group("at"))
            if when is not None:
                since_at, note = when, (m.group("note") or "").strip()
        if since_at is None:
            continue                # a Blocked row we cannot date is not "stale N days"
        age = now - since_at
        if age < horizon:
            continue
        out.append({"repo": d.repo, "file": key[1], "since": since_at,
                    "days": round(age.total_seconds() / 86400, 1),
                    "note": note, "suggestion": _suggestion(note)})
    return sorted(out, key=lambda r: r["since"])


def announce_stale_blocked(settings, state: dict, now, result: dict) -> None:
    """The attention level's stale-Blocked announcement: one brief line per row,
    announced once and tracked in state so the next 10-minute tick does not
    re-announce what Robert already saw. stale_blocked stays the queryable shape the
    daily harness report reads directly. Raises on failure; the caller logs."""
    from agentflow_loop import brief
    blocked_days = int((settings.wip or {}).get("blocked_days", BLOCKED_DAYS))
    seen = set(state.get("stale_blocked_seen") or ())
    fresh = []
    for row in stale_blocked(settings.workspace, settings.protected, now,
                             blocked_days=blocked_days):
        key = f"{row['repo']}/{row['file']}@{row['since'].isoformat()}"
        if key in seen:
            continue
        seen.add(key)
        fresh.append(row)
        brief.append(settings.brief_file, "wip",
                     f"stale Blocked: {row['repo']}/{row['file']} - {row['days']}d "
                     f"({row['suggestion']})" + (f" - {row['note']}" if row["note"] else ""),
                     now)
    if fresh:
        state["stale_blocked_seen"] = sorted(seen)[-200:]
        result["stale_blocked"] = [f"{r['repo']}/{r['file']}" for r in fresh]


# --- the daily report's three wip sections -------------------------------------


def report_sections(settings, repos: list[str], workspace_root, now: datetime,
                    since_dt: datetime, protected, seams, gaps: list[str]):
    """(time_in_review, wip_status, stale_blocked); each a named gap line in
    `gaps` on failure. The composition lived in daily_report.py until the
    focus section pushed that file over the 600-line architecture ratchet -
    every call here is wip-domain either way."""
    tir, status, stale = None, None, None
    try:
        found = []
        for repo in repos:
            durations = review_durations_hours(repo, workspace_root, since_dt,
                                               seams=seams)
            if durations:
                found.append((repo, statistics.median(durations), len(durations)))
        tir = tuple(found)
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"time-in-Review: agentflow_loop.wip failed ({exc})")
    try:
        if settings is None:
            raise ValueError("no install settings for wip.caps")
        lines = []
        for repo in repos:
            cap = caps(repo, settings, now, seams=seams)
            review, inflight = counts(repo, workspace_root, seams=seams)
            line = (f"{repo}: review {review}/{cap.review_cap} "
                    f"({'over' if review > cap.review_cap else 'under'})")
            if cap.in_progress_cap:
                line += (f", in-progress {inflight}/{cap.in_progress_cap} "
                         f"({'over' if inflight > cap.in_progress_cap else 'under'})")
            else:
                line += f", in-progress {inflight} (no cap)"
            lines.append(line)
        status = tuple(lines) or ("no repo touched this window",)
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"WIP-limit status: agentflow_loop.wip failed ({exc})")
    try:
        days = int((getattr(settings, "report", None) or {}).get("stale_blocked_days", 3)) \
            if settings is not None else 3
        stale = tuple(stale_blocked(workspace_root, protected, now,
                                    blocked_days=days, seams=seams))
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"stale Blocked rows: agentflow_loop.wip failed ({exc})")
    return tir, status, stale
