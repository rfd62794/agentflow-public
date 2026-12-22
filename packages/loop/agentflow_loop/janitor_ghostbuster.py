"""The `ghostbuster` janitor kind: reap reused-pid ghost run records, never
the processes (Ghost_Buster_Janitor_Directive).

Every cycle `agentflow dead-agents` reports the same N ghost records -
runs.jsonl rows whose recorded pid is alive but is not the recorded run
(Windows reuses pids fast; a dead dispatch's pid now belongs to Chrome or a
service). dead-agents DETECTS and reports them and prunes expired leases;
nothing reaps the record, so the ghosts keep masquerading as in-flight
capacity. This kind is the reaper: classify every newest-per-row run record,
mark the ghosts dead with cause ghost-pid-reuse (or orphan-record), clear the
devin harness record's live verdict and any matching expired agent-lease, and
write <state_dir>/janitor/ghostbuster/report.{json,md}. A reaped record whose
queue row still reads In progress is named under queue_followup - the
overseer/beat owns the row move, never the janitor.

It never signals a process: no kill, taskkill, os.kill, Terminate or signal,
on any class, for any reason. The pid is somebody else's now.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import dead_agents_newest
from agentflow_loop import janitor_ghostbuster_facts as facts

KIND = "ghostbuster"

_STATE_DIRNAME = "ghostbuster"
REPORT_JSON = "report.json"
REPORT_MD = "report.md"
_MAIL_STATE = "mail.json"

DEFAULT_MIN_AGE_MIN = 120.0
DEFAULT_ORPHAN_AGE_DAYS = 7.0
DEFAULT_MAX_REAPS_PER_PASS = 20
DEFAULT_MAIL_COOLDOWN_MIN = 360.0
DEFAULT_LEASE_TTL_MINUTES = 60.0

#: Classes whose rows a live pass may reap (apply + not dry-run).
_REAPABLE = ("ghost", "orphan_record")


def _kind_cfg(settings) -> dict:
    """[janitor.ghostbuster] - a plain permissive sub-table, like every kind."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    sec = get(KIND, {})
    sec = sec if isinstance(sec, dict) else {}
    return {"min_age_min": float(sec.get("min_age_min", DEFAULT_MIN_AGE_MIN)),
            "orphan_age_days": float(sec.get("orphan_age_days", DEFAULT_ORPHAN_AGE_DAYS)),
            "apply": bool(sec.get("apply", False)),
            "max_reaps_per_pass": int(sec.get("max_reaps_per_pass",
                                              DEFAULT_MAX_REAPS_PER_PASS)),
            "mail_cooldown_min": float(sec.get("mail_cooldown_min",
                                               DEFAULT_MAIL_COOLDOWN_MIN)),
            "lease_ttl_minutes": float(sec.get("lease_ttl_minutes",
                                               DEFAULT_LEASE_TTL_MINUTES))}


# --- default seams: every world read/write is injectable --------------------------


def _default_run_records(settings):
    """Every runs.jsonl line for this install - kill._read_records' shape."""
    from agentflow_loop import kill
    return kill._read_records(settings.dispatch_logs / "runs.jsonl")


def _default_directive_map(settings) -> dict:
    """(repo, queue-file) -> DirectiveInfo, lowercase keys - kill._directive_map's
    shape, built straight off the workspace scan (janitor passes carry no deps)."""
    try:
        from directive_queue_mcp import scanner
        directives = scanner.scan_workspace(Path(settings.workspace))
    except Exception:                                                    # noqa: BLE001
        return {}
    try:
        qname = scanner.queue_name
    except Exception:                                                    # noqa: BLE001
        qname = lambda p: p.name
    out = {}
    for d in directives:
        path = getattr(d, "path", None)
        if path is not None:
            out[(str(getattr(d, "repo", "") or "").lower(),
                 qname(path).lower())] = d
    return out


