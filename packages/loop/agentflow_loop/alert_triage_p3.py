"""Alert triage, phase 3: recurring-alert directives and closure verification
(Alert_Triage_P3_Recurrence_Closure_Directive).

The P1 step diagnoses what is open; this module watches what repeats and what
clears, riding the same beat inside alert_triage.run().

- WP1 recurrence: open episodes live in the triage state (`episodes` /
  `clearing` maps) and every transition lands on alert_triage.jsonl as an
  `event` row (opened / clearing / flapped / closed / draft / evidence_note /
  deferred / unwritable / fix_confirmed / fix_not_effective), so occurrences
  per 24h and 7d - and the open/close flaps - compute off the ledger the
  directive names. Thresholds ride `[alert_triage]` config: 3 opens in 24h,
  10 in 7d, or an alert open and diagnosed `real` for over 24h.
- WP2 drafter (alert_triage_draft): a key past threshold earns ONE Draft
  directive in the runbook's `owner_repo`'s docs/directives/ - the standard
  8 sections, an evidence section filled from the ledger, the work packages a
  proposal. The queue lookup comes first: an existing alert-key draft gets a
  dated evidence note, never a second file. Draft is the ceiling - never
  approved or dispatched by this step.
- WP3 notify: ONE threaded Slack note on the alert plus a daily-report line.
  At most `drafts_per_day` new drafts a day.
- WP4 closure: a cleared alert is `clearing` for the quiet period (warn
  `quiet_warn_hours` 6, crit `quiet_crit_hours` 24); a reopen inside it is
  `flapped` (counts toward recurrence, notes the interval), a full quiet
  period is `closed` - closed rows feed the weekly digest's source.
- WP5 linkage: a linked directive reaching Done makes the overseer check the
  alert's state and record `fix_confirmed` or `fix_not_effective` with the
  evidence; only `fix_not_effective` mails Robert.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from agentflow_loop import ledgers
from agentflow_loop.alert_triage import (
    Alert,
    _parse_ts,
    _record,
    _slack_reply,
    runbook_dir,
)
from agentflow_loop.alert_triage_draft import (
    append_note,
    find_draft,
    repo_dir,
    snippets,
    unwritable,
    write_draft,
)
from agentflow_loop.alert_triage_runbooks import load_runbooks, runbook_for

LEDGER = "alert_triage"
OPEN_EVENTS = ("opened", "flapped")


def _iso(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def _rows(settings) -> list:
    try:
        records, _bad = ledgers.read(settings.state_dir, LEDGER)
    except Exception:                                                # noqa: BLE001
        return []
    return [r for r in records if isinstance(r, dict)]


# --- WP1: recurrence maths -----------------------------------------------------


def recurrence(records, now: datetime) -> dict:
    """Per alert key: opens in the last 24h and 7d (`opened` + `flapped`
    events), open/close flaps in 7d, the newest ledger verdict and the newest
    event time - all off the ledger rows, never the live feed."""
    day_ago = now - timedelta(hours=24)
    week_ago = now - timedelta(days=7)
    out: dict[str, dict] = {}
    for rec in records or []:
        key = str(rec.get("alert_key") or "")
        if not key:
            continue
        s = out.setdefault(key, {"opens_24h": 0, "opens_7d": 0, "flaps_7d": 0,
                                 "last_verdict": "", "last_verdict_at": None,
                                 "last_event_at": None})
        ts = _parse_ts(rec.get("at") or rec.get("ts"))
        if ts is None:
            continue
        if s["last_event_at"] is None or ts > s["last_event_at"]:
            s["last_event_at"] = ts
        if str(rec.get("event") or "") in OPEN_EVENTS and ts >= week_ago:
            s["opens_7d"] += 1
            if ts >= day_ago:
                s["opens_24h"] += 1
            if rec.get("event") == "flapped":
                s["flaps_7d"] += 1
        if rec.get("verdict") and (s["last_verdict_at"] is None
                                   or ts >= s["last_verdict_at"]):
            s["last_verdict"] = str(rec["verdict"])
            s["last_verdict_at"] = ts
    return out


def threshold_reason(stat: dict | None, episode: dict | None,
                     verdict: str, cfg: dict, now: datetime) -> str | None:
    """The recurrence rule's trigger text, or None: `recur_opens_24h` opens in
    24h, `recur_opens_7d` in 7d, or open and diagnosed `real` for over
    `recur_real_open_hours` hours."""
    stat = stat or {}
    if int(stat.get("opens_24h") or 0) >= int(cfg["recur_opens_24h"]):
        return f"{stat['opens_24h']} opens in 24h"
    if int(stat.get("opens_7d") or 0) >= int(cfg["recur_opens_7d"]):
        return f"{stat['opens_7d']} opens in 7d"
    opened_at = _parse_ts((episode or {}).get("opened_at"))
    if (verdict == "real" and opened_at is not None
            and (now - opened_at).total_seconds()
            > float(cfg["recur_real_open_hours"]) * 3600):
        return (f"open and diagnosed real for over "
                f"{float(cfg['recur_real_open_hours']):g}h")
    return None


# --- WP4: the closure state machine ---------------------------------------------


def _quiet_hours(severity: str, cfg: dict) -> float:
    if str(severity or "").lower() in ("page", "crit", "critical"):
        return float(cfg["quiet_crit_hours"])
    return float(cfg["quiet_warn_hours"])


def observe(settings, now: datetime, *, alerts, cleared, state: dict,
            cfg: dict, emit) -> dict:
    """Fold this pass's open set into episodes/clearing and emit the event
    rows. `emit` is the ledger append seam (one dict per event)."""
    episodes = state.setdefault("episodes", {})
    clearing = state.setdefault("clearing", {})
    open_now = {a.key: a for a in alerts or []}
    cleared = cleared or {}
    out = {"opened": 0, "flapped": 0, "closed": 0}

    # A clearing key that reappears inside its quiet period flapped (counted
    # toward recurrence); past the period the quiet completed first, so the
    # reopen is a fresh `opened`. A clearing key still absent past the period
    # is `closed`.
    for key in sorted(clearing):
        c = clearing[key]
        since = _parse_ts(c.get("since")) or now
        hours = _quiet_hours(c.get("severity"), cfg)
        quiet_done = (now - since).total_seconds() >= hours * 3600
        if key in open_now:
            a = open_now[key]
            if quiet_done:
                emit({"at": _iso(now), "event": "closed", "alert_key": key,
                      "code": c.get("code"), "service": c.get("service"),
                      "instance": c.get("instance"),
                      "severity": c.get("severity"), "quiet_hours": hours})
                out["closed"] += 1
                emit({"at": _iso(now), "event": "opened", "alert_key": key,
                      "code": a.code, "service": a.service,
                      "instance": a.instance, "severity": a.severity})
                episodes[key] = {"opened_at": str(a.first_seen or _iso(now)),
                                 "severity": a.severity, "code": a.code,
                                 "service": a.service, "instance": a.instance}
                out["opened"] += 1
            else:
                emit({"at": _iso(now), "event": "flapped", "alert_key": key,
                      "code": a.code, "service": a.service,
                      "instance": a.instance, "severity": a.severity,
                      "after_min": int((now - since).total_seconds() // 60)})
                episodes[key] = {"opened_at": str(a.first_seen
                                                  or c.get("opened_at")
                                                  or _iso(now)),
                                 "severity": a.severity, "code": a.code,
                                 "service": a.service, "instance": a.instance}
                out["flapped"] += 1
            del clearing[key]
        elif quiet_done:
            emit({"at": _iso(now), "event": "closed", "alert_key": key,
                  "code": c.get("code"), "service": c.get("service"),
                  "instance": c.get("instance"),
                  "severity": c.get("severity"), "quiet_hours": hours})
            del clearing[key]
            out["closed"] += 1

    # A key open the machine does not know opened; one it knew that is gone
    # turns `clearing`.
    for key in sorted(open_now):
        if key in episodes or key in clearing:
            continue
        a = open_now[key]
        emit({"at": _iso(now), "event": "opened", "alert_key": key,
              "code": a.code, "service": a.service, "instance": a.instance,
              "severity": a.severity})
        episodes[key] = {"opened_at": str(a.first_seen or _iso(now)),
                         "severity": a.severity, "code": a.code,
                         "service": a.service, "instance": a.instance}
        out["opened"] += 1
    for key in sorted(episodes):
        if key in open_now:
            continue
        ep = episodes.pop(key)
        old = cleared.get(key) or {}
        entry = {"since": _iso(now),
                 "severity": ep.get("severity") or old.get("severity") or "warn",
                 "code": ep.get("code") or old.get("code") or "",
                 "service": ep.get("service") or old.get("service") or "",
                 "instance": ep.get("instance") or old.get("instance") or "",
                 "opened_at": ep.get("opened_at") or "",
                 "verdict": str(old.get("verdict") or "")}
        clearing[key] = entry
        emit({"at": _iso(now), "event": "clearing", "alert_key": key,
              "code": entry["code"], "service": entry["service"],
              "instance": entry["instance"], "severity": entry["severity"],
              "quiet_hours": _quiet_hours(entry["severity"], cfg)})
    # A cleared key P1 knew but episodes never saw (a pre-P3 state file): it
    # still lands the watch - its open history is simply thinner.
    for key in sorted(cleared):
        if key in clearing or key in open_now:
            continue
        old = cleared[key] or {}
        entry = {"since": _iso(now),
                 "severity": str(old.get("severity") or "warn"),
                 "code": str(old.get("code") or ""),
                 "service": str(old.get("service") or ""),
                 "instance": str(old.get("instance") or ""),
                 "opened_at": "", "verdict": str(old.get("verdict") or "")}
        clearing[key] = entry
        emit({"at": _iso(now), "event": "clearing", "alert_key": key,
              "code": entry["code"], "service": entry["service"],
              "instance": entry["instance"], "severity": entry["severity"],
              "quiet_hours": _quiet_hours(entry["severity"], cfg)})
    return out


# --- WP5: the link check ---------------------------------------------------------


def _mail_robert(settings, key: str, link: dict, evidence: str, *,
                 mail=None) -> bool:
    """`fix_not_effective` is the one outcome Robert gets mailed about;
    hardware_alerts' mailbox path, fail-soft."""
    fn = mail or _send_mail
    try:
        from directive_queue_mcp import config as qconfig
        to = qconfig.human_actor("robert-claude")
        return bool(fn(settings, to,
                       f"alert triage: fix_not_effective - "
                       f"{link['repo']}/{link['file']} reached Done but alert "
                       f"`{key}` is still open ({evidence})",
                       f"alert-triage-{key[:40]}"))
    except Exception:                                                # noqa: BLE001
        return False


