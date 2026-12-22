"""The `agentflow decisions` reassign nudge (Default_Assignee_Devin_Directive).

A Queued or Approved row sitting on `robert` or `claude-cloud` stalls silently:
no install's dispatcher claims `robert` (a person, not an agent), and
`claude-cloud` self-claims from a GitHub clone so a laptop/tower tick never
picks the row up. Measured 2026-10-06 from the live queue: nine `robert` rows
stale 8-9 days, and `Tower_Install_Live_Config` Blocked on `dispatch refused
every tick: assigned_to robert is not a dispatchable agent (unknown agent)`.

`suggest` is the whole module: candidate rows in, one-line Suggestions out.
Pure - no I/O and no queue writes (the caller attaches each row's parsed
`## Sandbox needs` rules as `row.needs`), and it never reassigns: the digest
shows the line unnumbered so Robert runs `set_directive_status` himself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The assignees nothing dispatches on any install. Install-scoped names
#: (devin-tower, claude-laptop, ...) DO dispatch and are never suggested, and
#: `tobor`/`aider`/the *-any pools are dispatchable lanes of their own.
STALLED_ASSIGNEES = ("robert", "claude-cloud")

#: The statuses a stalled assignee can sit at: Queued waits for approval and
#: Approved waits for a dispatcher that never comes. Blocked/In progress rows
#: already have their own surfaces (stale_blocked, the digest's buckets).
STALLED_STATUSES = ("Queued", "Approved")

#: The decision-only marker: backlog.write_directive's HUMAN_ONLY_KINDS rows
#: (the generated missing-direction question sheets) are written `robert` on
#: PURPOSE - they ask the repo's owner, and their first queue-log line says so.
#: That text, not the filename or the assignee, is the marker: a row that was
#: reassigned away from `robert` earlier keeps the line and stays excluded.
OWNER_MARKER = "asks the repo's owner"

#: A declared `## Sandbox needs` rule naming Tailscale or the live config can
#: only run where a human set it up - suggesting `devin` for one would just
#: dispatch a run that dies on the grant, so the row is never suggested.
_BLOCKED_NEED_RE = re.compile(r"tailscale|live-config", re.IGNORECASE)


@dataclass(frozen=True)
class Suggestion:
    """One stalled row; `line` is the digest's `- <line>` text."""
    repo: str
    file: str
    assigned_to: str

    @property
    def line(self) -> str:
        return (f"{self.repo}/{self.file}: assigned to {self.assigned_to}, "
                "nothing dispatches it - reassign to devin?")


def _status(row) -> str:
    """The row's queue status: `queue_label` (a scanned DirectiveInfo's block
    status) first, a plain `status` attribute as fallback."""
    return str(getattr(row, "queue_label", None)
               or getattr(row, "status", "") or "").strip()


def _file(row) -> str:
    path = getattr(row, "path", None)
    name = getattr(path, "name", None) if path is not None else None
    return str(name or getattr(row, "file", "") or path or "?")


def _asks_owner(row) -> bool:
    """The decision-only marker on the FIRST log line - later entries may be
    requeues or notes; only the creation line carries the generator's intent."""
    log = getattr(row, "queue_log", ()) or ()
    return bool(log) and OWNER_MARKER in str(log[0])


def _blocked_needs(row) -> bool:
    """A needs entry naming tailscale(d)/live-config keeps the row off the list.
    `needs` is what the caller attaches: a sandbox.parse_needs Needs (rules +
    malformed are both scanned - a malformed grant still signals the need) or a
    plain iterable of rule strings; absent reads as none declared, and None
    means the file could not be read, so the row is never suggested blind."""
    needs = getattr(row, "needs", ())
    if needs is None:
        return True
    entries = getattr(needs, "rules", needs)
    malformed = getattr(needs, "malformed", ())
    return any(_BLOCKED_NEED_RE.search(str(rule))
               for rule in (*entries, *malformed))


def _protected(row) -> bool:
    from directive_queue_mcp import config
    return getattr(row, "repo", "") in config.PROTECTED_REPOS


def suggest(rows, now=None) -> list[Suggestion]:
    """The stalled rows among `rows`, in the order given.

    A row is suggested only when ALL hold: status Queued or Approved;
    `assigned_to` is `robert` or `claude-cloud`; its first queue-log line lacks
    the `asks the repo's owner` decision-only marker; no `## Sandbox needs`
    rule names tailscale/tailscaled or live-config; and its repo is not
    protected (directive_queue_mcp.config.PROTECTED_REPOS).

    `now` is accepted for symmetry with the digest's other section helpers;
    nothing here measures age - sitting on one of these assignees IS the stall.
    """
    out = []
    for row in rows or ():
        who = str(getattr(row, "assigned_to", "") or "").strip()
        if _status(row) not in STALLED_STATUSES or who not in STALLED_ASSIGNEES:
            continue
        if _asks_owner(row) or _blocked_needs(row) or _protected(row):
            continue
        out.append(Suggestion(str(getattr(row, "repo", "") or ""), _file(row), who))
    return out
