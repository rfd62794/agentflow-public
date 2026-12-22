"""Advisory notes for `mailbox_send` (docs/MAIL_FORMATS.md): the kind a typed
`agentflow/1` block calls for, and how a sent text departs from the format. Both
lean on agentflow_loop.mail_block, imported lazily - queue never needs loop - and
neither ever raises, because the message is (or is about to be) sent either way."""

from __future__ import annotations

from typing import Any


def block_kind(text: str) -> str:
    """The kind an `agentflow/1` block in `text` calls for, "" when none or no loop."""
    try:
        from agentflow_loop import mail_block
        return mail_block.type_kind(text)
    except Exception:                                    # noqa: BLE001
        return ""


def format_notes(text: str, sender: str, kind: str = "") -> dict[str, Any]:
    """{"format": [notes], "format_doc": ...} when `text` departs from the format, else {}."""
    try:
        from agentflow_loop import mail_block
        notes = mail_block.lint(text, sender)
        mismatch = mail_block.kind_note(text, kind)
    except Exception:                                    # noqa: BLE001 - mail already sent
        return {}
    notes = notes + [mismatch] if mismatch else notes
    return {"format": notes, "format_doc": "docs/MAIL_FORMATS.md"} if notes else {}
