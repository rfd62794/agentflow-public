"""The only types adapters and the router share."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Message:
    channel: str            # "telegram", "slack", "cli"
    chat_id: str
    user: str               # the channel's user id (adapters check it against the owner)
    text: str
    thread: str | None = None
    # A button tap rides in as a synthetic message: `text` is the desugared reply and
    # `callback` the channel's own ack/edit handle (Telegram: the callback_query id,
    # the tapped message's id and its text). Plain messages leave it None.
    callback: dict | None = None

    @property
    def key(self) -> str:
        """One conversation per channel, chat and thread."""
        return f"{self.channel}:{self.chat_id}:{self.thread or ''}"


@dataclass(frozen=True)
class Reply:
    text: str
    who: str = "agentflow"      # which agent answered; adapters may show it ("claude", "devin")
