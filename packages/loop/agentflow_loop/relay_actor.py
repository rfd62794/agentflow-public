"""The /command relay's actor binding: which install claims to have sent this,
and whether that install may speak for the claimed actor.

POST /command's only authentication is the shared fastpath token - it proves a
peer install, never which one and never which actor. This module is the second
factor the endpoint applies before routing (Relay_Command_Actor_Binding,
2026-10-10): the client asserts its install name in the body, and the verdict
refuses the call when

- the named install is not a configured peer - the token is still the gate;
  the name only binds the actor to an install this install already knows;
- the actor is a human - a human acts at a keyboard on the install they are
  at; a human name never crosses the relay;
- the actor is not one the named install speaks for - the same
  docs/identity/<install>.actors rule the mailbox verifies;
- the command resolves to a Robert-only verb - approve and done never relay.

power_remote.py's signed-mailbox path got this binding first (the signature
names the install; the receiver's own authorization table accepts the actor).
/command is the token-plane version of the same rule - self-asserted, not
proven, which is why the signed request stays the named follow-up.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from directive_queue_mcp import queue_block as qb

# approve and done move a queue row under Robert's powers - they run on the
# install that owns the row, or through the signed mailbox, never the relay.
NEVER_RELAYED = frozenset({"approve", "done"})
NEVER_RELAYED_WHY = ("approve and done are never relayed; run them on the install "
                     "that owns the queue row or through the signed mailbox")


def command_kind(command: str) -> str:
    """The verb `command` resolves to under the router's own classify.

    The spellings collapse to their verb so the Robert-only check cannot be
    dodged by picking a different one: `approve roadmap <repo>` and the
    queue_action fallback (`approve X.md`, `approve 3`) are all "approve".
    """
    from agentflow_chat import router
    kind, payload = router.classify(command)
    if kind == "roadmap":
        return "approve"
    if kind == "queue_action":
        return (payload.split(" ", 1)[0] or kind).lower()
    return kind


def relay_actor_verdict(install: str, actor: str, command_kind: str, *,
                        peers: Iterable[str],
                        speaks_for: Callable[[str, str], bool]) -> str | None:
    """None when the relayed command may proceed; the refusal reason otherwise.

    `peers` is the set of install names this install has configured
    ([collective] peers); `speaks_for` is the mailbox's binding,
    (install, actor) -> bool. Both are caller-supplied so the function stays
    pure - the handler is one call, the tests a table.
    """
    if not install or install not in peers:
        return f"install {install!r} is not a configured peer"
    if actor in qb.HUMAN_ACTORS:
        return (f"actor {actor!r} is a human; a human acts at a keyboard on the "
                "install they are at - a human name never crosses the relay")
    if not speaks_for(install, actor):
        return (f"install {install!r} does not speak for actor {actor!r} "
                f"(docs/identity/{install}.actors)")
    if command_kind in NEVER_RELAYED:
        return NEVER_RELAYED_WHY
    return None
