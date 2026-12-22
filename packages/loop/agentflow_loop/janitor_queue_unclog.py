"""The `queue_unclog` janitor kind (Queue_Unclog_Janitor_Directive).

The per-Blocked-row triage the overseer ran by hand, made mechanical: find the
newest dispatch log + `.exit.json`, read the tail, classify the death, then
requeue the transient, keep the deterministic and escalate the repeats.

Report-first like `disk_pressure`: every logged pass writes
`<state_dir>/janitor/queue_unclog/report.{json,md}` — one row per Blocked
directive, class + reason + action-taken-or-would-take. A `--dry-run` preview
writes nothing at all. `[janitor.unclog] apply = true` performs the requeues
(queue writes carrying `expected_status="Blocked"` and the cause in `note`),
each gated by a per-row `cooldown_min` and the pass's `max_requeues_per_pass`.
Escalations are one cooldowned `send_mail` to the install's overseer actor —
disk_guard._mail_once's stamp pattern under `mail_cooldown_min`. dead_agents
owns dead-pid bookkeeping; this kind never touches processes, worktrees or
non-Blocked rows. The report/state-file half lives in
janitor_queue_unclog_report (the 600-line ratchet split).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from agentflow_loop import janitor_queue_unclog_facts as facts
from agentflow_loop import janitor_queue_unclog_report as rep

KIND = "queue_unclog"

#: doctor.py and the tests keep their old name: the block itself lives in the
#: report module.
doctor_checks = rep.doctor_checks

#: The §3 classification table, in matching order. First hit wins.
CLASSES = ("protected", "parked", "peer_owned", "no_log", "dep_met",
           "provision_fail", "deterministic", "repeat_death", "transient",
           "unknown")

_REQUEUE_CLASSES = frozenset({"dep_met", "transient"})
_ESCALATE_CLASSES = frozenset({"provision_fail", "repeat_death"})
_TAIL_BYTES = 8192                         # the log tail the classifiers read

#: [janitor.unclog] defaults - a sub-table of the permissive [janitor] section.
DEFAULTS = {"apply": False, "cooldown_min": 60, "mail_cooldown_min": 360,
            "max_requeues_per_pass": 5, "silent_bytes": 4096}


def _cfg(settings) -> dict:
    raw = getattr(settings, "janitor", None) or {}
    unclog = raw.get("unclog") if isinstance(raw, dict) \
        else getattr(raw, "unclog", None)
    unclog = dict(unclog) if isinstance(unclog, dict) else {}
    cfg = {"apply": bool(unclog.get("apply", DEFAULTS["apply"])),
           "never": [str(x) for x in (unclog.get("never") or ())]}
    for key in ("cooldown_min", "mail_cooldown_min", "max_requeues_per_pass",
                "silent_bytes"):
        try:
            cfg[key] = int(float(unclog.get(key, DEFAULTS[key])))
        except (TypeError, ValueError):
            cfg[key] = DEFAULTS[key]
    return cfg


# --- real seams -------------------------------------------------------------


def _blocked_rows(settings) -> list:
    """Every queue row in Blocked, via the scanner the sweep shares."""
    from directive_queue_mcp import scanner
    return [d for d in scanner.scan_workspace(Path(settings.workspace))
            if d.queue_label == "Blocked"]


def _run_record(repo: str, file: str) -> dict | None:
    """The newest runs.jsonl record for the row (None when none was written)."""
    from directive_queue_mcp import runner
    return runner.last_runs().get((str(repo).lower(), str(file).lower()))


def _log_tail(path, nbytes: int) -> str:
    try:
        raw = Path(path).read_bytes()
    except (OSError, TypeError, ValueError):
        return ""
    return raw[-nbytes:].decode("utf-8", errors="replace")


def _log_size(path) -> int | None:
    try:
        return Path(path).stat().st_size
    except (OSError, TypeError, ValueError):
        return None


def _load_exit(path) -> dict | None:
    try:
        from directive_queue_mcp import exitwatch
        return exitwatch.load_exit(path)
    except Exception:                                                    # noqa: BLE001
        return None


def _devin_config_exists(path) -> bool:
    """`<log>.devin.json` beside the run's log (service writes it pre-launch)."""
    try:
        return Path(str(path)).with_suffix(".devin.json").is_file()
    except (OSError, TypeError, ValueError):
        return False


