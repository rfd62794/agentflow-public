"""The actor a mailbox process settles on - including headless ones.

A scheduled task starts with no AGENTFLOW_AGENT and no DQ_ACTOR, so
mailbox_client.settings() used to fail "no identity" before it could read or
send a word (Mailbox_Headless_Identity_Directive; Robert 2026-10-15: the async
mailbox must not depend on an interactive Claude session). With
`[mailbox] headless_identity = true` - off by default; the controller flips it
per install only after a config backup - settings() falls back to the
install-derived actor: the `[mailbox] headless_actor` base (default
"devin-overseer") scoped through queue_block.INSTALL_SUFFIXES exactly as
config.human_actor does, so tower-b resolves "devin-overseer-tower" - a name
the signer's docs/identity/<install>.actors can declare like any other.

resolve_actor is the pure core - it reads no files and never raises - and
doctor_line builds doctor's `mailbox identity:` row set on top of it.
"""

from __future__ import annotations

_UNSET = {"", "unknown"}
_DEFAULT_BASE = "devin-overseer"


def _clean(value) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in _UNSET else text


def _install_actor(install, block: dict) -> str:
    """human_actor()'s rule with the install handed in, so resolve_actor stays
    pure (config.human_actor would re-read agentflow.toml): the [mailbox]
    headless_actor base - default devin-overseer - plus the install's
    INSTALL_SUFFIXES suffix, lowercased. An install with no suffix row keeps
    the bare base; never invent a suffix for an install we don't recognise."""
    from directive_queue_mcp import queue_block
    base = _clean((block or {}).get("headless_actor")) or _DEFAULT_BASE
    suffix = queue_block.INSTALL_SUFFIXES.get(str(install or "").strip())
    return (f"{base}-{suffix}" if suffix else base).lower()


def resolve_actor(env, install, block) -> tuple[str, str]:
    """(actor, source) for a mailbox identity; ("", "none") when unset.

    Order: AGENTFLOW_AGENT ("env"), DQ_ACTOR ("dq_actor"), then - only when the
    [mailbox] block carries `headless_identity = true` - the install-derived
    default ("install"). "unknown" and empty count as unset at every tier.
    Never raises: a settings() fallback must not become the new thing that
    fails a scheduled task.
    """
    try:
        env, block = env or {}, block or {}
        agent = _clean(env.get("AGENTFLOW_AGENT"))
        if agent:
            return agent, "env"
        actor = _clean(env.get("DQ_ACTOR"))
        if actor:
            return actor, "dq_actor"
        if block.get("headless_identity") is True:
            derived = _install_actor(install, block)
            if derived:
                return derived, "install"
        return "", "none"
    except Exception:                                            # noqa: BLE001
        return "", "none"


def _fix(reason: str) -> str:
    """The one-line fix a doctor `overseer mail:` row appends for a verdict reason."""
    if "not declared by" in reason:
        return "add the actor to docs/identity/<signer>.actors and commit"
    if "retired" in reason or "chain" in reason:
        return "key state - Robert inspects the signer's rotation.json and .revoked"
    if reason.startswith("unsigned"):
        return "no published signing key for the signer - a key step for Robert"
    return "the stored at/from/to/text differ from what was signed"


def doctor_line(env, install, block: dict | None = None, *,
                failed=()) -> list[tuple[bool, str]]:
    """doctor's `mailbox identity:` row set.

    `mailbox identity: <actor> via <source>` names the actor resolve_actor
    settles on and which tier supplied it. While headless_identity is off and
    nothing resolves, the row is the dry run - `via none (flag off, would be
    <actor>)` names what flipping the flag would use. `failed` is the last
    24h's verified-False mail; each distinct verify_reason on a message from an
    overseer adds an `overseer mail: <reason>, fix: <one line>` warn.
    """
    try:
        env = env or {}
        if block is None:
            from directive_queue_mcp import mailbox_client
            block = mailbox_client.config_block(env)
        actor, source = resolve_actor(env, install, block)
        if source == "none":
            text = (f"mailbox identity: none via none (flag off, would be "
                    f"{_install_actor(install, block)})")
        else:
            text = f"mailbox identity: {actor} via {source}"
        rows = [(True, text)]
        reasons = {str(m.get("verify_reason") or "") for m in failed
                   if "overseer" in str(m.get("from") or "")}
        for reason in sorted(reasons - {""}):
            rows.append((False, f"overseer mail: {reason}, fix: {_fix(reason)}"))
        return rows
    except Exception:                                            # noqa: BLE001
        return []


def doctor_rows(settings, install, failed=()) -> list[tuple[bool, str]]:
    """doctor_line for the install whose config file `settings` was loaded from."""
    return doctor_line({"AGENTFLOW_CONFIG": str(getattr(settings, "source", "") or "")}, install,
                       failed=failed)


def fill_agent(agent: str, env: dict, block: dict) -> str:
    """`agent` itself, or the resolved headless actor when it is empty/unknown."""
    if agent and agent != "unknown":
        return agent
    from directive_queue_mcp import config
    return resolve_actor(env, config.install_name(env), block)[0] or agent
