"""The orchestrator-digest picture: status documents plus the local queue
scan -> the five-section model (Devices / Ongoing / Remaining / Resolved /
Attention). Pure functions - every machine read arrives in `got` from
orchestrator_digest._gather; the only config reads are [collective] (the
peer-stale limit), [wip] (blocked_days, the Review cap) and `protected`,
matching the command module's own posture. See orchestrator_digest.py for
the command contract this model serves.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

FIRST_RUN_WINDOW = timedelta(hours=24)    # no baseline: Resolved shows this window only
DONE_LABELS = frozenset({"Done", "Done (legacy)"})
BUCKET_LABELS = ("Approved", "Queued", "Review")
QUEUE_LABELS = ("Approved", "In progress", "Review", "Blocked")


def _dt(value) -> datetime | None:
    """ISO -> naive datetime (the status documents' own stamp convention);
    an aware stamp is read as the same instant in local time."""
    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return at.astimezone().replace(tzinfo=None) if at.tzinfo else at


def _runs_of(doc: dict) -> tuple[list, int]:
    """(agentflow run dicts, other_count) from a status document's runs block."""
    runs = doc.get("runs") if isinstance(doc.get("runs"), dict) else {}
    named = [r for r in runs.get("agentflow") or [] if isinstance(r, dict)]
    try:
        other = int(runs.get("other_count") or 0)
    except (TypeError, ValueError):
        other = 0
    return named, other


def _device_row(doc, *, install: str, last_seen, now: datetime,
                stale_s: float, error: str = "", detail: str = "") -> dict:
    """One Devices entry. `no_status` is the directive's exact staleness rule:
    doc None, an error, or an age over the stale limit - never shown healthy."""
    from agentflow_loop import peers
    doc = doc if isinstance(doc, dict) else None
    age = peers._age_s(last_seen, now) if last_seen else None
    if doc is None or error or (age is not None and age > stale_s):
        return {"install": install, "label": install, "no_status": True,
                "last_seen": last_seen, "age_s": age,
                "error": error, "detail": detail}
    power = doc.get("power") if isinstance(doc.get("power"), dict) else {}
    named, other = _runs_of(doc)
    budget = next((str(b).strip() for b in doc.get("budget") or []
                   if str(b).strip()), "")
    last_error = str(doc.get("last_error") or "").splitlines()
    return {
        "install": install,
        "label": str(doc.get("label") or install),
        "role": str(doc.get("role") or ""),
        "head": str(doc.get("head") or ""),
        "behind": doc.get("behind"),
        "power_mode": str(power.get("mode") or "normal"),
        "power_until": power.get("until"),
        "runs_live": len(named) + other,
        "queue": {label: peers._queue_count(doc.get("queue"), label)
                  for label in QUEUE_LABELS},
        "budget": budget[:60] or None,
        "last_error": last_error[0][:80] if last_error and last_error[0] else None,
        "no_status": False,
        "last_seen": last_seen, "age_s": age,
        "error": "", "detail": "",
    }


def _ongoing_row(doc: dict, index: dict, now: datetime, *, self_: bool) -> dict:
    """One device's Ongoing group: live runs (elapsed from their `since`) and
    the queue's named In progress rows. Self's rows enrich from the local scan
    (branch, last-touched); a peer's doc names AgentFlow files only (C2)."""
    runs = []
    named, other = _runs_of(doc)
    for r in named:
        started = _dt(r.get("since"))
        runs.append({
            "key": "/".join(str(x) for x in (r.get("repo"), r.get("file")) if x),
            "agent": r.get("agent"), "lane": r.get("lane"),
            "elapsed_s": (now - started).total_seconds() if started else None})
    queue = doc.get("queue") if isinstance(doc.get("queue"), dict) else {}
    afq = queue.get("agentflow") if isinstance(queue.get("agentflow"), dict) else {}
    in_prog = []
    for name in afq.get("In progress") or []:
        d = index.get(str(name)) if self_ else None
        touched = None
        if d is not None:
            try:
                touched = now.timestamp() - float(getattr(d, "last_modified", 0) or 0)
            except (TypeError, ValueError, OSError):
                touched = None
        repo = getattr(d, "repo", None) if d is not None else None
        in_prog.append({"key": f"{repo}/{name}" if repo else str(name),
                        "branch": getattr(d, "branch", None) if d else None,
                        "touched_s": touched})
    return {"label": str(doc.get("label") or doc.get("install") or "?"),
            "runs": runs, "other_runs": other, "in_progress": in_prog}


def _blocked_note(d) -> str:
    """The note on the row's newest `-> Blocked` transition - the queue log's
    own `at · actor · old -> new - note` line, scorecard._LINE_RE's parse."""
    from agentflow_loop import scorecard
    note = ""
    for raw in getattr(d, "queue_log", ()) or ():
        m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
        if m and m.group("new").strip() == "Blocked":
            note = (m.group("note") or "").strip()
    return note


def _self_stamp(rows: list, doc: dict | None) -> str:
    """This install's work-state stamp: the newest directive mtime in the scan.
    The doc's own updated_at is rebuilt on every call, so it cannot be one."""
    latest = 0.0
    for d in rows or []:
        try:
            latest = max(latest, float(getattr(d, "last_modified", 0) or 0))
        except (TypeError, ValueError):
            continue
    if latest:
        return datetime.fromtimestamp(latest).isoformat(timespec="seconds")
    return str((doc or {}).get("updated_at") or "")


def model(settings, seams, got: dict, errors: dict[str, str],
          prior: dict | None, since, now: datetime) -> dict:
    """gather's raw reads -> the full digest model. `prior` is the stored
    baseline (done set + per-device stamps), `since` the --since peek
    horizon; both None means first run (Resolved shows the last 24 h)."""
    from agentflow_loop import collective_peers, wip
    conf = getattr(settings, "collective", None) or {}
    stale_s = collective_peers._peer_stale_s(conf)
    protected = frozenset(getattr(settings, "protected", None) or ())
    rows = [d for d in (got.get("queue") or [])
            if getattr(d, "repo", None) not in protected]
    unknown = dict(errors)

    # queue_name -> row; an AgentFlow row wins a same-name collision because a
    # status doc's named rows are always AgentFlow's (C2).
    index = {}
    for d in rows:
        name = str(getattr(d, "queue_name", "")
                   or Path(getattr(d, "path", "")).name)
        if name not in index or getattr(d, "repo", "") == "AgentFlow":
            index[name] = d

    devices, ongoing, attention = [], [], []
    self_doc = got.get("self") if isinstance(got.get("self"), dict) else None
    if self_doc is not None:
        dev = _device_row(self_doc,
                          install=str(self_doc.get("install")
                                      or getattr(settings, "name", "?")),
                          last_seen=self_doc.get("updated_at"),
                          now=now, stale_s=stale_s)
        dev["stamp"] = _self_stamp(rows, self_doc)
        devices.append(dev)
        # The same rule as every peer: a stale self doc is NO STATUS, lands in
        # Attention and contributes no Ongoing group - missing data is never
        # good news, including our own install's.
        if dev["no_status"]:
            attention.append(f"{dev['install']}: NO STATUS "
                             f"(last seen {dev['last_seen'] or 'never'})")
        else:
            ongoing.append(_ongoing_row(self_doc, index, now, self_=True))
    for entry in (got.get("peers") or []):
        if not isinstance(entry, dict):
            continue
        doc = entry.get("doc") if isinstance(entry.get("doc"), dict) else None
        dev = _device_row(doc, install=str(entry.get("install") or "?"),
                          last_seen=entry.get("last_seen")
                          or (doc or {}).get("updated_at"),
                          now=now, stale_s=stale_s,
                          error=str(entry.get("error") or ""),
                          detail=str(entry.get("detail") or ""))
        dev["stamp"] = str((doc or {}).get("updated_at")
                           or entry.get("last_seen") or "")
        devices.append(dev)
        if dev["no_status"]:
            attention.append(f"{dev['install']}: NO STATUS "
                             f"(last seen {dev['last_seen'] or 'never'})")
        else:
            ongoing.append(_ongoing_row(doc, index, now, self_=False))

    # Remaining: Approved/Queued/Review rows grouped by repo (the local scan -
    # the one place every repo's rows are named); Blocked rows separately.
    buckets: dict[str, dict[str, list]] = {}
    blocked = []
    done: dict[str, datetime | None] = {}
    for d in rows:
        label = getattr(d, "queue_label", None)
        repo = str(getattr(d, "repo", "") or "?")
        name = str(getattr(d, "queue_name", "")
                   or Path(getattr(d, "path", "")).name)
        if label in BUCKET_LABELS:
            buckets.setdefault(repo, {b: [] for b in BUCKET_LABELS})[label].append(name)
        elif label == "Blocked":
            blocked.append({"repo": repo, "file": name, "note": _blocked_note(d)})
        elif label in DONE_LABELS:
            try:
                touched = datetime.fromtimestamp(
                    float(getattr(d, "last_modified", 0) or 0))
            except (TypeError, ValueError, OSError):
                touched = None
            done[f"{repo}/{name}"] = touched

    # Resolved: the state-file diff; --since and a first run use a time window.
    stamps = {d["install"]: d.get("stamp") or "" for d in devices}
    if since is not None:
        resolved = sorted(k for k, t in done.items() if t and t > since)
        changed = any((t := _dt(s)) is not None and t > since
                      for s in stamps.values())
    elif prior is not None:
        resolved = sorted(set(done) - set(prior.get("done") or []))
        stored = prior.get("devices") or {}
        changed = any(stamps[i] != stored.get(i) for i in stamps)
    else:
        horizon = now - FIRST_RUN_WINDOW
        resolved = sorted(k for k, t in done.items() if t and t >= horizon)
        changed = True

    # Attention: (b) stale Blocked rows, (c) Review piles over the cap - the
    # wip module's own checks, persist=False (a read must never write).
    wip_seams = getattr(seams, "wip", None)
    if wip_seams is not None:
        try:
            cfg = getattr(settings, "wip", None) or {}
            days = int(cfg.get("blocked_days", wip.BLOCKED_DAYS))
            for r in wip.stale_blocked(getattr(settings, "workspace", "."),
                                       protected, now,
                                       blocked_days=days, seams=wip_seams):
                line = (f"{r['repo']}/{r['file']}: Blocked {r['days']}d "
                        f"({r['suggestion']})")
                if r.get("note"):
                    line += f" - {str(r['note'])[:80]}"
                attention.append(line)
            for repo in sorted(buckets):
                n = len(buckets[repo]["Review"])
                if not n:
                    continue
                cap = wip.caps(repo, settings, now, seams=wip_seams,
                               persist=False).review_cap
                if n > cap:
                    attention.append(f"{repo}: Review pile {n} over cap {cap}")
        except Exception as exc:                                          # noqa: BLE001
            unknown["wip"] = f"{type(exc).__name__}: {exc}"

    # (d) the same filename In progress on two devices - the published queue
    # names only carry AgentFlow files, so this is an AgentFlow-row check.
    claimed: dict[str, set] = {}
    for og in ongoing:
        for item in og["in_progress"]:
            claimed.setdefault(str(item["key"]).rsplit("/", 1)[-1], set()).add(og["label"])
    for name, labels in sorted(claimed.items()):
        if len(labels) > 1:
            attention.append(f"{name}: In progress on "
                             f"{' + '.join(sorted(labels))}")
    # (e) a paused device still showing live runs.
    for dev in devices:
        if not dev["no_status"] and dev.get("power_mode") == "paused" \
                and dev.get("runs_live"):
            attention.append(f"{dev['label']}: power paused but "
                             f"{dev['runs_live']} live run(s)")

    for name, err in sorted(unknown.items()):
        attention.append(f"{name}: unknown ({err})")

    nothing_new = (prior is not None or since is not None) and not unknown \
        and not attention and not resolved and not changed

    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "install": str(getattr(settings, "name", "") or ""),
        "first_run": prior is None and since is None,
        "since": since.isoformat() if since else None,
        "devices": devices,
        "ongoing": ongoing,
        "remaining": {"by_repo": {r: buckets[r] for r in sorted(buckets)},
                      "blocked": blocked},
        "resolved": [{"repo": k.split("/", 1)[0], "file": k.split("/", 1)[1]}
                     for k in resolved],
        "attention": attention,
        "unknown": [{"source": n, "error": e} for n, e in sorted(unknown.items())],
        "changed": changed,
        "nothing_new": nothing_new,
        "baseline": {"done": sorted(done), "devices": stamps},
    }
