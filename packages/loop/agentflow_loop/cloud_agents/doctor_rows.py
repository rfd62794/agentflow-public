"""`agentflow doctor` rows for the cloud-agents lane: never raises.

The *_file settings are PATHS - this module only checks they exist (the one
place they are checked). The Devin key and org id are read only to prove they
are present and to run the two read-only v3 probes (/v3/self, one-session
list); a row never prints either value. Probes go through an injectable
HttpClient and a transport failure is a failing row, not an exception.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from agentflow_loop.cloud_agents import devin_adapter, http, lane
from agentflow_loop.cloud_agents.settings import load


def _file_missing(settings, value: str) -> bool:
    path = Path(value)
    if not path.is_absolute():
        path = Path(settings.state_dir) / path
    return not path.is_file()


def _age(delta) -> str:
    s = max(0, int(delta.total_seconds()))
    if s >= 86400:
        return f"{s // 86400}d"
    if s >= 3600:
        return f"{s // 3600}h"
    return f"{s // 60}min"


def _peer_row(settings, claude_on: bool) -> tuple:
    """The watch's cloud peer ([collective] cloud_peer, or the peers entry with install
    = claude-cloud or claude-cloud-<x>). Missing is a finding only when the claude lane
    is configured - a devin-only install needs no peer; a non-boolean merge is one too."""
    try:
        from agentflow_loop import cloud_watch
        peer = cloud_watch.cloud_peer(settings)
        merges, bad = cloud_watch.merge_enabled(peer), cloud_watch.merge_problem(peer)
    except Exception:                                        # noqa: BLE001
        peer = None
    if peer:
        name = peer.get("hostname") or peer.get("install") or "claude-cloud"
        tail = "" if merges else ", merges off"
        if bad:
            return (False, f"cloud agents: cloud peer {name}: {bad}; treated as merges off")
        return (True, f"cloud agents: cloud peer {name} seen{tail}")
    if claude_on:
        return (False, "cloud agents: claude lane configured but no [collective] "
                       "cloud_peer (or peers entry) names it")
    return (True, "cloud agents: no cloud peer configured")


def _session_row(seams) -> tuple:
    """Age of the newest cloud-claude session in the run ledger."""
    try:
        rows = list(seams.rows() or [])
        now = seams.now()
    except Exception as exc:                                 # noqa: BLE001
        return (False, f"cloud agents: session ledger unreadable ({exc})")
    latest = None
    for session in lane._sessions(rows, "claude"):
        for r in session:
            try:
                t = datetime.fromisoformat(str(r.get("started")))
            except (TypeError, ValueError):
                continue
            if t.tzinfo is None:
                t = t.replace(tzinfo=now.tzinfo)
            if latest is None or t > latest:
                latest = t
    if latest is None:
        return (True, "cloud agents: no claude cloud sessions yet")
    return (True, f"cloud agents: last claude session {_age(now - latest)} ago")


def _devin_rows(settings, client) -> list:
    """Key present, org id present, /v3/self probe, list-permission probe:
    every row fails closed and none carries a key or org id."""
    key = devin_adapter.load_key(settings)
    org_id = devin_adapter.load_org_id(settings)
    out = [(key is not None, "cloud agents: devin DEVIN_API_KEY "
            + ("present" if key else "missing from the key/secrets file")),
           (org_id is not None, "cloud agents: devin DEVIN_ORG_ID "
            + ("present" if org_id else "missing from the key/secrets file"))]
    if not key or not org_id:
        return out
    client = client or http.UrllibClient()
    probe = devin_adapter.probe_self(client, key, org_id)
    if not probe["ok"]:
        out.append((False, f"cloud agents: devin /v3/self failed (HTTP "
                           f"{probe['status']}): {probe['error']}"))
        return out
    who = f"{probe['principal_type']} {probe['service_user_name'] or ''}".strip()
    out.append((True, f"cloud agents: devin /v3/self ok ({who})"))
    if probe["org_match"] is False:
        out.append((False, "cloud agents: devin org id does not match the "
                           "org the key belongs to"))
    try:
        page = devin_adapter.DevinAdapter(client, key, org_id).list_sessions(first=1)
        total = page.get("total")
        out.append((True, "cloud agents: devin session list permission ok"
                          + (f" ({total} sessions)" if isinstance(total, int) else "")))
    except Exception as exc:                                    # noqa: BLE001
        status = getattr(exc, "status", 0)
        out.append((False, f"cloud agents: devin session list failed (HTTP "
                           f"{status}): {exc}"))
    return out


def rows(settings, seams=None, client=None) -> list:
    try:
        return _rows(settings, seams, client)
    except Exception as exc:                                    # noqa: BLE001
        return [(True, f"cloud agents: rows unreadable ({exc})")]


def _rows(settings, seams, client=None) -> list:
    cfg = load(settings)
    if not cfg.enabled:
        return [(True, "cloud agents: off ([cloud_agents] enabled = false)")]
    seams = seams or lane.default_seams(settings)
    state = ", ".join([f"dry_run={str(cfg.dry_run).lower()}",
                       "kill file present" if seams.kill_file_exists()
                       else "kill file absent"])
    out = [(True, f"cloud agents: on ({state})")]
    out += [(False, f"cloud agents: config warning: {w}") for w in cfg.warnings]
    for provider in ("devin", "claude"):
        caps = getattr(cfg, provider)
        for key in ("max_concurrent", "max_per_day"):
            if getattr(caps, key) <= 0:
                out.append((False, f"cloud agents: {provider} {key} is 0 "
                                   "while enabled"))
    claude_caps_set = any(v > 0 for v in (cfg.claude.max_concurrent,
                                          cfg.claude.max_per_day,
                                          cfg.claude.max_window_pct))
    if cfg.claude.mode == "" and claude_caps_set:
        out.append((False, "cloud agents: claude.mode is empty while a Claude "
                           "cap is set"))
    readings = {}
    for provider in ("devin", "claude"):
        try:
            reading = (seams.devin_reading() if provider == "devin"
                       else seams.claude_reading())
        except Exception as exc:                                # noqa: BLE001
            reading = None
            why = f"meter raised ({exc})"
        else:
            why = getattr(reading, "why", "no reading")
        readings[provider] = reading
        if not getattr(reading, "available", False):
            out.append((False, f"cloud agents: {provider} meter unreadable: {why}"))
    claude_meter = readings.get("claude")
    if getattr(claude_meter, "available", False):
        five = claude_meter.values.get("five_hour_pct")
        seven = claude_meter.values.get("seven_day_pct")
        out.append((True, "cloud agents: claude window "
                          f"5h {five if five is not None else '?'}% / "
                          f"7d {seven if seven is not None else '?'}%"))
    claude_on = bool(cfg.claude.mode) or claude_caps_set
    out.append(_peer_row(settings, claude_on))
    out.append(_session_row(seams))
    if cfg.devin.api_key_file and _file_missing(settings, cfg.devin.api_key_file):
        out.append((False, "cloud agents: devin api_key_file missing: "
                           f"{cfg.devin.api_key_file}"))
    if getattr(getattr(cfg, "pilot", None), "configured", False):
        # The Tower pilot's own rows (WP5): a configured pilot with an empty
        # allowed_repos or a 0 cap refuses every launch - findings, not
        # silent holds.
        if not cfg.pilot.allowed_repos:
            out.append((False, "cloud agents: pilot allowed_repos is empty "
                               "while enabled"))
        for key in ("max_acu_per_day", "max_acu_per_month", "max_prs_per_day"):
            if getattr(cfg.pilot, key) <= 0:
                out.append((False, f"cloud agents: pilot {key} is 0 "
                                   "while enabled"))
    out += _devin_rows(settings, client)
    for name, path in sorted((cfg.claude.routine_token_files or {}).items()):
        if _file_missing(settings, path):
            out.append((False, f"cloud agents: claude routine_token_files.{name} "
                               f"missing: {path}"))
    return out
