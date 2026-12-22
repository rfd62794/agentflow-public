"""The website as a chat channel: answers are appended to a file the chat page reads.

It never polls - the web server hands messages to the router directly - so only `send` and
`allowed` exist. `cfg` is filled in by serve.answer with the store path.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from agentflow_chat.message import Message

_WHO_RE = re.compile(r"[^A-Za-z0-9_-]+")


def store(state_dir: Path) -> Path:
    return Path(state_dir) / "web-chat.jsonl"


def clean_who(name) -> str:
    """An actor name safe for the store and the chat page's CSS class - `who` is a
    bulletin-board label, so anything that is not a plain name folds to `agentflow`."""
    cleaned = _WHO_RE.sub("", str(name or ""))[:32]
    return cleaned or "agentflow"


def append(path: Path, who: str, text: str, now: datetime | None = None) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": (now or datetime.now()).strftime("%Y-%m-%d %H:%M"), "who": who, "text": text})
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def allowed(cfg: dict, msg: Message) -> bool:
    return True          # the web server checks its token and origin before anything gets here


def format(message) -> str:
    """The same contract rendering the other channels send; the chat page shows
    the text as stored, so the sender leads it like everywhere else."""
    from agentflow_loop.messages import render
    return render(message)


def poll(cfg: dict, offset, *, timeout: int = 0):
    return [], offset


def send(cfg: dict, chat_id: str, text: str, thread: str | None = None, *, who: str | None = None) -> bool:
    append(Path(cfg["store"]), clean_who(who or "claude"), text)
    return True