def _send_mail(settings, to: str, text: str, topic: str) -> bool:
    from directive_queue_mcp import mailbox_client
    try:
        s = mailbox_client.settings(actor=str(getattr(settings, "name", "")))
        if s.problems or not s.hubs or not s.token_file:
            return False
        mailbox_client.send(
            s.hubs, mailbox_client.token(s.token_file), s.agent, to, text,
            topic=topic,
            **mailbox_client.signature(s.agent, to, text, kind="fyi"))
        return True
    except Exception:                                                # noqa: BLE001
        return False


def check_links(settings, now: datetime, *, state: dict, open_now: dict,
                clearing: dict, stats: dict, emit, mail=None) -> list:
    """For every alert-key link with no verdict yet: when its directive reads
    Done, the alert's state settles the record - open means `fix_not_effective`
    (and Robert is mailed), `clearing` waits for the quiet watch, otherwise
    `fix_confirmed`."""
    resolved = []
    links = state.get("links") or {}
    for key in sorted(links):
        link = links[key]
        if not isinstance(link, dict) or link.get("result"):
            continue
        path = (repo_dir(settings, str(link.get("repo") or ""))
                / "docs" / "directives" / str(link.get("file") or ""))
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            from directive_queue_mcp import queue_block as qb
            block = qb.parse(text)
        except Exception:                                            # noqa: BLE001
            continue
        if block is None or block.status != "Done":
            continue
        if key in open_now or key in (state.get("episodes") or {}):
            stat = stats.get(key) or {}
            evidence = (f"still open - {int(stat.get('opens_7d') or 0)} opens "
                        f"in 7d, {int(stat.get('opens_24h') or 0)} in 24h")
            outcome = "fix_not_effective"
        elif key in clearing:
            continue                                # the quiet watch is settling
        else:
            stat = stats.get(key) or {}
            evidence = ("alert closed - no open episode on the ledger "
                        f"({int(stat.get('opens_7d') or 0)} opens in 7d)")
            outcome = "fix_confirmed"
        link["result"] = outcome
        link["resolved_at"] = _iso(now)
        mailed = (outcome == "fix_not_effective"
                  and _mail_robert(settings, key, link, evidence, mail=mail))
        emit({"at": _iso(now), "event": outcome, "alert_key": key,
              "repo": link.get("repo"), "file": link.get("file"),
              "evidence": evidence, "mailed": mailed})
        resolved.append({"alert_key": key, "file": link.get("file"),
                         "result": outcome})
    return resolved


