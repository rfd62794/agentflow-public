"""The one place an outgoing mailbox text gets its automatic session stamp
(agentflow_loop.session_identity) and the per-actor lease check. The CLI
(`mailbox send`, `mailbox relay send`) and the queue MCP `mailbox_send` tool both call
`stamped` once, before send_any signs the text, so the signature covers the stamp.

Warn-only by default (stderr + a `[2nd session on ...]` prefix); refusing is opt-in
(flag, AGENTFLOW_SESSION_STRICT, [mailbox] session_strict). Anything else that goes wrong
fails soft to the unchanged text. send_any and the hub /send are deliberately NOT stamping
points: send_any also carries automated mail and the CLI stamps before calling it, and the
hub relays already-stamped mail."""

from __future__ import annotations

import sys


def session_state_dir():
    """The install's state dir for the session lease, or None (no config, no lease)."""
    try:
        from agentflow_loop import config
        return config.load().state_dir
    except Exception:                                                    # noqa: BLE001
        return None


def stamped(agent: str, block: dict | None, text: str, *, refuse: bool = False,
            state_dir_fn=None, error=RuntimeError) -> str:
    """`text` with the session stamp and, when another live session holds `agent`'s lease,
    the `[2nd session ...]` prefix plus a stderr warning. Already-stamped text is returned
    as is (never stamped twice). Raises `error` only in opted-in strict mode."""
    from agentflow_loop import session_identity as si
    try:
        me = si.derive()
        if f"[session {me.stamp_label}]" in text:
            return text
        sd = (state_dir_fn or session_state_dir)() if agent and agent != "unknown" else None
        verdict = si.check(sd, agent, me)
        prefix = si.prefix_for(agent, me, verdict)
        if verdict.second:
            print(si.warning_for(agent, me, verdict), file=sys.stderr)
            if si.strict_wanted(refuse, block):
                raise error(f"refusing to send: {prefix}")
        return si.stamp_text(text, me, prefix)
    except error:
        raise
    except Exception:                                                    # noqa: BLE001
        return text


def send(route, s, to: str, text: str, **kw):
    """The queue MCP `mailbox_send` road: stamp `text` once (this install's [mailbox] block
    decides strict mode), then route.send_any it. Returns send_any's (via, seq, why)."""
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block()
    text = stamped(s.agent, block, text, error=mailbox_client.MailboxError)
    return route.send_any(s, block, to, text, **kw)
