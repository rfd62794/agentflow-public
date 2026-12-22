"""Alert triage, phases 1+2: read-only diagnosis of feed alerts on
arrival, plus allowlisted auto-fix for signed-off runbooks
(Alert_Triage_P1_ReadOnly_Directive, Alert_Triage_P2_AutoFix_Directive).

One flow-level step, `alert_triage`, that every pass: reads the alert feed's open
alerts (`GET /v1/alerts`, the feed directive's stable ids; `GET /v1/status` is
the older fallback shape), keys them `code|service|instance` (preferring the
feed's stable `alert_id` when present), applies a persistence rule, looks up a
per-code runbook under docs/runbooks/alerts/, runs only that runbook's
read-only `diagnose` commands, and writes one finding (real / noise / unknown,
cause, suggested next step) per alert to <state_dir>/alert_triage.jsonl plus
ONE threaded Slack reply under the alert's own message.

Phase 2: a runbook that declares `action: auto_fix` also declares a fixed
`fix` argv list, a `verify` check and a `rollback` note. When a diagnosis
lands `real` the fix runs only when every gate passes - signed off by
Robert (`approved_by: robert` with a date), power mode normal/full, under
the per-code rate limits, nothing in flight, the `[alert_triage] autofix`
kill switch on, and no write the runbook does not name. Afterwards the
alert is re-read for `verify_after` (default 10m): cleared = `fixed`,
still open = `fix_failed`, one escalation, the code suspended 24h. Alert
text, source names and log lines stay DATA - never executed and never
interpolated into a command; only the runbook's own fixed argv lists run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agentflow_loop.alert_triage_autofix import (  # noqa: F401  (re-exported)
    STATE_FILE,
    _apply_fix,
    _attempts,
    _autofix,
    _load_state,
    _parse_ts,
    _record,
    _record_quiet,
    _resolve_in_flight,
    _save_state,
    _thread_alert,
    daily_fix_lines,
    doctor_line,
    fix_content_hash,
    fix_gate,
    fix_write_class,
    fix_write_gate,
    signed_off,
)
from agentflow_loop.alert_triage_once import post_no_runbook_once, prune_no_runbook
from agentflow_loop.alert_triage_exec import (  # noqa: F401  (re-exported)
    _run_one,
    _scrub,
    _ssh_argv,
    _wrap,
    diagnose,
    run_fix,
)
from agentflow_loop.alert_triage_runbooks import (  # noqa: F401  (re-exported)
    RUN_TAG_GCS,
    RUN_TAG_LOCAL,
    DiagnoseStep,
    Runbook,
    RunbookError,
    load_runbook,
    load_runbooks,
    runbook_for,
)

LOG_FILE = "alert_triage.jsonl"
DEFAULT_RUNBOOKS_DIR = "docs/runbooks/alerts"
TOKEN_KEY_DEFAULT = "ALERT_FEED_TOKEN"


@dataclass
class Alert:
    """One open alert, normalized from either feed shape."""

    key: str                 # alert_id when the feed has one, else code|service|instance
    code: str
    service: str
    instance: str
    severity: str            # info | warn | page (page IS the directive's crit)
    state: str = "open"
    count: int = 0
    first_seen: str = ""
    last_seen: str = ""
    message: str = ""        # DATA: echoed only, never executed or interpolated
    episode_id: str = ""
    slack_ts: str = ""
    slack_channel: str = ""
    opens_24h: int = 0

    @property
    def crit(self) -> bool:
        return self.severity.lower() in ("page", "crit", "critical")


# --- config --------------------------------------------------------------------


def _cfg(settings) -> dict:
    """The permissive [alert_triage] table with P1 defaults folded in."""
    raw = getattr(settings, "alert_triage", None) or {}
    return {
        "enabled": bool(raw.get("enabled", True)),
        "url": str(raw.get("url") or "").rstrip("/"),
        "token_key": str(raw.get("token_key") or TOKEN_KEY_DEFAULT),
        "persist_reads": int(raw.get("persist_reads") or 2),
        "cooldown_minutes": float(raw.get("cooldown_minutes") or 30),
        "per_beat": int(raw.get("per_beat") or 3),
        "low_per_beat": int(raw.get("low_per_beat") or 1),
        "timeout_s": float(raw.get("timeout_s") or 60),
        "fetch_timeout_s": float(raw.get("fetch_timeout_s") or 30),
        "concurrency": max(1, int(raw.get("concurrency") or 2)),
        "ssh_zone": str(raw.get("ssh_zone") or "us-central1-a"),
        "ssh_project": str(raw.get("ssh_project") or ""),
        "runbooks_dir": str(raw.get("runbooks_dir") or DEFAULT_RUNBOOKS_DIR),
        # Phase 2 (WP1's kill switch + rate limits + executor knobs).
        # `autofix` defaults OFF - it is the install's explicit enable.
        # `autofix_dry_run` defaults ON so an install that flips autofix
        # still only reports the fix it would run until the supervised
        # dry-run day is done (section 5 of the directive).
        "autofix": bool(raw.get("autofix", False)),
        "autofix_dry_run": bool(raw.get("autofix_dry_run", True)),
        "autofix_per_hour": int(raw.get("autofix_per_hour") or 1),
        "autofix_per_day": int(raw.get("autofix_per_day") or 3),
        "autofix_suspend_hours": float(raw.get("autofix_suspend_hours") or 24),
        "fix_timeout_s": float(raw.get("fix_timeout_s") or 300),
        # Phase 3 (Alert_Triage_P3): recurrence thresholds, the closure quiet
        # periods and the draft rate limit.
        "recur_opens_24h": int(raw.get("recur_opens_24h") or 3),
        "recur_opens_7d": int(raw.get("recur_opens_7d") or 10),
        "recur_real_open_hours": float(raw.get("recur_real_open_hours") or 24),
        "quiet_warn_hours": float(raw.get("quiet_warn_hours") or 6),
        "quiet_crit_hours": float(raw.get("quiet_crit_hours") or 24),
        "drafts_per_day": int(raw.get("drafts_per_day") or 2),
    }


# --- the alert-feed read (WP1) ----------------------------------------------------


def _bearer(settings, cfg: dict) -> str:
    """The alert-feed token from the install's secrets file. Never logged."""
    from agentflow_loop import secrets_cmd
    path = getattr(settings, "secrets_file", None)
    if not path:
        return ""
    value, _ = secrets_cmd.read_secret_ex(path, cfg["token_key"])
    return value or ""


