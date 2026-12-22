"""The chat feed's non-event sources, split out of watch.py (the 600-line ratchet).

feed_lines - every directive's queue status log as feed lines, newest first.
mail_reader - unread mail to the install's human actor, without marking it read.
intro_line - the B3 header sentence (`agentflow intro`).
numbered_decisions - tick.numbered_decisions, () when it cannot be read.
"""

from __future__ import annotations

import re

#: Queue-block status-log lines look like
#: "2026-09-23 15:46 · dispatcher · Approved → In progress — note"; the time is
#: optional (older entries are date-only).
_LOG_ENTRY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?\s*·\s*(.*)$")


def feed_lines(directives, limit: int) -> tuple[str, ...]:
    """Every directive's queue status log as feed lines, newest first."""
    rows = []
    for d in directives:
        for entry in d.queue_log:
            m = _LOG_ENTRY_RE.match(entry)
            if m:
                stamp = f"{m.group(1)} {m.group(2) or '00:00'}"
                when = m.group(2) or m.group(1)
                rest = m.group(3)
            else:
                stamp, when, rest = "", "", entry
            rows.append((stamp, f"{when} {d.title}: {rest}".strip()))
    rows.sort(key=lambda r: r[0], reverse=True)
    return tuple(line for _stamp, line in rows[:limit])


def mail_reader(settings):
    """(since) -> new messages to the install's human actor, or None when this install has no
    [mailbox]. The TUI keeps its own cursor (tui-mail.json), so reading here never marks mail
    read for `agentflow mailbox read` or the MCP tools."""
    from directive_queue_mcp import config as qconfig
    from directive_queue_mcp import mailbox_client
    actor = qconfig.human_actor("robert-claude")
    s = mailbox_client.settings({"AGENTFLOW_CONFIG": str(getattr(settings, "source", ""))},
                                actor=actor)
    if not s.hubs or not s.token_file:
        return None
    tok = mailbox_client.token(s.token_file)
    return lambda since: mailbox_client.read(s.hubs, tok, actor, since)


def intro_line(settings) -> str:
    """The header sentence (B3): `agentflow intro`, one source of truth for who and what."""
    try:
        from agentflow_loop import intro
        return intro.text(intro.facts(settings))
    except Exception as exc:                                             # noqa: BLE001
        return f"{getattr(settings, 'name', 'AgentFlow')} (intro unavailable: {exc})"


def numbered_decisions(settings) -> tuple:
    """The shared decisions numbering (tick.numbered_decisions); () when it cannot be read -
    the pane says so rather than the window failing."""
    try:
        from agentflow_loop import tick
        return tuple(tick.numbered_decisions(settings))
    except Exception:                                                    # noqa: BLE001
        return ()
