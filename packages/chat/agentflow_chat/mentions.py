"""Room mentions: a say post that names an agent becomes queue work or mail - never
a room reply.

The room is a bulletin board (COLLABORATION.md 5a): a say is a statement, it never
reaches the router and nobody answers in it. So a post is appended first, exactly
as before, and this scan runs after the append as a side effect - serve.say and
POST /say both call it:

- `@devin <repo>: <task>` - and the chat spelling `devin: <repo>: <task>` typed
  into the say box - become queue work through the same devin_do dispatch the
  router's `devin:` contract uses: a directive file, Queued, then the queue's own
  approve decides whether it runs. That contract itself is untouched.
- `@<name> <text>` for any other agent becomes a mailbox message to that name
  (mailbox_relay.send_any - the hub when it answers, the git relay when not),
  sent under the poster's room name.

Nothing the scan produces is ever posted back into the room - that is the room
rule. A post that names its own poster is just a statement (it scans to nothing),
and every failure - a task with no `<repo>:` shape, an undeclared mailbox name,
no mailbox on this install, a power mode that dims the install - is a returned
line for the caller to log or show, never a broken post: the scan never raises
and never writes to web-chat.jsonl.
"""

from __future__ import annotations

import re

from agentflow_chat import router
from agentflow_chat.message import Message

# `@<name> <text>` - a leading @-mention, with an optional colon after the name
# (`@devin: AgentFlow: fix it` reads naturally next to chat's `devin:` contract).
# A bare `@name` with nothing after it is still just a statement.
_MENTION_RE = re.compile(r"^@(?P<name>[A-Za-z][A-Za-z0-9_-]*)[:\s]\s*(?P<rest>\S.*)$",
                         re.DOTALL)
# The mailbox's own name shape ([a-z0-9-]); room display names fold into it.
_NAME_RE = re.compile(r"[^a-z0-9-]+")


def mailbox_name(who) -> str:
    """A room display name folded to the mailbox's [a-z0-9-] shape (`Devin Bot` ->
    `devin-bot`)."""
    return _NAME_RE.sub("-", str(who or "").lower()).strip("-")


def scan(settings, who: str, text: str, *, actor: str, services=None, send_mail=None) -> str:
    """The side effect of an already-appended room post: the poster's room name (`who`),
    the post `text`, and the caller's queue `actor` for anything the queue stamps.

    Returns a one-line outcome the caller logs or shows, "" for a plain post. Never
    posts to the room and never raises - a mention that cannot be delivered is a
    line, not a failed say.
    """
    try:
        return _scan(settings, who, text, actor=actor, services=services,
                     send_mail=send_mail)
    except Exception as exc:                                    # noqa: BLE001
        return f"mention not delivered: {exc}"


def _scan(settings, who, text, *, actor, services, send_mail) -> str:
    text = (text or "").strip()
    poster = mailbox_name(who)
    mention = _MENTION_RE.match(text)
    if mention is not None:
        name = mailbox_name(mention.group("name"))
        if name == poster:
            return ""                  # an agent's own-name post is a statement, not an order
        if name == "devin":
            return _dispatch(settings, mention.group("rest"), who,
                             actor=actor, services=services)
        return _notify(settings, poster or "agentflow", name, mention.group("rest"),
                       actor=actor, services=services, send_mail=send_mail)
    devin = router._DEVIN_RE.match(text)
    if devin is not None and poster != "devin":
        return _dispatch(settings, devin.group("task"), who, actor=actor,
                         services=services)
    return ""


def _dispatch(settings, task: str, who: str, *, actor: str, services) -> str:
    """`devin: <repo>: <task>` in the room: the same services.devin call the router
    makes for the chat contract, power-gated like it (`low`/`paused` refuse)."""
    services = _services(settings, actor, services)
    refused = _refused(services, "devin")
    if refused is not None:
        return f"@devin not dispatched: {refused}"
    return services.devin(task, Message("room", "local", who, task))


def _notify(settings, sender: str, to: str, text: str, *, actor: str, services,
            send_mail) -> str:
    """`@<name> <text>`: mail to that agent over the mailbox. Gated like an ask -
    a paused install sends nothing, a low one still may."""
    services = _services(settings, actor, services)
    refused = _refused(services, "ask")
    if refused is not None:
        return f"@{to} not notified: {refused}"
    send = send_mail or _mailbox_send
    return send(settings, sender, to, text)


def _services(settings, actor: str, services):
    if services is not None:
        return services
    from agentflow_chat.services import AgentFlowServices
    if actor == "robert-claude":
        # The one literal both installs share gets the install's name, exactly as
        # handle_one scopes it; every other actor is taken as given.
        from directive_queue_mcp.config import human_actor
        actor = human_actor(actor)
    return AgentFlowServices(settings, actor=actor)


def _refused(services, kind: str) -> str | None:
    gate = getattr(services, "power_gate", None)
    return gate(kind) if gate is not None else None


def _mailbox_send(settings, sender: str, to: str, text: str) -> str:
    """The default mail channel: the configured hub, else the git relay (send_any's
    own fallback). Raises MailboxError when this install has neither - the caller
    reports it."""
    from agentflow_loop import mailbox_relay
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block()
    client = mailbox_client.settings(block=block, actor=sender)
    via, msg_id, _why = mailbox_relay.send_any(client, block, to, text, kind="request")
    return f"mailed @{to} via {via} (#{msg_id})"