# --- the pass --------------------------------------------------------------------


def run_pass(settings, now: datetime, *, alerts, cleared, state: dict,
             cfg: dict, post=None, books=None, mail=None,
             emit=None) -> dict:
    """One P3 pass, inside alert_triage.run's successful-fetch path: closure
    bookkeeping first, then recurrence->draft, then the Done link check.
    `emit`/`post`/`mail` are the test seams."""
    now = now or datetime.now()
    emit = emit or (lambda rec: _record(settings, rec))
    out = observe(settings, now, alerts=alerts, cleared=cleared, state=state,
                  cfg=cfg, emit=emit)
    out.update({"drafted": [], "appended": [], "listed": [], "deferred": [],
                "resolved": []})
    episodes = state.get("episodes") or {}
    clearing = state.get("clearing") or {}
    links = state.setdefault("links", {})
    open_now = {a.key: a for a in alerts or []}

    records = _rows(settings)
    stats = recurrence(records, now)
    today = now.date().isoformat()
    drafts = state.setdefault("drafts_today", {"date": today, "count": 0})
    if drafts.get("date") != today:
        drafts["date"], drafts["count"] = today, 0

    candidates = sorted(set(episodes) | set(clearing)
                        | {k for k, s in stats.items() if s["opens_7d"]})
    book_map = books
    for key in candidates:
        stat = stats.get(key) or {}
        verdict = ""
        if key in open_now:
            verdict = str((state.get("alerts") or {}).get(key, {})
                          .get("verdict") or "")
        verdict = verdict or str(stat.get("last_verdict") or "")
        reason = threshold_reason(stat, episodes.get(key), verdict, cfg, now)
        if reason is None:
            continue
        link = links.get(key)
        if link and link.get("file"):
            if link.get("noted_on") != today:
                line = (f"still recurring - {int(stat.get('opens_7d') or 0)} "
                        f"opens in 7d, {int(stat.get('opens_24h') or 0)} in "
                        f"24h; latest verdict `{verdict or 'none'}`")
                path = (repo_dir(settings, str(link.get("repo") or ""))
                        / "docs" / "directives" / str(link["file"]))
                if append_note(path, now, line):
                    link["noted_on"] = today
                    out["appended"].append(str(link["file"]))
                    emit({"at": _iso(now), "event": "evidence_note",
                          "alert_key": key, "repo": link.get("repo"),
                          "file": link.get("file")})
            continue

        info = _info_for(key, open_now, episodes, clearing, state)
        if book_map is None:
            book_map = load_runbooks(runbook_dir(settings, cfg))
        probe = Alert(key=key, code=info.get("code") or "",
                      service=info.get("service") or "",
                      instance=info.get("instance") or "",
                      severity=info.get("severity") or "warn")
        book = runbook_for(book_map, probe)
        owner = str(getattr(book, "owner_repo", "") or "")
        why = unwritable(settings, owner)
        if why is not None:
            listed = {"alert_key": key, "repo": owner, "why": why,
                      "reason": reason}
            out["listed"].append(listed)
            flag = state.setdefault("unwritable", {})
            if flag.get(key) != today:
                flag[key] = today
                emit({"at": _iso(now), "event": "unwritable",
                      "alert_key": key, "repo": owner, "why": why})
            continue
        repo_dir_ = repo_dir(settings, owner)
        existing = find_draft(repo_dir_, key)
        if existing is not None:
            from directive_queue_mcp import scanner
            links[key] = {"repo": owner,
                          "file": scanner.queue_name(existing),
                          "drafted_at": "", "result": "", "found": "queue"}
            continue                            # next pass appends the note
        if int(drafts["count"]) >= int(cfg["drafts_per_day"]):
            if key not in out["deferred"]:
                out["deferred"].append(key)
            flag = state.setdefault("deferred_on", {})
            if flag.get(key) != today:
                flag[key] = today
                emit({"at": _iso(now), "event": "deferred", "alert_key": key,
                      "reason": f"drafts_per_day {cfg['drafts_per_day']} hit"})
            continue
        quiet = f"{_quiet_hours(info.get('severity'), cfg):g}h"
        try:
            path = write_draft(settings, repo_dir_, key, info, stat, verdict,
                               reason, book, cfg, quiet, now,
                               snippets(records, key))
        except Exception as exc:                                    # noqa: BLE001
            # One key's unwritable/odd draft must not drop the rest of the
            # pass; the failure is stamped once a day, not every beat.
            flag = state.setdefault("draft_failed_on", {})
            if flag.get(key) != today:
                flag[key] = today
                emit({"at": _iso(now), "event": "draft_failed",
                      "alert_key": key, "repo": owner, "why": str(exc)[:200]})
            continue
        from directive_queue_mcp import scanner
        links[key] = {"repo": owner, "file": scanner.queue_name(path),
                      "drafted_at": _iso(now), "result": ""}
        drafts["count"] = int(drafts["count"]) + 1
        out["drafted"].append(f"{owner}/{scanner.queue_name(path)}")
        emit({"at": _iso(now), "event": "draft", "alert_key": key,
              "repo": owner, "file": scanner.queue_name(path),
              "reason": reason})
        if key in open_now:
            _slack_reply(settings, open_now[key],
                         f"recurring: draft directive {path.name} is in the "
                         "queue", cfg, post=post)

    out["resolved"] = check_links(settings, now, state=state,
                                  open_now=open_now, clearing=clearing,
                                  stats=stats, emit=emit, mail=mail)
    return out


