"""Close the Auto_missing-direction rows once the interview is answered.

Each repo with an unfinished direction interview gets one human-only row,
`docs/directives/Auto_missing-direction-direction.md`, assigned to `robert`.
`find_missing_direction` stops producing the finding the moment all six answers
exist - but nothing moved the already-filed row, so it sat Approved forever
(measured on RFD_IT_Services_Site, 2026-10-10). This module is the close pass:
the backlog step calls `close_answered` every tick with the queue's
`service.set_status` bound as `supersede`, and the queue's narrow
`direction-answered:` edge is what lets the policy actor carry it.

`open_rows` doubles as the finder's second dedupe: the generated filename is
fixed, but a row filed under a different `Auto_missing-direction*.md` name
(an older file, a hand rename) is the same open interview and suppresses a
re-file just the same.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_board import direction

#: The note every closure carries. queue_block's `_direction_answered` edge
#: keys on this exact prefix - it is the whole grant, so it lives once, here.
NOTE = "direction-answered: all six answers recorded in docs/DIRECTION.md"

#: The statuses that still wait on something: Done and Superseded are history,
#: and a row already In progress or in Review is past this pass's concern.
OPEN = ("Queued", "Approved", "Blocked", "Draft")


def _rows(repo_root: Path) -> list[tuple[Path, str]]:
    """(path, status) for every `Auto_missing-direction*.md` with a queue block.

    A file that cannot be read or carries no parseable block is skipped: it has
    no status to move, and a mangled row must never stall the pass.
    """
    from directive_queue_mcp import queue_block as qb

    rows = []
    for path in sorted((Path(repo_root) / "docs" / "directives")
                       .glob("Auto_missing-direction*.md")):
        try:
            block = qb.parse(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if block is not None:
            rows.append((path, block.status))
    return rows


def open_rows(repo_root: Path) -> list[Path]:
    """The repo's still-open `Auto_missing-direction*.md` rows - Queued,
    Approved, Blocked or Draft. backlog.already_handled uses this so an open
    row under ANY matching name suppresses a re-file, not just the one the
    generator would write."""
    return [path for path, status in _rows(repo_root) if status in OPEN]


def is_answered(repo_root: Path) -> bool:
    """The interview finished: DIRECTION.md loaded a valid block and all six
    questions have answers. No file, a prose-only file, a broken block and a
    partial one all count as unanswered - those rows stay untouched."""
    d = direction.load(repo_root)
    return d is not None and not d.errors and not direction.unanswered(d)


def close_answered(workspace, repos, *, supersede, log=None) -> list[str]:
    """Supersede every open missing-direction row in each answered repo.

    `supersede(repo, filename, expected_status, note)` is the injected queue
    write. Returns the `repo/filename` strings actually closed; never raises -
    a per-repo failure is logged and that repo is skipped. A refused write (a
    dict carrying "error") is logged and not counted as closed.
    """
    closed = []
    for repo in repos:
        try:
            root = Path(workspace) / repo
            if not is_answered(root):
                continue
            for path, status in _rows(root):
                if status not in OPEN:
                    continue
                result = supersede(repo, path.name, status, NOTE)
                if isinstance(result, dict) and result.get("error"):
                    if log:
                        log(f"direction-closure: {repo}/{path.name}: {result['error']}")
                    continue
                closed.append(f"{repo}/{path.name}")
        except Exception as exc:                          # noqa: BLE001 - never takes the pass down
            if log:
                log(f"direction-closure: {repo}: {exc}")
    return closed
