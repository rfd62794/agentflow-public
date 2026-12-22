"""Which pause-rule code wrote a budget picture.

2026-12-03: `agentflow budget` printed "Claude: PAUSED - window ~238% used"
right above an official "5h 28%" line, after PR #1248 had made a fresh
official 5h reading decide that gate. The picture was not wrong for the code
that wrote it: budget-status.json is written by whichever process refreshes
it, and long-running processes (a `pulse --serve` started the day before, a
tick that imported its modules while the live checkout sat mid-rebase on a
mirror without #1248) kept the OLD policy in memory. Readers served that
cached picture for its whole freshness window.

`LOADED` is the fingerprint of the deciding modules' source as this process
imported them; refresh() stamps it into the picture. `on_disk()` is the same
fingerprint of the files as they are now. A reader whose on-disk fingerprint
differs from the picture's stamp - or a picture with no stamp at all, written
before this existed - recomputes instead of serving it.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

_HERE = Path(__file__).resolve().parent
#: The modules whose code decides a verdict or the ledgers it reads.
DECIDING = ("policy.py", "report.py", "claude.py", "snapshots.py", "code_version.py")


def _fingerprint() -> str:
    digest = hashlib.sha1()
    for name in DECIDING:
        try:
            digest.update((_HERE / name).read_bytes())
        except OSError:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()[:12]


def on_disk() -> str:
    """The deciding modules' fingerprint as the files stand right now."""
    return _fingerprint()


#: Captured once, at import: the code this process actually runs.
LOADED = _fingerprint()