def _info_for(key: str, open_now: dict, episodes: dict, clearing: dict,
              state: dict) -> dict:
    """Everything the draft needs for the key, newest source first: the live
    alert, the episode/clearing entry, P1's own row."""
    a = open_now.get(key)
    if a is not None:
        return {"code": a.code, "service": a.service, "instance": a.instance,
                "severity": a.severity, "slack_ts": a.slack_ts,
                "slack_channel": a.slack_channel, "first_seen": a.first_seen,
                "message": a.message}
    src = (episodes.get(key) or clearing.get(key)
           or (state.get("alerts") or {}).get(key) or {})
    return {"code": str(src.get("code") or ""),
            "service": str(src.get("service") or ""),
            "instance": str(src.get("instance") or ""),
            "severity": str(src.get("severity") or "warn"),
            "slack_ts": "", "slack_channel": "",
            "first_seen": str(src.get("opened_at")
                              or src.get("first_diagnosed_at") or ""),
            "message": ""}


# --- the digest feeds ------------------------------------------------------------


def closed_week(records, now: datetime, days: int = 7) -> list:
    """`closed` event rows in the trailing window - the rows a weekly digest
    reads off the ledger (WP4's 'feed the weekly digest')."""
    cutoff = now - timedelta(days=days)
    return [r for r in records or []
            if isinstance(r, dict) and r.get("event") == "closed"
            and (_parse_ts(r.get("at")) or datetime.min) >= cutoff]


