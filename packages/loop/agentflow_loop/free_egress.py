"""The egress boundary's loop side: the scrub hook client.ask applies.

agentflow_free cannot import agentflow_loop (the architecture ratchet
refuses the edge), so client.ask exposes a module-level hook instead:
register() - run from agentflow_loop.__init__ - installs egress_text as it.
From then on every client.ask call scrubs its prompt once, at the top,
before routing.order, the request body or any usage/log line sees it, and a
call with no hook registered fails closed rather than send the raw prompt.

egress_text is also the wrap for the one door client.ask does not cover: a
configured plug-in specialist's own transport -
specialists._resolve_specialist wraps the plug-in's ask() with it.
"""

from __future__ import annotations

from agentflow_loop import free_shadow_scrub


def egress_text(text, settings=None) -> str:
    """`text` safe to send to an outside provider: free_shadow_scrub.egress
    with the install's secrets_file when the settings carrying it is given."""
    return free_shadow_scrub.egress(
        text, secrets_file=getattr(settings, "secrets_file", None))


def token_scrub(text) -> str:
    """The boundary scrub for text being PERSISTED rather than sent -
    call_meta.redact_ids's injected half, for the provider error detail that
    lands in limits.json on a 429. The same shapes as egress_text; no
    settings (no secrets_file) and no truncation."""
    return free_shadow_scrub.egress(text)


def register() -> None:
    """Install egress_text as client.ask's egress hook and token_scrub as
    call_meta.redact_ids's hook. Runs from
    egress_boot when agentflow_free.client is first imported - importing the
    loop package is what closes the boundary. Idempotent. The client import
    stays inside: a module-level one re-enters this very module through
    egress_boot's hook while it is still initializing."""
    from agentflow_free import call_meta, client
    client.set_egress(egress_text)
    call_meta.set_token_scrub(token_scrub)