def _default_mark_run(settings, rec: dict, cause: str, now: datetime) -> None:
    """Append the ghost reap marker to runs.jsonl: same line shape as
    kill._mark_run (ended + cause instead of smart_kill/evidence) plus the
    record's own `started`, so newest-wins picks the marker over the ghost
    line. It deliberately carries NO pid - a marker is not a live process, and
    dead-agents skips pid-less records instead of re-reporting the ghost."""
    record = {
        "repo": rec.get("repo"), "file": rec.get("file"), "agent": rec.get("agent"),
        "started": rec.get("started"), "ended": now.isoformat(timespec="seconds"),
        "dead": True, "cause": cause, "ghost_pid": rec.get("pid"),
    }
    runs_path = Path(settings.dispatch_logs) / "runs.jsonl"
    runs_path.parent.mkdir(parents=True, exist_ok=True)
    with open(runs_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _default_devin_record(rec: dict):
    """The devin harness's own run record for this dispatch (its `state` field
    is the live verdict), matched on the record's agent_id; None when the
    harness store is absent, unreadable, or has no live claim on this run."""
    agent_id = str(rec.get("agent_id") or "")
    if not agent_id:
        return None
    try:
        from devin_cli_mcp import runs as devin_runs
        for record in devin_runs.all_records():
            if record.agent_id == agent_id and record.state == "running":
                return record
    except Exception:                                                    # noqa: BLE001
        return None
    return None


def _default_devin_reap(record, cause: str, now: datetime) -> None:
    """Clear the harness record's live verdict: exited_unreported is the
    existing "ended without a report" state; the note carries this kind's
    cause. Never touches the run's pid."""
    from devin_cli_mcp import runs as devin_runs
    record.state = "exited_unreported"
    record.note = (f"{cause}: recorded pid {record.pid} is another process; "
                   f"reaped by the ghostbuster janitor at "
                   f"{now.isoformat(timespec='seconds')}")
    devin_runs.save(record)


def _default_leases_path(settings) -> Path:
    return Path(settings.state_dir) / "agent-leases.json"


def _default_leases_load(path) -> dict:
    from agentflow_budget import leases as leases_mod
    return leases_mod._load(path)


def _default_leases_drop(path, lease_keys, pending_idx) -> dict:
    """Remove exactly the named lease keys / pending indices from the file;
    returns {"dropped_leases": n, "dropped_pending": n}."""
    from agentflow_budget import leases as leases_mod
    data = leases_mod._load(path)
    if not data:
        return {"dropped_leases": 0, "dropped_pending": 0}
    leases = data.get("leases") or {}
    dropped_leases = sum(1 for k in lease_keys if leases.pop(k, None) is not None)
    pending = data.get("pending") or []
    dropped_pending = 0
    for i in sorted(set(pending_idx), reverse=True):
        if 0 <= i < len(pending):
            pending.pop(i)
            dropped_pending += 1
    if dropped_leases or dropped_pending:
        data["leases"], data["pending"] = leases, pending
        leases_mod._save(path, data)
    return {"dropped_leases": dropped_leases, "dropped_pending": dropped_pending}


def extra_seams(settings) -> dict:
    """The ghostbuster readers/writers janitor.default_seams folds in. A test's
    seams namespace simply omits them: absent seams mean skip, never probe.
    `directive`'s workspace scan memoizes to one map per pass - a
    `_default_directive_map` rescan per record was a pass-time leak
    (Janitor_Pass_Respects_Budget)."""
    directive_map = {}

    def _directive(repo, file):
        if "map" not in directive_map:
            directive_map["map"] = _default_directive_map(settings)
        return directive_map["map"].get(
            (str(repo).lower(), str(file).lower()))

    return {"run_records": lambda: _default_run_records(settings),
            "directive": _directive,
            "mark_run": lambda rec, cause, now: _default_mark_run(
                settings, rec, cause, now),
            "devin_record": _default_devin_record,
            "devin_reap": _default_devin_reap,
            "leases_path": lambda: _default_leases_path(settings),
            "leases_load": _default_leases_load,
            "leases_drop": _default_leases_drop}


# --- report -----------------------------------------------------------------------


def _report_dir(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / _STATE_DIRNAME


def _report_md(report: dict) -> str:
    lines = [f"# ghostbuster pass {report.get('ts', '')}",
             "",
             f"apply={report.get('apply')} reaped={report.get('reaped', 0)} "
             f"leases_dropped={report.get('leases_dropped', 0)}",
             "",
             "| class | record | pid | live process | reason / action |",
             "|---|---|---|---|---|"]
    order = {cls: i for i, cls in enumerate(facts.CLASSES)}
    for row in sorted(report.get("rows") or [],
                      key=lambda r: order.get(r.get("class"), len(order))):
        live = ""
        if row.get("live_name"):
            live = str(row["live_name"])
            if row.get("live_created"):
                live += f" @{row['live_created']:g}"
        lines.append(f"| {row.get('class')} | {row.get('repo')}/{row.get('file')} "
                     f"| {row.get('pid')} | {live} | {row.get('reason')} "
                     f"-> {row.get('action', 'kept')} |")
    follow = report.get("queue_followup") or []
    if follow:
        lines += ["", "## queue_followup (the beat owns the row move)"]
        lines += [f"- {f}" for f in follow]
    return "\n".join(lines) + "\n"


def _save_report(settings, report: dict) -> None:
    try:
        out_dir = _report_dir(settings)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / REPORT_JSON).write_text(
            json.dumps(report, indent=1, sort_keys=True, default=str),
            encoding="utf-8")
        (out_dir / REPORT_MD).write_text(_report_md(report), encoding="utf-8")
    except (OSError, TypeError, AttributeError):
        pass


def load_report(settings) -> dict:
    """The last pass's report.json; {} when absent or unreadable."""
    try:
        data = json.loads((_report_dir(settings) / REPORT_JSON)
                          .read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# --- escalation --------------------------------------------------------------------


def _mail_once(settings, text: str, now: datetime, seams, cooldown_min: float) -> None:
    """One mail per cooldown, and identical text is never re-sent. The stamp
    lives beside the report; a failed send is not stamped. Inert without a
    send_mail seam."""
    send = getattr(seams, "send_mail", None)
    if send is None:
        return
    path = _report_dir(settings) / _MAIL_STATE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if isinstance(state, dict) and state.get("text") == text:
        return                                        # identical text: never re-sent
    try:
        sent_at = datetime.fromisoformat(str(state.get("ts")))
        if (now.replace(tzinfo=None) - sent_at.replace(tzinfo=None)) \
                .total_seconds() < cooldown_min * 60:
            return
    except (TypeError, ValueError, AttributeError):
        pass
    try:
        from agentflow_loop import hardware_alerts
        to = hardware_alerts._overseer_actor(settings) or "all"
        sent = send(settings, to, text, "janitor-ghostbuster")
    except Exception:                                                    # noqa: BLE001
        sent = False
    if sent:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"ts": now.isoformat(), "text": text}),
                            encoding="utf-8")
        except OSError:
            pass


