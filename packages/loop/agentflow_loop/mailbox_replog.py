"""The replicator's own log: what each round did, kept on disk
(Mailbox_Lag_And_Health_Directive).

The hub runs under pythonw - no stdout - and replicate_loop's only output was a
print(), so a round's verdict (in/out/skipped, or the exception it survived) was
recorded nowhere and a quiet hub left no trace it was alive. `make_sink` hands the
loop a sink that timestamps each line into <state_dir>/mailbox-replicate.log
through a rotating file handler and still prints it where a console exists.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FILE = "mailbox-replicate.log"
MAX_BYTES = 524288               # ~0.5 MB a file: months of one-line rounds
BACKUPS = 3                      # live file + .1/.2/.3: 4 files on disk at most


def make_sink(state_dir):
    """replicate_loop's default sink: append `line`, timestamped, to
    <state_dir>/mailbox-replicate.log (rotating at MAX_BYTES, BACKUPS backups)
    and also print it, so a console run still shows the rounds live. The logger
    is named for the file, so two sinks on one state_dir share one handler."""
    path = Path(state_dir) / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"agentflow_loop.mailbox_replog.{path}")
    logger.setLevel(logging.INFO)
    logger.propagate = False                       # the print IS the console copy
    if not logger.handlers:
        handler = RotatingFileHandler(path, maxBytes=MAX_BYTES,
                                      backupCount=BACKUPS, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        logger.addHandler(handler)

    def sink(line) -> None:
        logger.info("%s", line)
        print(line, flush=True)

    return sink
