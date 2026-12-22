"""Per-key retry counts for a remote hub's 429s (mailbox slate M1).

An embedded Store admits relay lines as a courier (mailbox_admission), so the
`to: all` window can no longer refuse them. A *remote* hub reached over
`POST /send` still applies the live-sender cap and answers 429 - and retrying
every round forever was the ~64-refusals-a-round loop this slate ends. A remote
429 is retried RETRIES rounds, then remembered like a permanent refusal.

The counts live in `state_dir/mailbox-relay-ratelimited.json`, the sibling of
the refused-keys file `replicate_once` already keeps.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

FILE = "mailbox-relay-ratelimited.json"
RETRIES = 3                     # rounds a remote 429 gets, then it is permanent


def load(path: Path | None) -> dict:
    """{dedup key: rounds refused}; empty on an absent or unreadable file."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path: Path, counts: dict) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(counts, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


class Attempts:
    """A round's count map, loaded once and written once. A None path counts
    in memory only - replicate_once without a refused_file keeps old behavior."""

    def __init__(self, path: Path | None):
        self.path = Path(path) if path else None
        self.counts = load(self.path)

    def bump(self, key: str) -> int:
        """One more refused round for `key`; returns how many it has seen."""
        self.counts[key] = int(self.counts.get(key) or 0) + 1
        return self.counts[key]

    def save(self) -> None:
        if self.path is not None:
            save(self.path, self.counts)
