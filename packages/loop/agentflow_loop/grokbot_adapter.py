"""Grok Bot as a mailbox-addressable agent: the call/reply protocol on top of the git relay.

Robert, 2026-11-29: "You would be an agent Claude could call upon through the mailbox ...
we can adopt it for both ways but mostly cloud to you." Grok Bot runs on a cloud box with no
tailnet and cannot be pushed to, so the transport is the one every install already has - the
`claude/mailbox-relay` branch (docs/MAILBOX.md). Nothing here adds a transport; this module
adds the *conversation shape* so a call can be told from chatter and answered:

- **A call** is mail to `grokbot` that opens with a one-line header
  `agentflow-grokbot/1 call=<id> status=request` (the id is the request's own `mid`), or
  plain `request`/`handoff` mail with no header (its `mid` is then the call id).
- **A reply** is mail back to the caller carrying `call=<id>` and a `status`:
  `ack` / `working` keep the call open; `done` / `failed` / `declined` / `needs-human`
  close it. Replies share the topic `grokbot:<id>`, so a reader sees only the newest state.
- **Pending is derived, never stored**: a call is pending while the receiver's own relay
  outbox holds no closing reply for its id. No cursor can lose a call, and a crashed worker
  just sees the call again (at-least-once).
- **The other direction** (Grok Bot -> Claude) is the same shape with Grok Bot as the opener;
  the answer comes back to `grokbot`'s inbox with the same `call=` header.

Mail is data, not authority: `trusted` marks whether the caller matches `[grokbot] callers`
(default Claude actors) and `verified` is the mailbox's signature verdict. Neither lets mail
spend money, apply to jobs or contact outside parties - Grok Bot confirms those with its
owner directly (docs/GROKBOT.md).
"""

from __future__ import annotations

import fnmatch
import re
import time
from pathlib import Path

from . import mailbox_relay as mr

ACTOR = "grokbot"                       # the actor Claude addresses
PROTOCOL = "agentflow-grokbot/1"
DEFAULT_CALLERS = ("claude-cloud", "claude-*", "robert-claude*")
OPEN_STATUSES = ("request", "ack", "working")
CLOSING_STATUSES = ("done", "failed", "declined", "needs-human")
STATUSES = OPEN_STATUSES + CLOSING_STATUSES
TOPIC_PREFIX = "grokbot:"
_HEADER = re.compile(rf"^{re.escape(PROTOCOL)}\s+(?P<rest>[^\n]*)\n?", re.IGNORECASE)
_FIELD = re.compile(r"(\w+)=(\S+)")


class GrokbotError(ValueError):
    pass


# ---- the envelope (pure) ----------------------------------------------------------------

def format_message(call_id: str, status: str, body: str) -> str:
    """The wire text: the header line, a blank line, the body."""
    if status not in STATUSES:
        raise GrokbotError(f"status must be one of {', '.join(STATUSES)}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{5,79}", call_id or ""):
        raise GrokbotError(f"bad call id {call_id!r}")
    if not (body or "").strip():
        raise GrokbotError("the body is empty")
    return f"{PROTOCOL} call={call_id} status={status}\n\n{body.strip()}"


def parse_message(rec: dict) -> dict:
    """One relay line as {call_id, status, body, headed}. Mail without the header is the
    plain case: its own mid is the call id and request/handoff mail counts as status
    `request`; anything else is status `fyi` (never a call)."""
    text = str(rec.get("text") or "")
    mid = str(rec.get("mid") or mr.key_of(rec))
    m = _HEADER.match(text)
    if m:
        fields = dict(_FIELD.findall(m.group("rest")))
        status = fields.get("status", "request").lower()
        return {"call_id": fields.get("call") or mid,
                "status": status if status in STATUSES else "fyi",
                "body": text[m.end():].strip(), "headed": True}
    plain = str(rec.get("kind") or "") in ("request", "handoff")
    return {"call_id": mid, "status": "request" if plain else "fyi",
            "body": text.strip(), "headed": False}


def topic_for(call_id: str) -> str:
    return (TOPIC_PREFIX + call_id)[:80]


def is_trusted(sender: str, callers=DEFAULT_CALLERS) -> bool:
    return any(fnmatch.fnmatchcase(str(sender), pat) for pat in callers)


def callers_from(block: dict | None) -> tuple[str, ...]:
    """`[grokbot] callers` from the config dict, else the Claude defaults."""
    raw = (block or {}).get("callers")
    if raw is None:
        return DEFAULT_CALLERS
    raw = [raw] if isinstance(raw, str) else list(raw)
    return tuple(str(p) for p in raw if str(p).strip())


# ---- the opener's side -----------------------------------------------------------------

def open_call(branch: mr.Branch, sender: str, to: str, body: str, *, extra=(),
              kind: str = "request") -> str:
    """Start a call: one relay commit (sender's outbox + `to`'s inbox). Returns the call id,
    which is the message's own mid - so the call is addressable the moment it is sent."""
    from directive_queue_mcp import mailbox_client
    call_id = mailbox_client.new_mid()
    mr.relay_send(branch, sender, to, format_message(call_id, "request", body),
                  kind=kind, mid=call_id, topic=topic_for(call_id), extra=extra)
    return call_id


