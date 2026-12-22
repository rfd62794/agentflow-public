"""Who a bare `to` name may be: the docs/identity declaration every writer shares.

A bare mailbox name is a dead letter unless an install claims it: the hub's Store.send
already refuses `to` when no <repo>/docs/identity/<install>.actors file declares it
("no install declares X"), while the relay wrote the same undeliverable line without
looking (the 2026-10-10 deep-dive). declared_names() is that union in one place both
sides call; check_declared() is the relay-side refusal; _recipients() - moved out of
mailbox_relay.py when it hit the 600-line cap - is the inbox expansion a send mirrors
into. Renamed agents ride on top through mailbox_alias: redirect() is the send-side
rewrite the hub and relay share, aliases_of() the read-side widening.
"""

from __future__ import annotations

from pathlib import Path


def declared_names(repo) -> set[str]:
    """Every bare name an install declares: identity.actors(repo, <install>) unioned
    over <repo>/docs/identity/*.actors - the same read the hub's _addressable makes."""
    from directive_queue_mcp import identity
    names: set[str] = set()
    for f in sorted((Path(repo) / identity.DIRECTORY).glob("*.actors")):
        names |= identity.actors(repo, f.stem)
    names.discard("")
    return names


def redirect(to: str, repo, known: set, courier: bool = False) -> tuple[bool, str, str]:
    """(ok, final to, "old -> ... -> final" note) for the send guards. A bare `to`
    in `known` passes verbatim; a live alias lands the send on its known target -
    except courier mail, which stays verbatim (its signature covers the old name
    and read-side widening still delivers it). AliasError on an expired alias -
    a refusal, never a silent miss."""
    if to in known:
        return True, to, ""
    from agentflow_loop import mailbox_alias
    final, note = mailbox_alias.resolve(to, mailbox_alias.safe_load(repo))
    if final not in known:
        return False, to, ""
    return True, (to if courier else final), ("" if courier else note)


def check_declared(to: str, repo, roster_names=()) -> str:
    """RelayError for a bare name nobody will ever read; the name the send lands
    on otherwise. `all`, `agent:<id>` and `work:<id>` route by other means (every
    known agent; the hub roster), so they pass unconditionally; a bare name
    passes when docs/identity declares it or the sender's own configuration
    ([mailbox] relay_agents) names it - or when a live mailbox.aliases rule lands
    it on a known name, in which case the resolved target is what the send
    carries and signs."""
    from agentflow_loop.mailbox_relay import RelayError      # late: it imports this module
    from agentflow_loop import mailbox_alias
    to = str(to or "")
    if to == "all" or to.startswith(("agent:", "work:")):
        return to
    known = declared_names(repo) | {str(n) for n in roster_names if str(n).strip()}
    try:
        ok, final, _ = redirect(to, repo, known)
    except mailbox_alias.AliasError as exc:
        raise RelayError(str(exc)) from exc
    if not ok:
        raise RelayError(f"no install declares {to}; add it to "
                         "docs/identity/<install>.actors or [mailbox] relay_agents")
    return final


def aliased(to: str, repo, roster_names=()) -> str:
    """The final name a send to `to` should be signed and stored under, else "":
    routed kinds and declared names are never rewritten (a live name is never
    shadowed), a live alias returns its resolved known target, and an unknown
    name returns "" so the dead-letter guard still refuses the original.
    MailboxError on an expired alias - a refusal, never a silent miss."""
    to = str(to or "")
    if to == "all" or to.startswith(("agent:", "work:")):
        return ""
    known = declared_names(repo) | {str(n) for n in roster_names if str(n).strip()}
    from agentflow_loop import mailbox_alias
    try:
        ok, final, _ = redirect(to, repo, known)
    except mailbox_alias.AliasError as exc:
        from directive_queue_mcp import mailbox_client
        raise mailbox_client.MailboxError(str(exc)) from exc
    return final if ok and final != to else ""


def aliases_of(name: str, repo) -> set[str]:
    """The old names a read as `name` also matches: every alias old-name whose
    chain ends at `name` and is still live (an expired one matches nothing)."""
    from agentflow_loop import mailbox_alias
    aliases = mailbox_alias.safe_load(repo)
    out = set()
    for old in aliases:
        try:
            final, _ = mailbox_alias.resolve(old, aliases)
        except mailbox_alias.AliasError:
            continue                            # expired matches nothing today
        if final == name:
            out.add(old)
    return out


def relay_inbox_lines(branch, agent: str) -> list[dict]:
    """The relay inbox lines a read as `agent` sees: its own file plus every live
    alias's old-name file, de-duplicated by key - mail committed before a rename
    still reaches the renamed agent."""
    from directive_queue_mcp import mailbox_client
    from .mailbox_relay import inbox_path, key_of   # late: it imports this module
    out, seen = [], set()
    for name in [agent] + sorted(aliases_of(agent, mailbox_client.HARNESS_ROOT)):
        for line in branch.lines(inbox_path(name)):     # lines() is the branch seam
            if key_of(line) not in seen:
                seen.add(key_of(line))
                out.append(line)
    return sorted(out, key=mailbox_client.sort_key)


def _recipients(to: str, known: set, members: dict | None = None) -> set:
    """The inbox files a message is mirrored into: a name -> itself; all -> every known
    agent; agent:<id>/work:<id> -> the actors the hub's roster resolves them to (the same
    roster mail already routes through)."""
    from .mailbox import _NAME_RE
    if to == "all":
        return set(known)
    if to.startswith("agent:") and members is not None:
        want = to[len("agent:"):]
        return {actor for actor, recs in members.items()
                for r in recs if r.get("id") == want}
    if to.startswith("work:") and members is not None:
        want = to[len("work:"):]
        return {actor for actor, recs in members.items()
                for r in recs if r.get("work_id") == want}
    return {to} if _NAME_RE.match(to or "") else set()