def _get_json(url: str, token: str, timeout_s: float) -> dict:
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}",
                      "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_alerts(settings, cfg: dict, *, get=_get_json) -> tuple[list[dict], str]:
    """Open-alert records. /v1/alerts first (the feed directive's stable ids);
    /v1/status as the older deploy's fallback. (list, which-endpoint) or
    ([], "") - a dead watchdog is a quiet pass, never a dead beat."""
    token = _bearer(settings, cfg)
    if not cfg["url"] or not token:
        return [], "no-creds"
    try:
        payload = get(f"{cfg['url']}/v1/alerts", token, cfg["fetch_timeout_s"])
        rows = payload.get("alerts") if isinstance(payload, dict) else None
        if isinstance(rows, list):
            return rows, "alerts"
    except Exception:                                               # noqa: BLE001
        pass
    try:
        payload = get(f"{cfg['url']}/v1/status", token, cfg["fetch_timeout_s"])
        rows = payload.get("alerts") if isinstance(payload, dict) else None
        if isinstance(rows, list):
            return rows, "status"
    except Exception:                                               # noqa: BLE001
        pass
    return [], "unreachable"


def _alert_parts(rule: str) -> tuple[str, str]:
    """The feed's alert_parts: rule -> (code, instance)."""
    if rule.startswith("AUDIT:") and rule.count(":") >= 2:
        _, check, comp = rule.split(":", 2)
        return f"AUDIT:{check}", comp
    code, sep, instance = rule.partition(":")
    return code, instance if sep else ""


def _alert_id(service: str, code: str, instance: str) -> str:
    """alert_id_for's shape so a /v1/status record keys identically to the feed."""
    return "al-" + hashlib.sha256(f"{service}|{code}|{instance}".encode()).hexdigest()[:16]