def _repo_root(settings, repo: str) -> Path:
    return Path(getattr(settings, "workspace", "") or ".") / str(repo)


def _default_branch(repo_root) -> str:
    try:
        from directive_queue_mcp import store
        return store.default_branch(repo_root) or "main"
    except Exception:                                                    # noqa: BLE001
        return "main"


def _overseer(settings) -> str:
    """The install's overseer actor - the delegate identity escalations mail to
    and requeue writes carry; 'devin-overseer' when it names none."""
    try:
        from agentflow_loop import hardware_alerts
        return hardware_alerts._overseer_actor(settings) or "devin-overseer"
    except Exception:                                                    # noqa: BLE001
        return "devin-overseer"


def _set_status(settings):
    def write(repo: str, file: str, status: str, expected: str, *,
              note: str | None = None) -> dict:
        from directive_queue_mcp import service
        return service.set_status(repo, file, status, expected, note=note,
                                  actor=_overseer(settings))
    return write


def _refused_calls(repo: str, file: str) -> list[dict]:
    """The refused-call ledger rows for the row's newest run."""
    try:
        from agentflow_loop import refusals
        path = refusals.ledger_path()
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (str(row.get("repo")) == repo
                    and str(row.get("directive")) == file):
                rows.append(row)
        return rows
    except (OSError, Exception):                                          # noqa: BLE001
        return []


def _install_name() -> str:
    try:
        from directive_queue_mcp import config as queue_config
        return queue_config.install_name() or ""
    except Exception:                                                    # noqa: BLE001
        return ""


def extra_seams(settings) -> dict:
    """The queue_unclog readers janitor.default_seams folds in (send_mail comes
    from janitor_disk's set - same hardware_alerts function). A test's own
    seams namespace simply omits them: absent means the row classifies no_log,
    never a probe."""
    return {"blocked_rows": lambda: _blocked_rows(settings),
            "run_record": _run_record,
            "log_tail": _log_tail,
            "log_size": _log_size,
            "load_exit": _load_exit,
            "file_exists": lambda p: Path(p).is_file(),
            "devin_config_exists": _devin_config_exists,
            "repo_root": lambda repo: _repo_root(settings, repo),
            "default_branch": _default_branch,
            "set_status": _set_status(settings),
            "overseer_actor": _overseer,
            "refused_calls": _refused_calls,
            "install_name": _install_name}


# --- per-row evidence + classification --------------------------------------


def _row_ref(d) -> tuple[str, str]:
    repo = str(getattr(d, "repo", "") or "")
    name = getattr(d, "queue_name", None) \
        or Path(str(getattr(d, "path", "") or "")).name
    return repo, str(name)


def _evidence(d, seams) -> dict:
    """Everything the classifiers read for one row - gathered once, seam-only."""
    repo, file = _row_ref(d)
    log_entries = tuple(getattr(d, "queue_log", ()) or ())
    record = None
    get_rec = getattr(seams, "run_record", None)
    if get_rec is not None:
        try:
            record = get_rec(repo, file)
        except Exception:                                                # noqa: BLE001
            record = None
    log_path = (record or {}).get("log")
    exists = getattr(seams, "file_exists", None) or (lambda p: Path(p).is_file())
    log_exists = bool(log_path) and bool(exists(log_path))
    tail = seams.log_tail(log_path, _TAIL_BYTES) if log_exists else ""
    return {"repo": repo, "file": file, "log": log_entries,
            "reason": facts.block_reason(log_entries),
            "last_actor": facts.last_actor(log_entries),
            "record": record, "log_path": log_path, "log_exists": log_exists,
            "tail": tail,
            "log_size": seams.log_size(log_path) if log_exists else None,
            "exit": seams.load_exit(log_path) if log_exists else None,
            "devin_json": bool(log_path)
            and getattr(seams, "devin_config_exists", lambda p: False)(log_path)}