# --- the pass -----------------------------------------------------------------------


def _work_ids(rec: dict) -> list[str]:
    """Slug spellings an agent-lease's work_id may carry for this record."""
    repo, file = str(rec.get("repo") or ""), str(rec.get("file") or "")
    if not (repo and file):
        return []
    try:
        from agentflow_budget import lineage
        return [lineage.directive_slug(repo, file)]
    except Exception:                                                    # noqa: BLE001
        return [file]


def ghostbuster(settings, now, seams, out, ctx) -> None:
    """One pass: classify every newest-per-row run record, write the report,
    and - only on a live apply pass - reap the ghost/orphan records' state."""
    from agentflow_loop import janitor, janitor_budget, kill

    cfg = _kind_cfg(settings)
    applying = not ctx["dry_run"] and cfg["apply"]
    report = {"ts": now.isoformat(timespec="seconds"),
              "apply": bool(cfg["apply"]), "dry_run": bool(ctx["dry_run"]),
              "rows": [], "queue_followup": [], "reaped": 0,
              "leases_dropped": 0, "counts": {}}
    run_records = getattr(seams, "run_records", None)
    if run_records is None:
        return            # no seam scoped the run store - inert, like
                          # janitor_disk's absent disk_free_gb: never probe for one
    try:
        records = list(run_records() or [])
    except Exception as exc:                                             # noqa: BLE001
        out["errors"].append(f"{KIND}: run records unreadable: {exc}")
        records = []
    records, superseded = dead_agents_newest.split_newest(records)
    report["superseded"] = superseded
    try:
        procs = list(seams.list_processes() or [])
    except Exception:                                                    # noqa: BLE001
        procs = None
    table = None
    if procs:
        table = {}
        for p in procs:
            try:
                table[int(p["pid"])] = p
            except (TypeError, ValueError, KeyError):
                continue
    lease_keys, pending_idx = [], []
    reaps = 0
    for rec in janitor_budget.budgeted_rows(ctx, KIND, records, out):
        repo, file = str(rec.get("repo") or ""), str(rec.get("file") or "")
        label = f"{repo}/{file}"
        pid = facts.pid_of(rec)
        try:
            is_prot = getattr(seams, "is_protected", None)
            protected = True if is_prot is None else bool(is_prot(repo))
        except Exception:                                                # noqa: BLE001
            protected = True                # unreadable protection list: never touch
        directive = None
        try:
            dfn = getattr(seams, "directive", None)
            directive = dfn(repo, file) if dfn is not None else None
        except Exception:                                                # noqa: BLE001
            directive = None
        status = kill._status_of(directive)
        proc = table.get(pid) if table is not None else None
        try:
            row = facts.classify(rec, proc, now=now,
                                 min_age_min=cfg["min_age_min"],
                                 orphan_age_days=cfg["orphan_age_days"],
                                 protected=protected,
                                 row_status=status or None,
                                 branch=kill._branch(directive),
                                 table_ok=table is not None)
        except Exception as exc:                                         # noqa: BLE001
            out["errors"].append(f"{KIND}: {label}: classify failed: {exc}")
            continue
        report["counts"][row["class"]] = report["counts"].get(row["class"], 0) + 1
        cause = facts.GHOST_CAUSE if row["class"] == "ghost" else facts.ORPHAN_CAUSE
        if row["class"] in _REAPABLE:
            if status == "In progress":
                followup = f"{label} still In progress; the beat owns the row move"
                report["queue_followup"].append(followup)
                out["reported"].append(f"{KIND}: queue_followup {followup}")
            mark_fn = getattr(seams, "mark_run", None)
            if reaps >= cfg["max_reaps_per_pass"]:
                row["action"] = f"cap: max_reaps_per_pass {cfg['max_reaps_per_pass']}"
                out["reported"].append(f"{KIND}: {label} - {row['action']}")
            elif not applying or mark_fn is None:
                row["action"] = "report-only" if not cfg["apply"] else "dry-run"
                if mark_fn is None:
                    row["action"] += " (no mark_run seam)"
                out["reported"].append(
                    f"{KIND}: {label} - {row['class']} ({row['reason']}) {row['action']}")
            else:
                try:
                    mark_fn(rec, cause, now)
                    devin_rec = getattr(seams, "devin_record", lambda r: None)(rec)
                    if devin_rec is not None:
                        seams.devin_reap(devin_rec, cause, now)
                    lease_keys_i, pending_i = _matching_leases(
                        seams, rec, cfg, now)
                    lease_keys += lease_keys_i
                    pending_idx += pending_i
                    row["action"] = f"reaped ({cause})"
                    reaps += 1
                    out["reaped"].append(
                        f"{KIND}: {label} - marked dead ({cause})")
                except Exception as exc:                                 # noqa: BLE001
                    row["action"] = f"reap failed: {exc}"
                    out["errors"].append(f"{KIND}: {label}: reap failed: {exc}")
        else:
            row["action"] = "kept"
            if row["class"] == "ambiguous":
                out["reported"].append(f"{KIND}: {label} - ambiguous: {row['reason']}")
            elif row["class"] == "protected":
                out["skipped"].append(f"{KIND}: {label} - {row['reason']}")
        report["rows"].append(row)
    if applying and (lease_keys or pending_idx):
        try:
            dropped = seams.leases_drop(seams.leases_path(), lease_keys, pending_idx)
            report["leases_dropped"] = int(dropped.get("dropped_leases") or 0) \
                + int(dropped.get("dropped_pending") or 0)
        except Exception as exc:                                         # noqa: BLE001
            out["errors"].append(f"{KIND}: lease prune failed: {exc}")
    report["reaped"] = reaps
    deferred = [d for d in out.get("deferred", ()) if d.startswith(KIND)]
    if deferred:
        report["deferred"] = deferred   # a budgeted pass is partial, honestly
    ambiguous = report["counts"].get("ambiguous", 0)
    if not ctx["dry_run"] and (reaps or ambiguous):
        _mail_once(
            settings,
            f"ghostbuster: {reaps} reaped, "
            f"{report['counts'].get('ghost', 0)} ghost(s), "
            f"{report['counts'].get('orphan_record', 0)} orphan record(s), "
            f"{ambiguous} ambiguous - {len(report['queue_followup'])} queue row(s) "
            "need the beat",
            now, seams, cfg["mail_cooldown_min"])
    if ctx["log"]:
        _save_report(settings, report)
        janitor._log(settings, {"kind": KIND, "reaped": reaps,
                                "counts": report["counts"],
                                "queue_followup": len(report["queue_followup"]),
                                "apply": bool(cfg["apply"]),
                                "dry_run": bool(ctx["dry_run"])})


