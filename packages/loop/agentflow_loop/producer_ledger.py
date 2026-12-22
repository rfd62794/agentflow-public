"""producer-sent.json: the producer-side "I already sent this" ledger.

cloud_watch's durable answered-facts stop a re-answer, but they only cover the answer
lane. Producer mail gets a cheaper second guard: identical (to, text) inside a window
is sent once, file-kept under the install's state_dir, pruned on write past a week.
The key is sha256 of `to + "\\n" + text`, so the file never stores the mail body
itself; the value is the epoch it last went out.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

NAME = "producer-sent.json"
WINDOW_S = 86400            # identical (to, text) is blocked for a day
PRUNE_S = 7 * 86400         # entries older than a week drop on the next write


def _key(to: str, text: str) -> str:
    return hashlib.sha256(f"{to}\n{text}".encode("utf-8")).hexdigest()


class SendLedger:
    """seen()/remember() over <state_dir>/producer-sent.json ({hash: epoch})."""

    def __init__(self, state_dir, now=time.time):
        self.path = Path(state_dir) / NAME
        self.now = now

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def seen(self, to: str, text: str, within_s: float = WINDOW_S) -> bool:
        """True when remember() already recorded this (to, text) inside within_s."""
        sent = self._load().get(_key(to, text))
        return sent is not None and self.now() - sent < within_s

    def remember(self, to: str, text: str) -> None:
        """Record the send and drop entries past PRUNE_S in the same write."""
        now = self.now()
        data = {k: v for k, v in self._load().items() if now - v < PRUNE_S}
        data[_key(to, text)] = now
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)