def _peer_names(seams) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(peer actor suffixes, peer install names) from the queue's own
    install/suffix table minus this install."""
    try:
        from directive_queue_mcp import queue_block
        suffixes = dict(queue_block.INSTALL_SUFFIXES)
    except Exception:                                                    # noqa: BLE001
        suffixes = {}
    name = ""
    fn = getattr(seams, "install_name", None)
    if fn is not None:
        try:
            name = str(fn() or "")
        except Exception:                                                # noqa: BLE001
            name = ""
    own_suffix = suffixes.get(name, "")
    return (tuple(s for s in suffixes.values() if s and s != own_suffix),
            tuple(i for i in suffixes if i != name))


def _dep_met(ev, d, seams) -> str | None:
    """The dep_met reason when the -> Blocked entry is machine-written and
    every dep artifact the reason names provably LANDED after the block at
    the dep repo's default ref; None otherwise. A path that merely exists -
    a config file, or a directive file present since its draft day - is not
    evidence; the proof goes through the git seam, never a checkout and never
    the dep row's status (§5)."""
    reason = ev["reason"]
    if not reason or not facts.dep_wording(reason):
        return None
    if not facts.dep_block_machine_written(ev["log"]):
        return None
    artifacts = facts.dep_artifacts(reason, getattr(d, "depends_on", ()) or ())
    if not artifacts:
        return None
    block_ts = facts.block_stamp(ev["log"])
    missing, ref_seen = [], ""
    for dep_repo, path in artifacts:
        root = seams.repo_root(dep_repo or ev["repo"])
        branch = seams.default_branch(root) or "main"
        ref_seen = f"origin/{branch}"
        met = _artifact_landed(seams, root, path, ref_seen, block_ts)
        if met is None:
            return None                       # unreadable: landing unproven
        if not met:
            missing.append(path)
    if missing:
        ev["dep_missing"] = missing
        return None
    return (f"all {len(artifacts)} dep artifact(s) landed after the block "
            f"at {ref_seen}")


def _artifact_landed(seams, root, path, ref, block_ts) -> bool | None:
    """Whether the named artifact landed on the default ref AFTER the block -
    its newest commit post-dates the -> Blocked stamp. None when the git seam
    cannot answer; never committed or merely old is False."""
    try:
        code, out_txt = seams.git(root, "log", "-1", "--format=%ct", ref,
                                  "--", path)
    except Exception:                                                    # noqa: BLE001
        return None
    if code != 0:
        return False                            # never committed: still absent
    try:
        stamp = float(str(out_txt).strip())
    except (TypeError, ValueError):
        return None
    if block_ts is None:
        return False                    # unparseable block stamp: nothing proven
    return stamp > block_ts.timestamp()


def _unavoidable_refusal(ev, seams) -> str | None:
    """The deterministic reason when the tail is refusal-terminal AND the
    ledger's newest refused call is one no ## Sandbox needs grant can cover
    (suggested_grant = NOT_GRANTABLE); None otherwise."""
    if not facts.refusal_terminal(ev["tail"]):
        return None
    fn = getattr(seams, "refused_calls", None)
    calls = []
    if fn is not None:
        try:
            calls = list(fn(ev["repo"], ev["file"]) or [])
        except Exception:                                                # noqa: BLE001
            calls = []
    if not calls:
        return None                          # no named call: transient owns it
    grant = str(calls[-1].get("suggested_grant") or "")
    if grant.startswith("not grantable"):
        call = str(calls[-1].get("described") or "a tool call")
        return f"refused call no Sandbox needs grant can cover: {call[:120]}"
    return None


