"""draft_claims' mail layer: the CLAIMS/RELEASES mailbox protocol.

Split from draft_claims.py (the git-evidence + lease + CLI layer) - this module
owns everything that touches the mailbox: the read/send seams, the peer list
the CLAIMS mail goes to, and the parser that turns mail text into claim events
(`CLAIMS <file> until <iso>` / `RELEASES <file>`, the loop's claim-by-mail
spelling). It also carries the small pure helpers both layers share
(_stem/_parse_dt/_iso_utc) so it has no dependency back on draft_claims.

Seams (SimpleNamespace, tests inject them):
  mail_read(settings) -> list[dict]|None   None = unreachable
  mail_send(settings, to, text) -> int     mail id; raises on failure
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

DEFAULT_HOURS = 6

# The loop's claim-by-mail spelling, machine-read: `CLAIMS <file> ...` /
# `RELEASES <file>` line-anchored, case-insensitive, `_Directive.md` optional.
_EVENT_RE = re.compile(r"^\s*(CLAIMS|RELEASES)\s+(\S+)", re.IGNORECASE | re.M)
_UNTIL_RE = re.compile(r"\buntil\s+(\S+)", re.IGNORECASE)
_TTL_RE = re.compile(r"\bttl\s+(\d+(?:\.\d+)?)\s*h", re.IGNORECASE)


def _stem(filename: str) -> str:
    """The claim-compare token: lowercase, suffix dropped."""
    base = filename[:-3] if filename.lower().endswith(".md") else filename
    for suffix in ("_directive",):
        if base.lower().endswith(suffix):
            base = base[: -len(suffix)]
    return base.lower()


def _parse_dt(value) -> float | None:
    """An ISO stamp to epoch seconds; a naive stamp is read as UTC so mail
    stamps and local claims compare in UTC only (the clock rule)."""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _actor(settings) -> str:
    from agentflow_loop import controller_beat
    return controller_beat.mail_name(settings)


def mail_peers(settings) -> list[str]:
    """The CLAIMS mail's recipients: `robert-claude-<suffix>` per `[collective]
    peers` install - the same naming mail_name() gives this install
    (INSTALL_SUFFIXES); no hard-coded addresses."""
    from directive_queue_mcp import queue_block

    out = set()
    coll = getattr(settings, "collective", None) or {}
    for spec in coll.get("peers") or []:
        install = str((spec or {}).get("install") or "")
        suffix = queue_block.INSTALL_SUFFIXES.get(install)
        out.add("robert-claude-" + (suffix or install) if install or suffix
                else "robert-claude")
    return sorted(out)


def _mail_read(settings) -> list[dict] | None:
    """This actor's hub inbox plus anything mail_beat already fetched into
    mail-new.jsonl - the controller_beat._mail_read pattern - or None when the
    mailbox isn't configured/reachable (distinguished from "inbox empty")."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mail_beat

    name = _actor(settings)
    env = {"AGENTFLOW_CONFIG": str(settings.source), "AGENTFLOW_AGENT": name}
    try:
        mb = mailbox_client.settings(env, block=mailbox_client.config_block(env))
    except Exception:                                   # noqa: BLE001
        return None
    if mb.problems:
        return None
    try:
        tok = mailbox_client.token(mb.token_file)
        found = {int(m.get("id") or 0): m
                 for m in mailbox_client.read(mb.hubs, tok, name, 0)}
    except Exception:                                   # noqa: BLE001
        return None
    for rec in mail_beat.load_new(settings.state_dir):
        rid = int(rec.get("id") or 0)
        if rec.get("to_name") == name and rid:
            found.setdefault(rid, {"id": rid,
                                   "from": rec.get("from_name") or rec.get("from") or "?",
                                   "at": rec.get("at") or "",
                                   "text": rec.get("text") or ""})
    return [found[k] for k in sorted(found)]


def _mail_send(settings, to: str, text: str) -> int:
    from directive_queue_mcp import mailbox_client

    name = _actor(settings)
    env = {"AGENTFLOW_CONFIG": str(settings.source), "AGENTFLOW_AGENT": name}
    mb = mailbox_client.settings(env, block=mailbox_client.config_block(env))
    if mb.problems:
        raise OSError("mailbox not configured: " + "; ".join(mb.problems))
    return mailbox_client.send(mb.hubs, mailbox_client.token(mb.token_file),
                               name, to, text)


def _mail_events(messages: list[dict], filename: str) -> list[dict]:
    """Every CLAIMS/RELEASES event naming `filename` in the mail, oldest first
    by mail `at` then position in the text."""
    events = []
    for msg in messages or []:
        who = str(msg.get("from") or msg.get("from_name") or "?")
        at = _parse_dt(msg.get("at")) or 0.0
        text = str(msg.get("text") or "")
        for m in _EVENT_RE.finditer(text):
            token = m.group(2).rstrip(".,;)")
            if _stem(token) != _stem(filename):
                continue
            until = _UNTIL_RE.search(text, m.end())
            ttl = _TTL_RE.search(text, m.end())
            events.append({
                "kind": m.group(1).upper(),
                "actor": who, "at": at, "mail_id": msg.get("id"),
                "until": (_parse_dt(until.group(1)) if until else None),
                "ttl_h": float(ttl.group(1)) if ttl else None,
            })
    events.sort(key=lambda e: (e["at"], e["mail_id"] or 0))
    return events


def live_mail_claims(messages: list[dict], filename: str, now: float) -> dict:
    """{actor: {actor, until, mail_id}} of unexpired CLAIMS events a later same-
    actor RELEASES has not cancelled. A CLAIMS without `until`/`ttl` defaults to
    the claimer's TTL: 6 h from the mail's `at`."""
    state: dict[str, dict] = {}
    for ev in _mail_events(messages, filename):
        key = ev["actor"].lower()
        if ev["kind"] == "RELEASES":
            state.pop(key, None)
            continue
        until = ev["until"]
        if until is None:
            until = ev["at"] + (ev["ttl_h"] if ev["ttl_h"] is not None
                                else DEFAULT_HOURS) * 3600
        if until > now:
            state[key] = {"actor": ev["actor"], "until": until,
                          "mail_id": ev["mail_id"]}
        else:
            state.pop(key, None)        # born expired: counts for nobody
    return state


def _competing_claim(messages, filename: str, actor: str,
                     now: float) -> dict | None:
    claims = live_mail_claims(messages, filename, now)
    return next((c for who, c in claims.items() if who != actor.lower()), None)


def _warn_send(settings, seams, peers: list[str], text: str,
               warnings: list[str]) -> None:
    if not peers:
        warnings.append("no collective peers found; the CLAIMS mail went to "
                        "nobody - the local claim stands")
        return
    for to in peers:
        try:
            seams.mail_send(settings, to, text)
        except Exception as exc:                        # noqa: BLE001
            warnings.append(f"CLAIMS mail to {to} failed ({exc}); "
                            "the local claim stands")
