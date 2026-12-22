"""Cross-install power delegation over the already-signed mailbox
(Power_On_Command_Directive.md). A power-request message is ordinary mailbox mail whose
`text` is JSON with "kind": "power_request" - the mail schema (at/from/to/text/sig/sigkey)
is unchanged, so nothing in mailbox_client, identity, or the hub needs to change.

The receiver applies a request only when ALL of:
  1. mailbox_client.mark() verified it (identity.verdict is True, not False/"unsigned");
  2. the verified signer (the SENDING INSTALL) is in this install's [power] remote_from;
  3. the message's `from` (the acting actor on the sending side) passes
     oversight.may_set_power against THIS install's OWN approvers/HUMAN_ACTORS/setters -
     the same authorization surface as a local call, just fed a remote-supplied name;
  4. the message is fresh (its signed `at` is within POWER_REQUEST_TTL_MINUTES) and its
     (from, id) pair has not been applied before.
Anything else is refused, with a reply mail stating why. Every applied or refused request is
appended to <state_dir>/power-remote.jsonl.

`paused` may be requested remotely; UN-pausing (moving off `paused` to any other mode) via a
remote request is refused unless the requesting actor is an approver or HUMAN_ACTOR (a mere
[power] setters delegate cannot remotely un-pause another install)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

POWER_REQUEST_TTL_MINUTES = 10
LOG_FILE = "power-remote.jsonl"


class PowerRemoteError(Exception):
    pass


# ---- sending ----------------------------------------------------------------------------

def send_request(settings, install: str, mode: str, for_: str | None, reason: str, *,
                 actor: str) -> dict:
    """Send a signed power-request to `install` (a mailbox agent name). Validates mode/for_/
    reason BEFORE sending - a bad request never crosses the wire."""
    from agentflow_loop import power as pw
    if mode not in pw.known_modes(settings):
        raise PowerRemoteError(f"unknown power mode {mode!r}; use one of "
                               f"{', '.join(pw.known_modes(settings))}")
    if mode == "max" and not for_:
        raise PowerRemoteError("max needs --for; a boost never runs open-ended")
    if for_ and pw.parse_duration(for_) is None:
        raise PowerRemoteError(f"bad duration {for_!r}: want e.g. 30m, 2h or 1h30m")
    if not reason.strip():
        raise PowerRemoteError("a remote power request needs a reason quoting Robert's command")
    text = json.dumps({"kind": "power_request", "mode": mode, "for": for_ or "",
                       "reason": reason, "requested_by": actor})
    from directive_queue_mcp import mailbox_client
    s = mailbox_client.settings(actor=actor)
    if s.problems:
        raise PowerRemoteError("; ".join(s.problems))
    block = mailbox_client.config_block()
    try:
        from agentflow_loop import mailbox_relay
        via, mid, why = mailbox_relay.send_any(s, block, install, text)
    except ImportError:
        mid = mailbox_client.send(s.hubs, mailbox_client.token(s.token_file), s.agent, install,
                                  text, **mailbox_client.signature(s.agent, install, text))
        via, why = "hub", ""
    return {"sent" if via == "hub" else "queued": mid, "via": via, "to": install,
            **({"why": why} if why else {})}


# ---- receiving ----------------------------------------------------------------------------

def _cursor_file(state_dir: Path, name: str) -> Path:
    safe = "".join(c for c in name if c.isalnum() or c in "-_")[:80] or "unknown"
    return Path(state_dir) / "power-remote" / f"{safe}.json"


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def check_inbox(settings, *, env: dict | None = None, read=None,
                now: datetime | None = None) -> dict:
    """One beat's look at this install's own mailbox names for power_request mail - its own
    read and its own cursor file (never mail_beat's truncated copies, never the shared CLI
    cursor: see the "do not reuse mail_beat.peek" note in the directive). Returns
    {"applied": [...], "refused": [...]}; never raises."""
    from agentflow_loop import mail_beat
    env = dict(os.environ if env is None else env)
    block = mail_beat._block(settings)
    who = mail_beat.names(block, env)
    if not block or not who:
        return {}
    if read is None:
        from agentflow_loop import mailbox_relay
        read = mailbox_relay.read_any
    from directive_queue_mcp import mailbox_client
    state_dir = Path(settings.state_dir)
    applied, refused = [], []
    for name in who:
        env["AGENTFLOW_AGENT"] = name
        s = mailbox_client.settings(env, block=block)
        cursor = _cursor_file(state_dir, name)
        since = mailbox_client.cursor_pair(_load_json(cursor).get("since"))
        try:
            _via, msgs, _why = read(s, block, since)
        except Exception:                                             # noqa: BLE001
            continue
        fresh = [m for m in msgs if mailbox_client.is_new(m, since)]
        for m in fresh:
            try:
                outcome = _handle_one(settings, m, now=now)
            except Exception:                                         # noqa: BLE001
                # One bad message (e.g. poison JSON) is logged and skipped, not allowed to jam
                # all future messages. The cursor must advance past it.
                import sys
                exc_type = type(sys.exc_info()[1]).__name__
                _log_unhandled(settings, m, exc_type)
                continue
            if outcome is None:
                continue
            (applied if outcome["applied"] else refused).append(outcome)
        # Every fresh message advances the cursor - handled, refused and skipped alike.
        after = mailbox_client.advance_cursor(since, fresh)
        if fresh and after != since:
            _save_json(cursor, {"since": {"seq": after[0], "key": after[1]}})
    out = {}
    if applied:
        out["applied"] = applied
    if refused:
        out["refused"] = refused
    return out


def _handle_one(settings, m: dict, *, now: datetime | None = None) -> dict | None:
    """None for anything that is not a power_request (leaves it for other readers); a
    decision dict otherwise. Never raises."""
    text = str(m.get("text", ""))
    # Skip very long messages before parsing to prevent DoS via deeply nested JSON
    if len(text) > 4000:
        return None
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError, TypeError):
        # ValueError: malformed JSON; RecursionError: deeply nested structure;
        # TypeError: invalid argument type
        return None
    if not isinstance(payload, dict) or payload.get("kind") != "power_request":
        return None
    now = now or datetime.now(timezone.utc)
    decision = _decide(settings, m, payload, now)
    _log(settings, m, payload, decision)
    _reply(settings, m, decision)
    return {"id": m.get("id"), "from": m.get("from"), "signer": m.get("signer"), **decision}


def _age_minutes(at, now: datetime) -> float | None:
    try:
        then = datetime.fromisoformat(str(at))
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds() / 60


def _decide(settings, m: dict, payload: dict, now: datetime) -> dict:
    from agentflow_loop import power as pw
    from agentflow_loop.oversight import may_set_power
    from directive_queue_mcp import queue_block as qb
    if m.get("verified") is not True:
        return {"applied": False, "why": f"not verified ({m.get('verify_reason', 'unsigned')})"}
    signer = m.get("signer") or m.get("sigkey")
    remote_from = set((getattr(settings, "power", None) or {}).get("remote_from") or [])
    if signer not in remote_from:
        return {"applied": False, "why": f"install {signer!r} is not in [power] remote_from"}
    actor = str(m.get("from", ""))
    if not may_set_power(settings, actor):
        return {"applied": False, "why": f"actor {actor!r} may not set power on this install"}
    age = _age_minutes(m.get("at"), now)
    if age is None or age > POWER_REQUEST_TTL_MINUTES or age < -1:   # -1: small clock slop only
        return {"applied": False,
                "why": f"stale or clockskewed request ({age!r} min old, limit "
                       f"{POWER_REQUEST_TTL_MINUTES})"}
    mode = payload.get("mode")
    # the RECEIVER's merged table decides: a profile in the sender's toml but
    # not this install's is refused, like any other unknown name
    if mode not in pw.known_modes(settings):
        return {"applied": False, "why": f"unknown mode {mode!r}"}
    current = pw.current(settings, now)
    is_approver_or_human = actor in set(settings.approvers) | set(qb.HUMAN_ACTORS)
    if current == "paused" and mode != "paused" and not is_approver_or_human:
        return {"applied": False,
                "why": "un-pausing remotely needs an approver, not just a setter"}
    for_ = payload.get("for") or ""
    delta = pw.parse_duration(for_) if for_ else None
    if for_ and delta is None:
        return {"applied": False, "why": f"bad duration {for_!r}"}
    try:
        pw.set_mode(settings, mode, for_=delta, set_by=f"remote:{signer}:{actor}",
                    reason=str(payload.get("reason") or ""), now=now)
    except ValueError as exc:                # `max` without/over-cap `for_`
        return {"applied": False, "why": str(exc)}
    return {"applied": True, "why": "ok", "mode": mode, "status": pw.status_line(settings, now)}


def _log(settings, m: dict, payload: dict, decision: dict) -> None:
    path = Path(settings.state_dir) / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
          "from": m.get("from"), "id": m.get("id"), "signer": m.get("signer"),
          "payload": payload, **decision}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def _log_unhandled(settings, m: dict, exc_type: str) -> None:
    """Log an unhandled exception during message processing."""
    path = Path(settings.state_dir) / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
          "from": m.get("from"), "id": m.get("id"), "signer": m.get("signer"),
          "unhandled": exc_type}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def _reply(settings, m: dict, decision: dict) -> None:
    to = m.get("from")
    if not to:
        return
    text = json.dumps({"kind": "power_ack", "applied": decision["applied"],
                       "why": decision["why"], **({"status": decision["status"]}
                                                  if decision.get("status") else {})})
    try:
        from directive_queue_mcp import mailbox_client
        from agentflow_loop import mailbox_relay
        s = mailbox_client.settings()
        mailbox_relay.send_any(s, mailbox_client.config_block(), str(to), text)
    except Exception:                                                 # noqa: BLE001
        pass                    # a failed ack must never fail the apply/refuse decision
