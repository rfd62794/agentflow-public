"""The pure rules of signed mail: what bytes are signed, and who may speak for whom.

Extracted from directive_queue_mcp.identity (Core_Extract, layered migration
step 1). That module keeps every key, file and crypto operation; what lives here
decides nothing by itself that needs I/O, so each I/O-shaped input is a callable
the caller supplies:

- `verify_fn(data, sig, raw_pub) -> bool` - signature check (identity.verify).
- `declared(install) -> set of actor names` - what an install has declared it
  speaks for (identity.actors reads docs/identity/<install>.actors).
- `speaks_for_fn(install, agent) -> bool` - speaks_for with the caller's
  declared-set source already bound (identity.speaks_for binds its `repo`).

None of them has a default: a caller that forgot one must fail, not silently
verify nothing. identity.verdict/speaks_for/known_peer keep their old call
shapes by supplying them.
"""

from __future__ import annotations

from collections.abc import Callable, Collection


def canonical(msg: dict) -> bytes:
    """The signed bytes: at, from, to, text joined by newlines - plus `kind` as a fifth
    field when the message carries a non-default one. "fyi" is the default kind and the
    byte layout treats it exactly like a missing field, so a message signed before `kind`
    existed - or an untyped send today - verifies unchanged, while a typed message cannot
    be re-typed (verdict -> hold, or kind stripped) without invalidating its signature.
    `id` is the hub's, never the sender's. A message the hub forwarded (an ended agent's
    mail) verifies against the address it was sent to, `agent:<forwarded_from>`."""
    to = f"agent:{msg['forwarded_from']}" if msg.get("forwarded_from") else msg.get("to", "")
    fields = [msg.get("at", ""), msg.get("from", ""), to, msg.get("text", "")]
    kind = str(msg.get("kind") or "").strip().lower()
    if kind and kind != "fyi":                       # the default signs as absent
        fields.append(kind)
    return "\n".join(str(v) for v in fields).encode("utf-8")


def speaks_for(install: str, agent: str, declared: Callable[[str], Collection[str]]) -> bool:
    """May `install`'s signing key vouch for mail from `agent`? Yes iff `agent` is in the set
    `install` has declared for itself (always including its own literal name). An empty
    install or agent never speaks, and `declared` is not consulted for it."""
    if not install or not agent:
        return False
    return agent in declared(install)


def verdict(msg: dict, known: dict[str, list[bytes]],
            verify_fn: Callable[[bytes, str, bytes], bool],
            speaks_for_fn: Callable[[str, str], bool]) -> bool | str:
    """True: signed by an accepted key of an install that speaks for its `from` - the
    current key, or a retired one still inside its rotation overlap window. False: a
    signature that fails every accepted key (a retired key past its window, an unknown
    one, or plain forgery), or a good one from an install that does not speak for that
    sender (impersonation). "unsigned": no signature, or a signer with no published
    key."""
    sig, signer = msg.get("sig"), msg.get("sigkey")
    if not sig or not signer or signer not in known:
        return "unsigned"
    if not any(verify_fn(canonical(msg), sig, key) for key in known[signer]):
        return False
    return speaks_for_fn(signer, str(msg.get("from", "")))


def known_peer(agent: str, known: dict[str, list[bytes]],
               speaks_for_fn: Callable[[str, str], bool]) -> bool:
    """Has the install `agent` runs on published a signing key? Then its mail should be signed."""
    return any(speaks_for_fn(install, agent) for install in known)