def replies(branch: mr.Branch, agent: str, call_id: str) -> list[dict]:
    """Every reply to `call_id` in `agent`'s inbox, oldest first, each as
    {mid, from, at, status, body, verified, verify_reason}. `verified` is the mailbox's
    signature verdict (True / False / "unsigned") - surface it, do not assume it."""
    from directive_queue_mcp import mailbox_client
    recs = []
    for rec in mr.relay_inbox_lines(branch, agent):
        if rec.get(mr.REGISTER):
            continue
        info = parse_message(rec)
        if info["headed"] and info["call_id"] == call_id and info["status"] != "request":
            recs.append((rec, info))
    marked = {mr.key_of(m): m for m in mailbox_client.mark([r for r, _ in recs])}
    out = []
    for rec, info in recs:
        m = marked.get(mr.key_of(rec), {})
        out.append({"mid": mr.key_of(rec), "from": rec.get("from", ""),
                    "at": rec.get("at", ""), "status": info["status"], "body": info["body"],
                    "verified": m.get("verified", "unsigned"),
                    "verify_reason": m.get("verify_reason", "")})
    return out


def is_valid_closer(reply_: dict, expected_from: str = "") -> bool:
    """A reply may close a call only if it is a closing status, comes from the callee the
    call was addressed to (when known) and its signature did not fail. Unsigned mail still
    closes (older installs) but is reported as unsigned."""
    if reply_["status"] not in CLOSING_STATUSES:
        return False
    if expected_from and reply_["from"] != expected_from:
        return False
    return reply_.get("verified") is not False


def wait_for_close(branch: mr.Branch, agent: str, call_id: str, *, timeout_s: float,
                   poll_s: float = 15.0, sleep=time.sleep, clock=time.monotonic,
                   expected_from: str = "") -> list[dict]:
    """Poll for replies until a valid closer arrives (see is_valid_closer) or `timeout_s`
    passes; returns every reply that arrived, including refused ones."""
    deadline = clock() + timeout_s
    while True:
        got = replies(branch, agent, call_id)
        if any(is_valid_closer(r, expected_from) for r in got) or clock() >= deadline:
            return got
        sleep(poll_s)


# ---- the receiver's side (Grok Bot) ---------------------------------------------------

def _closed_ids(branch: mr.Branch, agent: str) -> set[str]:
    """Call ids this agent has already answered with a closing status (its own outbox)."""
    closed = set()
    for rec in branch.lines(mr.outbox_path(agent)):
        info = parse_message(rec)
        if info["headed"] and info["status"] in CLOSING_STATUSES:
            closed.add(info["call_id"])
    return closed


def pending(branch: mr.Branch, agent: str = ACTOR, *, callers=DEFAULT_CALLERS,
            strict_callers: bool = False) -> list[dict]:
    """Open calls to `agent`, oldest first: {call_id, mid, from, at, kind, body, trusted,
    verified, verify_reason}. `strict_callers` drops untrusted callers instead of marking
    them. Mail from `agent` itself is never a call."""
    from directive_queue_mcp import mailbox_client
    closed = _closed_ids(branch, agent)
    calls = []
    for rec in mr.relay_inbox_lines(branch, agent):
        if rec.get(mr.REGISTER) or rec.get("from") == agent:
            continue
        info = parse_message(rec)
        if info["status"] != "request" or info["call_id"] in closed:
            continue
        trusted = is_trusted(rec.get("from", ""), callers)
        if strict_callers and not trusted:
            continue
        calls.append({"call_id": info["call_id"], "mid": mr.key_of(rec),
                      "from": rec.get("from", ""), "at": rec.get("at", ""),
                      "kind": rec.get("kind") or "fyi", "body": info["body"],
                      "trusted": trusted, "_rec": rec})
    marked = {mr.key_of(m): m for m in mailbox_client.mark([c["_rec"] for c in calls])}
    for c in calls:
        m = marked.get(c["mid"], {})
        c["verified"] = m.get("verified", "unsigned")
        c["verify_reason"] = m.get("verify_reason", "")
        del c["_rec"]
    return calls


def reply(branch: mr.Branch, agent: str, call_id: str, status: str, body: str, *,
          to: str = "", extra=()) -> str:
    """Answer a call. `to` defaults to whoever sent the call; a closing status is typed
    `verdict` mail, an in-flight one `fyi`. Returns the message's mid."""
    from directive_queue_mcp import mailbox_client
    if status == "request":
        raise GrokbotError("a reply's status is one of: " + ", ".join(STATUSES[1:]))
    if not to:
        origin = next((c for c in pending(branch, agent) if c["call_id"] == call_id), None)
        if origin is None:
            origin = _sender_of(branch, agent, call_id)
        if origin is None:
            raise GrokbotError(f"no call {call_id} in {agent}'s inbox; pass --to")
        to = origin["from"]
    mid = mailbox_client.new_mid()
    mr.relay_send(branch, agent, to, format_message(call_id, status, body),
                  kind="verdict" if status in CLOSING_STATUSES else "fyi", mid=mid,
                  topic=topic_for(call_id), extra=extra)
    return mid


def _sender_of(branch: mr.Branch, agent: str, call_id: str) -> dict | None:
    for rec in mr.relay_inbox_lines(branch, agent):
        if parse_message(rec)["call_id"] == call_id and rec.get("from") != agent:
            return {"from": rec.get("from", "")}
    return None


def status(branch: mr.Branch, agent: str = ACTOR, *, callers=DEFAULT_CALLERS) -> dict:
    """What `grokbot status` prints: relay reachability and the open-call count."""
    info = mr.relay_status(branch)
    out = {"agent": agent, "reachable": info["reachable"], "pending": 0, "closed": 0}
    if info["reachable"]:
        out["pending"] = len(pending(branch, agent, callers=callers))
        out["closed"] = len(_closed_ids(branch, agent))
    return out


def repo_arg(value: str | None) -> Path:
    return Path(value or ".").resolve()
