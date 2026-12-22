"""Alert triage phase 2 (Alert_Triage_P2_AutoFix): the fix contract and the
auto-fix machinery - the write-class gate, the fix hash + Robert's
sign-off, the WP1 gates, the executor glue, the verify watch, the
fix_failed escalation, the daily line and the doctor line, plus the small
state/ledger helpers the lane and this module share (split out of
alert_triage.py to keep every module under the 600-line architecture
ratchet).

The lane's own helpers (_cfg, Alert, _slack_reply) stay in
alert_triage.py; this module reaches them through lazy function-level
imports so the dependency stays one-way - alert_triage imports this
module at load time, this module never imports it at top level.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from agentflow_loop.alert_triage_exec import (  # noqa: F401  (re-exported)
    _run_one,
    diagnose,
    run_fix,
)
from agentflow_loop.alert_triage_runbooks import (
    Runbook,
    _PSQL_WRITE,
    _basename,
    _check_argv,
    _fix_inner,
    _is_gcs_rm,
    _psql_query,
)

if TYPE_CHECKING:  # pragma: no cover
    from agentflow_loop.alert_triage import Alert

STATE_FILE = "alert_triage_state.json"


# --- shared state + ledger helpers (the lane's, used by both halves) ---------


def _load_state(settings) -> dict:
    try:
        data = json.loads((Path(settings.state_dir) / STATE_FILE)
                          .read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"alerts": {}, "metrics": {"seen": 0, "diagnosed": 0,
                                      "real": 0, "noise": 0, "unknown": 0},
            "runbook_gaps": []}


def _save_state(settings, state: dict) -> None:
    path = Path(settings.state_dir) / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _parse_ts(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _record(settings, rec: dict) -> None:
    """One stamped, scrubbed row on the registered alert_triage ledger."""
    from agentflow_loop import ledgers
    ledgers.append(settings.state_dir, "alert_triage", rec,
                   secrets_file=getattr(settings, "secrets_file", None))


# --- the fix contract: write class, gate, hash, sign-off ----------------------


# systemctl verbs a fix may run: the directive's "idempotent -> restart once"
# shape. enable/disable/mask/daemon-reload are config edits, not a restart.
_SERVICE_OPS = frozenset({"restart", "start", "stop", "reload"})

_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def fix_write_class(argv: list[str] | tuple[str, ...]) -> str:
    """The write class of one fix step: read-only (a command inside the P1
    allowlist), service-op (systemctl restart/start/stop/reload - a service
    action, not a production-data write), db-write, object-delete,
    file-write or other-write. Anything not provably non-data counts as a
    write the runbook must name. Launcher wrappers are peeled first, so
    `env FOO=1 systemctl restart x` classes by the command that runs."""
    argv = list(argv)
    inner = _fix_inner(argv)
    if inner:
        argv = inner
    if _check_argv(argv) is None:
        return "read-only"
    head = _basename(argv[0])
    if head == "systemctl":
        return ("service-op" if len(argv) > 2 and argv[1] in _SERVICE_OPS
                else "other-write")
    if head == "psql":
        query = _psql_query(argv) or ""
        body = query.strip().rstrip(";").strip()
        if re.match(r"(?is)^\s*(select|with)\b", body) \
                and not _PSQL_WRITE.search(body):
            return "read-only"
        return "db-write"
    if _is_gcs_rm(argv) or (head in ("rm", "rmdir", "unlink")) \
            or (head == "find" and "-delete" in argv):
        return "object-delete"
    if head in ("mv", "cp", "touch", "mkdir", "tee", "dd", "truncate",
                "chmod", "chown", "chgrp", "ln", "install"):
        return "file-write"
    return "other-write"


def fix_write_gate(runbook: Runbook) -> str | None:
    """WP1's last gate: no fix step may be a production-data write the
    runbook does not name as an allowed write class with a size bound.
    service-op steps carry their own requirement: `idempotent: true` (the
    directive's 'a failed systemd unit that is idempotent -> restart once')."""
    for step in runbook.fix:
        cls = fix_write_class(step.argv)
        if cls == "read-only":
            continue
        if cls == "service-op":
            if not runbook.idempotent:
                return (f"fix step `{' '.join(step.argv)}` restarts a service "
                        "the runbook does not declare idempotent")
            continue
        if cls not in runbook.write_classes or not runbook.size_bound:
            return (f"fix step `{' '.join(step.argv)}` is a {cls} write the "
                    "runbook does not name as an allowed write class with a "
                    "size bound")
    return None


def fix_content_hash(fix, verify_steps, write_classes, size_bound,
                     idempotent, fix_env, rollback="",
                     verify_after_minutes=10.0) -> str:
    """The fingerprint Robert's sign-off binds to: every fix step's run
    target (`where` routes through `gcloud compute ssh` - it IS the
    execution target, so `run: tower` -> `run: host-1` must invalidate
    the signature), its argv and older_than_days guard, the verify steps'
    targets and argv, the declared write classes, the size bound, the
    idempotent flag, the verify window, the fix env names and the rollback
    note. Editing ANY of them changes the hash, so a signed runbook cannot
    be re-aimed without re-signing (`fix_sha256` must be updated to the new
    `fix_hash`)."""
    canon = {
        "fix": [[step.where, list(step.argv), step.older_than_days]
                for step in fix],
        "verify": [[step.where, list(step.argv)] for step in verify_steps],
        "write_classes": sorted(str(c) for c in write_classes),
        "size_bound": str(size_bound or ""),
        "idempotent": bool(idempotent),
        "verify_after_minutes": float(verify_after_minutes or 10),
        "fix_env": sorted(str(n) for n in fix_env),
        "rollback": str(rollback or ""),
    }
    blob = json.dumps(canon, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def signed_off(runbook: Runbook) -> bool:
    """Robert's sign-off: `approved_by` names robert, a YYYY-MM-DD date sits
    in approved_by or approved_date, AND `fix_sha256` equals the runbook's
    computed `fix_hash` - the signature covers the fix content, so editing
    the fix list invalidates it. An auto_fix runbook without all three is
    diagnose-only - the gate refuses the fix, not the file."""
    who = (runbook.approved_by or "").strip().lower()
    if not who.startswith("robert"):
        return False
    if not _DATE_RE.search(f"{runbook.approved_by} {runbook.approved_date}"):
        return False
    declared = (runbook.fix_sha256 or "").strip().lower()
    return bool(declared) and declared == (runbook.fix_hash or "")


# --- phase 2: gates, the fix itself, and the verify watch ---------------------


def _autofix(state: dict) -> dict:
    """The autofix sub-state inside alert_triage_state.json: fixes in
    flight (code -> record), per-code attempt timestamps for the rate
    limits, and per-code suspensions from a fix_failed."""
    af = state.setdefault("autofix", {})
    af.setdefault("in_flight", {})
    af.setdefault("history", {})
    af.setdefault("suspended", {})
    af.setdefault("gate_logged", {})   # code -> last fix_gate ledger stamp
    return af


def _attempts(af: dict, code: str, now: datetime, hours: float) -> int:
    """Recorded fix runs for `code` inside the last `hours` - the rate
    limit's input. Stamps older than a day are pruned so the list stays
    small."""
    kept, recent = [], 0
    horizon = now - timedelta(hours=24)
    window = now - timedelta(hours=hours)
    for ts in af["history"].get(code) or []:
        dt = _parse_ts(ts)
        if dt is None or dt < horizon:
            continue
        kept.append(ts)
        if dt >= window:
            recent += 1
    af["history"][code] = kept
    return recent


def fix_gate(alert: "Alert", rb: Runbook, verdict_: str, cfg: dict, af: dict,
             mode: str, now: datetime) -> str | None:
    """WP1's gates, in the directive's order; the first failure's reason,
    or None when the fix may run. Called only for `action: auto_fix`
    runbooks - "runbook is auto_fix and signed off" is the entry
    condition, and the caller only asks after a `real` verdict."""
    if rb.action != "auto_fix":
        return "runbook action is not auto_fix"
    if not signed_off(rb):
        return ("runbook not signed off (needs approved_by: robert + a date "
                f"+ fix_sha256 {rb.fix_hash})")
    if verdict_ != "real":
        return f"verdict is {verdict_}, not real"
    if mode not in ("normal", "full"):
        return f"power mode {mode}"
    if _attempts(af, alert.code, now, 1) >= cfg["autofix_per_hour"]:
        return f"rate limited: {cfg['autofix_per_hour']} fix per code per hour"
    if _attempts(af, alert.code, now, 24) >= cfg["autofix_per_day"]:
        return f"rate limited: {cfg['autofix_per_day']} fixes per code per day"
    if alert.code in af["in_flight"]:
        return "a fix for this code is already in flight"
    until = _parse_ts(af["suspended"].get(alert.code))
    if until is not None and until > now:
        return f"code suspended until {until.isoformat(timespec='minutes')}"
    if not cfg["autofix"]:
        return "kill switch off ([alert_triage] autofix)"
    return fix_write_gate(rb)


def _thread_alert(fl: dict) -> "Alert":
    """A minimal Alert for threading the fixed/failed reply under the
    original message - the in-flight record carries the thread anchors."""
    from agentflow_loop import alert_triage as _at
    return _at.Alert(key=str(fl.get("alert_key") or ""),
                     code=str(fl.get("code") or ""),
                     service=str(fl.get("service") or ""),
                     instance=str(fl.get("instance") or ""),
                     severity="warn", slack_ts=str(fl.get("slack_ts") or ""),
                     slack_channel=str(fl.get("slack_channel") or ""))


def _escalate_robert(settings, text: str, topic: str, *, send=None) -> str:
    """The fix_failed escalation: one mailbox mail toward Robert - the same
    fail-soft road hardware alerts use (`hardware_alerts._send_mail`), so a
    mailbox outage records 'mail failed' instead of raising into the verify
    watch. `send` is the test seam. Returns 'mailed' / 'mail failed' /
    'no mailbox' for the ledger record."""
    fn = send
    if fn is None:
        try:
            from agentflow_loop import hardware_alerts
            fn = hardware_alerts._send_mail
        except Exception:                                       # noqa: BLE001
            return "no mailbox"
    try:
        ok = fn(settings, "robert-claude-laptop", text, topic)
    except Exception:                                           # noqa: BLE001
        return "mail failed"
    return "mailed" if ok else "mail failed"


def _suspend_tail(cfg: dict) -> str:
    return (f"auto-fix is suspended {int(cfg['autofix_suspend_hours'])}h and "
            "is never retried automatically. Command log: "
            "alert_triage.jsonl.")


def _resolve_in_flight(settings, alerts: list, books: dict, af: dict,
                       cfg: dict, now: datetime, *, run_cmd, post,
                       mail=None) -> list[str]:
    """WP3's verify watch, run every pass: for each fix in flight, is its
    alert still open? Cleared -> `fixed` with the runbook's verify
    evidence. Still open once verify_after has passed -> `fix_failed`, one
    escalation to Robert (threaded Slack reply + one mailbox mail, the
    command log stays in alert_triage.jsonl), and the code is suspended
    for autofix_suspend_hours. Still inside the window -> keep watching."""
    from agentflow_loop import alert_triage as _at
    open_by_key = {a.key: a for a in alerts}
    resolved = []
    for code in [c for c in af["in_flight"]]:
        fl = af["in_flight"][code]
        alert = open_by_key.get(fl.get("alert_key"))
        until = _parse_ts(fl.get("verify_until"))
        if alert is not None and until is not None and now < until:
            continue                                        # still watching
        rb = books.get(code)
        evidence = ""
        if rb is not None and rb.verify_steps:
            try:
                res = diagnose(rb.verify_steps, cfg, run=run_cmd or _run_one)
                evidence = res["evidence"][:600]
            except Exception as exc:                               # noqa: BLE001
                # A crashed verify must not kill the pass or the other
                # in-flight watches: resolve on an empty evidence tail.
                from agentflow_loop import tick
                tick._log(settings, f"alert autofix verify {code}: "
                                    f"{type(exc).__name__}: {exc}")
        rec = {"at": now.isoformat(timespec="seconds"), "kind": "fix_outcome",
               "alert_key": fl.get("alert_key"), "code": code,
               "service": fl.get("service"), "runbook": fl.get("runbook"),
               "verify_evidence": evidence}
        af["in_flight"].pop(code, None)
        if alert is None:
            rec["outcome"] = "fixed"
            posted = _at._slack_reply(
                settings, _thread_alert(fl),
                f"alert-triage *fixed* `{code}` on `{fl.get('service')}` - "
                "the signed-off fix ran and the alert cleared.", cfg, post=post)
        else:
            rec["outcome"] = "fix_failed"
            rec["commands"] = fl.get("commands")
            af["suspended"][code] = (
                now + timedelta(hours=cfg["autofix_suspend_hours"])
            ).isoformat(timespec="seconds")
            posted = _at._slack_reply(
                settings, alert,
                f"alert-triage *fix_failed* `{code}` on `{alert.service}` - "
                "the signed-off fix ran but the alert is still open past "
                f"the {fl.get('verify_after_minutes')}m verify window. "
                f"auto-fix for `{code}` is suspended "
                f"{int(cfg['autofix_suspend_hours'])}h and is never retried "
                "automatically. Robert: the command log is in "
                "alert_triage.jsonl.", cfg, post=post)
            rec["escalation"] = _escalate_robert(
                settings,
                f"alert-triage fix_failed `{code}` on `{alert.service}`: "
                "the signed-off fix ran but the alert is still open past "
                f"the {fl.get('verify_after_minutes')}m verify window. "
                + _suspend_tail(cfg),
                f"alert-triage-fix_failed-{code}", send=mail)
        rec["slack"] = posted
        try:
            _record(settings, rec)
        except OSError:
            pass
        resolved.append(rec["outcome"])
    return resolved


def _record_quiet(settings, rec: dict) -> None:
    """An audit append that must never take a fix (or a pass) down with it."""
    try:
        _record(settings, rec)
    except OSError:
        pass


def _apply_fix(settings, alert: "Alert", rb: Runbook, verdict_: str, cfg: dict,
               af: dict, mode: str, now: datetime, *, fix_cmd, post,
               save=None, mail=None) -> tuple[str, str]:
    """The fix side of one `real` diagnosis: gate, dry-run or execute,
    record every decision, mark the verify watch. Returns (next_step text
    for the finding line, the event kind). `save` persists the autofix
    state immediately after each mutation so a later failure in this same
    pass cannot lose the rate-limit stamp or the verify watch."""
    from agentflow_loop import alert_triage as _at

    def _persist() -> None:
        if save is None:
            return
        try:
            save()
        except OSError:
            pass

    gate = fix_gate(alert, rb, verdict_, cfg, af, mode, now)
    if gate is not None:
        unsigned = gate.startswith("runbook not signed off")
        # An unsigned runbook gates identically every eligible beat - one
        # ledger row per code per day is the audit trail, not one per beat.
        last_gate = _parse_ts(af["gate_logged"].get(alert.code))
        if not unsigned or last_gate is None \
                or (now - last_gate).total_seconds() >= 86400:
            af["gate_logged"][alert.code] = now.isoformat(timespec="seconds")
            _persist()
            _record_quiet(settings, {"at": now.isoformat(timespec="seconds"),
                           "kind": "fix_gate", "decision": "blocked",
                           "gate": gate, "alert_key": alert.key,
                           "code": alert.code, "service": alert.service,
                           "runbook": f"{rb.file} v{rb.version}"})
        if unsigned:
            return "auto-fix declared but awaiting Robert's sign-off", "gate"
        return f"auto-fix blocked: {gate}", "gate"
    if cfg["autofix_dry_run"]:
        try:
            res = run_fix(rb.fix, cfg, env_names=rb.fix_env,
                          size_bound=rb.size_bound,
                          run=fix_cmd or _run_one, now=now, dry_run=True)
        except Exception as exc:                                   # noqa: BLE001
            res = {"commands": [], "error": f"{type(exc).__name__}: {exc}"}
        _record_quiet(settings, {"at": now.isoformat(timespec="seconds"),
                       "kind": "fix_dry_run", "alert_key": alert.key,
                       "code": alert.code, "service": alert.service,
                       "runbook": f"{rb.file} v{rb.version}",
                       "would_run": res["commands"]})
        if res.get("error"):
            return f"auto-fix dry-run error: {res['error']}", "dry_run"
        return ("auto-fix dry-run: would run "
                f"{len(res['commands'])} step(s) "
                "(autofix_dry_run is on)"), "dry_run"
    try:
        res = run_fix(rb.fix, cfg, env_names=rb.fix_env, size_bound=rb.size_bound,
                      run=fix_cmd or _run_one, now=now)
    except Exception as exc:                                       # noqa: BLE001
        # The executor itself died mid-fix: some commands may have run, so
        # this is a failed fix - stamp the rate budget and suspend, never
        # a silent retry next beat.
        res = {"ok": False, "timed_out": False, "blocked": "",
               "commands": [], "error": f"{type(exc).__name__}: {exc}"}
    rec = {"at": now.isoformat(timespec="seconds"), "alert_key": alert.key,
           "code": alert.code, "service": alert.service,
           "instance": alert.instance, "runbook": f"{rb.file} v{rb.version}",
           "commands": res["commands"]}
    if res.get("error"):
        rec["error"] = res["error"]
    if res.get("blocked"):
        rec["kind"] = "fix_blocked"
        rec["blocked"] = res["blocked"]
        _record_quiet(settings, rec)
        return f"auto-fix blocked at exec: {res['blocked']}", "blocked"
    af["history"].setdefault(alert.code, []).append(
        now.isoformat(timespec="seconds"))
    _persist()                                # the rate-limit stamp first
    if res["ok"]:
        verify_min = rb.verify_after_minutes or 10
        af["in_flight"][alert.code] = {
            "alert_key": alert.key, "code": alert.code,
            "service": alert.service, "instance": alert.instance,
            "slack_ts": alert.slack_ts, "slack_channel": alert.slack_channel,
            "runbook": f"{rb.file} v{rb.version}",
            "started_at": now.isoformat(timespec="seconds"),
            "verify_after_minutes": verify_min,
            "verify_until": (now + timedelta(minutes=verify_min))
            .isoformat(timespec="seconds"),
            "commands": res["commands"]}
        _persist()                            # then the verify watch
        rec["kind"] = "fix_attempted"
        _record_quiet(settings, rec)
        return (f"auto-fix ran {len(res['commands'])} command(s); "
                f"verifying for {int(verify_min)}m"), "attempted"
    # The fix itself errored: there is nothing to verify - fix_failed now.
    rec["kind"] = "fix_failed"
    rec["outcome"] = "exec_failed"
    rec["escalation"] = _escalate_robert(
        settings,
        f"alert-triage fix_failed `{alert.code}` on `{alert.service}`: the "
        "signed-off fix's own commands errored. "
        + _suspend_tail(cfg),
        f"alert-triage-fix_failed-{alert.code}", send=mail)
    _record_quiet(settings, rec)
    af["suspended"][alert.code] = (
        now + timedelta(hours=cfg["autofix_suspend_hours"])
    ).isoformat(timespec="seconds")
    _persist()                                # then the suspension
    _at._slack_reply(
        settings, alert,
        f"alert-triage *fix_failed* `{alert.code}` on `{alert.service}` - "
        "the signed-off fix's own commands failed. auto-fix for "
        f"`{alert.code}` is suspended {int(cfg['autofix_suspend_hours'])}h "
        "and is never retried automatically. Robert: the command log is in "
        "alert_triage.jsonl.", cfg, post=post)
    return "auto-fix FAILED (commands errored); suspended 24h, escalated", "failed"


def daily_fix_lines(state_dir, since: datetime) -> tuple[str, ...]:
    """WP5: the daily report's auto-fix section - fixes attempted,
    succeeded, failed, and the gates that blocked one, counted off the
    alert_triage ledger's `kind` records since `since`."""
    from agentflow_loop import ledgers
    counts = {"fix_attempted": 0, "fixed": 0, "fix_failed": 0,
              "fix_dry_run": 0, "fix_blocked": 0}
    gates: dict[str, int] = {}
    try:
        recs, _ = ledgers.read(state_dir, "alert_triage")
    except ledgers.LedgerError:
        return ("alert auto-fix: ledger corrupt (see alert_triage.jsonl)",)
    for r in recs:
        kind = r.get("kind")
        if kind not in counts and kind != "fix_gate" \
                and r.get("outcome") not in ("fixed", "fix_failed"):
            continue
        ts = _parse_ts(r.get("ts") or r.get("at"))
        if ts is None or ts < since.replace(tzinfo=None):
            continue
        if kind == "fix_gate":
            name = str(r.get("gate") or "?").split(":")[0]
            gates[name] = gates.get(name, 0) + 1
        elif kind == "fix_outcome":
            counts["fixed" if r.get("outcome") == "fixed"
                   else "fix_failed"] += 1
        else:
            counts[kind] += 1
    blocked = sum(gates.values()) + counts["fix_blocked"]
    line = (f"alert auto-fix (24h): {counts['fix_attempted']} attempted · "
            f"{counts['fixed']} fixed · {counts['fix_failed']} failed · "
            f"{blocked} gate-blocked · {counts['fix_dry_run']} dry-runs")
    if gates:
        line += " (" + ", ".join(
            f"{g} x{n}" for g, n in sorted(gates.items())) + ")"
    return (line,)


# --- the doctor line (WP6) ----------------------------------------------------


def doctor_line(settings) -> tuple[bool, str]:
    """One summary line for `agentflow doctor`: enabled/configured state, then
    the counters, then the runbook gap list - never alert text."""
    from agentflow_loop import alert_triage as _at
    cfg = _at._cfg(settings)
    if not cfg["enabled"]:
        return True, "alert triage: disabled"
    state = _load_state(settings)
    m = state.get("metrics") or {}
    gaps = state.get("runbook_gaps") or []
    if not cfg["url"]:
        return True, ("alert triage: enabled but [alert_triage] url is unset "
                      "- the step reads nothing")
    line = (f"alert triage: {m.get('seen', 0)} seen · {m.get('diagnosed', 0)} diagnosed "
            f"({m.get('real', 0)} real / {m.get('noise', 0)} noise / "
            f"{m.get('unknown', 0)} unknown)")
    af_mode = ("dry-run" if cfg["autofix_dry_run"] else "on") \
        if cfg["autofix"] else "off"
    attempted = m.get("fix_attempted", 0) + m.get("fix_failed", 0)
    line += f" · autofix {af_mode}"
    if attempted or m.get("fixed", 0):
        line += (f" ({attempted} attempted · {m.get('fixed', 0)} fixed · "
                 f"{m.get('fix_failed', 0)} failed)")
    # Phase 3 counters: linked drafts and their verdicts, plus the live watch.
    links = state.get("links") or {}
    if links:
        checked = sum(1 for link in links.values()
                      if isinstance(link, dict) and link.get("result"))
        line += f" · {len(links)} linked draft(s) ({checked} checked)"
    watching = len(state.get("clearing") or {})
    if watching:
        line += f" · {watching} clearing"
    if gaps:
        line += f" · runbook gaps: {', '.join(gaps[:6])}"
    return True, line