def _matching_leases(seams, rec: dict, cfg: dict, now: datetime) -> tuple[list, list]:
    """Expired lease keys / pending indices matching this reaped record. Any
    read failure reads as none - a reap never blocks on the lease file."""
    load = getattr(seams, "leases_load", None)
    path_fn = getattr(seams, "leases_path", None)
    if load is None or path_fn is None:
        return [], []
    try:
        data = load(path_fn()) or {}
    except Exception:                                                    # noqa: BLE001
        return [], []
    from agentflow_budget import leases as leases_mod
    match = facts.stale_lease_matches(
        data, now, ttl_minutes=cfg["lease_ttl_minutes"],
        pending_ttl_minutes=leases_mod.PENDING_TTL_MINUTES,
        agent_ids=[rec.get("agent_id")], work_ids=_work_ids(rec))
    return match["leases"], match["pending"]


# --- doctor -------------------------------------------------------------------------


def doctor_checks(settings, *, now: datetime | None = None) -> list[tuple[bool, str]]:
    """The `ghosts:` block: rendered from the last saved report - doctor never
    walks the process table live. A missing report is ok information."""
    now = now or datetime.now(timezone.utc)
    report = load_report(settings)
    if not report:
        return [(True, "ghosts: no ghostbuster pass recorded yet")]
    counts = report.get("counts") or {}
    ghosts = int(counts.get("ghost") or 0)
    orphans = int(counts.get("orphan_record") or 0)
    ambiguous = int(counts.get("ambiguous") or 0)
    followups = len(report.get("queue_followup") or [])
    head = (f"ghosts: {ghosts} ghost record(s), {orphans} orphan record(s), "
            f"{ambiguous} ambiguous, {report.get('reaped', 0)} reaped "
            f"(pass {report.get('ts', '?')}, apply={report.get('apply')})")
    pending = ghosts + orphans - int(report.get("reaped") or 0)
    ok = pending <= 0 and ambiguous == 0
    rows = [(ok, head)]
    for line in (report.get("queue_followup") or [])[:5]:
        rows.append((False, f"ghosts: queue followup - {line}"))
    if followups > 5:
        rows.append((False, f"ghosts: ... and {followups - 5} more queue followups"))
    return rows