def _classify(ev, d, cfg, srow, seams, now_local, peers) -> tuple[str, str]:
    """(class, reason) in §3's table order - first match wins."""
    protected = getattr(seams, "is_protected", None)
    if protected is not None and protected(ev["repo"]):
        return "protected", f"{ev['repo']} is in [repos] protected"
    if ev["file"] in cfg["never"] or Path(ev["file"]).name in cfg["never"]:
        return "parked", "named in [janitor.unclog] never"
    peer = facts.peer_owned(ev["log"], peer_suffixes=peers[0],
                            peer_installs=peers[1])
    if peer:
        return "peer_owned", f"last write names {peer} - a peer install's triage"
    if not ev["log_exists"]:
        # A dispatcher-written 'setup failed before spawn' reason is itself
        # this install's dispatch evidence, so the provisioning check below
        # still applies; only a genuinely traceless row is no_log.
        if not facts.provision_failed(ev["reason"], ""):
            return "no_log", "no dispatch log for the row on this install"
    if ev["record"]:
        pid_alive = getattr(seams, "pid_alive", None)
        try:
            if pid_alive and pid_alive(int(ev["record"].get("pid") or 0)):
                return "unknown", "a newer dispatch run is still live on this install"
        except (TypeError, ValueError):
            pass
    dep = _dep_met(ev, d, seams)
    if dep:
        return "dep_met", dep
    if (facts.provision_failed(ev["reason"], ev["tail"])
            or (ev["devin_json"] and not ev["tail"].strip()
                and ev["exit"] is None)):
        return "provision_fail", ("a setup step exited nonzero before agent "
                                  "start - deterministic, escalate")
    if facts.self_blocked_report(ev["tail"]):
        return "deterministic", "the log ends in the run's own ## Blocked report"
    unavoidable = _unavoidable_refusal(ev, seams)
    if unavoidable:
        return "deterministic", unavoidable
    sig = facts.refusal_signature(ev["tail"])
    seen_at = None
    try:
        seen_at = datetime.fromisoformat(str(srow.get("seen_at")))
    except (TypeError, ValueError):
        seen_at = None
    if (sig and srow.get("signature") == sig
            and (srow.get("last_requeue")
                 or facts.requeued_after(ev["log"], seen_at))):
        return "repeat_death", ("same refusal signature as the last requeue's "
                                "death - never requeue again")
    cause = facts.transient_cause(ev["exit"], ev["log_size"], ev["tail"],
                                  cfg["silent_bytes"])
    if cause:
        return "transient", cause
    if ev.get("dep_missing"):
        return ("unknown", "dependency artifacts still absent at the default "
                f"ref: {', '.join(ev['dep_missing'][:4])}")
    return "unknown", "no classification signal matched - kept, never guessed"


# --- actions ------------------------------------------------------------------


def _in_cooldown(ev, srow, cfg, now, now_local) -> bool:
    """Inside cooldown_min since the newest requeue - ours (persisted) or any
    actor's (the row's own log entries)."""
    window = cfg["cooldown_min"] * 60
    age = rep.age_s(now, srow.get("last_requeue"))
    if age is not None and age < window:
        return True
    stamps = facts.requeue_entries(ev["log"])
    return bool(stamps) and (now_local - stamps[-1]).total_seconds() < window


def _mail_once(settings, key: str, text: str, topic: str, now, seams, cfg,
               state) -> bool:
    """One escalation mail, stamped under `key` so identical text is never
    re-sent inside mail_cooldown_min (disk_guard._mail_once's pattern; a failed
    send is not stamped). Inert without the send_mail seam."""
    send = getattr(seams, "send_mail", None)
    if send is None:
        return False
    mails = state.setdefault("mail", {})
    age = rep.age_s(now, mails.get(key))
    if age is not None and age < cfg["mail_cooldown_min"] * 60:
        return False
    try:
        to_fn = getattr(seams, "overseer_actor", None)
        to = (to_fn(settings) if to_fn else "") or "all"
        sent = bool(send(settings, to, text, topic))
    except Exception:                                                    # noqa: BLE001
        sent = False
    if sent:
        mails[key] = now.isoformat()
        rep.save_json(rep.state_dir(settings) / "state.json", state)
    return sent


