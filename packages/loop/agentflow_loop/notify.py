"""How the loop reaches Robert. The core ships a file digest; installs may name another notifier."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Protocol

from agentflow_loop import messages
from agentflow_loop.messages import Message

HEADER = "# AgentFlow digest\n\nNewest first. `agentflow status` summarises this file.\n\n"


class Notifier(Protocol):
    """`text` is always the rendered message. `message` carries the structured
    contract when the caller has it; a notifier that only wants text can ignore
    it (messages.deliver falls back for legacy callables)."""

    def notify(self, text: str, *, urgent: bool = False, message: Message | None = None) -> str: ...


class FileNotifier:
    def __init__(self, settings, max_entries: int = 200):
        self.path = Path(settings.digest)
        self.max_entries = max_entries

    def notify(self, text: str, *, urgent: bool = False, message: Message | None = None,
               now: datetime | None = None) -> str:
        now = now or datetime.now()
        if message is not None:
            text = messages.render(message)
        entry = f"- {now:%Y-%m-%d %H:%M} {'URGENT ' if urgent else ''}{' '.join(text.split())}"
        try:
            old = [l for l in self.path.read_text(encoding="utf-8").splitlines() if l.startswith("- ")]
        except OSError:
            old = []
        body = HEADER + "\n".join([entry] + old[: self.max_entries - 1]) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp, self.path)
        return "sent"