UNAVAILABLE = ("unavailable - no alert_triage ledger (P1 not merged "
               "or never run)",)


def daily_section(settings, now: datetime, gaps: list) -> tuple | None:
    """The daily report's `## Alert triage` lines (WP3's 'one line in the
    daily summary'): today's drafts, closures, flaps and unwritable listings,
    plus the trailing-week closed count the weekly digest feeds on."""
    if settings is None:
        gaps.append("alert triage section: unavailable - no install settings")
        return None
    try:
        records = _rows(settings)
    except Exception as exc:                                        # noqa: BLE001
        gaps.append(f"alert triage section: could not read the ledger ({exc})")
        return None
    try:
        return _daily_lines(records, now)
    except Exception as exc:                                        # noqa: BLE001
        gaps.append(f"alert triage section: could not summarise ({exc})")
        return None


def _daily_lines(records: list, now: datetime) -> tuple:
    today = now.date().isoformat()
    day = [r for r in records
           if str(r.get("at") or "").startswith(today)]
    drafts = [f"{r.get('repo')}/{r.get('file')}"
              for r in day if r.get("event") == "draft"]
    unwritable_ = [r for r in day if r.get("event") == "unwritable"]
    lines = [
        f"alert triage: {len(drafts)} draft(s), "
        f"{sum(1 for r in day if r.get('event') == 'closed')} closed, "
        f"{sum(1 for r in day if r.get('event') == 'flapped')} flapped, "
        f"{sum(1 for r in day if r.get('event') == 'fix_not_effective')} "
        f"fix_not_effective, {len(unwritable_)} unwritable listed today"]
    if drafts:
        lines.append("drafts: " + ", ".join(drafts[:6]))
    if unwritable_:
        lines.append("unwritable: " + ", ".join(
            f"{r.get('repo') or '?'} ({r.get('alert_key')})"
            for r in unwritable_[:6]))
    lines.append(f"closed alerts (7d): {len(closed_week(records, now))} "
                 "- the weekly digest's feed")
    return tuple(lines)


