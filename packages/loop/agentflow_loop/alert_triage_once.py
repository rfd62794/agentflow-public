"""Alert triage: the `unknown - no runbook` note, once per alert episode.

The P1 cooldown re-triages an open alert every `cooldown_minutes` (sooner
when its occurrence count moves). Before this module every re-triage of an
alert with no runbook posted the same `unknown - no runbook` reply into the
alert's Slack thread again - every 5 to 30 minutes for as long as it stayed
open. The marker below makes that note once per episode. Diagnosis and the
metrics are unchanged; the ledger row keeps its shape, and on a re-triage
its `slack` field reads `already posted <at>`.
"""

from __future__ import annotations

from datetime import datetime

from agentflow_loop.alert_triage_autofix import _parse_ts

# The marker lives in the triage state file (alert_triage_state.json, the
# file P1-P3 already persist) under `no_runbook_posted`, so it survives
# passes and restarts. It is dropped only when the episode ends: the key is
# no longer open, no longer in phase 3's `episodes`, and its `clearing` quiet
# period is over. A clear-and-reopen inside the quiet period is a flap of the
# same episode and stays silent; a reopen after it posts once more.
# Each pass the key is open stamps `seen` on its marker. The backstop counts
# from that stamp, not from `at`: an alert open longer than the backstop
# keeps its marker through a flap that follows its clear.
NO_RUNBOOK_STATE = "no_runbook_posted"
NO_RUNBOOK_KEEP_DAYS = 7     # backstop if phase 3's maps stop updating


def _quiet_done(entry: dict, cfg: dict, now: datetime) -> bool:
    """Phase 3's closure rule (alert_triage_p3._quiet_hours), restated so
    this module needs no import of p3 (p3 imports alert_triage). An
    unparseable `since` is read as now, as p3 does, so it never ends here."""
    since = _parse_ts(entry.get("since"))
    if since is None:
        return False
    crit = str(entry.get("severity") or "").lower() in ("page", "crit", "critical")
    hours = float((cfg.get("quiet_crit_hours") or 24) if crit
                  else (cfg.get("quiet_warn_hours") or 6))
    return (now - since).total_seconds() >= hours * 3600


def prune_no_runbook(state: dict, open_keys: set, cleared: dict, cfg: dict,
                     now: datetime) -> None:
    """Once per pass, before triage. Drop the marker of every episode that has
    ended, so the next open of that key is a new episode and gets its one
    note. A state file from before the marker existed is migrated here: an
    open row last triaged `unknown` whose code is a runbook gap had its note
    posted by the old code. (`unknown` alone also covers a runbook whose
    evidence was inconclusive; the gap list keys on the code, so a code with
    a runbook for some services and none for others still seeds.)"""
    if NO_RUNBOOK_STATE not in state:
        gaps = set(state.get("runbook_gaps") or [])
        state[NO_RUNBOOK_STATE] = {
            key: {"at": str(row["triaged_at"]), "thread": "", "seeded": True}
            for key, row in (state.get("alerts") or {}).items()
            if row.get("triaged_at") and row.get("verdict") == "unknown"
            and row.get("code") in gaps}
    posted = state[NO_RUNBOOK_STATE]
    episodes = state.get("episodes") or {}
    clearing = state.get("clearing") or {}
    for key in list(posted):
        mark = posted[key] if isinstance(posted[key], dict) else {}
        if key in clearing:
            # Back inside the quiet period is a flap of the same episode; at
            # or past it the episode closed, even if the key is open again.
            ended = _quiet_done(clearing[key], cfg, now)
        else:
            ended = not (key in open_keys or key in episodes or key in cleared)
        if ended:
            del posted[key]
            continue
        if key in open_keys:
            mark["seen"] = now.isoformat(timespec="seconds")
            posted[key] = mark
            continue
        last = _parse_ts(mark.get("seen") or mark.get("at"))
        if last is None or (now - last).total_seconds() >= NO_RUNBOOK_KEEP_DAYS * 86400:
            del posted[key]


def no_runbook_posted(state: dict, alert) -> dict | None:
    """The marker when this alert's episode already had its note, else None."""
    return state.setdefault(NO_RUNBOOK_STATE, {}).get(alert.key)


def post_no_runbook_once(state: dict, alert, now: datetime, reply) -> str:
    """Post the no-runbook note through `reply()` unless this episode already
    had it. Returns the Slack status for the ledger row; a failed or
    unanchored post sets no marker, so a later pass may still deliver it."""
    mark = no_runbook_posted(state, alert)
    if mark:
        return f"already posted {mark.get('at') or ''}".strip()
    posted = reply()
    if posted == "posted":
        state.setdefault(NO_RUNBOOK_STATE, {})[alert.key] = {
            "at": now.isoformat(timespec="seconds"), "thread": alert.slack_ts}
    return posted