def _requeue(ev, reason, cls, cfg, srow, seams, now, apply, counts) -> str:
    """The queue write or the would/cooldown/cap outcome string."""
    if not apply:
        return "would requeue"
    if counts["requeued"] >= cfg["max_requeues_per_pass"]:
        return "kept (max_requeues_per_pass reached)"
    now_local = now.astimezone().replace(tzinfo=None) if now.tzinfo else now
    if _in_cooldown(ev, srow, cfg, now, now_local):
        return "kept (requeue cooldown)"
    note = (f"queue-unclog requeue: {cls} - {reason}; "
            "re-run instead of holding Blocked")[:300]
    try:
        res = seams.set_status(ev["repo"], ev["file"], "Queued", "Blocked",
                               note=note)
    except Exception as exc:                                             # noqa: BLE001
        res = {"error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(res, dict) or "error" in (res or {}):
        err = (res or {}).get("error", "no result") if isinstance(res, dict) else "no result"
        return f"moved ({str(err)[:120]})"          # refused write: record, never retry
    counts["requeued"] += 1
    srow["last_requeue"] = now.isoformat()
    sig = facts.refusal_signature(ev["tail"])
    if sig:
        srow.setdefault("seen_at", now.isoformat())
        srow["signature"] = sig
    return "requeue"


def _escalate(ev, cls, reason, cfg, seams, settings, now, apply, state) -> str:
    """The cooldowned overseer mail or the would/cooldowned outcome string."""
    if not apply:
        return "would escalate"
    evidence = ev["log_path"] or f"reason: {ev['reason'][:120]}"
    text = (f"queue-unclog: {ev['repo']}/{ev['file']} class={cls} - {reason}; "
            f"evidence: {evidence}")
    key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
    topic = f"queue-unclog-{ev['repo']}-{Path(ev['file']).stem}"[:80]
    sent = _mail_once(settings, key, text, topic, now, seams, cfg, state)
    return "escalate" if sent else "escalate (mail cooldown or no hub)"


# --- the pass -----------------------------------------------------------------


def queue_unclog(settings, now, seams, out, ctx) -> None:
    """One sweep over every Blocked queue row: classify per the §3 table, act
    per §4 (requeue under cooldown/cap, escalate under mail cooldown), then
    write the report on every logged pass."""
    cfg = _cfg(settings)
    apply = bool(cfg["apply"]) and not ctx["dry_run"]
    rows_fn = getattr(seams, "blocked_rows", None)
    if rows_fn is None:
        return                          # absent seam: silent no-op, never an error
    try:
        rows = [d for d in (rows_fn() or []) if _is_blocked(d)]
    except Exception as exc:                                             # noqa: BLE001
        out["errors"].append(f"{KIND}: row enumeration failed: {exc}")
        return
    state = rep.load_state(settings)
    row_state = state.setdefault("rows", {})
    peers = _peer_names(seams)
    now_local = now.astimezone().replace(tzinfo=None) if now.tzinfo else now
    results, counts = [], {"requeued": 0}
    live = ctx["log"] and not ctx["dry_run"]
    for d in rows:
        try:
            ev = _evidence(d, seams)
            key = f"{ev['repo']}/{ev['file']}"
            srow = row_state.get(key) or {}
            cls, reason = _classify(ev, d, cfg, srow, seams, now_local, peers)
            if cls in _REQUEUE_CLASSES:
                action = _requeue(ev, reason, cls, cfg, srow, seams, now,
                                  apply, counts)
            elif cls in _ESCALATE_CLASSES:
                action = _escalate(ev, cls, reason, cfg, seams, settings,
                                   now, apply, state)
            else:
                action = "keep" + ("; needs_human" if cls in
                                   ("deterministic", "unknown") else "")
            if action == "requeue" and live:
                row_state[key] = srow
            elif live:
                _track_signature(row_state, key, ev, now)
            results.append({"repo": ev["repo"], "file": ev["file"],
                            "class": cls, "reason": reason, "action": action,
                            "log": str(ev["log_path"] or "")})
            out["reported"].append(f"{KIND}: {key}: {cls} - {reason} [{action}]")
        except Exception as exc:                                         # noqa: BLE001
            out["errors"].append(f"{KIND}: {getattr(d, 'repo', '?')}: {exc}")
    results.sort(key=lambda r: (CLASSES.index(r["class"])
                                if r["class"] in CLASSES else len(CLASSES),
                                str(r["repo"]), str(r["file"])))
    if ctx["log"]:
        rep.save_json(rep.report_path(settings),
                      {"ts": now.isoformat(timespec="seconds"), "apply": apply,
                       "rows": results,
                       "requeued": counts["requeued"]})
        try:
            (rep.report_path(settings).with_suffix(".md")).write_text(
                rep.render_markdown(results, apply, now), encoding="utf-8")
        except OSError:
            pass
        if live:
            rep.save_json(rep.state_dir(settings) / "state.json", state)


def _is_blocked(d) -> bool:
    return str(getattr(d, "queue_label", None)
               or getattr(d, "explicit_status", "") or "") == "Blocked"


def _track_signature(row_state, key, ev, now) -> None:
    """Remember the row's refusal signature + first-sighting so a later pass
    can tell a same-signature re-death after a requeue (repeat_death)."""
    sig = facts.refusal_signature(ev["tail"])
    if not sig:
        return
    entry = row_state.get(key) or {}
    if entry.get("signature") != sig:
        entry = {"signature": sig, "seen_at": now.isoformat()}
    row_state[key] = entry