# --- the replay (section 5 verification) ------------------------------------------


def expand_history(history: dict) -> list:
    """A recorded week -> [(t, [feed rows])] snapshots. `history` is
    {"start", "step_minutes", "days", "series": [{"alert": <feed record>,
    "episodes": [[open_at, close_at], ...]}]}; a series' alert record is open
    exactly while t sits inside one of its episodes."""
    start = _parse_ts(history.get("start"))
    step = timedelta(minutes=int(history.get("step_minutes") or 60))
    end = start + timedelta(days=int(history.get("days") or 7))
    episodes = [(_parse_ts(a), _parse_ts(b), s.get("alert") or {})
                for s in history.get("series") or []
                for a, b in s.get("episodes") or []]
    out = []
    t = start
    while t < end:
        rows = []
        for opened, closed, base in episodes:
            if opened <= t < closed:
                rec = dict(base)
                rec["state"] = "open"
                rec["first_seen"] = rec.get("first_seen") or opened.isoformat()
                rec["last_seen"] = t.isoformat()
                rows.append(rec)
        out.append((t, rows))
        t += step
    return out


def replay(settings, history: dict, *, cfg: dict | None = None,
           books=None, run_cmd=None, post=None) -> dict:
    """Replay a week of recorded alert history through the real triage pass
    and report what the lane would have produced: the drafts (once per
    recurring key), the event tallies and the paths written."""
    from agentflow_loop import alert_triage as at
    cfg = cfg or at._cfg(settings)
    books = at.load_runbooks(runbook_dir(settings, cfg)) \
        if books is None else books
    run_cmd = run_cmd or (lambda argv, t: {"rc": 0, "out": ""})
    post = post or (lambda *a, **k: True)
    for t, rows in expand_history(history):
        at.run(settings, t, cfg=cfg, books=books,
               fetch=lambda rows=tuple(rows): (list(rows), "alerts"),
               run_cmd=run_cmd, post=post)
    records = _rows(settings)
    drafts = {str(r.get("alert_key")): f"{r.get('repo')}/{r.get('file')}"
              for r in records if r.get("event") == "draft"}
    events = ("opened", "clearing", "flapped", "closed", "draft",
              "evidence_note", "deferred", "unwritable",
              "fix_confirmed", "fix_not_effective")
    return {"drafts": drafts,
            "events": {ev: sum(1 for r in records if r.get("event") == ev)
                       for ev in events},
            "records": len(records)}