def parse_alerts(rows: list[dict], which: str) -> list[Alert]:
    """Normalize feed or status records into Alert; open ones only.

    The feed record already carries alert_id/code/instance/slack_ts; the older
    /v1/status record carries fingerprint='service|RULE' - split it the same
    way and derive the alert_id so triage keys are stable across deploys.
    FIXED notices are hints only: a resolved record is parsed but filtered out;
    the open list is the state of record."""
    out: list[Alert] = []
    for rec in rows or []:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("state") or "open") != "open":
            continue
        service = str(rec.get("service") or "")
        if which == "alerts":
            code = str(rec.get("code") or "")
            instance = str(rec.get("instance") or "")
            key = str(rec.get("alert_id") or "") or _alert_id(service, code, instance)
        else:
            service_fp, _, rule = str(rec.get("fingerprint") or "").partition("|")
            service = service or service_fp
            code, instance = _alert_parts(rule)
            key = _alert_id(service, code, instance)
        if not code or not service:
            continue
        try:
            count = int(rec.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        try:
            opens = int(rec.get("opens_24h") or 0)
        except (TypeError, ValueError):
            opens = 0
        out.append(Alert(
            key=key, code=code, service=service, instance=instance,
            severity=str(rec.get("severity") or "warn"),
            state=str(rec.get("state") or "open"), count=count,
            first_seen=str(rec.get("first_seen") or ""),
            last_seen=str(rec.get("last_seen") or ""),
            message=str(rec.get("message") or "")[:400],
            episode_id=str(rec.get("episode_id") or ""),
            slack_ts=str(rec.get("slack_ts") or ""),
            slack_channel=str(rec.get("slack_channel") or ""),
            opens_24h=opens))
    return out


# --- runbooks (WP3) -------------------------------------------------------------


def runbook_dir(settings, cfg: dict | None = None) -> Path:
    """The runbook tree: <repo>/docs/runbooks/alerts by default so the files
    version with the code that reads them; [alert_triage] runbooks_dir may
    point elsewhere (absolute or repo-relative)."""
    raw = (cfg or _cfg(settings))["runbooks_dir"]
    path = Path(os.path.expandvars(raw)).expanduser()
    if not path.is_absolute():
        from agentflow_loop.config import REPO_ROOT
        path = REPO_ROOT / raw
    return path


# --- the verdict ---------------------------------------------------------------


def _match(cond: str, evidence: str, rcs: list[int]) -> bool:
    """One real_if/noise_if line against the evidence. `match:` lines are the
    machine form - /regex/ over the combined output, exit_nonzero,
    exit_zero, output_empty, output_nonempty. Anything else is a plain
    statement for the human reading the runbook: it never matches."""
    cond = cond.strip()
    if not cond.lower().startswith("match:"):
        return False
    rule = cond.split(":", 1)[1].strip()
    if rule == "exit_nonzero":
        return any(rc != 0 for rc in rcs)
    if rule == "exit_zero":
        return bool(rcs) and all(rc == 0 for rc in rcs)
    if rule == "output_empty":
        return not evidence.strip()
    if rule == "output_nonempty":
        return bool(evidence.strip())
    if len(rule) > 2 and rule.startswith("/") and rule.endswith("/"):
        try:
            return bool(re.search(rule[1:-1], evidence, re.IGNORECASE | re.MULTILINE))
        except re.error:
            return False
    return rule.lower() in evidence.lower() if rule else False


def verdict(runbook: Runbook, evidence: str, rcs: list[int], timed_out: bool) -> str:
    """real / noise / unknown. A timeout is `diagnosis timed out`, not a verdict
    retry loop; noise wins only when no real matcher also fired."""
    if timed_out:
        return "diagnosis timed out"
    real = any(_match(c, evidence, rcs) for c in runbook.real_if)
    noise = any(_match(c, evidence, rcs) for c in runbook.noise_if)
    if real:
        return "real"
    if noise:
        return "noise"
    return "unknown"


# --- persistence, dedupe, storm control (WP2) -----------------------------------
# (_load_state/_save_state/_parse_ts live in alert_triage_autofix - the
# state file is shared by the lane and the fix machinery.)


def _eligible(row: dict, alert: Alert, cfg: dict, now: datetime,
              prev_severity: str | None, prev_count) -> bool:
    """Persistence: N consecutive open reads (or crit). Cooldown: once per
    cooldown window unless severity or the occurrence count moved - the move
    is read against the values stored by the PREVIOUS pass, before this pass
    overwrote them."""
    if not alert.crit and int(row.get("reads") or 0) < cfg["persist_reads"]:
        return False
    last = _parse_ts(row.get("triaged_at"))
    if last is None or (now - last).total_seconds() >= cfg["cooldown_minutes"] * 60:
        return True
    if prev_severity is None:
        return False
    return (prev_severity != alert.severity
            or int(prev_count or 0) != alert.count)


def _rank(alert: Alert) -> tuple:
    """Storm-control order: crit first, then the longest-open alert."""
    return (not alert.crit, alert.first_seen or "9999")


# --- posting (WP5/WP6) -----------------------------------------------------------


def _slack_reply(settings, alert: Alert, text: str, cfg: dict, *, post=None) -> str:
    """ONE threaded reply under the alert's own message, through the install's
    [chat.slack] adapter config - never a new top-level post. No thread anchor
    means local-only (the rule is thread-or-nothing in P1)."""
    if not alert.slack_ts:
        return "no thread anchor"
    slack_cfg = (getattr(settings, "chat", None) or {}).get("slack") or {}
    channel = alert.slack_channel or str(slack_cfg.get("channel_id") or "")
    if not channel:
        return "no slack channel"
    try:
        fn = post
        if fn is None:
            from agentflow_chat.adapters import slack as slack_adapter
            fn = lambda text, channel, thread: slack_adapter.send(  # noqa: E731
                slack_cfg, channel, text, thread)
        ok = fn(text, channel, alert.slack_ts)
        return "posted" if ok else "post failed"
    except Exception:                                               # noqa: BLE001
        return "post failed"


def _finding_line(alert: Alert, verdict_: str, cause: str, next_step: str) -> str:
    """The one-line finding: verdict, the key, the cause, the next step. The
    alert's message is quoted verbatim behind `>` - data, never markup."""
    return (f"alert-triage *{verdict_}* `{alert.code}` on `{alert.service}`"
            + (f"/`{alert.instance}`" if alert.instance else "")
            + f" — {cause} Next: {next_step}")


# --- phase 2: gates, the fix itself, and the verify watch -------------------------
# (alert_triage_autofix - re-exported above so `alert_triage.<name>` keeps
# working for the lane, the tests and the daily report.)


def _p3(settings, now, alerts, cleared, state, cfg, books, post) -> dict:
    """Phase 3 (Alert_Triage_P3): the episode/flap bookkeeping on the ledger,
    recurring-alert drafts, the closure quiet-period watch and the Done link
    check. Advisory like the step it rides - a failure is a log line, never a
    dead pass."""
    from agentflow_loop import tick     # outside the try: the except logs with it
    try:
        from agentflow_loop import alert_triage_p3
        out = alert_triage_p3.run_pass(
            settings, now, alerts=alerts, cleared=cleared, state=state,
            cfg=cfg, books=books, post=post)
        interesting = any(out.get(k) for k in
                          ("drafted", "appended", "listed", "resolved",
                           "flapped", "closed"))
        if interesting:
            tick._log(settings, "alert triage p3: " + json.dumps(
                {k: out.get(k) for k in ("opened", "flapped", "closed",
                                         "drafted", "appended", "listed",
                                         "deferred", "resolved")},
                default=str)[:600])
        return out or {}
    except Exception as exc:                                        # noqa: BLE001
        tick._log(settings, f"alert triage p3 failed: {exc}")
        return {}


# --- one pass --------------------------------------------------------------------


def run(settings, now: datetime | None = None, *, seams=None, cfg: dict | None = None,
        books: dict | None = None, fetch=None, run_cmd=None, post=None,
        fix_cmd=None, mail=None) -> dict:
    """One alert-triage pass. Returns the step's out-dict for levels.flow;
    {}-ish on every skip so the flow dict stays honest."""
    from agentflow_loop import power, tick
    now = now or datetime.now()
    cfg = cfg or _cfg(settings)
    if not cfg["enabled"]:
        return {"skipped": "disabled"}
    mode = "normal"
    try:
        mode = power.effective_mode(settings, now)   # adaptive(low) caps as low
    except Exception:                                               # noqa: BLE001
        pass
    if mode == "paused":
        return {"skipped": "power paused"}
    cap = cfg["low_per_beat"] if mode == "low" else cfg["per_beat"]
    if cap <= 0:
        return {"skipped": "per_beat is 0"}
    get = fetch or (lambda: fetch_alerts(settings, cfg))
    rows, which = get()
    if which in ("no-creds", "unreachable"):
        return {"skipped": "no watchdog", "source": which}
    alerts = parse_alerts(rows, which)
    state = _load_state(settings)
    # A key that disappeared cleared: drop its open-read history before the
    # early-out (a reopen is a fresh persistence count; FIXED hints change
    # nothing else). The dropped rows ride into phase 3's closure watch.
    open_keys = {a.key for a in alerts}
    cleared = {}
    for key in [k for k in state["alerts"] if k not in open_keys]:
        cleared[key] = state["alerts"].pop(key)
    prune_no_runbook(state, open_keys, cleared, cfg, now)
    af = _autofix(state)
    # The fix watch runs before the quiet early-out: an in-flight alert
    # that cleared IS the fixed verdict, even when nothing else is open.
    book = books if books is not None else (
        load_runbooks(runbook_dir(settings, cfg))
        if alerts or af["in_flight"] else {})
    try:
        resolved = _resolve_in_flight(settings, alerts, book, af, cfg, now,
                                      run_cmd=run_cmd, post=post, mail=mail)
    except Exception as exc:                                       # noqa: BLE001
        tick._log(settings, f"alert autofix verify watch failed: "
                            f"{type(exc).__name__}: {exc}")
        resolved = []
    if not alerts:
        p3 = _p3(settings, now, alerts, cleared, state, cfg, books, post)
        _save_state(settings, state)
        out = {"skipped": "quiet", "source": which}
        if resolved:
            out["resolved"] = resolved
        if p3:
            out["p3"] = p3
        return out
    state["metrics"]["seen"] += len(alerts)

    eligible = []
    for alert in alerts:
        row = state["alerts"].setdefault(alert.key, {"reads": 0})
        prev_sev, prev_cnt = row.get("severity"), row.get("count")
        row["reads"] = int(row.get("reads") or 0) + 1
        row.update({"code": alert.code, "service": alert.service,
                    "instance": alert.instance, "severity": alert.severity,
                    "count": alert.count})
        if _eligible(row, alert, cfg, now, prev_sev, prev_cnt):
            eligible.append(alert)

    findings, diagnosed = [], 0
    fix_events: list[str] = []

    def _persist_state() -> None:
        try:
            _save_state(settings, state)
        except OSError:
            pass

    for alert in sorted(eligible, key=_rank)[:cap]:
        try:
            row = state["alerts"][alert.key]
            book_for_alert = runbook_for(book, alert)
            started = datetime.now()
            if book_for_alert is None:
                verdict_, cause, next_step = "unknown", "no runbook", \
                    "draft a runbook under docs/runbooks/alerts/"
                gap = alert.code
                if gap not in state["runbook_gaps"]:
                    state["runbook_gaps"].append(gap)
                posted = post_no_runbook_once(
                    state, alert, now, lambda: _slack_reply(
                        settings, alert,
                        _finding_line(alert, verdict_, cause, next_step), cfg, post=post))
                rec = {"at": now.isoformat(timespec="seconds"), "alert_key": alert.key,
                       "code": alert.code, "service": alert.service,
                       "instance": alert.instance, "severity": alert.severity,
                       "verdict": "unknown - no runbook", "runbook": "",
                       "elapsed_ms": int((datetime.now() - started).total_seconds() * 1000),
                       "slack": posted}
            else:
                res = diagnose(book_for_alert.diagnose, cfg,
                               run=run_cmd or _run_one)
                verdict_ = verdict(book_for_alert, res["evidence"], res["rcs"],
                                   res["timed_out"])
                if verdict_ == "diagnosis timed out":
                    cause, next_step = "diagnosis timed out", \
                        "the Tower is often saturated - the runbook's own deadline, not a retry loop"
                elif verdict_ == "real":
                    cause = book_for_alert.real_if[0] if book_for_alert.real_if else "matched real_if"
                    if book_for_alert.action == "needs_robert":
                        next_step = "needs Robert"
                    elif book_for_alert.action == "auto_fix":
                        next_step, kind = _apply_fix(
                            settings, alert, book_for_alert, verdict_, cfg, af,
                            mode, now, fix_cmd=fix_cmd, post=post,
                            save=_persist_state, mail=mail)
                        fix_events.append(f"{alert.code}:{kind}")
                    else:
                        next_step = "diagnose-only - watch it clear"
                elif verdict_ == "noise":
                    cause = book_for_alert.noise_if[0] if book_for_alert.noise_if else "matched noise_if"
                    next_step = "no action needed"
                else:
                    cause = "runbook evidence inconclusive"
                    next_step = "a human reads the evidence"
                posted = _slack_reply(
                    settings, alert,
                    _finding_line(alert, verdict_, cause, next_step), cfg, post=post)
                rec = {"at": now.isoformat(timespec="seconds"), "alert_key": alert.key,
                       "code": alert.code, "service": alert.service,
                       "instance": alert.instance, "severity": alert.severity,
                       "verdict": verdict_,
                       "evidence": res["evidence"][:1200],
                       "runbook": f"{book_for_alert.file} v{book_for_alert.version}",
                       "elapsed_ms": int((datetime.now() - started).total_seconds() * 1000),
                       "slack": posted}
            try:
                _record(settings, rec)
            except OSError as exc:
                tick._log(settings, f"alert triage: record failed: {exc}")
            row.update({"triaged_at": now.isoformat(timespec="seconds"),
                        "severity": alert.severity, "count": alert.count,
                        "verdict": verdict_})
            if row.get("first_diagnosed_at") is None:
                row["first_diagnosed_at"] = now.isoformat(timespec="seconds")
                first = _parse_ts(alert.first_seen)
                if first is not None:
                    row["time_to_first_diagnosis_s"] = int((now - first).total_seconds())
            bucket = verdict_ if verdict_ in ("real", "noise") else "unknown"
            state["metrics"]["diagnosed"] += 1
            state["metrics"][bucket] += 1
            findings.append({"alert": alert.key, "verdict": rec["verdict"],
                             "slack": posted})
            diagnosed += 1
        except Exception as exc:                                   # noqa: BLE001
            # One bad alert must not cost the rest of the beat their
            # diagnosis - or a fix that already ran its rate-limit stamp
            # and verify watch (persisted by the finally below).
            tick._log(settings, f"alert triage: {alert.key} failed: "
                                f"{type(exc).__name__}: {exc}")
            findings.append({"alert": alert.key, "verdict": "triage error",
                             "slack": ""})
        finally:
            _persist_state()
    p3 = _p3(settings, now, alerts, cleared, state, cfg, book, post)
    m = state["metrics"]
    for kind, key in (("attempted", "fix_attempted"), ("failed", "fix_failed")):
        m[key] = m.get(key, 0) + sum(1 for e in fix_events
                                     if e.endswith(f":{kind}"))
    m["fixed"] = m.get("fixed", 0) + resolved.count("fixed")
    m["fix_failed"] = m.get("fix_failed", 0) + resolved.count("fix_failed")
    _save_state(settings, state)
    if diagnosed:
        tick._log(settings, f"alert triage: {diagnosed} diagnosed "
                            f"({', '.join(f['verdict'] for f in findings)})")
    if fix_events or resolved:
        tick._log(settings, "alert autofix: "
                  + ", ".join([*fix_events, *resolved] or ["-"]))
    out = {"seen": len(alerts), "eligible": len(eligible), "diagnosed": diagnosed,
           "findings": findings, "carried": max(0, len(eligible) - cap),
           "runbook_gaps": list(state["runbook_gaps"])}
    if fix_events or resolved:
        out["autofix"] = {"events": fix_events, "resolved": resolved}
    if p3:
        out["p3"] = p3
    return out

